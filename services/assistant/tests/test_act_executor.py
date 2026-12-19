"""Executor tests using an in-memory fake backend (no real OS input)."""

from __future__ import annotations

import time
from typing import Any, NoReturn

import pytest

from jarvis.act.executor import ActContext, ActExecutor


class FakeBackend:
    def __init__(self, *, fail_on: set[str] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.fail_on = fail_on or set()
        self.inspect_result: dict[str, Any] = {"text": "inspected"}
        self.copy_result: dict[str, Any] = {"text": "copied"}

    def _record(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if name in self.fail_on:
            message = f"{name} failed"
            raise RuntimeError(message)
        if name == "inspect":
            return self.inspect_result
        if name == "copy_region":
            return self.copy_result
        if name == "list_elements":
            return []
        if name == "front_app":
            return "Test App"
        return f"{name} ok"

    def move_pointer(self, x: int, y: int) -> str:
        return str(self._record("move_pointer", x, y))

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> str:
        return str(self._record("click", x, y, button, count))

    def double_click(self, x: int, y: int) -> str:
        return str(self._record("double_click", x, y))

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        return str(self._record("drag", x1, y1, x2, y2))

    def scroll(self, x: int, y: int, dx: int, dy: int) -> str:
        return str(self._record("scroll", x, y, dx, dy))

    def type_text(self, text: str) -> str:
        return str(self._record("type_text", text))

    def press_keys(self, keys: list[str]) -> str:
        return str(self._record("press_keys", keys))

    def hold_key(self, key: str) -> str:
        return str(self._record("hold_key", key))

    def release_key(self, key: str) -> str:
        return str(self._record("release_key", key))

    def inspect(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        result = self._record("inspect", x, y, w, h)
        return result if isinstance(result, dict) else {"text": str(result)}

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        result = self._record("copy_region", x, y, w, h)
        return result if isinstance(result, dict) else {"text": str(result)}

    def open_target(self, target: str) -> str:
        return str(self._record("open_target", target))

    def focus_element(self, element: dict[str, Any]) -> str:
        return str(self._record("focus_element", element))

    def click_element(
        self, element: dict[str, Any], button: str = "left", count: int = 1
    ) -> str:
        return str(self._record("click_element", element, button, count))

    def type_into_element(self, element: dict[str, Any], text: str) -> str:
        return str(self._record("type_into_element", element, text))

    def list_elements(self) -> list[dict[str, Any]]:
        return []

    def front_app(self) -> str | None:
        return "Test App"


class FakeClocks:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


def test_dry_run_plans_without_calling_backend() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = (
        "move 10 20\n"
        "click 30 40 right x2\n"
        'type "hello"\n'
        'say "hi"\n'
        'done "finished"\n'
        'note "remember this"\n'
        'point 50 50 "here"'
    )
    result = executor.execute_script(script, context=ActContext(mode="dry_run"))
    assert backend.calls == []
    assert result.ok is True
    assert result.mode == "dry_run"
    assert [o.status for o in result.outcomes] == [
        "planned",
        "planned",
        "planned",
        "done",
        "done",
        "done",
        "annotated",
    ]
    assert all(o.message for o in result.outcomes[:3])
    assert result.spoken == ["hi"]
    assert result.done == "finished"
    assert result.notes == ["remember this"]
    assert len(result.annotations) == 1
    annotation = result.annotations[0]
    assert (annotation.kind, annotation.x, annotation.y, annotation.text) == (
        "point",
        50.0,
        50.0,
        "here",
    )
    assert result.outcomes[6].annotation is annotation
    assert result.telemetry["commands"] == 7  # noqa: PLR2004 - seven script lines
    assert result.telemetry["lines"] == 7  # noqa: PLR2004 - seven script lines
    assert "started_at" in result.telemetry
    assert "finished_at" in result.telemetry
    assert result.telemetry["app_response_ms"] == 0.0


def test_guide_mode_draws_annotations_and_skips_actions() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = (
        "move 1 2\n"
        "click 3 4\n"
        'point 5 6 "look"\n'
        'say "hello"\n'
        'done "all set"\n'
        'note "a note"'
    )
    result = executor.execute_script(script, context=ActContext(mode="guide"))
    assert backend.calls == []
    assert result.ok is True
    assert result.outcomes[0].status == "skipped"
    assert result.outcomes[0].message == "Guide mode annotates only; no action was taken."
    assert result.outcomes[1].status == "skipped"
    assert result.outcomes[2].status == "annotated"
    assert len(result.annotations) == 1
    assert result.spoken == ["hello"]
    assert result.done == "all set"
    assert result.notes == ["a note"]


def test_background_blocks_pointer_verbs_but_allows_elements_and_other_actions() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    element = {"index": 1, "name": "Save", "role": "button", "x": 100, "y": 50, "w": 40, "h": 20}
    script = (
        "move 10 10\n"
        "click 20 20\n"
        "double 30 30\n"
        "drag 1 1 2 2\n"
        "scroll 5 5 0 -120\n"
        "click #1\n"
        "double #1\n"
        "inspect 1 2 3 4\n"
        "copy 1 2 3 4\n"
        'find "Save"\n'
        'open "https://example.com"\n'
        'type "hi"\n'
        "press ctrl+s"
    )
    context = ActContext(mode="background", elements=[element])
    result = executor.execute_script(script, context=context)
    assert [o.status for o in result.outcomes[:5]] == ["blocked"] * 5
    assert all("Drive" in o.message for o in result.outcomes[:5])
    assert result.outcomes[5].status == "done"
    assert result.outcomes[6].status == "done"
    assert result.outcomes[9].status == "done"
    assert result.outcomes[9].data["index"] == 1
    assert result.outcomes[9].data["element"]["name"] == "Save"
    assert result.ok is False

    names = [call[0] for call in backend.calls]
    assert "move_pointer" not in names
    assert "click" not in names
    assert "double_click" not in names
    assert "drag" not in names
    assert "scroll" not in names
    assert names == [
        "click_element",
        "click_element",
        "inspect",
        "copy_region",
        "open_target",
        "type_text",
        "press_keys",
    ]
    assert backend.calls[0] == ("click_element", (element, "left", 1), {})
    assert backend.calls[1] == ("click_element", (element, "left", 2), {})
    assert backend.calls[2] == ("inspect", (1, 2, 3, 4), {})
    assert backend.calls[3] == ("copy_region", (1, 2, 3, 4), {})
    assert backend.calls[4] == ("open_target", ("https://example.com",), {})
    assert backend.calls[5] == ("type_text", ("hi",), {})
    assert backend.calls[6] == ("press_keys", (["ctrl", "s"],), {})


def test_drive_maps_coordinates_and_dispatches_every_action() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    element = {"index": 1, "name": "OK", "role": "button"}
    context = ActContext(
        mode="drive",
        elements=[element],
        screen_bounds={
            "left": -1920.0,
            "top": 0.0,
            "width": 3840.0,
            "height": 1080.0,
            "capture_width": 1920.0,
            "capture_height": 1080.0,
        },
    )
    script = (
        "move 100 200\n"
        "click 10 20 right x2\n"
        "double 5 6\n"
        "drag 0 0 10 10\n"
        "scroll 100 100 0 -3\n"
        'type "abc"\n'
        "press ctrl+shift+s\n"
        "hold shift\n"
        "release shift\n"
        "wait 0\n"
        "inspect 0 0 10 10\n"
        "copy 0 0 5 5\n"
        'open "https://example.com"\n'
        "focus #1\n"
        "click #1 left x3\n"
        "double #1\n"
        'type #1 "done"\n'
        "press #1"
    )
    result = executor.execute_script(script, context=context)
    assert result.ok is True
    assert all(o.status == "done" for o in result.outcomes)
    calls = [(name, args) for name, args, _ in backend.calls]
    assert calls == [
        ("move_pointer", (-1720, 200)),
        ("click", (-1900, 20, "right", 2)),
        ("double_click", (-1910, 6)),
        ("drag", (-1920, 0, -1900, 10)),
        ("scroll", (-1720, 100, 0, -3)),
        ("type_text", ("abc",)),
        ("press_keys", (["ctrl", "shift", "s"],)),
        ("hold_key", ("shift",)),
        ("release_key", ("shift",)),
        ("inspect", (-1920, 0, 20, 10)),
        ("copy_region", (-1920, 0, 10, 5)),
        ("open_target", ("https://example.com",)),
        ("focus_element", (element,)),
        ("click_element", (element, "left", 3)),
        ("click_element", (element, "left", 2)),
        ("type_into_element", (element, "done")),
        ("focus_element", (element,)),
    ]
    assert result.outcomes[10].data == {"text": "inspected"}
    assert result.outcomes[11].data == {"text": "copied"}


def test_gate_denies_unsafe_commands_and_stops_remaining() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = 'say "before"\nopen "javascript:alert(1)"\nmove 1 2'
    result = executor.execute_script(script, context=ActContext(mode="drive"))
    assert result.ok is False
    assert backend.calls == []
    assert [o.status for o in result.outcomes] == ["done", "blocked", "skipped"]
    assert result.outcomes[1].message.startswith("Blocked by safety gate:")
    assert result.outcomes[1].data["verdict"] == "deny"
    assert result.outcomes[2].verb == "move"

    sensitive = executor.execute_script(
        'type "secret"',
        context=ActContext(mode="drive", sensitive_field=True, confirm_enabled=False),
    )
    assert backend.calls == []
    assert sensitive.ok is False
    assert sensitive.outcomes[0].status == "blocked"
    assert sensitive.outcomes[0].data["category"] == "sensitive_field"

    backend3 = FakeBackend()
    executor3 = ActExecutor(backend3)
    denied = executor3.execute_script(
        "press ctrl+alt+delete", context=ActContext(mode="drive", confirm_enabled=False)
    )
    assert denied.ok is False
    assert denied.outcomes[0].status == "blocked"
    assert denied.outcomes[0].data["verdict"] == "deny"
    assert backend3.calls == []

    denied_open = executor3.execute_script(
        'open "data:text/html,hi"', context=ActContext(mode="drive", confirm_enabled=False)
    )
    assert denied_open.outcomes[0].status == "blocked"
    assert backend3.calls == []


def test_hold_then_press_cannot_bypass_gate_and_releases_keys() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "hold alt\npress f4\nsay \"never\"", context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["done", "blocked", "skipped"]
    assert result.outcomes[1].data["category"] == "held_shortcut"
    assert backend.calls == [
        ("hold_key", ("alt",), {}),
        ("release_key", ("alt",), {}),
    ]

    backend2 = FakeBackend()
    executor2 = ActExecutor(backend2)
    denied = executor2.execute_script(
        "hold ctrl\nhold alt\nhold delete",
        context=ActContext(mode="drive"),
    )
    assert denied.ok is False
    assert denied.outcomes[2].status == "blocked"
    assert denied.outcomes[2].data["verdict"] == "deny"
    assert ("hold_key", ("delete",), {}) not in backend2.calls
    assert {call[1][0] for call in backend2.calls if call[0] == "release_key"} == {
        "ctrl",
        "alt",
    }


def test_sensitive_element_target_and_focused_element_block_type_inspect_copy() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    password_element = {"index": 1, "name": "Password", "role": "password"}
    targeted = executor.execute_script(
        'type #1 "hunter2"\nclick #1',
        context=ActContext(mode="drive", elements=[password_element]),
    )
    assert targeted.ok is False
    assert targeted.outcomes[0].status == "blocked"
    assert targeted.outcomes[0].data["category"] == "sensitive_field"
    assert targeted.outcomes[1].status == "skipped"
    assert backend.calls == []

    focused = executor.execute_script(
        "inspect 1 2 3 4\ncopy 1 2 3 4",
        context=ActContext(
            mode="drive",
            elements=[{**password_element, "focused": True}],
        ),
    )
    assert focused.ok is False
    assert focused.outcomes[0].status == "blocked"
    assert focused.outcomes[0].data["category"] == "sensitive_field"
    assert backend.calls == []


def test_dry_run_reports_blocked_gate_denial() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'open "javascript:alert(1)"', context=ActContext(mode="dry_run")
    )
    assert result.ok is False
    assert result.outcomes[0].status == "blocked"
    assert backend.calls == []


def test_confirm_needed_returns_pending_and_ttl() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend, confirm_ttl_s=15.0)
    before = time.time()
    script = 'move 10 10\npress enter\nsay "after"'
    result = executor.execute_script(
        script, context=ActContext(mode="drive", compose_like=True)
    )
    assert result.ok is True
    assert result.pending is not None
    pending = result.pending
    assert len(pending.id) == 32  # noqa: PLR2004 - uuid4 hex length
    assert pending.command_line == 2  # noqa: PLR2004 - second script line
    assert pending.command_raw == "press enter"
    assert pending.reason
    assert pending.ttl_s == 15.0  # noqa: PLR2004 - configured ttl
    assert before + 14.0 <= pending.expires_at <= time.time() + 16.0
    assert pending.remaining_ms() > 0
    assert [o.status for o in result.outcomes] == ["done", "awaiting_confirmation"]
    assert backend.calls == [("move_pointer", (10, 10), {})]
    assert result.spoken == []


def test_confirmed_true_skips_pending_and_executes() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = 'move 10 10\npress enter\nsay "after"'
    result = executor.execute_script(
        script, context=ActContext(mode="drive", compose_like=True), confirmed=True
    )
    assert result.ok is True
    assert result.pending is None
    assert [o.status for o in result.outcomes] == ["done", "done", "done"]
    assert backend.calls == [
        ("move_pointer", (10, 10), {}),
        ("press_keys", (["enter"],), {}),
    ]
    assert result.spoken == ["after"]


def test_confirm_enabled_false_allows_confirmed_command() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "press alt+f4", context=ActContext(mode="drive", confirm_enabled=False)
    )
    assert result.pending is None
    assert result.ok is True
    assert backend.calls == [("press_keys", (["alt", "f4"],), {})]


