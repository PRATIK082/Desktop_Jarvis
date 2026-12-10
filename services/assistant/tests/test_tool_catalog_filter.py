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
