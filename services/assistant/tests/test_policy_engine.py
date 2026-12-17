"""Policy engine approval rules (hermetic, no tool execution)."""

from __future__ import annotations

import importlib.util

import pytest

from jarvis.policy.engine import (
    _AUTO_ALLOW_LEVEL2,
    PolicyDecision,
    PolicyEngine,
    RiskLevel,
)
from jarvis.tools.registry import build_default_registry

_BENIGN_DESKTOP_TOOLS = [
    ("open_application", "apps:launch"),
    ("open_url", "url:open"),
    ("type_text", "input:control"),
    ("editor_control", "input:control"),
    ("browser_control", "input:control"),
    ("focus_window", "apps:control"),
    ("click_at", "input:control"),
    ("get_top_news", "network:read"),
    ("web_search", "web:read"),
    ("show_desktop_notification", "notification:show"),
    ("create_text_file", "filesystem:write"),
    ("update_text_file", "filesystem:write"),
    ("copy_text_to_clipboard", "clipboard:write"),
    ("get_screen_layout", "screen:read"),
]


def _editor_module_available() -> bool:
    return importlib.util.find_spec("jarvis.tools.win.editor") is not None


def _browser_module_available() -> bool:
    return importlib.util.find_spec("jarvis.tools.win.browser_actions") is not None


def _optional_module_absent(tool_id: str) -> bool:
    if tool_id == "editor_control":
        return not _editor_module_available()
    if tool_id == "browser_control":
        return not _browser_module_available()
    return False

_DESTRUCTIVE_TOOLS = (
    "delete_path",
    "move_path",
    "rename_path",
    "sleep_pc",
    "empty_recycle_bin",
    "close_application",
    "run_coding_agent",
)


def test_allowlisted_app_launch_is_auto_approved() -> None:
    """open_application's name is enum-restricted to a fixed allowlist."""
    result = PolicyEngine().evaluate(
        tool_id="open_application",
        args={"name": "notepad"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="apps:launch",
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


def test_allowlisted_url_open_is_auto_approved() -> None:
    result = PolicyEngine().evaluate(
        tool_id="open_url",
        args={"url": "https://example.com"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="url:open",
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


def test_every_level1_read_is_auto_approved() -> None:
    """Reads never change state, and a card breaks a hands-free flow.

    Level 1 was gated behind an approval card unless the tool was on a narrow
    allowlist. The orchestrator drops any decision that is not ALLOW, so every
    deterministic read intent ("what is on my screen", "list my windows") was
    silently abandoned and fell back to the language model.
    """
    result = PolicyEngine().evaluate(
        tool_id="clipboard_read",
        args={},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="clipboard:read",
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


def test_non_allowlisted_level2_tools_still_require_approval() -> None:
    """Tools outside the benign map keep their approval card at Level 2."""
    result = PolicyEngine().evaluate(
        tool_id="create_reminder",
        args={"title": "Call back", "due_at": "2026-01-01T09:00:00"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="scheduler:write",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL
    assert result.requires_approval is True


@pytest.mark.parametrize(("tool_id", "category"), _BENIGN_DESKTOP_TOOLS)
def test_benign_desktop_tools_are_auto_approved(tool_id: str, category: str) -> None:
    """Everyday desktop actions run without an approval card at Level 2."""
    result = PolicyEngine().evaluate(
        tool_id=tool_id,
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category=category,
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


@pytest.mark.parametrize(("tool_id", "category"), _BENIGN_DESKTOP_TOOLS)
def test_benign_desktop_tools_require_matching_category(tool_id: str, category: str) -> None:
    """A mismatched category cannot ride the Level 2 auto-allow map."""
    result = PolicyEngine().evaluate(
        tool_id=tool_id,
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category=f"{category}:wrong",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL
    assert result.requires_approval is True


def test_additive_document_writes_are_auto_approved() -> None:
    """Excel/Word opened but nothing happened: the intent was never allowed.

    Every office action only adds (a sheet, cells, a chart, appended text), so
    a spoken instruction is the authorization and no card is needed.
    """
    result = PolicyEngine().evaluate(
        tool_id="office_document",
        args={"app": "excel", "action": "add_sheet", "name": "Pratik"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:write",
    )
    assert result.decision is PolicyDecision.ALLOW


def test_granting_a_folder_needs_no_card() -> None:
    result = PolicyEngine().evaluate(
        tool_id="grant_workspace_access",
        args={"path": r"D:\Project\Api"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="workspace:grant",
    )
    assert result.decision is PolicyDecision.ALLOW


def test_a_wrong_category_does_not_ride_the_level2_allowlist() -> None:
    result = PolicyEngine().evaluate(
        tool_id="office_document",
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:delete",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL


def test_every_auto_allow_entry_matches_a_registered_tool() -> None:
    """A renamed tool or changed category must not silently diverge from policy."""
    registry = build_default_registry()
    for tool_id, category in _AUTO_ALLOW_LEVEL2.items():
        tool = registry.get(tool_id)
        if tool is None and _optional_module_absent(tool_id):
            # EditorControl and BrowserControl ship in optional modules; when
            # present they are registered and must match the policy map.
            continue
        assert tool is not None, f"{tool_id} is not registered"
        assert tool.definition.permission_category == category


def test_every_auto_allow_entry_allows_at_level2() -> None:
    """Each map entry must actually match its category at Level 2."""
    engine = PolicyEngine()
    for tool_id, category in _AUTO_ALLOW_LEVEL2.items():
        result = engine.evaluate(
            tool_id=tool_id,
            args={},
            risk_level=RiskLevel.LEVEL_2,
            permission_category=category,
        )
        assert result.decision is PolicyDecision.ALLOW, tool_id
        assert result.requires_approval is False


def test_every_auto_allow_entry_is_allowed_at_its_registered_risk_level() -> None:
    """A map entry registered as Level 3 would still be denied at runtime."""
    registry = build_default_registry()
    engine = PolicyEngine()
    for tool_id in _AUTO_ALLOW_LEVEL2:
        tool = registry.get(tool_id)
        if tool is None and _optional_module_absent(tool_id):
            continue
        assert tool is not None, f"{tool_id} is not registered"
        definition = tool.definition
        result = engine.evaluate(
            tool_id=tool_id,
            args={},
            risk_level=RiskLevel(int(definition.risk_level)),
            permission_category=definition.permission_category,
        )
        assert result.decision is PolicyDecision.ALLOW, (tool_id, definition.risk_level)


def test_destructive_desktop_actions_still_ask() -> None:
    """Delete, move, sleep, close and coding agents never auto-allow."""
    registry = build_default_registry()
    engine = PolicyEngine()
    for tool_id in _DESTRUCTIVE_TOOLS:
        assert tool_id not in _AUTO_ALLOW_LEVEL2, tool_id
        tool = registry.get(tool_id)
        assert tool is not None, tool_id
        definition = tool.definition
        result = engine.evaluate(
            tool_id=tool_id,
            args={},
            risk_level=definition.risk_level,
            permission_category=definition.permission_category,
        )
        # Level 3 is denied by default; Level 2 without an entry asks first.
        assert result.decision is not PolicyDecision.ALLOW, tool_id
        if definition.risk_level is RiskLevel.LEVEL_3:
            assert result.decision is PolicyDecision.DENY, tool_id
        else:
            assert result.decision is PolicyDecision.REQUIRE_APPROVAL, tool_id
            assert result.requires_approval is True