def test_dangerous_click_and_enter_pending() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    click = executor.execute_script(
        "double 5 5", context=ActContext(mode="drive", danger_target=True)
    )
    assert click.pending is not None
    assert click.pending.command_line == 1
    assert click.outcomes[0].data["risk"] == "high"
    assert backend.calls == []
    enter = executor.execute_script(
        "press enter", context=ActContext(mode="drive", danger_target=True)
    )
    assert enter.pending is not None
    assert enter.outcomes[0].status == "awaiting_confirmation"


def test_element_out_of_range_fails_and_stops() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    element = {"index": 1, "name": "Only", "role": "button"}
    result = executor.execute_script(
        "click #2\nmove 5 5",
        context=ActContext(mode="drive", elements=[element]),
    )
    assert result.ok is False
    assert result.outcomes[0].status == "failed"
    assert result.outcomes[0].message == "Element #2 is not in the current accessibility list."
    assert result.outcomes[1].status == "skipped"
    assert backend.calls == []


def test_point_element_annotation_uses_element_center() -> None:
    executor = ActExecutor(FakeBackend())
    element = {"index": 1, "name": "Button", "x": 100, "y": 50, "w": 40, "h": 20}
    result = executor.execute_script(
        'point #1 "Button"',
        context=ActContext(mode="guide", elements=[element]),
    )
    assert result.ok is True
    assert result.outcomes[0].status == "annotated"
    annotation = result.annotations[0]
    assert annotation.kind == "point"
    assert annotation.x == 120.0  # noqa: PLR2004 - center x
    assert annotation.y == 60.0  # noqa: PLR2004 - center y
    assert annotation.text == "Button"


