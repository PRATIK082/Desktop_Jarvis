"""Tests for the ActTool wrapper and its schema/verdicts."""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.act import service as act_service
from jarvis.act.service import ActService
from jarvis.act.tool import ActTool
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolResult


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail_on: set[str] = set()

    def _record(self, name: str, *args: Any) -> str:
        self.calls.append((name, args))
        if name in self.fail_on:
            message = f"{name} failed"
            raise RuntimeError(message)
        return f"{name} ok"

    def move_pointer(self, x: int, y: int) -> str:
        return self._record("move_pointer", x, y)

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> str:
        return self._record("click", x, y, button, count)

    def double_click(self, x: int, y: int) -> str:
        return self._record("double_click", x, y)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        return self._record("drag", x1, y1, x2, y2)

    def scroll(self, x: int, y: int, dx: int, dy: int) -> str:
        return self._record("scroll", x, y, dx, dy)

    def type_text(self, text: str) -> str:
        return self._record("type_text", text)

    def press_keys(self, keys: list[str]) -> str:
        return self._record("press_keys", list(keys))

    def hold_key(self, key: str) -> str:
        return self._record("hold_key", key)

    def release_key(self, key: str) -> str:
        return self._record("release_key", key)

    def inspect(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        return {}

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        return {}

    def open_target(self, target: str) -> str:
        return self._record("open_target", target)

    def focus_element(self, element: dict[str, Any]) -> str:
        return self._record("focus_element")

    def click_element(
        self, element: dict[str, Any], button: str = "left", count: int = 1
    ) -> str:
        return self._record("click_element", button, count)

    def type_into_element(self, element: dict[str, Any], text: str) -> str:
        return self._record("type_into_element", text)

    def list_elements(self) -> list[dict[str, Any]]:
        return []

    def front_app(self) -> str | None:
        return None


class FakeRecorder:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> None:
        self.entries.append(kwargs)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> tuple[ActService, FakeBackend]:
    backend = FakeBackend()
    act_service_instance = ActService(backend, recorder=FakeRecorder(), mode="dry_run")
    monkeypatch.setattr(act_service, "get_act_service", lambda: act_service_instance)
    return act_service_instance, backend


def test_definition_schema_and_metadata() -> None:
    tool = ActTool()
    definition = tool.definition
    assert definition.id == "act"
    assert definition.description.startswith("Run desktop command script:")
    assert (
        "In dry-run nothing executes; in background pointer movement is blocked; "
        "guide draws annotations only; drive executes for real."
    ) in definition.description
    assert definition.risk_level == RiskLevel.LEVEL_2
    assert int(definition.risk_level) == 2  # noqa: PLR2004 - contract risk level
    assert definition.permission_category == "desktop_control"
    properties = definition.input_schema["properties"]
    assert properties["script"]["type"] == "string"
    assert "confirmed" not in properties
    assert definition.input_schema["required"] == ["script"]


def test_invalid_args_fail_cleanly(
    service: tuple[ActService, FakeBackend],
) -> None:
    tool = ActTool()
    missing = tool.execute({})
    assert missing.tool_id == "act"
    assert missing.ok is False
    assert missing.verdict == "failed"
    assert missing.message is not None
    assert "script" in missing.message
    wrong_type = tool.execute({"script": 123})
    assert wrong_type.ok is False
    assert wrong_type.verdict == "failed"
    assert service[1].calls == []


def test_dry_run_result_message_and_verdict(
    service: tuple[ActService, FakeBackend],
) -> None:
    tool = ActTool()
    result = tool.execute(
        {"script": 'move 1 2\nsay "hi"\npoint 5 5 "look"'}
    )
    assert isinstance(result, ToolResult)
    assert result.ok is True
    assert result.verdict == "done"
    assert result.message is not None
    assert "Dry run" in result.message
    assert "planned" in result.message
    assert "nothing was executed" in result.message
    assert result.result["mode"] == "dry_run"
    assert result.result["ok"] is True
    assert result.result["pending"] is None
    assert [o["status"] for o in result.result["outcomes"]] == [
        "planned",
        "done",
        "annotated",
    ]
    assert len(result.result["annotations"]) == 1
    assert service[1].calls == []


def test_guide_mode_message_and_verdict(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, backend = service
    act_service_instance.set_mode("guide")
    tool = ActTool()
    result = tool.execute({"script": 'move 1 2\npoint 5 5 "look"\nsay "hi"'})
    assert result.ok is True
    assert result.verdict == "done"
    assert result.message is not None
    assert "Guide mode" in result.message
    assert "annotated" in result.message
    assert "no actions" in result.message
    assert len(result.result["annotations"]) == 1
    assert backend.calls == []


def test_background_block_message_and_failed_verdict(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, backend = service
    act_service_instance.set_mode("background")
    tool = ActTool()
    result = tool.execute({"script": 'move 1 2\nsay "hi"'})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.message is not None
    assert "Background mode" in result.message
    assert "blocked" in result.message
    assert result.result["ok"] is False
    assert backend.calls == []


def test_pending_confirmation_returns_ask_and_model_cannot_self_confirm(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, backend = service
    act_service_instance.set_mode("drive")
    tool = ActTool()
    pending_result = tool.execute({"script": "press alt+f4"})
    assert pending_result.ok is True
    assert pending_result.verdict == "ask"
    assert pending_result.message is not None
    assert "Confirmation required" in pending_result.message
    assert pending_result.result["pending"] is not None
    assert pending_result.result["pending"]["command_raw"] == "press alt+f4"
    pending = act_service_instance.pending
    assert pending is not None
    assert backend.calls == []

    # A model-supplied "confirmed" argument must not bypass the gate/pill:
    # it still returns a fresh pending confirmation and runs nothing.
    self_confirmed = tool.execute({"script": "press alt+f4", "confirmed": True})
    assert self_confirmed.ok is True
    assert self_confirmed.verdict == "ask"
    assert self_confirmed.result["pending"] is not None
    assert self_confirmed.result["pending"]["id"] != pending.id
    pending = act_service_instance.pending
    assert pending is not None
    assert backend.calls == []

    # Only the user-facing confirm flow approves the pending step.
    approved = act_service_instance.confirm(pending.id, True)
    assert approved.ok is True
    assert approved.pending is None
    assert backend.calls == [("press_keys", (["alt", "f4"],))]


def test_element_reference_script_loads_current_elements(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, backend = service
    act_service_instance.set_mode("drive")
    element = {"index": 1, "name": "Save", "role": "button"}
    backend.list_elements = lambda: [element]  # type: ignore[method-assign]
    tool = ActTool()

    result = tool.execute({"script": "click #1\nfocus #1"})

    assert result.ok is True
    assert result.verdict == "done"
    assert backend.calls == [
        ("click_element", ("left", 1)),
        ("focus_element", ()),
    ]


def test_drive_backend_failure_returns_failed(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, backend = service
    act_service_instance.set_mode("drive")
    backend.fail_on.add("move_pointer")
    tool = ActTool()
    result = tool.execute({"script": "move 1 2"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.message is not None
    assert "Drive mode" in result.message
    assert "move_pointer failed" in result.message
    assert result.result["ok"] is False
    assert result.result["outcomes"][0]["status"] == "failed"


def test_parse_issue_reports_failed_with_detail(
    service: tuple[ActService, FakeBackend],
) -> None:
    act_service_instance, _ = service
    act_service_instance.set_mode("drive")
    tool = ActTool()
    result = tool.execute({"script": "bogus command"})
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.message is not None
    assert "Drive mode" in result.message
    assert "Unknown verb" in result.message
    assert result.result["outcomes"][0]["status"] == "failed"


def test_service_exception_is_converted_to_failed_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise() -> ActService:
        message = "boom"
        raise RuntimeError(message)

    monkeypatch.setattr(act_service, "get_act_service", _raise)
    tool = ActTool()
    result = tool.execute({"script": "move 1 2"})
    assert result.tool_id == "act"
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.message is not None
    assert "could not be run" in result.message
    assert "boom" in result.message
