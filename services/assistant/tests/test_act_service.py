"""Tests for ActService: modes, tasks, notes, pending confirmations, telemetry."""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.act.models import PendingConfirmation
from jarvis.act.service import ActService, get_act_service, reset_act_service


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, name: str, *args: Any) -> str:
        self.calls.append((name, args))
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
        return {"x": x, "y": y, "w": w, "h": h}

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        return {"text": "copied"}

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


def _service(mode: str = "drive", backend: FakeBackend | None = None) -> ActService:
    return ActService(
        backend if backend is not None else FakeBackend(),
        recorder=FakeRecorder(),
        mode=mode,
    )


def _mode(service: ActService) -> str:
    return service.mode


def test_mode_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_ACT_MODE", raising=False)
    service = ActService(backend=FakeBackend(), recorder=FakeRecorder())
    assert _mode(service) == "drive"
    assert service.state()["mode"] == "drive"

    service.set_mode("guide")
    assert _mode(service) == "guide"
    assert service.state()["mode"] == "guide"

    with pytest.raises(ValueError):
        service.set_mode("teleport")
    assert _mode(service) == "guide"

    with pytest.raises(ValueError):
        ActService(backend=FakeBackend(), recorder=FakeRecorder(), mode="invalid")

    monkeypatch.setenv("JARVIS_ACT_MODE", "guide")
    env_service = ActService(backend=FakeBackend(), recorder=FakeRecorder())
    assert _mode(env_service) == "guide"
    assert env_service.state()["mode"] == "guide"

    monkeypatch.setenv("JARVIS_ACT_MODE", "not-a-mode")
    fallback = ActService(backend=FakeBackend(), recorder=FakeRecorder())
    assert _mode(fallback) == "drive"
    assert fallback.state()["mode"] == "drive"

    override = ActService(
        backend=FakeBackend(), recorder=FakeRecorder(), mode="background"
    )
    assert _mode(override) == "background"