def test_backend_exception_becomes_failed_outcome() -> None:
    backend = FakeBackend(fail_on={"type_text"})
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'type "hi"\nsay "after"', context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert result.outcomes[0].status == "failed"
    assert "type_text failed" in result.outcomes[0].message
    assert result.outcomes[1].status == "skipped"
    assert result.spoken == []
    assert result.telemetry["app_response_ms"] >= 0.0


def test_inspect_reports_backend_failure_dict() -> None:
    backend = FakeBackend()
    backend.inspect_result = {"ok": False, "error": "cannot inspect"}
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "inspect 1 2 3 4", context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert result.outcomes[0].status == "failed"
    assert "cannot inspect" in result.outcomes[0].message


def test_find_uses_target_matching_and_reports_no_match() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    elements = [
        {"index": 1, "name": "Cancel", "role": "button"},
        {"index": 2, "name": "Save changes", "role": "button"},
    ]
    found = executor.execute_script(
        'find "save"', context=ActContext(mode="drive", elements=elements)
    )
    assert found.ok is True
    assert found.outcomes[0].status == "done"
    assert found.outcomes[0].data["index"] == 2  # noqa: PLR2004 - second element
    assert found.outcomes[0].data["element"]["name"] == "Save changes"
    assert backend.calls == []

    missing = executor.execute_script(
        'find "zzzzzz"', context=ActContext(mode="drive", elements=elements)
    )
    assert missing.ok is False
    assert missing.outcomes[0].status == "failed"
    assert "No element matched" in missing.outcomes[0].message


