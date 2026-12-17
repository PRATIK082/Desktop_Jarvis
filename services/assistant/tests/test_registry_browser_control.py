"""Hermetic tests for optional BrowserControl registration and policy wiring.

``BrowserControl`` lives in ``jarvis.tools.win.browser_actions`` and is loaded
lazily by ``build_default_registry``. These tests inject a fake module so no
real browser, UI or network action is ever performed.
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

_BROWSER_TIMEOUT_S = 30.0


class _FakeBrowserControl(Tool):
    def __init__(self) -> None:
        super().__init__(
            ToolDefinition(
                id="browser_control",
                description="Fake browser control for registration tests.",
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
            message="Browser action accepted.",
            verdict="done",
        )


def test_registry_registers_browser_control_when_module_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.tools.win.browser_actions")
    fake_module.BrowserControl = _FakeBrowserControl  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.browser_actions", fake_module)
    monkeypatch.setattr(win_pkg, "browser_actions", fake_module, raising=False)

    registry = build_default_registry()

    tool = registry.get("browser_control")
    assert tool is not None
    assert isinstance(tool, _FakeBrowserControl)
    assert tool.definition.id == "browser_control"
    assert tool.definition.risk_level == RiskLevel.LEVEL_2
    assert tool.definition.permission_category == "input:control"
    assert tool.definition.timeout_s == _BROWSER_TIMEOUT_S
    definitions = {definition.id: definition for definition in registry.list_tools()}
    assert definitions["browser_control"].group == "web"

    result = registry.execute("browser_control", {"action": "read_page"})
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["action"] == "read_page"


def test_registry_registers_browser_control_via_module_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.tools.win.browser_actions")
    registered: list[Any] = []

    def fake_register(registry: Any) -> None:
        tool = _FakeBrowserControl()
        registered.append(tool)
        registry.register(tool)

    fake_module.register = fake_register  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.browser_actions", fake_module)
    monkeypatch.setattr(win_pkg, "browser_actions", fake_module, raising=False)

    registry = build_default_registry()

    assert len(registered) == 1
    assert registry.get("browser_control") is registered[0]


def test_registry_constructs_when_browser_actions_module_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.browser_actions", None)
    if hasattr(win_pkg, "browser_actions"):
        monkeypatch.delattr(win_pkg, "browser_actions")

    registry = build_default_registry()

    assert registry.get("get_current_datetime") is not None
    assert registry.get("office_document") is not None
    assert registry.get("browser_control") is None


def test_registry_survives_browser_module_register_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.tools.win.browser_actions")

    def broken_register(registry: Any) -> None:
        del registry
        message = "broken optional module"
        raise RuntimeError(message)

    fake_module.register = broken_register  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.tools.win.browser_actions", fake_module)
    monkeypatch.setattr(win_pkg, "browser_actions", fake_module, raising=False)

    registry = build_default_registry()

    assert registry.get("get_current_datetime") is not None
    assert registry.get("browser_control") is None


def test_policy_auto_allows_browser_control_with_matching_category() -> None:
    engine = PolicyEngine()
    allowed = engine.evaluate(
        tool_id="browser_control",
        args={"action": "next_tab"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="input:control",
    )
    assert allowed.decision is PolicyDecision.ALLOW
    assert allowed.requires_approval is False

    wrong_category = engine.evaluate(
        tool_id="browser_control",
        args={"action": "next_tab"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="web:read",
    )
    assert wrong_category.decision is PolicyDecision.REQUIRE_APPROVAL
    assert wrong_category.requires_approval is True
