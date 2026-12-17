"""Regression tests for verdict-checked tools (E5).

Covers the E5 findings: ToolRegistry.execute() used to rebuild ToolResult
WITHOUT the verdict field (silently discarding tool-set verdicts); stubs
reported ok=True with did-nothing payloads; ListRunningApplications was an
empty stub; the orchestrator prompt had no verdict-speaking rules.

Hermetic: no live Ollama, no UI, no real side effects (open_application launch
paths are exercised with stubbed shell/browser seams, never launched for real).
"""

from __future__ import annotations

import os
from typing import Any

import jarvis.tools.registry as registry_module
from jarvis.orchestration.orchestrator import Orchestrator
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.providers.base import MockOllamaProvider as MockOllama
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    build_default_registry,
)


def _definition(tool_id: str) -> ToolDefinition:
    return ToolDefinition(
        id=tool_id,
        description="test tool",
        input_schema={"type": "object", "properties": {}},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="test",
        timeout_s=5.0,
    )


class _UnverifiedTool(Tool):
    """Test double: reports ok=True but verdict unverified."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"note": "could not confirm"},
            verdict="unverified",
        )


def test_execute_preserves_tool_verdict() -> None:
    registry = ToolRegistry()
    registry.register(_UnverifiedTool(_definition("probe_unverified")))
    result = registry.execute("probe_unverified", {})
    assert result.verdict == "unverified"
    assert result.ok is True


def test_execute_default_verdict_done_when_ok() -> None:
    registry = build_default_registry()
    result = registry.execute("get_current_datetime", {})
    assert result.ok is True
    assert result.verdict == "done"


def test_list_running_applications_is_real() -> None:
    registry = build_default_registry()
    result = registry.execute("list_running_applications", {})
    assert result.ok is True, result
    apps = result.result.get("applications")
    assert isinstance(apps, list) and len(apps) > 0
    assert result.verdict == "done"


def test_memory_stub_verdict_unverified() -> None:
    registry = build_default_registry()
    result = registry.execute("search_local_memories", {"query": "test"})
    assert result.verdict == "unverified"
    assert result.message


def test_clipboard_read_is_real_or_unsupported() -> None:
    registry = build_default_registry()
    result = registry.execute("get_clipboard_text", {})
    if os.name == "nt":
        assert result.ok is True
        assert "text" in result.result
        assert result.verdict == "done"
    else:
        assert result.ok is False
        assert result.error_code == "unsupported_platform"


def test_open_application_rejects_unknown_app(monkeypatch: Any) -> None:
    registry = build_default_registry()
    # Hermetic: no user data alias, no catalog scan, no PATH lookup.
    monkeypatch.setattr(registry_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(registry_module, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(registry_module, "_match_installed_app", lambda name: None)
    monkeypatch.setattr(registry_module, "_resolve_executable", lambda name: None)
    result = registry.execute("open_application", {"name": "definitely-not-allowed"})
    assert result.ok is False
    assert result.error_code == "app_not_found"
    assert result.verdict == "ask"


def test_open_url_rejects_non_http_scheme() -> None:
    registry = build_default_registry()
    result = registry.execute("open_url", {"url": "file:///etc/passwd"})
    assert result.ok is False
    assert result.error_code == "invalid_scheme"


def test_open_url_reports_done_when_the_browser_accepted_it(monkeypatch: Any) -> None:
    """webbrowser.open returning True IS the success signal for this tool."""
    registry = build_default_registry()
    monkeypatch.setattr(registry_module.webbrowser, "open", lambda *a, **k: True)
    result = registry.execute("open_url", {"url": "https://example.com"})
    assert result.ok is True
    assert result.verdict == "done"


def test_open_url_reports_failed_when_the_browser_rejected_it(monkeypatch: Any) -> None:
    registry = build_default_registry()
    monkeypatch.setattr(registry_module.webbrowser, "open", lambda *a, **k: False)
    result = registry.execute("open_url", {"url": "https://example.com"})
    assert result.ok is False
    assert result.verdict == "failed"


def test_open_application_does_not_report_unverified_for_a_shell_uri(
    monkeypatch: Any,
) -> None:
    """A shell URI handler (ms-settings:) has no process to poll; the launch is real."""
    registry = build_default_registry()
    monkeypatch.setattr(registry_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        registry_module,
        "_resolve_user_app",
        lambda name: {"name": "Settings", "target": "ms-settings:", "source": "user_data"},
    )
    launched: list[str] = []
    monkeypatch.setattr(registry_module, "_launch_with_shell", launched.append)
    result = registry.execute("open_application", {"name": "settings"})
    assert result.ok is True
    assert result.verdict == "done"
    assert launched == ["ms-settings:"]


def test_open_application_opens_drive_with_done_verdict(monkeypatch: Any) -> None:
    registry = build_default_registry()
    monkeypatch.setattr(registry_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(registry_module, "_resolve_user_app", lambda name: None)
    launched: list[str] = []
    monkeypatch.setattr(registry_module, "_launch_with_shell", launched.append)
    result = registry.execute("open_application", {"name": "C drive"})
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == "C:\\"
    assert launched == ["C:\\"]


def test_open_application_opens_url_with_done_verdict(monkeypatch: Any) -> None:
    registry = build_default_registry()
    monkeypatch.setattr(registry_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(registry_module, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(registry_module.webbrowser, "open", lambda *a, **k: True)
    result = registry.execute(
        "open_application", {"name": "https://example.com"}
    )
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["url"] == "https://example.com"
    assert result.result["opened"] is True


def test_notification_stub_verdict_started() -> None:
    registry = build_default_registry()
    result = registry.execute("show_desktop_notification", {"title": "t", "body": "b"})
    assert result.verdict == "started"


def test_scheduler_stub_verdict_ask() -> None:
    registry = build_default_registry()
    result = registry.execute("create_reminder", {"text": "x", "at": "tomorrow"})
    assert result.verdict == "ask"


def test_model_shaped_app_args_pass_proposal_validation() -> None:
    registry = build_default_registry()
    orchestrator = Orchestrator(
        ollama=MockOllama(), registry=registry, policy=PolicyEngine()
    )
    for tool_id in ("open_application", "launch_app"):
        for args in (
            {"application": "Excel", "mode": "new_window"},
            {"app": "Excel"},
            {"target": "Excel", "mode": "new_window"},
        ):
            validation = orchestrator._validate_proposal(  # noqa: SLF001
                tool_id, args
            )
            assert validation.ok is True, (tool_id, args, validation.error)
        normalized = orchestrator._normalize_tool_arguments(  # noqa: SLF001
            tool_id, {"target": "Excel", "mode": "new_window"}
        )
        assert normalized["name"] == "Excel"
        assert orchestrator._validate_proposal(tool_id, normalized).ok is True  # noqa: SLF001


def test_open_application_executes_model_shaped_args(monkeypatch: Any) -> None:
    registry = build_default_registry()
    monkeypatch.setattr(registry_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        registry_module,
        "_resolve_user_app",
        lambda name: {"name": "Excel", "target": "excel.exe", "source": "user_data"},
    )
    monkeypatch.setattr(
        registry_module, "_resolve_executable", lambda target: r"C:\Office\excel.exe"
    )
    launched: list[list[str]] = []
    monkeypatch.setattr(
        registry_module.subprocess,
        "Popen",
        lambda argv, **kwargs: launched.append(argv)
        or type("P", (), {"pid": 7, "poll": lambda self: None})(),
    )
    result = registry.execute(
        "open_application", {"application": "Excel", "mode": "new_window"}
    )
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "Excel"
    assert launched == [[r"C:\Office\excel.exe"]]


def test_system_prompt_has_verdict_speaking_rules() -> None:
    orchestrator = Orchestrator(
        ollama=MockOllama(), registry=ToolRegistry(), policy=PolicyEngine()
    )
    prompt = orchestrator._system_prompt("conversation", {})
    for word in ("done", "unverified", "failed", "ask", "started"):
        assert word in prompt
    assert "never claim success" in prompt