def test_task_verbs_record_outcomes_and_meta_works_in_dry_run() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = 'task add "Write report"\ntask list\nsay "ok"\npoint 1 2 "p"'
    result = executor.execute_script(script, context=ActContext(mode="dry_run"))
    assert result.ok is True
    assert result.outcomes[0].status == "done"
    assert result.outcomes[0].verb == "task"
    assert result.outcomes[0].data == {"action": "add", "title": "Write report"}
    assert result.outcomes[1].data == {"action": "list"}
    assert result.spoken == ["ok"]
    assert backend.calls == []


def test_parse_issues_fail_overall_but_valid_lines_still_run() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'move 1 2\nnot_a_verb x\nsay "ok"', context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["done", "failed", "done"]
    assert result.outcomes[1].verb == "parse"
    assert result.outcomes[1].line == 2  # noqa: PLR2004 - second script line
    assert backend.calls == [("move_pointer", (1, 2), {})]
    assert result.spoken == ["ok"]


def test_pending_confirmation_does_not_mask_earlier_parse_failure() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "not_a_verb x\npress enter",
        context=ActContext(mode="drive", compose_like=True),
    )
    assert result.pending is not None
    assert result.pending.command_line == 2  # noqa: PLR2004 - second script line
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["failed", "awaiting_confirmation"]
    assert backend.calls == []


def test_executor_records_clock_when_recorder_supplied() -> None:
    backend = FakeBackend()
    clocks = FakeClocks()
    executor = ActExecutor(backend, clocks=clocks)
    result = executor.execute_script("move 1 2", context=ActContext(mode="drive"))
    assert result.ok is True
    assert len(clocks.records) == 1
    record = clocks.records[0]
    assert record["mode"] == "drive"
    assert record["observation_ms"] == 0.0
    assert record["transport_ms"] == 0.0
    assert record["feedback_ms"] == 0.0
    assert record["dispatch_ms"] >= 0.0
    assert record["app_response_ms"] >= 0.0
    assert record["detail"]["commands"] == 1


def test_clear_annotation_empties_result_annotations() -> None:
    executor = ActExecutor(FakeBackend())
    result = executor.execute_script(
        'point 1 2 "x"\nclear', context=ActContext(mode="guide")
    )
    assert result.ok is True
    assert [o.status for o in result.outcomes] == ["annotated", "annotated"]
    assert result.outcomes[1].annotation is not None
    assert result.outcomes[1].annotation.kind == "clear"
    assert result.annotations == []


def test_default_context_mode_is_drive() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script("move 3 4")
    assert result.mode == "drive"
    assert result.ok is True
    assert backend.calls == [("move_pointer", (3, 4), {})]


