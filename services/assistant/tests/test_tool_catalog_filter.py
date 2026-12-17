"""The model only sees the tool families the sentence points at.

Every registered tool used to be pasted into one system message with its full
argument schema. With sixty tools a 3B model picks the wrong one, so the
catalog is filtered per turn and capped.
"""

from jarvis.orchestration.orchestrator import (
    _MAX_CATALOG_TOOLS,
    _relevant_tools,
)
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolDefinition, build_default_registry

_CATALOG_CAP_LIMIT = 22


def _tool(tool_id: str, group: str) -> ToolDefinition:
    return ToolDefinition(
        id=tool_id,
        description=f"{tool_id} does something",
        input_schema={"type": "object", "properties": {}},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="files:read",
        timeout_s=5.0,
        group=group,
    )


def test_plain_conversation_only_advertises_core_tools() -> None:
    tools = [_tool("core_one", "core"), _tool("delete_path", "files")]

    chosen = _relevant_tools(tools, "how are you doing today")

    assert [tool.id for tool in chosen] == ["core_one"]


def test_a_sentence_about_files_advertises_the_file_tools() -> None:
    tools = [_tool("core_one", "core"), _tool("delete_path", "files")]

    chosen = _relevant_tools(tools, "delete this folder please")

    assert [tool.id for tool in chosen] == ["core_one", "delete_path"]


def test_two_families_can_be_advertised_at_once() -> None:
    tools = [
        _tool("core_one", "core"),
        _tool("launch_app", "apps"),
        _tool("office_document", "office"),
        _tool("set_volume", "system"),
    ]

    chosen = _relevant_tools(tools, "open excel and add a chart")

    assert [tool.id for tool in chosen] == ["core_one", "launch_app", "office_document"]


def test_core_tools_come_first_so_they_survive_the_cap() -> None:
    tools = [_tool(f"file_{index:02d}", "files") for index in range(30)]
    tools.append(_tool("core_one", "core"))

    chosen = _relevant_tools(tools, "copy the file")

    assert len(chosen) == _MAX_CATALOG_TOOLS
    assert chosen[0].id == "core_one"


def test_the_real_registry_carries_groups() -> None:
    registry = build_default_registry()
    groups = {tool.id: tool.group for tool in registry.list_tools()}

    assert groups["office_document"] == "office"
    assert groups["open_application"] == "apps"
    assert groups["get_top_news"] == "web"
    assert groups["get_current_datetime"] == "core"


def test_act_is_always_advertised_even_outside_core() -> None:
    tools = [
        _tool("core_one", "core"),
        _tool("act", "desktop"),
        _tool("delete_path", "files"),
    ]

    chosen = _relevant_tools(tools, "how are you doing today")

    ids = [tool.id for tool in chosen]
    assert "act" in ids
    assert "delete_path" not in ids
    assert ids[0] == "core_one"


def test_act_survives_the_catalog_cap() -> None:
    tools = [_tool(f"aaaa_{index:02d}", "core") for index in range(30)]
    tools.append(_tool("act", "desktop"))
    tools.append(_tool("other", "files"))

    chosen = _relevant_tools(tools, "tell me something")

    assert len(chosen) == _MAX_CATALOG_TOOLS
    assert any(tool.id == "act" for tool in chosen)


def test_control_request_advertises_key_desktop_tools_within_cap() -> None:
    registry = build_default_registry()
    chosen = _relevant_tools(registry.list_tools(), "take control of my pc")

    ids = {tool.id for tool in chosen}
    for expected in ("act", "open_application", "launch_app", "click_at", "type_text"):
        assert expected in ids, expected
    assert len(chosen) <= _MAX_CATALOG_TOOLS
    assert _MAX_CATALOG_TOOLS <= _CATALOG_CAP_LIMIT


def test_mouse_cursor_control_hints_select_the_input_family() -> None:
    tools = [_tool("core_one", "core"), _tool("type_text", "input"), _tool("delete_path", "files")]

    for utterance in (
        "where is the cursor",
        "switch the drive mode",
        "guide me through this",
        "use the pc",
        "act on the screen",
    ):
        chosen = _relevant_tools(tools, utterance)
        assert any(tool.id == "type_text" for tool in chosen), utterance
        assert not any(tool.id == "delete_path" for tool in chosen), utterance


def test_ordinary_words_do_not_trigger_control_desktop_tools() -> None:
    tools = [
        _tool("core_one", "core"),
        _tool("type_text", "input"),
        _tool("delete_path", "files"),
    ]

    chosen = _relevant_tools(tools, "contact my friend about the exact action")

    assert [tool.id for tool in chosen] == ["core_one"]
