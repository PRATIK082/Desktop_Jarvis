"""Hermetic tests for the keyboard and pointer tools.

Nothing here sends a real keystroke or moves the real cursor: the PowerShell
bridges are replaced by recording stubs. What is pinned is the part that
matters — that only allowlisted shortcuts reach the OS, that a point outside
the screen is refused before anything is clicked, and that a click is only
called "done" when the pointer read-back agrees.
"""

from __future__ import annotations

from typing import Any

import pytest

import jarvis.tools.win.input as input_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError

_SCREEN_1080P = {"left": 0, "top": 0, "width": 1920, "height": 1080, "right": 1919, "bottom": 1079}
_PRESS_KEYS_TIMEOUT_S = 20.0
_CURSOR_TIMEOUT_S = 15.0
_REPEAT_THREE = 3
_CLICKS_THREE = 3


@pytest.fixture(autouse=True)
def _pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every keystroke and pointer call is faked; run the Windows paths anywhere."""
    monkeypatch.setattr(input_mod, "_IS_WINDOWS", True)


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    input_mod.register(registry)
    return registry


def _run(tool_id: str, args: dict[str, Any]) -> ToolResult:
    tool = _registry().get(tool_id)
    assert tool is not None
    return tool.execute(args)


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    message = "the PowerShell script must not be called"
    raise AssertionError(message)


# ── registration ────────────────────────────────────────────────────────


def test_registration_publishes_keyboard_and_pointer_tools() -> None:
    definitions = {tool.id: tool for tool in _registry().list_tools()}

    assert set(definitions) == {"press_keys", "click_at", "get_cursor_position"}
    assert definitions["press_keys"].risk_level is RiskLevel.LEVEL_2
    assert definitions["click_at"].risk_level is RiskLevel.LEVEL_3
    assert definitions["get_cursor_position"].risk_level is RiskLevel.LEVEL_1
    assert definitions["click_at"].permission_category == "input:control"
    assert definitions["get_cursor_position"].permission_category == "input:read"
    assert definitions["press_keys"].timeout_s == _PRESS_KEYS_TIMEOUT_S
    assert definitions["get_cursor_position"].timeout_s == _CURSOR_TIMEOUT_S
    # The schema must not accept extra keys: the model cannot smuggle a script.
    assert definitions["press_keys"].input_schema["additionalProperties"] is False
    assert definitions["click_at"].input_schema["required"] == ["x", "y"]


# ── shortcut parsing ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("combo", "modifiers", "key"),
    [
        ("ctrl+s", ["Ctrl"], "S"),
        ("alt+tab", ["Alt"], "Tab"),
        ("win+d", ["Win"], "D"),
        ("windows+e", ["Win"], "E"),
        ("CONTROL+SHIFT+ESC", ["Ctrl", "Shift"], "Escape"),
        ("control+windows+e", ["Ctrl", "Win"], "E"),
        ("ctrl+ctrl+s", ["Ctrl"], "S"),
        ("page down", [], "PageDown"),
        ("Page Down", [], "PageDown"),
        ("pagedown", [], "PageDown"),
        ("f5", [], "F5"),
        ("f24", [], "F24"),
        ("0", [], "0"),
        ("enter", [], "Enter"),
        ("return", [], "Enter"),
        ("del", [], "Delete"),
        ("printscreen", [], "PrintScreen"),
    ],
)
def test_valid_shortcuts_resolve_to_virtual_key_names(
    combo: str, modifiers: list[str], key: str
) -> None:
    assert input_mod._parse_combo(combo) == (modifiers, key)


@pytest.mark.parametrize(
    "combo",
    [
        "ctrl+semicolon",
        "ctrl+{f5}",  # SendKeys-style escape must never be interpreted
        "ctrl+%s",
        "ctrl+^c",
        "ctrl++s",
        "ctrl+",
        "super+s",
        "shift",
        "ctrl+a+b",
        "ctrl+page sideways",
    ],
)
def test_unsupported_shortcuts_never_reach_the_script(monkeypatch: Any, combo: str) -> None:
    monkeypatch.setattr(input_mod, "_send_combo", _forbidden)

    result = _run("press_keys", {"keys": combo})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code in {"unsupported_key", "invalid_combination"}
    assert result.message


def test_unknown_token_is_named_in_the_message(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_send_combo", _forbidden)

    result = _run("press_keys", {"keys": "ctrl+semicolon"})

    assert result.error_code == "unsupported_key"
    assert "semicolon" in (result.message or "")


def test_missing_keys_is_an_ask_not_a_failure(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_send_combo", _forbidden)

    result = _run("press_keys", {})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


# ── press_keys ──────────────────────────────────────────────────────────


def test_press_keys_sends_the_canonical_combo_and_reports_the_names(
    monkeypatch: Any,
) -> None:
    calls: list[tuple[str, int]] = []

    def fake_send(combo: str, repeat: int) -> dict[str, Any]:
        calls.append((combo, repeat))
        return {"ok": True, "sent": ["Ctrl", "Shift", "S"], "repeat": 1, "count": 1}

    monkeypatch.setattr(input_mod, "_send_combo", fake_send)

    result = _run("press_keys", {"keys": "ctrl + shift + s"})

    assert calls == [("Ctrl+Shift+S", 1)]
    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "Sent Ctrl+Shift+S."
    assert result.result["sent"] == ["Ctrl", "Shift", "S"]
    # Fire-and-forget: the outcome of the app is never claimed.
    assert result.result["fire_and_forget"] is True


def test_press_keys_falls_back_to_its_own_names_when_script_is_terse(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(input_mod, "_send_combo", lambda combo, repeat: {"ok": True})

    result = _run("press_keys", {"keys": "win+d"})

    assert result.verdict == "done"
    assert result.result["sent"] == ["Win", "D"]
    assert result.message == "Sent Win+D."


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(0, 1), (-5, 1), (1, 1), (7, 7), (999, 20), ("12", 12), (None, 1), (True, 1)],
)
def test_repeat_is_clamped_into_range(
    monkeypatch: Any, requested: Any, expected: int
) -> None:
    calls: list[tuple[str, int]] = []

    def fake_send(combo: str, repeat: int) -> dict[str, Any]:
        calls.append((combo, repeat))
        return {"ok": True, "sent": ["F5"], "repeat": repeat, "count": repeat}

    monkeypatch.setattr(input_mod, "_send_combo", fake_send)

    result = _run("press_keys", {"keys": "f5", "repeat": requested})

    assert calls == [("F5", expected)]
    assert result.result["repeat"] == expected


def test_repeat_is_announced_when_it_is_more_than_once(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        input_mod, "_send_combo", lambda combo, repeat: {"ok": True, "sent": ["Tab"]}
    )

    result = _run("press_keys", {"keys": "tab", "repeat": _REPEAT_THREE})

    assert result.message == "Sent Tab 3 times."
    assert result.result["repeat"] == _REPEAT_THREE


def test_a_script_refusal_is_reported_as_ask(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        input_mod,
        "_send_combo",
        lambda combo, repeat: {"ok": False, "error": "unsupported_key", "token": "nope"},
    )

    result = _run("press_keys", {"keys": "ctrl+s"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "unsupported_key"
    assert "nope" in (result.message or "")


def test_press_keys_never_raises_when_powershell_fails(monkeypatch: Any) -> None:
    def boom(combo: str, repeat: int) -> dict[str, Any]:
        message = "PowerShell produced no output"
        raise PowerShellError(message)

    monkeypatch.setattr(input_mod, "_send_combo", boom)

    result = _run("press_keys", {"keys": "ctrl+s"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "powershell_error"


# ── click_at ────────────────────────────────────────────────────────────


def test_click_outside_the_screen_is_refused_before_clicking(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)

    result = _run("click_at", {"x": 5000, "y": 300})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "outside_screen"
    assert "nothing was clicked" in (result.message or "")


@pytest.mark.parametrize(("x", "y"), [(-1, 10), (10, -1), (1920, 10), (10, 1080)])
def test_click_outside_every_edge_is_refused(monkeypatch: Any, x: int, y: int) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)

    result = _run("click_at", {"x": x, "y": y})

    assert result.error_code == "outside_screen"


def test_click_is_done_only_when_the_pointer_lands_there(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {
            "ok": True,
            "moved": True,
            "button": button,
            "clicks": clicks,
            "cursor_x": x,
            "cursor_y": y,
        },
    )

    result = _run("click_at", {"x": 100, "y": 200, "button": "right", "clicks": 2})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "Clicked right at 100,200 (2 clicks)."
    assert result.result["verified"] is True
    assert result.result["cursor"] == {"x": 100, "y": 200}


def test_click_tolerates_two_pixels_of_dpi_drift(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {
            "ok": True,
            "moved": True,
            "cursor_x": x + 2,
            "cursor_y": y - 2,
        },
    )

    result = _run("click_at", {"x": 640, "y": 480})

    assert result.verdict == "done"


def test_click_is_unverified_when_the_pointer_is_elsewhere(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {
            "ok": True,
            "moved": True,
            "cursor_x": 300,
            "cursor_y": 301,
        },
    )

    result = _run("click_at", {"x": 100, "y": 200})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.error_code == "cursor_mismatch"
    assert "300,301" in (result.message or "")
    assert result.result["verified"] is False


def test_click_is_unverified_when_the_pointer_cannot_be_read(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {"ok": True, "moved": True, "cursor_x": None},
    )

    result = _run("click_at", {"x": 100, "y": 200})

    assert result.verdict == "unverified"
    assert result.result["cursor"] is None


def test_click_refuses_a_button_that_is_not_on_the_list(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)

    result = _run("click_at", {"x": 10, "y": 10, "button": "double"})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


@pytest.mark.parametrize("args", [{}, {"x": "left", "y": 10}, {"x": 10}, {"x": 10, "y": None}])
def test_click_needs_whole_number_coordinates(monkeypatch: Any, args: dict[str, Any]) -> None:
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)

    result = _run("click_at", args)

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


def test_clicks_are_clamped_to_three(monkeypatch: Any) -> None:
    seen: list[int] = []

    def fake_click(x: int, y: int, button: str, clicks: int) -> dict[str, Any]:
        seen.append(clicks)
        return {"ok": True, "moved": True, "cursor_x": x, "cursor_y": y}

    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(input_mod, "_send_click", fake_click)

    result = _run("click_at", {"x": 5, "y": 5, "clicks": 9})

    assert seen == [_CLICKS_THREE]
    assert result.result["clicks"] == _CLICKS_THREE


def test_unreadable_screen_bounds_means_nothing_is_clicked(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", dict)
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)

    result = _run("click_at", {"x": 10, "y": 10})

    assert result.verdict == "ask"
    assert result.error_code == "screen_bounds_unavailable"


def test_a_script_refusal_on_click_is_reported(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_virtual_screen", lambda: dict(_SCREEN_1080P))
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {"ok": False, "error": "invalid_button", "token": "left"},
    )

    result = _run("click_at", {"x": 10, "y": 10})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "invalid_button"


# ── get_cursor_position ─────────────────────────────────────────────────


def test_cursor_position_is_returned(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_read_cursor", lambda: {"ok": True, "x": 42, "y": 24})

    result = _run("get_cursor_position", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {"x": 42, "y": 24}


def test_cursor_position_fails_honestly_when_unavailable(monkeypatch: Any) -> None:
    monkeypatch.setattr(input_mod, "_read_cursor", lambda: {"ok": False, "x": None, "y": None})

    result = _run("get_cursor_position", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "cursor_unavailable"


# ── platform guard ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool_id", "args"),
    [
        ("press_keys", {"keys": "ctrl+s"}),
        ("click_at", {"x": 10, "y": 10}),
        ("get_cursor_position", {}),
    ],
)
def test_non_windows_hosts_are_refused_without_scripting(
    monkeypatch: Any, tool_id: str, args: dict[str, Any]
) -> None:
    monkeypatch.setattr(input_mod, "_IS_WINDOWS", False)
    monkeypatch.setattr(input_mod, "_send_combo", _forbidden)
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)
    monkeypatch.setattr(input_mod, "_virtual_screen", _forbidden)
    monkeypatch.setattr(input_mod, "_read_cursor", _forbidden)

    result = _run(tool_id, args)

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"