def test_dry_run_plans_every_action_verb() -> None:
    backend = FakeBackend()
    element = {"index": 1, "name": "OK", "role": "button"}
    executor = ActExecutor(backend)
    script = (
        "move 1 2\n"
        "click 3 4\n"
        "click #1\n"
        "double 5 6\n"
        "double #1\n"
        "drag 1 2 3 4\n"
        "scroll 5 6 0 -1\n"
        'type "hi"\n'
        'type #1 "hi"\n'
        "press ctrl+s\n"
        "press #1\n"
        "hold shift\n"
        "release shift\n"
        "wait 5\n"
        "inspect 1 2 3 4\n"
        "copy 1 2 3 4\n"
        'find "Save"\n'
        'open "https://example.com"\n'
        "focus #1"
    )
    result = executor.execute_script(
        script, context=ActContext(mode="dry_run", elements=[element])
    )
    assert backend.calls == []
    assert result.ok is True
    messages = [o.message for o in result.outcomes]
    assert [o.status for o in result.outcomes] == ["planned"] * len(result.outcomes)
    assert all(message.startswith("Would ") for message in messages)
    assert all("Would run" not in message for message in messages)
    assert "Would click element #1." in messages
    assert "Would double-click element #1." in messages
    assert "Would double-click at (5.0, 6.0)." in messages
    assert "Would wait 5 ms." in messages
    assert "Would focus element #1." in messages
    assert "Would open https://example.com." in messages


def test_wait_sleeps_for_requested_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("jarvis.act.executor.time.sleep", slept.append)
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "wait 250\nwait 0", context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert slept == [0.25]
    assert [o.message for o in result.outcomes] == [
        "Waited 250 ms.",
        "Waited 0 ms.",
    ]
    assert backend.calls == []


def test_wait_only_sleeps_in_executing_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("jarvis.act.executor.time.sleep", slept.append)
    executor = ActExecutor(FakeBackend())
    dry = executor.execute_script("wait 100", context=ActContext(mode="dry_run"))
    guide = executor.execute_script("wait 100", context=ActContext(mode="guide"))
    assert dry.outcomes[0].status == "planned"
    assert guide.outcomes[0].status == "skipped"
    assert slept == []
    background = executor.execute_script(
        "wait 100", context=ActContext(mode="background")
    )
    assert background.ok is True
    assert slept == [0.1]


def test_held_key_is_released_when_script_ends_without_release() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'hold shift\nsay "still here"', context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert backend.calls == [
        ("hold_key", ("shift",), {}),
        ("release_key", ("shift",), {}),
    ]


def test_held_key_is_released_when_pending_pauses_script() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "hold shift\npress alt+f4\nmove 1 2",
        context=ActContext(mode="drive"),
    )
    assert result.pending is not None
    assert result.pending.command_raw == "press alt+f4"
    assert [o.status for o in result.outcomes] == ["done", "awaiting_confirmation"]
    assert backend.calls == [
        ("hold_key", ("shift",), {}),
        ("release_key", ("shift",), {}),
    ]


def test_release_failure_during_cleanup_does_not_mask_outcome() -> None:
    backend = FakeBackend(fail_on={"release_key"})
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "hold alt\npress f4", context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["done", "blocked"]
    assert backend.calls == [
        ("hold_key", ("alt",), {}),
        ("release_key", ("alt",), {}),
    ]


@pytest.mark.parametrize(
    ("script", "backend_name"),
    [
        ("move 1 2", "move_pointer"),
        ("click 1 2", "click"),
        ("double 1 2", "double_click"),
        ("drag 1 2 3 4", "drag"),
        ("scroll 1 2 0 -1", "scroll"),
        ('type "hi"', "type_text"),
        ("press ctrl+s", "press_keys"),
        ("hold shift", "hold_key"),
        ("release shift", "release_key"),
        ('open "https://example.com"', "open_target"),
        ("focus #1", "focus_element"),
        ("click #1", "click_element"),
        ("double #1", "click_element"),
        ('type #1 "hi"', "type_into_element"),
        ("press #1", "focus_element"),
    ],
)
def test_backend_failure_for_every_action_maps_to_failed(
    script: str, backend_name: str
) -> None:
    backend = FakeBackend(fail_on={backend_name})
    executor = ActExecutor(backend)
    element = {"index": 1, "name": "OK", "role": "button"}
    result = executor.execute_script(
        f'{script}\nsay "after"',
        context=ActContext(mode="drive", elements=[element]),
    )
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["failed", "skipped"]
    assert result.outcomes[0].message == f"Backend error: {backend_name} failed"
    assert result.outcomes[0].data == {"error": f"{backend_name} failed"}
    assert result.spoken == []
    assert backend.calls[-1][0] == backend_name


