"""Hermetic tests for the window-arranging tools.

No real window is ever moved: every PowerShell call is replaced by a fake that
returns the JSON the fixed script would have printed. The tests pin the honesty
rules — a move is only "done" when the rectangle read back matches, and a title
that matches nothing is a failure, not a guess.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import jarvis.tools.win.windows as windows_mod
from jarvis.tools.registry import RiskLevel, ToolRegistry

_LIST_TIMEOUT_S = 20.0
_SECOND_OCCURRENCE = 2


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    windows_mod.register(registry)
    return registry


def _rect(x: int, y: int, width: int, height: int) -> dict[str, int]:
    return {"x": x, "y": y, "width": width, "height": height}


class _Calls:
    """Recorded PowerShell invocations so tests can check the data channel."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, index: int) -> dict[str, Any]:
        return self.items[index]


def _capture_json(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> _Calls:
    calls = _Calls()

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.items.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return reply

    monkeypatch.setattr(windows_mod, "run_powershell_json", fake)
    return calls


def test_list_monitors_parses_screens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "monitors": [
            {
                "index": 0,
                "device": r"\\.\DISPLAY1",
                "primary": True,
                "bounds": _rect(0, 0, 1920, 1080),
                "working_area": _rect(0, 0, 1920, 1040),
            },
            {
                "index": 1,
                "device": r"\\.\DISPLAY2",
                "primary": False,
                "bounds": _rect(1920, 0, 2560, 1440),
                "working_area": _rect(1920, 0, 2560, 1400),
            },
        ],
        "count": 2,
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute("list_monitors", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["count"] == len(reply["monitors"])
    monitors = result.result["monitors"]
    assert [monitor["index"] for monitor in monitors] == [0, 1]
    assert monitors[0]["primary"] is True
    assert monitors[1]["device"] == r"\\.\DISPLAY2"
    assert monitors[1]["bounds"] == _rect(1920, 0, 2560, 1440)
    assert monitors[1]["working_area"] == _rect(1920, 0, 2560, 1400)
    assert len(calls) == 1
    assert calls[0]["timeout"] == _LIST_TIMEOUT_S


def test_find_window_parses_and_filters_by_title(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "windows": [
            {
                "title": "Notes - Notepad",
                "process": "notepad",
                "rect": _rect(10, 20, 800, 600),
                "monitor": 0,
            },
            {
                "title": "Calculator",
                "process": "CalculatorApp",
                "rect": _rect(100, 200, 400, 500),
                "monitor": 1,
            },
        ],
        "count": 2,
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("find_window", {"title": "NOTE"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["query"] == "NOTE"
    assert result.result["count"] == 1
    window = result.result["windows"][0]
    assert window["title"] == "Notes - Notepad"
    assert window["process"] == "notepad"
    assert window["rect"] == _rect(10, 20, 800, 600)
    assert window["monitor"] == 0


def test_arrange_window_without_a_match_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    _capture_json(monkeypatch, {"found": False})

    result = _registry().execute(
        "arrange_window", {"title": "File Explorer", "action": "maximize"}
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_not_found"
    assert result.message == "I could not find a window called File Explorer."


def test_snap_window_is_done_only_when_the_rect_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "zebra notes",
        "action": "left",
        "monitor": 0,
        "before": _rect(100, 100, 800, 600),
        "expected": _rect(0, 0, 960, 1040),
        "after": _rect(0, 0, 960, 1040),
        "applied": True,
        "maximized": False,
        "minimized": False,
        "error": "",
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"title": "zebra", "action": "left"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["matched"] is True
    assert result.result["verified"] is True
    assert result.result["before"] == _rect(100, 100, 800, 600)
    assert result.result["after"] == _rect(0, 0, 960, 1040)
    # The title must travel as data on stdin, never inside the fixed script.
    assert len(calls) == 1
    assert "zebra" not in calls[0]["script"].lower()
    assert calls[0]["stdin"] is not None
    assert json.loads(calls[0]["stdin"]) == {"title": "zebra", "action": "left", "monitor": 0}


def test_unchanged_rect_is_unverified_and_reports_both_rects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "right",
        "monitor": 0,
        "before": _rect(100, 100, 800, 600),
        "expected": _rect(960, 0, 960, 1040),
        "after": _rect(100, 100, 800, 600),
        "applied": False,
        "maximized": False,
        "minimized": False,
        "error": "",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"title": "notepad", "action": "right"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["matched"] is False
    assert result.result["verified"] is False
    assert result.result["expected"] == _rect(960, 0, 960, 1040)
    assert result.result["after"] == _rect(100, 100, 800, 600)
    assert result.message


def test_maximize_verification_uses_the_window_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "maximize",
        "monitor": 0,
        "before": _rect(100, 100, 800, 600),
        "expected": _rect(0, 0, 1920, 1040),
        "after": _rect(-8, -8, 1936, 1056),
        "applied": True,
        "maximized": True,
        "minimized": False,
        "error": "",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"title": "notepad", "action": "maximize"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["verified"] is True


def test_monitor_out_of_range_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "monitor",
        "monitor": 4,
        "monitor_count": 2,
        "before": _rect(100, 100, 800, 600),
        "expected": None,
        "after": _rect(100, 100, 800, 600),
        "applied": False,
        "maximized": False,
        "minimized": False,
        "error": "monitor_out_of_range",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute(
        "arrange_window", {"title": "notepad", "action": "monitor", "monitor": 4}
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "monitor_not_found"


def test_every_tool_refuses_non_windows_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", False)

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no PowerShell may run on a non-Windows host"
        raise AssertionError(message)

    monkeypatch.setattr(windows_mod, "run_powershell_json", fail_if_called)

    registry = _registry()
    cases = (
        ("list_monitors", {}),
        ("arrange_window", {"title": "Notepad", "action": "left"}),
        ("find_window", {}),
    )
    for tool_id, args in cases:
        result = registry.execute(tool_id, args)
        assert result.ok is False
        assert result.verdict == "failed"
        assert result.error_code == "unsupported_platform"
        assert result.message


def test_tool_metadata_is_scoped() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {"list_monitors", "arrange_window", "find_window"}
    assert definitions["list_monitors"].risk_level == RiskLevel.LEVEL_1
    assert definitions["list_monitors"].permission_category == "system:read"
    assert definitions["arrange_window"].risk_level == RiskLevel.LEVEL_2
    assert definitions["arrange_window"].permission_category == "window:control"
    assert definitions["find_window"].risk_level == RiskLevel.LEVEL_1
    assert definitions["find_window"].permission_category == "window:read"


def test_the_window_title_is_optional() -> None:
    """Only the action is required: the user says "move this", not its title."""
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert definitions["arrange_window"].input_schema["required"] == ["action"]


def test_a_window_moves_to_the_other_screen_without_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Untitled - Notepad",
        "action": "monitor",
        "monitor": 1,
        "monitor_count": 2,
        "before": _rect(0, 0, 800, 600),
        "expected": _rect(1920, 0, 800, 600),
        "after": _rect(1920, 0, 800, 600),
        "applied": True,
        "maximized": False,
        "minimized": False,
        "error": None,
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"action": "monitor", "monitor": -2})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result is not None
    assert result.result["window_title"] == "Untitled - Notepad"
    payload = json.loads(calls[0]["stdin"] or "{}")
    assert payload["title"] == ""
    # -2 is "the other screen" and must reach the script, not be rejected as a
    # negative monitor number.
    assert payload["monitor"] == windows_mod._MONITOR_OTHER


def test_process_selector_finds_a_window_by_process_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge's title says "Wikipedia", not "browser": the process is the selector."""
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Indian cricket - Wikipedia - Microsoft Edge",
        "action": "minimize",
        "monitor": 1,
        "before": _rect(1920, 0, 1280, 1040),
        "expected": None,
        "after": _rect(1920, 0, 1280, 1040),
        "applied": True,
        "maximized": False,
        "minimized": True,
        "error": "",
        "matched": 1,
        "candidates": ["Indian cricket - Wikipedia - Microsoft Edge"],
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"action": "minimize", "process": "msedge"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["window_title"] == "Indian cricket - Wikipedia - Microsoft Edge"
    assert result.result["process"] == "msedge"
    assert len(calls) == 1
    assert "msedge" not in calls[0]["script"].lower()
    payload = json.loads(calls[0]["stdin"] or "{}")
    assert payload["title"] == ""
    assert payload["process"] == "msedge"
    assert "occurrence" not in payload
    assert "monitor_from" not in payload


def test_occurrence_is_forwarded_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Second Edge window",
        "action": "minimize",
        "monitor": 0,
        "before": _rect(0, 0, 800, 600),
        "expected": None,
        "after": _rect(0, 0, 800, 600),
        "applied": True,
        "maximized": False,
        "minimized": True,
        "error": "",
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute(
        "arrange_window", {"action": "minimize", "process": "msedge", "occurrence": 2}
    )

    assert result.ok is True
    payload = json.loads(calls[0]["stdin"] or "{}")
    assert payload["occurrence"] == _SECOND_OCCURRENCE


def test_monitor_from_is_forwarded_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Indian cricket - Wikipedia - Microsoft Edge",
        "action": "minimize",
        "monitor": 0,
        "before": _rect(1920, 0, 1280, 1040),
        "expected": None,
        "after": _rect(1920, 0, 1280, 1040),
        "applied": True,
        "maximized": False,
        "minimized": True,
        "error": "",
    }
    calls = _capture_json(monkeypatch, reply)

    result = _registry().execute(
        "arrange_window",
        {"action": "minimize", "process": "msedge", "monitor_from": 1},
    )

    assert result.ok is True
    assert result.result["monitor_from"] == 1
    payload = json.loads(calls[0]["stdin"] or "{}")
    assert payload["monitor_from"] == 1


def test_no_match_names_the_process_and_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    _capture_json(
        monkeypatch,
        {"found": False, "matched": 0, "candidates": ["Notes - Notepad"]},
    )

    result = _registry().execute(
        "arrange_window",
        {"action": "minimize", "process": "msedge", "monitor_from": 2},
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_not_found"
    assert result.message == "I could not find a msedge window on monitor 2."
    assert result.result["matched"] == 0
    assert result.result["candidates"] == ["Notes - Notepad"]


def test_arrange_window_schema_declares_the_three_optional_selectors() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}
    schema = definitions["arrange_window"].input_schema
    properties = schema["properties"]

    assert schema["required"] == ["action"]
    assert schema["additionalProperties"] is False
    assert properties["process"]["type"] == "string"
    assert properties["occurrence"]["type"] == "integer"
    assert properties["occurrence"]["minimum"] == 1
    assert properties["monitor_from"]["type"] == "integer"
    assert properties["monitor_from"]["minimum"] == 0
    assert set(properties) == {
        "title",
        "process",
        "occurrence",
        "monitor_from",
        "action",
        "monitor",
    }


def test_other_screen_on_a_single_monitor_is_an_honest_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "monitor",
        "monitor": -1,
        "monitor_count": 1,
        "before": _rect(0, 0, 800, 600),
        "expected": None,
        "after": _rect(0, 0, 800, 600),
        "applied": False,
        "maximized": False,
        "minimized": False,
        "error": "no_other_monitor",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"action": "monitor", "monitor": -2})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "monitor_not_found"
    assert result.message == (
        "There is only one monitor, so there is no other screen to move it to."
    )


def test_an_unexpected_window_error_is_failed_not_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "left",
        "monitor": 0,
        "before": _rect(0, 0, 800, 600),
        "expected": _rect(0, 0, 960, 1040),
        "after": _rect(0, 0, 800, 600),
        "applied": False,
        "maximized": False,
        "minimized": False,
        "error": "unknown_action",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"action": "left"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_action_failed"
    assert "unknown_action" in (result.message or "")


def test_restore_without_window_state_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    reply = {
        "found": True,
        "title": "Notes - Notepad",
        "action": "restore",
        "before": _rect(100, 100, 800, 600),
        "expected": _rect(100, 100, 800, 600),
        "after": _rect(100, 100, 800, 600),
        "applied": True,
        "error": "",
    }
    _capture_json(monkeypatch, reply)

    result = _registry().execute("arrange_window", {"action": "restore"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["verified"] is False


def test_find_window_reports_a_bridge_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        message = "PowerShell produced no output: boom"
        raise windows_mod.PowerShellError(message)

    monkeypatch.setattr(windows_mod, "run_powershell_json", explode)

    result = _registry().execute("find_window", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_query_failed"
    assert "boom" in (result.message or "")


def test_list_monitors_with_no_screens_is_an_honest_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_mod, "_IS_WINDOWS", True)
    _capture_json(monkeypatch, {"monitors": [], "count": 0})

    result = _registry().execute("list_monitors", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "no_monitors"
    assert result.message
