"""Hermetic tests for the generic browser-control tool.

Nothing here touches a real browser, clipboard, keyboard, UI Automation tree or
PowerShell process. Every bridge in ``jarvis.tools.win.browser_actions`` is a
recording stub, so the tests pin the contract: registration/schema, the exact
ordered sequence of focus/key/type/click/read calls for each action, honest
validation and failure results, non-Windows refusal, and injection safety
(model text travels as JSON on stdin, never as script text).
"""

from __future__ import annotations

import inspect
import json
import subprocess
from typing import Any

import pytest

import jarvis.tools.registry as registry_mod
import jarvis.tools.win.browser_actions as actions_mod
import jarvis.tools.win.input as input_mod
import jarvis.tools.win.uia as uia_mod
import jarvis.tools.win.windows as windows_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError

_EXPECTED_ACTIONS = [
    "new_tab",
    "close_tab",
    "next_tab",
    "prev_tab",
    "reopen_tab",
    "back",
    "forward",
    "reload",
    "scroll",
    "click_link",
    "read_page",
    "select_tab",
    "search",
    "open_url",
]
_WINDOW = "Cats - Google Chrome"
_URL = "https://youtube.com/results?search_query=cats"
_RECT = {"x": 100, "y": 50, "width": 800, "height": 600}
_RECT_CENTER = (500, 350)
_TOOL_TIMEOUT_S = 30.0
_MIN_AMOUNT = 1
_MAX_AMOUNT = 20
_DEFAULT_AMOUNT = 3
_TWO_MATCHES = 2
_EXPECTED_SEARCH_CALLS = 3
_UIA_TIMEOUT_S = 20.0
_EDGE_HANDLE = 5


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    actions_mod.register(registry)
    return registry


def _run(args: dict[str, Any]) -> ToolResult:
    return _registry().execute("browser_control", args)


