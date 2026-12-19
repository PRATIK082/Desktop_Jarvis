"""Hermetic tests for optional EditorControl registration in the registry.

The editor/IDE module is loaded lazily from ``jarvis.tools.win.editor``.
These tests inject a fake module (real OS calls are never made) and verify
that registry construction still succeeds when the module is unavailable.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

import pytest

import jarvis.tools.win as win_pkg
from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolResult,
    build_default_registry,
)


class _FakeEditorControl(Tool):
    def __init__(self) -> None:
        super().__init__(
            ToolDefinition(
                id="editor_control",
                description="Fake editor control for registration tests.",
                input_schema={
                    "type": "object",
                    "properties": {"action": {"type": "string"}},
                    "required": ["action"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="input:control",
                timeout_s=30.0,
            )
        )

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"action": args.get("action")},
            message="Editor action accepted.",
            verdict="done",
        )


def test_registry_registers_editor_control_when_module_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.tools.win.editor")
    fake_module.EditorControl = _FakeEditorControl  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.editor", fake_module)
    monkeypatch.setattr(win_pkg, "editor", fake_module, raising=False)

    registry = build_default_registry()

    tool = registry.get("editor_control")
    assert tool is not None
    assert isinstance(tool, _FakeEditorControl)
    assert tool.definition.id == "editor_control"
    assert tool.definition.risk_level == RiskLevel.LEVEL_2
    assert tool.definition.permission_category == "input:control"
    definitions = {definition.id: definition for definition in registry.list_tools()}
    assert definitions["editor_control"].group == "apps"

    result = registry.execute("editor_control", {"action": "quick_open", "path": "a.py"})
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["action"] == "quick_open"


def test_registry_registers_editor_control_via_module_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.tools.win.editor")
    registered: list[Any] = []

    def fake_register(registry: Any) -> None:
        tool = _FakeEditorControl()
        registered.append(tool)
        registry.register(tool)

    fake_module.register = fake_register  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.editor", fake_module)
    monkeypatch.setattr(win_pkg, "editor", fake_module, raising=False)

    registry = build_default_registry()

    assert len(registered) == 1
    assert registry.get("editor_control") is registered[0]


def test_registry_constructs_when_editor_module_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.editor", None)
    if hasattr(win_pkg, "editor"):
        monkeypatch.delattr(win_pkg, "editor")

    registry = build_default_registry()

    assert registry.get("get_current_datetime") is not None
    assert registry.get("open_application") is not None


def test_policy_auto_allows_editor_control_and_news() -> None:
    engine = PolicyEngine()
    editor = engine.evaluate(
        tool_id="editor_control",
        args={"action": "find_text", "text": "needle"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="input:control",
    )
    assert editor.decision is PolicyDecision.ALLOW
    assert editor.requires_approval is False

    wrong_category = engine.evaluate(
        tool_id="editor_control",
        args={"action": "find_text"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:launch",
    )
    assert wrong_category.decision is PolicyDecision.REQUIRE_APPROVAL

    news = engine.evaluate(
        tool_id="get_top_news",
        args={"query": "India", "limit": 10},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="network:read",
    )
    assert news.decision is PolicyDecision.ALLOW
    assert news.requires_approval is False