def test_inspect_and_copy_backend_errors_map_to_failed() -> None:
    raising = FakeBackend(fail_on={"inspect", "copy_region"})
    executor = ActExecutor(raising)
    inspect_result = executor.execute_script(
        "inspect 1 2 3 4", context=ActContext(mode="drive")
    )
    assert inspect_result.ok is False
    assert inspect_result.outcomes[0].status == "failed"
    assert inspect_result.outcomes[0].message == "Backend error: inspect failed"
    copy_result = executor.execute_script(
        "copy 1 2 3 4", context=ActContext(mode="drive")
    )
    assert copy_result.ok is False
    assert copy_result.outcomes[0].status == "failed"
    assert copy_result.outcomes[0].message == "Backend error: copy_region failed"

    dict_backend = FakeBackend()
    dict_backend.copy_result = {
        "ok": False,
        "copied": False,
        "error": "No text was recognized in that region.",
    }
    dict_result = ActExecutor(dict_backend).execute_script(
        "copy 1 2 3 4", context=ActContext(mode="drive")
    )
    assert dict_result.ok is False
    assert dict_result.outcomes[0].status == "failed"
    assert "No text was recognized" in dict_result.outcomes[0].message

    error_only = FakeBackend()
    error_only.inspect_result = {"error": "not ready"}
    error_only_result = ActExecutor(error_only).execute_script(
        "inspect 1 2 3 4", context=ActContext(mode="drive")
    )
    assert error_only_result.ok is False
    assert error_only_result.outcomes[0].status == "failed"
    assert error_only_result.outcomes[0].message == "not ready"


def test_action_backend_mapping_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeBackend()
    monkeypatch.setattr(
        backend, "open_target", lambda target: {"ok": False, "error": "no browser"}
    )
    result = ActExecutor(backend).execute_script(
        'open "https://example.com"', context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert result.outcomes[0].status == "failed"
    assert result.outcomes[0].message == "Backend error: no browser"
    assert result.outcomes[0].data["error"] == "no browser"

    monkeypatch.setattr(
        backend, "move_pointer", lambda x, y: {"error": "pointer locked"}
    )
    second = ActExecutor(backend).execute_script(
        "move 1 2", context=ActContext(mode="drive")
    )
    assert second.ok is False
    assert second.outcomes[0].status == "failed"
    assert second.outcomes[0].message == "Backend error: pointer locked"


def test_find_reports_search_failure_and_malformed_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = ActExecutor(FakeBackend())

    def _raise(query: str, elements: list[dict[str, Any]]) -> NoReturn:
        message = "uia down"
        raise RuntimeError(message)

    monkeypatch.setattr("jarvis.act.targets.find_element", _raise)
    failed = executor.execute_script(
        'find "save"', context=ActContext(mode="drive", elements=[])
    )
    assert failed.ok is False
    assert "Element search is unavailable: uia down" in failed.outcomes[0].message
    assert failed.outcomes[0].data["query"] == "save"

    monkeypatch.setattr(
        "jarvis.act.targets.find_element", lambda query, elements: (0, {"name": "Bad"})
    )
    malformed = executor.execute_script(
        'find "save"', context=ActContext(mode="drive", elements=[])
    )
    assert malformed.ok is False
    assert "No element matched" in malformed.outcomes[0].message


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ('point 1 2 "p"', "point"),
        ('box 1 2 3 4 "b"', "box"),
        ('highlight 1 2 3 4 "h"', "highlight"),
        ('circle 1 2 5 "c"', "circle"),
        ('ellipse 1 2 3 4 "e"', "ellipse"),
        ('arrow 1 2 3 4 "a"', "arrow"),
        ('step 1 2 "s"', "step"),
        ('step "only text"', "step"),
        ('label 1 2 "l"', "label"),
    ],
)
def test_annotation_verbs_draw_in_guide_mode_without_backend(
    line: str, kind: str
) -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        line, context=ActContext(mode="guide")
    )
    assert result.ok is True
    assert result.outcomes[0].status == "annotated"
    annotation = result.outcomes[0].annotation
    assert annotation is not None
    assert annotation.kind == kind
    assert len(result.annotations) == 1
    assert backend.calls == []


def test_point_annotation_with_missing_element_fails_and_stops() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'point #2 "missing"\nmove 1 2',
        context=ActContext(mode="guide", elements=[{"index": 1, "name": "One"}]),
    )
    assert result.ok is False
    assert [o.status for o in result.outcomes] == ["failed", "skipped"]
    assert "Element #2 is not in the current accessibility list." in (
        result.outcomes[0].message
    )
    assert backend.calls == []


def test_meta_and_task_verbs_record_values_without_backend() -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        'task add "Alpha"\n'
        "task done 1\n"
        "task activate 1\n"
        "task list\n"
        'say "hello"\n'
        'done "finished"\n'
        'note "remember"',
        context=ActContext(mode="guide"),
    )
    assert result.ok is True
    assert [o.verb for o in result.outcomes] == [
        "task",
        "task",
        "task",
        "task",
        "say",
        "done",
        "note",
    ]
    assert all(o.status == "done" for o in result.outcomes)
    assert result.outcomes[0].data == {"action": "add", "title": "Alpha"}
    assert result.outcomes[1].data == {"action": "done", "index": 1}
    assert result.outcomes[2].data == {"action": "activate", "index": 1}
    assert result.outcomes[3].data == {"action": "list"}
    assert result.outcomes[4].message == "Say: hello"
    assert result.outcomes[5].message == "Done: finished"
    assert result.outcomes[6].message == "Note added."
    assert result.spoken == ["hello"]
    assert result.done == "finished"
    assert result.notes == ["remember"]
    assert backend.calls == []