@pytest.mark.parametrize("mode", ["drive", "background", "guide", "dry_run"])
def test_explicit_constructor_mode_wins(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_ACT_MODE", "guide")
    service = ActService(backend=FakeBackend(), recorder=FakeRecorder(), mode=mode)
    assert _mode(service) == mode
    assert service.state()["mode"] == mode


@pytest.mark.parametrize("mode", ["drive", "background", "guide", "dry_run"])
def test_valid_env_mode_overrides_default(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_ACT_MODE", f" {mode.upper()} ")
    service = ActService(backend=FakeBackend(), recorder=FakeRecorder())
    assert _mode(service) == mode
    assert service.state()["mode"] == mode


def test_state_tasks_and_notes() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = (
        'task add "First"\n'
        'task add "Second"\n'
        "task list\n"
        'note "remember this"\n'
        'say "hello"'
    )
    result = service.run_script(script)
    assert result.ok is True
    assert service.tasks == [
        {"title": "First", "status": "open", "active": False},
        {"title": "Second", "status": "open", "active": False},
    ]
    assert result.outcomes[0].data["index"] == 1
    assert result.outcomes[1].data["index"] == 2  # noqa: PLR2004 - second task
    list_data = result.outcomes[2].data
    assert list_data["action"] == "list"
    assert [task["title"] for task in list_data["tasks"]] == ["First", "Second"]
    assert service.notes == ["remember this"]
    assert result.notes == ["remember this"]
    assert result.spoken == ["hello"]

    done = service.run_script("task done 1")
    assert done.ok is True
    assert done.outcomes[0].status == "done"
    assert done.outcomes[0].data["index"] == 1
    assert done.outcomes[0].data["status"] == "done"
    assert service.tasks[0]["status"] == "done"

    activated = service.run_script("task activate 2")
    assert activated.ok is True
    assert service.tasks[0]["active"] is False
    assert service.tasks[1]["active"] is True
    assert activated.outcomes[0].data["title"] == "Second"

    invalid_done = service.run_script("task done 99")
    assert invalid_done.ok is False
    assert invalid_done.outcomes[0].status == "failed"
    assert "does not exist" in invalid_done.outcomes[0].message

    invalid_activate = service.run_script("task activate 0")
    assert invalid_activate.outcomes[0].status == "failed"

    state = service.state()
    assert state["tasks"] == service.tasks
    assert state["notes"] == ["remember this"]
    assert state["pending"] is None


def test_task_list_before_add_and_notes_accumulate() -> None:
    service = _service("drive")
    first = service.run_script('task list\nnote "one"')
    assert first.ok is True
    assert first.outcomes[0].data["tasks"] == []
    assert service.notes == ["one"]
    second = service.run_script('note "two"')
    assert second.notes == ["two"]
    assert service.notes == ["one", "two"]


def test_run_script_records_six_clock_telemetry() -> None:
    recorder = FakeRecorder()
    backend = FakeBackend()
    service = ActService(backend, recorder=recorder, mode="drive")
    result = service.run_script(
        'move 1 2\nsay "hi"', inference_ms=12.5, turn_id="turn-1"
    )
    assert result.ok is True
    assert result.telemetry["inference_ms"] == 12.5  # noqa: PLR2004 - supplied value
    assert result.telemetry["turn_id"] == "turn-1"
    assert result.telemetry["mode"] == "drive"
    assert result.telemetry["dispatch_ms"] >= 0.0
    assert result.telemetry["app_response_ms"] >= 0.0
    assert len(recorder.entries) == 1
    entry = recorder.entries[0]
    assert entry["observation_ms"] == 0.0
    assert entry["transport_ms"] == 0.0
    assert entry["inference_ms"] == 12.5  # noqa: PLR2004 - supplied value
    assert entry["feedback_ms"] == 0.0
    assert entry["dispatch_ms"] == result.telemetry["dispatch_ms"]
    assert entry["app_response_ms"] == result.telemetry["app_response_ms"]
    assert entry["turn_id"] == "turn-1"
    assert entry["mode"] == "drive"
    assert entry["detail"]["commands"] == 2  # noqa: PLR2004 - two commands
    assert entry["detail"]["ok"] is True


def test_clock_telemetry_records_final_ok_after_task_failure() -> None:
    recorder = FakeRecorder()
    service = ActService(FakeBackend(), recorder=recorder, mode="drive")
    result = service.run_script("task done 42")

    assert result.ok is False
    assert len(recorder.entries) == 1
    assert recorder.entries[0]["detail"]["ok"] is False


def test_clock_path_recorder_writes_jsonl(tmp_path: Any) -> None:
    clock_path = tmp_path / "clocks.jsonl"
    backend = FakeBackend()
    service = ActService(backend, mode="dry_run", clock_path=clock_path)
    result = service.run_script("move 1 2", inference_ms=3.0, turn_id="t-file")
    assert result.ok is True
    lines = clock_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert '"turn_id":"t-file"' in lines[0].replace(" ", "")


def test_pending_stored_and_confirm_approve_resumes_without_repeating() -> None:
    recorder = FakeRecorder()
    backend = FakeBackend()
    service = ActService(backend, recorder=recorder, mode="drive")
    script = 'move 10 10\npress enter\nmove 20 20\nsay "finished"'
    result = service.run_script(
        script,
        compose_like=True,
        inference_ms=5.0,
        turn_id="turn-1",
    )
    assert result.ok is True
    pending = result.pending
    assert isinstance(pending, PendingConfirmation)
    assert pending.command_line == 2  # noqa: PLR2004 - second script line
    assert service.pending is pending
    state = service.state()
    assert state["pending"] == pending.to_dict()
    assert backend.calls == [("move_pointer", (10, 10))]
    assert [o.status for o in result.outcomes] == ["done", "awaiting_confirmation"]

    wrong = service.confirm("not-the-id", True)
    assert wrong.ok is False
    assert wrong.pending is None
    assert wrong.outcomes[0].verb == "confirm"
    assert wrong.outcomes[0].status == "failed"
    assert wrong.outcomes[0].message == "There is no pending confirmation with that id."
    assert service.pending is pending

    approved = service.confirm(pending.id, True)
    assert approved.ok is True
    assert approved.pending is None
    assert service.pending is None
    assert service.state()["pending"] is None
    assert backend.calls == [
        ("move_pointer", (10, 10)),
        ("press_keys", (["enter"],)),
        ("move_pointer", (20, 20)),
    ]
    assert [o.status for o in approved.outcomes] == ["done", "done", "done", "done"]
    assert [o.line for o in approved.outcomes] == [1, 2, 3, 4]
    assert [o.verb for o in approved.outcomes] == ["move", "press", "move", "say"]
    assert approved.spoken == ["finished"]
    assert approved.telemetry["inference_ms"] == 5.0  # noqa: PLR2004 - supplied value
    assert len(recorder.entries) == 2  # noqa: PLR2004 - initial run and resume
    resume_entry = recorder.entries[1]
    assert resume_entry["turn_id"] == "turn-1"
    assert resume_entry["mode"] == "drive"
    assert resume_entry["detail"]["resumed"] is True
    assert resume_entry["inference_ms"] == 0.0


def test_confirm_cancel_blocks_pending_and_skips_rest() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'move 10 10\npoint 5 5 "look"\npress enter\nmove 20 20\nsay "never"'
    result = service.run_script(script, compose_like=True)
    pending = result.pending
    assert pending is not None
    assert pending.command_line == 3  # noqa: PLR2004 - third script line
    assert len(result.annotations) == 1

    cancelled = service.confirm(pending.id, False)
    assert cancelled.ok is True
    assert cancelled.pending is None
    assert service.pending is None
    assert backend.calls == [("move_pointer", (10, 10))]
    assert len(cancelled.annotations) == 1
    statuses = [o.status for o in cancelled.outcomes]
    assert statuses == ["done", "annotated", "blocked", "skipped", "skipped"]
    assert cancelled.outcomes[2].message == "Cancelled by user."
    assert "cancelled" in cancelled.outcomes[3].message.lower()
    assert cancelled.spoken == []
    assert cancelled.outcomes[-1].line == 5  # noqa: PLR2004 - fifth script line


def test_confirm_expired_fails_and_clears() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    result = service.run_script('press enter\nmove 20 20', compose_like=True)
    pending = result.pending
    assert pending is not None
    pending.expires_at = 0.0

    expired = service.confirm(pending.id, True)
    assert expired.ok is False
    assert expired.pending is None
    assert service.pending is None
    assert expired.outcomes[0].status == "failed"
    assert expired.outcomes[0].message == "Confirmation timed out; nothing was run."
    assert backend.calls == []


def test_confirm_without_pending_fails() -> None:
    service = _service("drive")
    result = service.confirm("missing", True)
    assert result.ok is False
    assert result.pending is None
    assert len(result.outcomes) == 1
    assert result.outcomes[0].line == 0
    assert result.outcomes[0].raw == ""
    assert result.outcomes[0].verb == "confirm"
    assert result.outcomes[0].status == "failed"
    assert result.outcomes[0].message == "There is no pending confirmation with that id."


def test_pending_confirmation_does_not_mask_earlier_parse_failure() -> None:
    recorder = FakeRecorder()
    service = ActService(FakeBackend(), recorder=recorder, mode="drive")
    result = service.run_script("bogus command\npress enter", compose_like=True)
    assert result.pending is not None
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["failed", "awaiting_confirmation"]
    assert recorder.entries[0]["detail"]["ok"] is False


def test_resumed_pending_keeps_earlier_failure_in_ok() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = "bogus command\npress enter\npress alt+f4"
    first = service.run_script(script, compose_like=True)
    pending = first.pending
    assert pending is not None
    assert pending.command_line == 2  # noqa: PLR2004 - second script line
    second = service.confirm(pending.id, True)
    assert second.pending is not None
    assert second.pending.command_line == 3  # noqa: PLR2004 - third script line
    assert second.ok is False
    assert [o.status for o in second.outcomes] == [
        "failed",
        "done",
        "awaiting_confirmation",
    ]


def test_confirm_only_approves_the_pending_line_and_asks_again() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'move 1 1\npress enter\npress alt+f4\nmove 2 2'

    first = service.run_script(script, compose_like=True)
    assert first.pending is not None
    assert first.pending.command_line == 2  # noqa: PLR2004 - second script line
    assert backend.calls == [("move_pointer", (1, 1))]

    second = service.confirm(first.pending.id, True)
    assert second.ok is True
    assert second.pending is not None
    assert second.pending.command_line == 3  # noqa: PLR2004 - third script line
    assert second.pending.command_raw == "press alt+f4"
    assert backend.calls == [
        ("move_pointer", (1, 1)),
        ("press_keys", (["enter"],)),
    ]
    assert service.pending is second.pending

    final = service.confirm(second.pending.id, True)
    assert final.ok is True
    assert final.pending is None
    assert service.pending is None
    assert backend.calls == [
        ("move_pointer", (1, 1)),
        ("press_keys", (["enter"],)),
        ("press_keys", (["alt", "f4"],)),
        ("move_pointer", (2, 2)),
    ]
    assert [o.line for o in final.outcomes] == [1, 2, 3, 4]


def test_confirm_uses_current_mode_after_mode_switch() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'move 1 1\npress alt+f4\nmove 2 2'
    first = service.run_script(script)
    pending = first.pending
    assert pending is not None
    assert backend.calls == [("move_pointer", (1, 1))]

    # Switching to Dry run before approving must prevent the real action.
    service.set_mode("dry_run")
    approved = service.confirm(pending.id, True)
    assert approved.ok is True
    assert approved.mode == "dry_run"
    assert approved.pending is None
    assert backend.calls == [("move_pointer", (1, 1))]
    assert [o.status for o in approved.outcomes] == ["done", "planned", "planned"]
    assert approved.outcomes[1].verb == "press"


def test_new_run_replaces_existing_pending() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    first = service.run_script("press enter", compose_like=True)
    first_pending = first.pending
    assert first_pending is not None
    second = service.run_script("move 1 2")
    assert second.ok is True
    assert second.pending is None
    assert service.pending is None
    after = service.confirm(first_pending.id, True)
    assert after.ok is False
    assert after.outcomes[0].message == "There is no pending confirmation with that id."


def test_tasks_on_resume_are_not_applied_twice() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'task add "Alpha"\npress enter\ntask done 1'
    result = service.run_script(script, compose_like=True)
    pending = result.pending
    assert pending is not None
    assert len(service.tasks) == 1
    assert service.tasks[0]["status"] == "open"
    assert service.tasks[0]["title"] == "Alpha"

    approved = service.confirm(pending.id, True)
    assert approved.ok is True
    assert len(service.tasks) == 1
    assert service.tasks[0]["status"] == "done"
    assert [o.verb for o in approved.outcomes] == ["task", "press", "task"]
    assert [o.line for o in approved.outcomes] == [1, 2, 3]
    assert approved.outcomes[2].data["index"] == 1


def test_notes_and_spoken_are_merged_on_resume() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'note "before"\npress enter\nnote "after"\nsay "done talking"'
    result = service.run_script(script, compose_like=True)
    pending = result.pending
    assert pending is not None
    assert service.notes == ["before"]
    approved = service.confirm(pending.id, True)
    assert approved.ok is True
    assert approved.notes == ["before", "after"]
    assert service.notes == ["before", "after"]
    assert approved.spoken == ["done talking"]


def test_clear_on_resume_discards_stored_annotations() -> None:
    backend = FakeBackend()
    service = _service("drive", backend)
    script = 'point 1 1 "a"\npress enter\npoint 2 2 "b"\nclear'
    result = service.run_script(script, compose_like=True)
    pending = result.pending
    assert pending is not None
    assert len(result.annotations) == 1
    approved = service.confirm(pending.id, True)
    assert approved.ok is True
    assert approved.annotations == []
    assert any(o.verb == "clear" for o in approved.outcomes)


def test_dry_run_service_modes_and_validation_errors() -> None:
    service = _service("dry_run")
    result = service.run_script('move 1 2\nsay "preview"')
    assert result.ok is True
    assert result.mode == "dry_run"
    assert [o.status for o in result.outcomes] == ["planned", "done"]
    assert result.spoken == ["preview"]

    invalid = service.run_script('move 1 2\nbogus')
    assert invalid.ok is False
    assert invalid.outcomes[0].status == "planned"
    assert invalid.outcomes[1].status == "failed"


def test_singleton_get_and_reset() -> None:
    reset_act_service()
    try:
        first = get_act_service()
        second = get_act_service()
        assert first is second
        reset_act_service()
        third = get_act_service()
        assert third is not first
    finally:
        reset_act_service()