class _Stub:
    """Records every bridge call instead of sending any OS input."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.focus_calls = 0
        self.focus_reply: Any = {
            "ok": True,
            "window": _WINDOW,
            "browser": "chrome",
            "rect": dict(_RECT),
        }
        self.combos: list[tuple[str, int]] = []
        self.combo_reply: Any = None
        self.texts: list[str] = []
        self.text_reply: Any = None
        self.scrolls: list[tuple[int, int, int, int]] = []
        self.scroll_reply: Any = None
        self.uia_clicks: list[dict[str, Any]] = []
        self.uia_click_reply: Any = {
            "ok": True,
            "clicked": "Indian Cricket",
            "role": "link",
            "window": _WINDOW,
            "count": 1,
            "how": "invoke",
        }
        self.read_calls: list[dict[str, Any]] = []
        self.read_reply: Any = {
            "ok": True,
            "window": _WINDOW,
            "text": "Example page text",
            "truncated": False,
        }
        self.browse_calls: list[dict[str, Any]] = []
        self.browse_reply: Any = {
            "ok": True,
            "browser": "chrome",
            "before_title": "New Tab - Google Chrome",
            "after_title": "Cats - YouTube - Google Chrome",
            "url": _URL,
        }
        self.await_calls: list[dict[str, Any]] = []
        self.await_title: str | None = "Cats - YouTube - Google Chrome"
        self.launch_calls: list[dict[str, Any]] = []
        self.launch_returncode = 0


@pytest.fixture(autouse=True)
def _pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actions_mod, "_is_windows", lambda: True)


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> _Stub:  # noqa: PLR0915 - explicit bridge stubs
    state = _Stub()

    def fake_focus() -> dict[str, Any]:
        state.focus_calls += 1
        state.events.append(("focus", None))
        if isinstance(state.focus_reply, BaseException):
            raise state.focus_reply
        return dict(state.focus_reply)

    def fake_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
        state.combos.append((combo, repeat))
        state.events.append(("combo", (combo, repeat)))
        if isinstance(state.combo_reply, BaseException):
            raise state.combo_reply
        if state.combo_reply is not None:
            return dict(state.combo_reply)
        return {"ok": True, "sent": combo.split("+"), "count": repeat}

    def fake_text(text: str) -> dict[str, Any]:
        state.texts.append(text)
        state.events.append(("text", text))
        if isinstance(state.text_reply, BaseException):
            raise state.text_reply
        if state.text_reply is not None:
            return dict(state.text_reply)
        return {"ok": True, "typed": len(text)}

    def fake_scroll(x: int, y: int, dx: int, dy: int) -> dict[str, Any]:
        state.scrolls.append((x, y, dx, dy))
        state.events.append(("scroll", (x, y, dx, dy)))
        if isinstance(state.scroll_reply, BaseException):
            raise state.scroll_reply
        if state.scroll_reply is not None:
            return dict(state.scroll_reply)
        return {"ok": True, "cursor_x": x, "cursor_y": y}

    def fake_uia_click(
        name: str,
        *,
        role: str = "link",
        window: str = "",
        index: int = 1,
    ) -> dict[str, Any]:
        call = {"name": name, "role": role, "window": window, "index": index}
        state.uia_clicks.append(call)
        state.events.append(("uia_click", call))
        if isinstance(state.uia_click_reply, BaseException):
            raise state.uia_click_reply
        return dict(state.uia_click_reply)

    def fake_read(*, window: str = "", limit: int = 4000) -> dict[str, Any]:
        call = {"window": window, "limit": limit}
        state.read_calls.append(call)
        state.events.append(("read_page", call))
        if isinstance(state.read_reply, BaseException):
            raise state.read_reply
        return dict(state.read_reply)

    def fake_browse(
        url: str,
        title: str,
        host: str,
        *,
        timeout: float,
        new_tab: bool = False,
    ) -> dict[str, Any]:
        call = {
            "url": url,
            "title": title,
            "host": host,
            "timeout": timeout,
            "new_tab": new_tab,
        }
        state.browse_calls.append(call)
        state.events.append(("browse", call))
        if isinstance(state.browse_reply, BaseException):
            raise state.browse_reply
        return dict(state.browse_reply)

    def fake_launch(url: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
        call = {"url": url, "timeout": timeout}
        state.launch_calls.append(call)
        state.events.append(("launch", call))
        return subprocess.CompletedProcess(
            args=["Start-Process"],
            returncode=state.launch_returncode,
            stdout="",
            stderr="",
        )

    def fake_await(url: str, *, before_title: str = "") -> str | None:
        call = {"url": url, "before_title": before_title}
        state.await_calls.append(call)
        state.events.append(("await_title", call))
        if isinstance(state.await_title, BaseException):
            raise state.await_title
        return state.await_title

    monkeypatch.setattr(actions_mod, "_focus_browser_window", fake_focus)
    monkeypatch.setattr(actions_mod, "_send_combo", fake_combo)
    monkeypatch.setattr(actions_mod, "_send_text", fake_text)
    monkeypatch.setattr(actions_mod, "_send_scroll", fake_scroll)
    monkeypatch.setattr(actions_mod, "_uia_click", fake_uia_click)
    monkeypatch.setattr(actions_mod, "_uia_read_page", fake_read)
    monkeypatch.setattr(actions_mod, "_browse_to_window", fake_browse)
    monkeypatch.setattr(actions_mod, "_launch_url", fake_launch)
    monkeypatch.setattr(actions_mod, "_await_title", fake_await)
    return state


# -- registration and schema ----------------------------------------------


def test_registration_publishes_the_browser_control_contract() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {"browser_control"}
    definition = definitions["browser_control"]
    assert definition.risk_level is RiskLevel.LEVEL_2
    assert definition.permission_category == "input:control"
    assert definition.timeout_s == _TOOL_TIMEOUT_S
    assert "browser" in definition.description.lower()

    schema = definition.input_schema
    assert schema["type"] == "object"
    assert schema["required"] == ["action"]
    assert schema["additionalProperties"] is False
    properties = schema["properties"]
    assert set(properties) == {"action", "query", "text", "direction", "amount", "url"}
    assert properties["action"]["type"] == "string"
    assert properties["action"]["enum"] == _EXPECTED_ACTIONS
    for name in ("query", "text", "url"):
        assert properties[name]["type"] == "string"
    assert properties["direction"]["type"] == "string"
    assert properties["direction"]["enum"] == ["up", "down"]
    assert properties["direction"]["default"] == "down"
    assert properties["amount"]["type"] == "integer"
    assert properties["amount"]["minimum"] == _MIN_AMOUNT
    assert properties["amount"]["maximum"] == _MAX_AMOUNT
    assert properties["amount"]["default"] == _DEFAULT_AMOUNT
    assert isinstance(_registry().get("browser_control"), actions_mod.BrowserControl)
    assert set(actions_mod.__all__) == {"BrowserControl", "register"}


# -- fire-and-forget keyboard actions -------------------------------------


@pytest.mark.parametrize(
    ("action", "combo"),
    [
        ("new_tab", "Ctrl+T"),
        ("close_tab", "Ctrl+W"),
        ("next_tab", "Ctrl+Tab"),
        ("prev_tab", "Ctrl+Shift+Tab"),
        ("reopen_tab", "Ctrl+Shift+T"),
        ("back", "Alt+Left"),
        ("forward", "Alt+Right"),
        ("reload", "F5"),
    ],
)
def test_key_actions_focus_the_browser_then_send_the_shortcut(
    stub: _Stub, action: str, combo: str
) -> None:
    result = _run({"action": action})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.tool_id == "browser_control"
    assert stub.focus_calls == 1
    assert stub.events == [("focus", None), ("combo", (combo, 1))]
    assert stub.combos == [(combo, 1)]
    assert result.result["action"] == action
    assert result.result["keys"] == combo
    assert result.result["window"] == _WINDOW
    assert result.result["browser"] == "chrome"
    assert result.result["fire_and_forget"] is True
    assert _WINDOW in (result.message or "")
    assert combo in (result.message or "")


@pytest.mark.parametrize(
    "args",
    [{}, {"action": ""}, {"action": "teleport"}, {"action": 5}, {"action": None}],
)
def test_an_unknown_or_missing_action_asks_without_calling_any_bridge(
    stub: _Stub, args: dict[str, Any]
) -> None:
    result = _run(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message
    assert stub.events == []


def test_non_windows_hosts_refuse_before_any_bridge_runs(
    monkeypatch: pytest.MonkeyPatch, stub: _Stub
) -> None:
    monkeypatch.setattr(actions_mod, "_is_windows", lambda: False)

    for action in _EXPECTED_ACTIONS:
        result = _run(
            {
                "action": action,
                "query": "cats",
                "text": "cats",
                "url": "example.com",
                "amount": 2,
                "direction": "down",
            }
        )
        assert result.ok is False
        assert result.verdict == "failed"
        assert result.error_code == "unsupported_platform"
        assert result.message == "Browser control is Windows-only; nothing was done on this host."

    assert stub.events == []


@pytest.mark.parametrize(
    ("reply", "expected_code", "expected_verdict"),
    [
        ({"ok": False, "error": "input_blocked", "token": "Ctrl+T"}, "input_blocked", "failed"),
        ({"ok": False, "error": "unsupported_key", "token": "x"}, "unsupported_key", "ask"),
        ({"ok": False, "error": "invalid_combination"}, "invalid_combination", "ask"),
        ({"ok": False, "error": "weird"}, "weird", "failed"),
    ],
)
def test_shortcut_bridge_failures_are_reported_honestly(
    stub: _Stub,
    reply: dict[str, Any],
    expected_code: str,
    expected_verdict: str,
) -> None:
    stub.combo_reply = reply

    result = _run({"action": "new_tab"})

    assert result.ok is False
    assert result.verdict == expected_verdict
    assert result.error_code == expected_code
    assert result.message


def test_shortcut_bridge_exception_is_a_failure_not_a_raise(stub: _Stub) -> None:
    stub.combo_reply = OSError("PowerShell missing")

    result = _run({"action": "reload"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "powershell_error"
    assert "PowerShell missing" in (result.message or "")


# -- focus errors ----------------------------------------------------------


@pytest.mark.parametrize(
    ("focus_reply", "expected_code", "expected_verdict"),
    [
        ({"ok": False, "detail": "no_browser_window"}, "no_browser_window", "failed"),
        ({"ok": False, "detail": "focus_failed"}, "focus_failed", "failed"),
        ({"ok": False, "detail": "window_query_failed"}, "browser_unavailable", "failed"),
        ({}, "no_browser_window", "failed"),
        (OSError("probe failed"), "browser_unavailable", "failed"),
        (KeyError("unexpected"), "tool_error", "failed"),
    ],
)
def test_focus_failures_send_no_keys(
    stub: _Stub,
    focus_reply: Any,
    expected_code: str,
    expected_verdict: str,
) -> None:
    stub.focus_reply = focus_reply

    result = _run({"action": "new_tab"})

    assert result.ok is False
    assert result.verdict == expected_verdict
    assert result.error_code == expected_code
    assert result.message
    assert stub.combos == []
    assert stub.texts == []


# -- scroll ----------------------------------------------------------------


def test_scroll_defaults_to_three_notches_down_at_window_centre(stub: _Stub) -> None:
    result = _run({"action": "scroll"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        ("focus", None),
        ("scroll", (*_RECT_CENTER, 0, 3)),
    ]
    assert result.result["action"] == "scroll"
    assert result.result["direction"] == "down"
    assert result.result["amount"] == _DEFAULT_AMOUNT
    assert result.result["x"] == _RECT_CENTER[0]
    assert result.result["y"] == _RECT_CENTER[1]
    assert result.result["fire_and_forget"] is True
    assert result.message == f"Scrolled down in {_WINDOW}."


@pytest.mark.parametrize(
    ("args", "expected_direction", "expected_amount", "expected_dy"),
    [
        ({"direction": "up", "amount": 5}, "up", 5, -5),
        ({"direction": "DOWN", "amount": "2"}, "down", 2, 2),
        ({"direction": "down", "amount": 50}, "down", 20, 20),
        ({"amount": 1}, "down", 1, 1),
    ],
)
def test_scroll_direction_and_amount_are_validated_and_clamped(
    stub: _Stub,
    args: dict[str, Any],
    expected_direction: str,
    expected_amount: int,
    expected_dy: int,
) -> None:
    result = _run({"action": "scroll", **args})

    assert result.ok is True
    assert stub.scrolls == [(*_RECT_CENTER, 0, expected_dy)]
    assert result.result["direction"] == expected_direction
    assert result.result["amount"] == expected_amount


@pytest.mark.parametrize(
    "args",
    [
        {"direction": "sideways"},
        {"direction": 5},
        {"amount": 0},
        {"amount": -1},
        {"amount": "0"},
        {"amount": "-2"},
        {"amount": "abc"},
        {"amount": True},
        {"amount": 3.5},
        {"amount": []},
    ],
)
def test_scroll_refuses_invalid_direction_or_amount_without_focusing(
    stub: _Stub, args: dict[str, Any]
) -> None:
    result = _run({"action": "scroll", **args})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message
    assert stub.events == []


def test_scroll_without_a_window_rectangle_fails_before_moving_the_pointer(
    stub: _Stub,
) -> None:
    stub.focus_reply = {"ok": True, "window": _WINDOW, "browser": "chrome", "rect": {}}

    result = _run({"action": "scroll"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "scroll_failed"
    assert result.message
    assert stub.scrolls == []


@pytest.mark.parametrize(
    ("reply", "expected_code"),
    [
        ({"ok": False, "error": "move_failed"}, "scroll_failed"),
        ({"ok": False, "error": "input_blocked"}, "input_blocked"),
        ({"ok": False, "error": "something_else"}, "scroll_failed"),
        (OSError("scroll bridge down"), "powershell_error"),
    ],
)
def test_scroll_bridge_failures_are_reported(stub: _Stub, reply: Any, expected_code: str) -> None:
    stub.scroll_reply = reply

    result = _run({"action": "scroll"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == expected_code
    assert result.message


# -- click_link ------------------------------------------------------------


@pytest.mark.parametrize("args", [{"text": "Indian Cricket"}, {"query": "Indian Cricket"}])
def test_click_link_uses_ui_automation_with_the_link_text_as_data(
    stub: _Stub, args: dict[str, Any]
) -> None:
    result = _run({"action": "click_link", **args})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        ("focus", None),
        (
            "uia_click",
            {"name": "Indian Cricket", "role": "link", "window": _WINDOW, "index": 1},
        ),
    ]
    assert result.result["action"] == "click_link"
    assert result.result["clicked"] == "Indian Cricket"
    assert result.result["role"] == "link"
    assert result.result["window"] == _WINDOW
    assert result.result["how"] == "invoke"
    assert result.result["count"] == 1
    assert result.result["browser"] == "chrome"
    assert result.message == "Clicked Indian Cricket."


def test_click_link_requires_short_printable_text_before_focusing(stub: _Stub) -> None:
    cases = [
        {},
        {"text": "   "},
        {"text": "x" * 301},
        {"text": "click\nme"},
        {"text": "click\x00me"},
    ]
    for extra in cases:
        result = _run({"action": "click_link", **extra})
        assert result.ok is False
        assert result.verdict == "ask"
        assert result.error_code == "invalid_arguments"
        assert result.message
    assert stub.events == []


def test_click_link_not_found_asks_with_nearby_choices(stub: _Stub) -> None:
    stub.uia_click_reply = {
        "ok": False,
        "detail": "element_not_found",
        "candidates": ["Cricket", "Football", ""],
    }

    result = _run({"action": "click_link", "text": "Hockey"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "element_not_found"
    assert result.result == {"candidates": ["Cricket", "Football"]}
    assert "Hockey" in (result.message or "")


@pytest.mark.parametrize(
    ("detail", "expected_code"),
    [
        ("window_not_found", "window_not_found"),
        ("no_uia", "uia_unavailable"),
        ("element_not_actionable", "click_failed"),
        ("weird_detail", "click_failed"),
    ],
)
def test_click_link_failures_are_honest(stub: _Stub, detail: str, expected_code: str) -> None:
    stub.uia_click_reply = {"ok": False, "detail": detail}

    result = _run({"action": "click_link", "text": "Cricket"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == expected_code
    assert result.message


def test_click_link_bridge_exception_is_a_failure(stub: _Stub) -> None:
    stub.uia_click_reply = PowerShellError("UIA crashed")

    result = _run({"action": "click_link", "text": "Cricket"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "click_failed"
    assert "UIA crashed" in (result.message or "")


# -- read_page -------------------------------------------------------------


def test_read_page_returns_the_visible_text_from_uia(stub: _Stub) -> None:
    result = _run({"action": "read_page"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        ("focus", None),
        ("read_page", {"window": _WINDOW, "limit": 4000}),
    ]
    assert result.result["action"] == "read_page"
    assert result.result["window"] == _WINDOW
    assert result.result["text"] == "Example page text"
    assert result.result["characters"] == len("Example page text")
    assert result.result["truncated"] is False
    assert result.result["browser"] == "chrome"
    assert result.message == f"Read {len('Example page text')} characters from {_WINDOW}."


def test_read_page_with_no_text_is_unverified_not_a_fake_success(stub: _Stub) -> None:
    stub.read_reply = {"ok": True, "window": _WINDOW, "text": "   ", "truncated": False}

    result = _run({"action": "read_page"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.error_code == "no_page_text"
    assert result.result["action"] == "read_page"
    assert result.result["text"] == ""
    assert result.message


@pytest.mark.parametrize(
    ("reply", "expected_code"),
    [
        ({"ok": False, "detail": "window_not_found"}, "window_not_found"),
        ({"ok": False, "detail": "no_uia"}, "uia_unavailable"),
        ({"ok": False, "detail": "scan_failed"}, "read_failed"),
        (PowerShellError("UIA crashed"), "read_failed"),
    ],
)
def test_read_page_failures_are_reported(stub: _Stub, reply: Any, expected_code: str) -> None:
    stub.read_reply = reply

    result = _run({"action": "read_page"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == expected_code
    assert result.message


# -- select_tab ------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "index"),
    [({"query": "2"}, 2), ({"text": "9"}, 9), ({"query": " 1 "}, 1)],
)
def test_select_tab_by_number_sends_the_fixed_ctrl_number_shortcut(
    stub: _Stub, args: dict[str, Any], index: int
) -> None:
    result = _run({"action": "select_tab", **args})

    assert result.ok is True
    assert result.verdict == "done"
    combo = f"Ctrl+{index}"
    assert stub.events == [("focus", None), ("combo", (combo, 1))]
    assert result.result["action"] == "select_tab"
    assert result.result["tab"] == index
    assert result.result["mode"] == "index"
    assert result.result["keys"] == combo
    assert result.result["fire_and_forget"] is True
    assert stub.uia_clicks == []


def test_select_tab_by_title_clicks_the_matching_tab_through_uia(stub: _Stub) -> None:
    stub.uia_click_reply = {
        "ok": True,
        "clicked": "Docs",
        "role": "tab",
        "window": _WINDOW,
        "count": 2,
        "how": "select",
    }

    result = _run({"action": "select_tab", "query": "Docs"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        ("focus", None),
        (
            "uia_click",
            {"name": "Docs", "role": "tab", "window": _WINDOW, "index": 1},
        ),
    ]
    assert result.result["action"] == "select_tab"
    assert result.result["tab"] == "Docs"
    assert result.result["mode"] == "title"
    assert result.result["role"] == "tab"
    assert result.result["count"] == _TWO_MATCHES
    assert result.message == "Selected tab Docs."


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": "   "},
        {"query": "0"},
        {"query": "10"},
        {"query": "x" * 501},
        {"query": "tab\nname"},
    ],
)
def test_select_tab_validates_before_focusing(stub: _Stub, args: dict[str, Any]) -> None:
    result = _run({"action": "select_tab", **args})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message
    assert stub.events == []


def test_select_tab_not_found_asks_with_choices(stub: _Stub) -> None:
    stub.uia_click_reply = {
        "ok": False,
        "detail": "element_not_found",
        "candidates": ["Inbox", "Docs"],
    }

    result = _run({"action": "select_tab", "query": "Photos"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "element_not_found"
    assert result.result == {"candidates": ["Inbox", "Docs"]}


@pytest.mark.parametrize(
    ("detail", "expected_code"),
    [
        ("window_not_found", "window_not_found"),
        ("no_uia", "uia_unavailable"),
        ("element_not_actionable", "click_failed"),
        ("weird_detail", "click_failed"),
    ],
)
def test_select_tab_failures_are_honest(stub: _Stub, detail: str, expected_code: str) -> None:
    stub.uia_click_reply = {"ok": False, "detail": detail}

    result = _run({"action": "select_tab", "query": "Docs"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == expected_code
    assert result.message


def test_select_tab_bridge_exception_is_a_failure(stub: _Stub) -> None:
    stub.uia_click_reply = OSError("UIA down")

    result = _run({"action": "select_tab", "query": "Docs"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "click_failed"


# -- search ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "query"),
    [
        ({"query": "best tech news"}, "best tech news"),
        ({"text": "python tutorial"}, "python tutorial"),
    ],
)
def test_search_focuses_the_address_bar_types_then_presses_enter(
    stub: _Stub, args: dict[str, Any], query: str
) -> None:
    result = _run({"action": "search", **args})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        ("focus", None),
        ("combo", ("Ctrl+L", 1)),
        ("text", query),
        ("combo", ("Enter", 1)),
    ]
    assert stub.combos == [("Ctrl+L", 1), ("Enter", 1)]
    assert stub.texts == [query]
    assert result.result["action"] == "search"
    assert result.result["query"] == query
    assert result.result["typed_chars"] == len(query)
    assert result.result["window"] == _WINDOW
    assert result.result["keys"] == "Ctrl+L"
    assert result.result["fire_and_forget"] is True
    assert query in (result.message or "")


@pytest.mark.parametrize(
    "args",
    [{}, {"query": "   "}, {"query": "x" * 501}, {"query": "cats\nrd /s /q C:\\"}],
)
def test_search_rejects_empty_oversized_or_control_character_queries(
    stub: _Stub, args: dict[str, Any]
) -> None:
    result = _run({"action": "search", **args})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert result.message
    assert stub.events == []


@pytest.mark.parametrize(
    ("text_reply", "expected_code", "expected_verdict"),
    [
        ({"ok": False, "error": "text_too_long"}, "text_too_long", "ask"),
        ({"ok": False, "error": "input_blocked"}, "input_blocked", "failed"),
        (OSError("type bridge down"), "powershell_error", "failed"),
    ],
)
def test_search_type_failures_stop_before_pressing_enter(
    stub: _Stub,
    text_reply: Any,
    expected_code: str,
    expected_verdict: str,
) -> None:
    stub.text_reply = text_reply

    result = _run({"action": "search", "query": "cats"})

    assert result.ok is False
    assert result.verdict == expected_verdict
    assert result.error_code == expected_code
    assert result.message
    assert stub.combos == [("Ctrl+L", 1)]


def test_search_enter_failure_is_reported_after_typing(
    monkeypatch: pytest.MonkeyPatch, stub: _Stub
) -> None:
    calls: list[str] = []

    def fake_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
        calls.append(combo)
        if combo == "Enter":
            return {"ok": False, "error": "input_blocked", "token": "Enter"}
        return {"ok": True, "sent": combo.split("+"), "count": repeat}

    monkeypatch.setattr(actions_mod, "_send_combo", fake_combo)

    result = _run({"action": "search", "query": "cats"})

    assert calls == ["Ctrl+L", "Enter"]
    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "input_blocked"
    assert result.message
    assert stub.texts == ["cats"]


# -- open_url --------------------------------------------------------------


def test_open_url_reuses_browser_navigation_helpers_and_verifies_the_page(
    stub: _Stub,
) -> None:
    result = _run({"action": "open_url", "url": "youtube.com/results?search_query=cats"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events == [
        (
            "browse",
            {
                "url": _URL,
                "title": "",
                "host": "youtube.com",
                "timeout": _TOOL_TIMEOUT_S,
                "new_tab": False,
            },
        ),
        (
            "await_title",
            {"url": _URL, "before_title": "New Tab - Google Chrome"},
        ),
    ]
    assert result.result["action"] == "open_url"
    assert result.result["url"] == _URL
    assert result.result["hostname"] == "youtube.com"
    assert result.result["browser"] == "chrome"
    assert result.result["reused"] is True
    assert result.result["new_tab"] is False
    assert result.result["window_title"] == "Cats - YouTube - Google Chrome"
    assert result.result["verified"] is True
    assert result.message == "Opened youtube.com in the window you already had open."


def test_open_url_encodes_spaces_in_search_addresses(stub: _Stub) -> None:
    result = _run({"action": "open_url", "url": "google.com/search?q=best tech news"})

    assert result.ok is True
    assert stub.browse_calls[0]["url"] == "https://google.com/search?q=best%20tech%20news"
    assert stub.browse_calls[0]["host"] == "google.com"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///C:/notes.txt",
        "chrome://settings",
        "mailto:me@example.com",
        "not a url",
        "",
    ],
)
def test_open_url_refuses_non_web_addresses_before_any_bridge(stub: _Stub, url: str) -> None:
    result = _run({"action": "open_url", "url": url})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_url"
    assert result.message
    assert stub.events == []


def test_open_url_unverified_when_the_title_never_proves_the_page(stub: _Stub) -> None:
    stub.await_title = None

    result = _run({"action": "open_url", "url": _URL})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.error_code == "navigation_unverified"
    assert result.result["action"] == "open_url"
    assert result.result["reused"] is True
    assert result.result["verified"] is False
    assert result.result["window_title"] == "Cats - YouTube - Google Chrome"
    assert result.message == (
        "I sent the address to youtube.com but could not confirm the page loaded."
    )


@pytest.mark.parametrize("detail", ["no_browser_window", "focus_failed"])
def test_open_url_falls_back_to_the_default_browser_and_says_so(stub: _Stub, detail: str) -> None:
    stub.browse_reply = {"ok": False, "detail": detail}

    result = _run({"action": "open_url", "url": "https://www.example.com/page"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.events[-1] == (
        "launch",
        {"url": "https://www.example.com/page", "timeout": 15.0},
    )
    assert stub.await_calls == []
    assert result.result["action"] == "open_url"
    assert result.result["reused"] is False
    assert result.result["new_window"] is True
    assert result.message == "Opened example.com in a new window."


def test_open_url_refusal_from_the_browser_script_is_a_failure(stub: _Stub) -> None:
    stub.browse_reply = {"ok": False, "detail": "clipboard_unavailable"}

    result = _run({"action": "open_url", "url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "browser_unavailable"
    assert stub.launch_calls == []


def test_open_url_browse_bridge_exception_is_a_failure(stub: _Stub) -> None:
    stub.browse_reply = PowerShellError("browse script failed")

    result = _run({"action": "open_url", "url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "browser_unavailable"


@pytest.mark.parametrize(
    ("returncode", "launch_error"),
    [(1, None), (0, OSError("Start-Process refused"))],
)
def test_open_url_launch_failures_are_reported(
    monkeypatch: pytest.MonkeyPatch,
    stub: _Stub,
    returncode: int,
    launch_error: Exception | None,
) -> None:
    stub.browse_reply = {"ok": False, "detail": "no_browser_window"}

    def failing_launch(url: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
        if launch_error is not None:
            raise launch_error
        return subprocess.CompletedProcess(
            args=["Start-Process"], returncode=returncode, stdout="", stderr=""
        )

    monkeypatch.setattr(actions_mod, "_launch_url", failing_launch)

    result = _run({"action": "open_url", "url": _URL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "launch_failed"
    assert result.message == "I could not open youtube.com."


# -- lazy bridges and injection safety -------------------------------------


def test_uia_click_bridge_passes_the_name_as_json_stdin_not_in_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return {"ok": True, "clicked": "x"}

    monkeypatch.setattr(uia_mod, "run_powershell_json", fake)
    malicious = '"; Remove-Item -Force C:\\ #'

    data = actions_mod._uia_click(malicious, role="link", window=_WINDOW)

    assert data == {"ok": True, "clicked": "x"}
    assert len(calls) == 1
    assert calls[0]["script"] == uia_mod._CLICK_SCRIPT
    assert calls[0]["timeout"] == _UIA_TIMEOUT_S
    assert json.loads(calls[0]["stdin"] or "{}") == {
        "name": malicious,
        "role": "link",
        "index": 1,
        "window": _WINDOW,
    }
    assert malicious not in calls[0]["script"]
    assert malicious not in uia_mod._CLICK_SCRIPT


def test_read_page_bridge_reuses_uia_scripts_and_sends_only_values_as_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return {"ok": True, "text": "hello"}

    monkeypatch.setattr(uia_mod, "run_powershell_json", fake)
    window = 'evil"; whoami #'

    data = actions_mod._uia_read_page(window=window, limit=1234)

    assert data == {"ok": True, "text": "hello"}
    assert len(calls) == 1
    script = calls[0]["script"]
    assert (
        script
        == uia_mod._ADD_TYPE_SCRIPT + uia_mod._PS_HELPERS + actions_mod._READ_PAGE_SCRIPT_BODY
    )
    assert calls[0]["timeout"] == _UIA_TIMEOUT_S
    assert json.loads(calls[0]["stdin"] or "{}") == {"window": window, "limit": 1234}
    assert window not in script
    assert actions_mod._READ_PAGE_SCRIPT_BODY in script


def test_send_text_bridge_reuses_input_script_and_passes_text_as_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return {"ok": True, "typed": 5}

    monkeypatch.setattr(input_mod, "run_powershell_json", fake)
    malicious = '"; Start-Process calc #'

    data = actions_mod._send_text(malicious)

    assert data == {"ok": True, "typed": 5}
    assert len(calls) == 1
    assert calls[0]["script"] == input_mod._TYPE_SCRIPT
    assert json.loads(calls[0]["stdin"] or "{}") == {"text": malicious}
    assert malicious not in calls[0]["script"]


def test_search_through_real_input_bridges_keeps_query_out_of_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "stdin": stdin_text})
        if script == input_mod._TYPE_SCRIPT:
            return {"ok": True, "typed": 12}
        return {"ok": True, "sent": ["Ctrl", "L"], "count": 1}

    monkeypatch.setattr(input_mod, "run_powershell_json", fake)
    # Only focus is stubbed; keys and typing use the real lazy input bridges.
    monkeypatch.setattr(
        actions_mod,
        "_focus_browser_window",
        lambda: {"ok": True, "window": _WINDOW, "browser": "chrome", "rect": dict(_RECT)},
    )
    query = 'cats"; Remove-Item -Force C:\\ #'

    result = _run({"action": "search", "query": query})

    assert result.ok is True
    assert len(calls) == _EXPECTED_SEARCH_CALLS
    assert [call["script"] for call in calls] == [
        input_mod._KEYS_SCRIPT,
        input_mod._TYPE_SCRIPT,
        input_mod._KEYS_SCRIPT,
    ]
    assert json.loads(calls[0]["stdin"] or "{}")["keys"] == "Ctrl+L"
    assert json.loads(calls[1]["stdin"] or "{}") == {"text": query}
    assert json.loads(calls[2]["stdin"] or "{}")["keys"] == "Enter"
    # The user's text only ever appears in the stdin JSON of the typing script.
    for call in calls:
        assert query not in call["script"]
    assert query not in (calls[0]["stdin"] or "")
    assert query not in (calls[2]["stdin"] or "")


def test_focus_browser_window_reuses_windows_enumeration_and_skips_non_browsers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows_reply = {
        "windows": [
            {
                "title": "Chrome notes - Visual Studio Code",
                "process": "Code",
                "rect": {"x": 0, "y": 0, "width": 400, "height": 300},
            },
            {
                "title": _WINDOW,
                "process": "chrome",
                "rect": dict(_RECT),
            },
            {
                "title": "Docs - Mozilla Firefox",
                "process": "firefox",
                "rect": {"x": 0, "y": 0, "width": 400, "height": 300},
            },
        ]
    }
    calls: list[dict[str, Any]] = []
    find_calls: list[str] = []
    focus_calls: list[int] = []

    def fake_windows(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        calls.append({"script": script, "timeout": timeout, "stdin": stdin_text})
        return windows_reply

    def fake_find(query: str) -> dict[str, Any] | None:
        find_calls.append(query)
        return {"handle": 77, "title": query}

    def fake_focus(handle: int) -> bool:
        focus_calls.append(handle)
        return True

    monkeypatch.setattr(actions_mod, "run_powershell_json", fake_windows)
    monkeypatch.setattr(registry_mod, "_find_window", fake_find)
    monkeypatch.setattr(registry_mod, "_focus_window", fake_focus)

    info = actions_mod._focus_browser_window()

    assert info == {
        "ok": True,
        "window": _WINDOW,
        "browser": "chrome",
        "rect": dict(_RECT),
    }
    assert calls == [{"script": windows_mod._FIND_SCRIPT, "timeout": 8.0, "stdin": None}]
    assert find_calls == [_WINDOW]
    assert focus_calls == [77]


def test_focus_browser_window_reports_no_browser_without_a_process_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows_reply = {
        "windows": [
            {
                "title": "Chrome notes - Visual Studio Code",
                "process": "Code",
                "rect": {"x": 0, "y": 0, "width": 400, "height": 300},
            }
        ]
    }
    monkeypatch.setattr(actions_mod, "run_powershell_json", lambda *_a, **_k: windows_reply)
    monkeypatch.setattr(
        registry_mod,
        "_find_window",
        lambda _query: (_ for _ in ()).throw(AssertionError("must not search")),
    )

    info = actions_mod._focus_browser_window()

    assert info == {"ok": False, "detail": "no_browser_window"}


def test_focus_browser_window_accepts_a_title_word_when_process_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows_reply = {
        "windows": [
            {
                "title": "Home - Microsoft Edge",
                "process": "",
                "rect": {"x": 10, "y": 20, "width": 300, "height": 200},
            }
        ]
    }
    monkeypatch.setattr(actions_mod, "run_powershell_json", lambda *_a, **_k: windows_reply)
    monkeypatch.setattr(
        registry_mod,
        "_find_window",
        lambda query: {"handle": _EDGE_HANDLE, "title": query},
    )
    monkeypatch.setattr(registry_mod, "_focus_window", lambda handle: handle == _EDGE_HANDLE)

    info = actions_mod._focus_browser_window()

    assert info["ok"] is True
    assert info["browser"] == "edge"
    assert info["window"] == "Home - Microsoft Edge"


def test_focus_browser_window_reports_focus_failure_and_query_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows_reply = {"windows": [{"title": _WINDOW, "process": "chrome", "rect": dict(_RECT)}]}
    monkeypatch.setattr(actions_mod, "run_powershell_json", lambda *_a, **_k: windows_reply)
    monkeypatch.setattr(registry_mod, "_find_window", lambda query: {"handle": 9, "title": query})
    monkeypatch.setattr(registry_mod, "_focus_window", lambda _handle: False)

    assert actions_mod._focus_browser_window() == {"ok": False, "detail": "focus_failed"}

    def failing_windows(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        message = "PowerShell missing"
        raise PowerShellError(message)

    monkeypatch.setattr(actions_mod, "run_powershell_json", failing_windows)

    info = actions_mod._focus_browser_window()
    assert info["ok"] is False
    assert info["detail"] == "window_query_failed"
    assert "PowerShell missing" in str(info.get("error") or "")


def test_module_source_has_no_hardcoded_site_tables() -> None:
    source = inspect.getsource(actions_mod).lower()

    for site in (
        "google.com",
        "youtube.com",
        "bing.com",
        "facebook.com",
        "instagram.com",
        "twitter.com",
        "x.com",
    ):
        assert site not in source
    # Generic browser names are allowed; hardcoded search URLs are not.
    assert "/search?q=" not in source