def test_confirm_line_only_confirms_target_line() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    script = "press enter\npress alt+f4\nmove 1 2"
    not_target = executor.execute_script(
        script,
        context=ActContext(mode="drive", compose_like=True),
        confirm_line=2,
    )
    assert not_target.pending is not None
    assert not_target.pending.command_line == 1
    assert backend.calls == []
    confirmed = executor.execute_script(
        script,
        context=ActContext(mode="drive", compose_like=True),
        confirm_line=1,
    )
    assert confirmed.pending is not None
    assert confirmed.pending.command_line == 2  # noqa: PLR2004 - second line
    assert confirmed.pending.command_raw == "press alt+f4"
    assert backend.calls == [("press_keys", (["enter"],), {})]


def test_dry_run_marks_command_requiring_confirmation() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        "press enter", context=ActContext(mode="dry_run", compose_like=True)
    )
    assert result.ok is True
    assert result.outcomes[0].status == "planned"
    assert result.outcomes[0].data["requires_confirmation"] is True
    assert result.outcomes[0].data["reason"]
    assert "would require confirmation" in result.outcomes[0].message
    assert backend.calls == []


def test_background_allows_wait_and_keyboard_hold_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("jarvis.act.executor.time.sleep", slept.append)
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        'wait 50\nhold shift\nrelease shift\nsay "ok"',
        context=ActContext(mode="background"),
    )
    assert result.ok is True
    assert [o.status for o in result.outcomes] == ["done", "done", "done", "done"]
    assert slept == [0.05]
    assert backend.calls == [
        ("hold_key", ("shift",), {}),
        ("release_key", ("shift",), {}),
    ]


def test_type_then_enter_requires_confirmation_without_compose_context() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    result = executor.execute_script(
        'type "hello"\npress enter\nmove 1 2',
        context=ActContext(mode="drive"),
    )
    assert result.pending is not None
    assert result.pending.command_line == 2  # noqa: PLR2004 - second line
    assert result.pending.command_raw == "press enter"
    assert [o.status for o in result.outcomes] == ["done", "awaiting_confirmation"]
    assert result.outcomes[1].data["category"] == "risky_enter"
    assert backend.calls == [("type_text", ("hello",), {})]


def test_typed_text_persists_across_commands_until_enter() -> None:
    backend = FakeBackend()
    executor = ActExecutor(backend)
    element = {"index": 1, "name": "Subject", "role": "text_field"}
    result = executor.execute_script(
        'type #1 "hello"\nmove 1 2\npress enter',
        context=ActContext(mode="drive", elements=[element]),
    )
    assert result.pending is not None
    assert result.pending.command_line == 3  # noqa: PLR2004 - third line
    assert [o.status for o in result.outcomes] == [
        "done",
        "done",
        "awaiting_confirmation",
    ]
    assert result.outcomes[2].data["category"] == "risky_enter"
    assert backend.calls == [
        ("type_into_element", (element, "hello"), {}),
        ("move_pointer", (1, 2), {}),
    ]


def test_plain_enter_after_empty_type_is_allowed() -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        'type ""\npress enter', context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert result.pending is None
    assert [o.status for o in result.outcomes] == ["done", "done"]
    assert backend.calls == [
        ("type_text", ("",), {}),
        ("press_keys", (["enter"],), {}),
    ]


def test_plain_enter_without_consequential_context_is_allowed() -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        "press enter", context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert result.pending is None
    assert backend.calls == [("press_keys", (["enter"],), {})]


def test_confirmed_enter_clears_last_typed() -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        'type "hello"\npress enter\npress enter',
        context=ActContext(mode="drive"),
        confirm_line=2,
    )
    assert result.ok is True
    assert result.pending is None
    assert [o.status for o in result.outcomes] == ["done", "done", "done"]
    assert backend.calls == [
        ("type_text", ("hello",), {}),
        ("press_keys", (["enter"],), {}),
        ("press_keys", (["enter"],), {}),
    ]


@pytest.mark.parametrize(
    ("element", "script", "risk"),
    [
        ({"index": 1, "name": "Delete", "role": "button"}, "click #1", "medium"),
        ({"index": 1, "name": "Send", "role": "button"}, "double #1", "high"),
        ({"index": 1, "name": "Continue", "role": "button"}, "click #1", "medium"),
        (
            {"index": 1, "name": "OK", "label": "Shut down"},
            "click #1",
            "medium",
        ),
        ({"index": 1, "name": "Button", "role": "delete"}, "click #1", "medium"),
        (
            {"index": 1, "name": "Item", "automation_id": "btnDelete"},
            "click #1",
            "medium",
        ),
        ({"index": 1, "name": "Pay now", "role": "button"}, "double #1", "high"),
    ],
)
def test_dangerous_element_click_requires_confirmation(
    element: dict[str, Any], script: str, risk: str
) -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        script, context=ActContext(mode="drive", elements=[element])
    )
    assert result.pending is not None
    assert result.pending.command_raw == script
    assert result.outcomes[0].status == "awaiting_confirmation"
    assert result.outcomes[0].data["category"] == "dangerous_click"
    assert result.outcomes[0].data["risk"] == risk
    assert backend.calls == []


@pytest.mark.parametrize(
    ("element", "script"),
    [
        ({"index": 1, "name": "Search", "role": "button"}, "click #1"),
        ({"index": 1, "name": "Open", "role": "button"}, "double #1"),
        ({"index": 1, "name": "Save", "role": "button"}, "click #1"),
        ({"index": 1, "name": "Next", "role": "link"}, "click #1"),
    ],
)
def test_benign_element_clicks_are_not_over_confirmed(
    element: dict[str, Any], script: str
) -> None:
    backend = FakeBackend()
    result = ActExecutor(backend).execute_script(
        script, context=ActContext(mode="drive", elements=[element])
    )
    assert result.ok is True
    assert result.pending is None
    assert result.outcomes[0].status == "done"


def test_composer_front_app_makes_enter_consequential() -> None:
    backend = FakeBackend()
    backend.front_app = lambda: "Inbox - Gmail - Compose"  # type: ignore[method-assign]
    result = ActExecutor(backend).execute_script(
        "press enter", context=ActContext(mode="drive")
    )
    assert result.pending is not None
    assert result.outcomes[0].data["category"] == "risky_enter"
    assert backend.calls == []


def test_focused_composer_element_makes_enter_consequential() -> None:
    backend = FakeBackend()
    element = {
        "index": 1,
        "name": "Message",
        "role": "text_field",
        "focused": True,
    }
    result = ActExecutor(backend).execute_script(
        "press enter", context=ActContext(mode="drive", elements=[element])
    )
    assert result.pending is not None
    assert result.outcomes[0].data["category"] == "risky_enter"
    assert backend.calls == []


def test_non_composer_app_and_focused_field_allow_enter() -> None:
    backend = FakeBackend()
    element = {
        "index": 1,
        "name": "Document",
        "role": "document",
        "focused": True,
    }
    result = ActExecutor(backend).execute_script(
        "press enter", context=ActContext(mode="drive", elements=[element])
    )
    assert result.ok is True
    assert result.pending is None
    assert result.outcomes[0].status == "done"


@pytest.mark.parametrize(
    ("script", "verb"),
    [
        ('type "hunter2"', "type"),
        ("inspect 1 2 3 4", "inspect"),
        ("copy 1 2 3 4", "copy"),
    ],
)
def test_focused_sensitive_element_blocks_plain_sensitive_scripts(
    script: str, verb: str
) -> None:
    backend = FakeBackend()
    password = {
        "index": 1,
        "name": "Input",
        "role": "textbox",
        "focused": True,
        "sensitive": True,
    }
    backend.list_elements = lambda: [password]  # type: ignore[method-assign]
    result = ActExecutor(backend).execute_script(
        script, context=ActContext(mode="drive")
    )
    assert result.ok is False
    assert result.outcomes[0].verb == verb
    assert result.outcomes[0].status == "blocked"
    assert result.outcomes[0].data["category"] == "sensitive_field"
    assert backend.calls == []


def test_plain_sensitive_script_fetches_elements_once_and_runs_when_safe() -> None:
    backend = FakeBackend()
    lookups: list[str] = []
    benign = {
        "index": 1,
        "name": "Search",
        "role": "textbox",
        "focused": True,
    }

    def _list_elements() -> list[dict[str, Any]]:
        lookups.append("list_elements")
        return [benign]

    backend.list_elements = _list_elements  # type: ignore[method-assign]
    result = ActExecutor(backend).execute_script(
        'type "hi"', context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert lookups == ["list_elements"]
    assert backend.calls == [("type_text", ("hi",), {})]


def test_non_sensitive_script_does_not_fetch_elements_or_front_app() -> None:
    backend = FakeBackend()
    lookups: list[str] = []

    def _list_elements() -> list[dict[str, Any]]:
        lookups.append("list_elements")
        return []

    def _front_app() -> str:
        lookups.append("front_app")
        return "Test App"

    backend.list_elements = _list_elements  # type: ignore[method-assign]
    backend.front_app = _front_app  # type: ignore[method-assign]
    result = ActExecutor(backend).execute_script(
        'move 1 2\nsay "hi"', context=ActContext(mode="drive")
    )
    assert result.ok is True
    assert lookups == []
    assert backend.calls == [("move_pointer", (1, 2), {})]
