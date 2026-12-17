"""Hermetic tests for jarvis.act.win_backend.

No real pointer, keyboard, screen capture, browser or app launch happens here:
every PowerShell bridge is replaced by a recording stub and the platform check
is flipped per test.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.win.apps as apps_mod
import jarvis.tools.win.browser as browser_mod
import jarvis.tools.win.common as common_mod
import jarvis.tools.win.input as input_mod
import jarvis.tools.win.uia as uia_mod
import jarvis.tools.win.vision as vision_mod
from jarvis.act import win_backend
from jarvis.act.executor import ActContext, ActExecutor

_INSPECT_WIDTH = 100
_INSPECT_HEIGHT = 50
_THREE_CLICKS = 3
_NOTEPAD_ENTRY = {"name": "Notepad", "target": "n.exe", "source": "start_menu"}


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_backend, "_is_windows", lambda: True)
    monkeypatch.setattr(win_backend, "_CLIPBOARD_RESTORE_DELAY_S", 0.0)


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    message = "this bridge must not be called"
    raise AssertionError(message)


# ── NullBackend and platform selection ─────────────────────────────────


def test_null_backend_reports_windows_only_honestly() -> None:
    backend = win_backend.NullBackend()
    expected = win_backend.WINDOWS_ONLY_MESSAGE
    actions = [
        lambda: backend.move_pointer(1, 2),
        lambda: backend.click(1, 2),
        lambda: backend.click(1, 2, "right", 2),
        lambda: backend.double_click(1, 2),
        lambda: backend.drag(1, 2, 3, 4),
        lambda: backend.scroll(1, 2, 0, 3),
        lambda: backend.type_text("hello"),
        lambda: backend.press_keys(["ctrl", "s"]),
        lambda: backend.hold_key("ctrl"),
        lambda: backend.release_key("ctrl"),
        lambda: backend.open_target("https://example.com"),
        lambda: backend.focus_element({"name": "Save"}),
        lambda: backend.click_element({"name": "Save"}),
        lambda: backend.type_into_element({"name": "Search"}, "x"),
    ]
    for action in actions:
        with pytest.raises(win_backend.BackendError, match="only available on Windows"):
            action()
    assert backend.list_elements() == []
    assert backend.front_app() is None

    inspected = backend.inspect(1, 2, 30, 40)
    assert inspected["ok"] is False
    assert inspected["error"] == expected
    assert inspected["region"] == {"x": 1, "y": 2, "width": 30, "height": 40}

    copied = backend.copy_region(1, 2, 30, 40)
    assert copied["ok"] is False
    assert copied["copied"] is False
    assert copied["error"] == expected


def test_null_backend_actions_fail_in_drive_script() -> None:
    result = ActExecutor(win_backend.NullBackend()).execute_script(
        'move 1 2\nsay "never"',
        context=ActContext(mode="drive"),
    )

    assert result.ok is False
    assert result.outcomes[0].status == "failed"
    assert win_backend.WINDOWS_ONLY_MESSAGE in result.outcomes[0].message
    assert result.outcomes[1].status == "skipped"


def test_build_windows_backend_selects_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_backend, "_is_windows", lambda: False)
    assert isinstance(win_backend.build_windows_backend(), win_backend.NullBackend)

    monkeypatch.setattr(win_backend, "_is_windows", lambda: True)
    assert isinstance(win_backend.build_windows_backend(), win_backend.WindowsBackend)


def test_windows_backend_refuses_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_backend, "_is_windows", lambda: False)
    monkeypatch.setattr(win_backend, "_run_ps_json", _forbidden)
    backend = win_backend.WindowsBackend()

    with pytest.raises(RuntimeError, match="only available on Windows"):
        backend.move_pointer(1, 2)
    with pytest.raises(RuntimeError, match="only available on Windows"):
        backend.open_target("https://example.com")
    assert backend.front_app() is None


# ── pointer and keyboard actions ────────────────────────────────────────


def test_move_pointer_verifies_readback(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: dict[str, Any] = {}

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        calls.update({"script": script, "payload": payload, "timeout": timeout})
        return {"ok": True, "moved": True, "cursor_x": 100, "cursor_y": 200}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)

    message = win_backend.WindowsBackend().move_pointer(100, 200)

    assert calls["script"] == win_backend._MOVE_SCRIPT
    assert calls["payload"] == {"x": 100, "y": 200}
    assert "100,200" in message


def test_move_pointer_fails_when_cursor_mismatches(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {
            "ok": True,
            "moved": True,
            "cursor_x": 5,
            "cursor_y": 5,
        },
    )

    with pytest.raises(RuntimeError, match="read back"):
        win_backend.WindowsBackend().move_pointer(100, 200)


def test_click_delegates_to_input_bridge(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks: int) -> dict[str, Any]:
        calls.append((x, y, button, clicks))
        return {"ok": True, "clicks": clicks, "moved": True, "cursor_x": x, "cursor_y": y}

    monkeypatch.setattr(input_mod, "_send_click", fake_click)
    backend = win_backend.WindowsBackend()

    message = backend.click(10, 20, "right", 2)

    assert calls == [(10, 20, "right", 2)]
    assert message == "Clicked right at 10,20 (2 clicks)."


def test_click_rejects_bad_button_and_failed_script(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(input_mod, "_send_click", _forbidden)
    backend = win_backend.WindowsBackend()

    with pytest.raises(RuntimeError, match="not one of left"):
        backend.click(1, 2, "sideways")
    with pytest.raises(RuntimeError, match="whole number"):
        backend.click(1, 2, count=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="at least 1"):
        backend.click(1, 2, count=0)

    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {"ok": False, "error": "invalid_button"},
    )
    with pytest.raises(RuntimeError, match="refused the click"):
        backend.click(1, 2)


def test_click_verifies_pointer_readback(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    backend = win_backend.WindowsBackend()
    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {
            "ok": True,
            "clicks": clicks,
            "moved": False,
            "cursor_x": x,
            "cursor_y": y,
        },
    )
    with pytest.raises(RuntimeError, match="could not move the pointer"):
        backend.click(10, 20)

    monkeypatch.setattr(
        input_mod,
        "_send_click",
        lambda x, y, button, clicks: {
            "ok": True,
            "clicks": clicks,
            "moved": True,
            "cursor_x": 3,
            "cursor_y": 4,
        },
    )
    with pytest.raises(RuntimeError, match="read back as 3,4"):
        backend.click(10, 20)


def test_double_click_sends_two_left_clicks(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks: int) -> dict[str, Any]:
        calls.append((x, y, button, clicks))
        return {"ok": True, "clicks": clicks, "moved": True, "cursor_x": x, "cursor_y": y}

    monkeypatch.setattr(input_mod, "_send_click", fake_click)

    message = win_backend.WindowsBackend().double_click(5, 6)

    assert calls == [(5, 6, "left", 2)]
    assert message == "Double-clicked at 5,6."


def test_drag_sends_start_and_end_payload(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: dict[str, Any] = {}

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        calls.update({"script": script, "payload": payload})
        return {"ok": True, "moved": True, "cursor_x": 30, "cursor_y": 40}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)

    message = win_backend.WindowsBackend().drag(1, 2, 30, 40)

    assert calls["script"] == win_backend._DRAG_SCRIPT
    assert calls["payload"] == {"x1": 1, "y1": 2, "x2": 30, "y2": 40}
    assert "EnableDpiAwareness" in calls["script"]
    assert message == "Dragged from 1,2 to 30,40."


def test_drag_reports_move_failure_and_unconfirmed_end(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    backend = win_backend.WindowsBackend()
    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {"ok": False, "error": "move_failed"},
    )
    with pytest.raises(RuntimeError, match="could not move the pointer to 1,2"):
        backend.drag(1, 2, 30, 40)

    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {
            "ok": True,
            "moved": True,
            "cursor_x": 90,
            "cursor_y": 90,
        },
    )
    with pytest.raises(RuntimeError, match="read back as 90,90"):
        backend.drag(1, 2, 30, 40)


def test_scroll_clamps_and_reports(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: dict[str, Any] = {}

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        calls.update({"script": script, "payload": payload})
        return {"ok": True, "moved": True, "cursor_x": 7, "cursor_y": 8}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)
    backend = win_backend.WindowsBackend()

    message = backend.scroll(7, 8, 30, -4)

    assert calls["script"] == win_backend._SCROLL_SCRIPT
    assert calls["payload"] == {"x": 7, "y": 8, "dx": 20, "dy": -4}
    assert "EnableDpiAwareness" in calls["script"]
    assert message == "Scrolled by 20,-4 at 7,8."

    monkeypatch.setattr(win_backend, "_run_ps_json", _forbidden)
    assert backend.scroll(7, 8, 0, 0) == "Nothing to scroll."


def test_scroll_reports_move_failure_and_unconfirmed_pointer(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    backend = win_backend.WindowsBackend()
    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {"ok": False, "error": "move_failed"},
    )
    with pytest.raises(RuntimeError, match="could not move the pointer to 7,8"):
        backend.scroll(7, 8, 0, 2)

    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {
            "ok": True,
            "moved": True,
            "cursor_x": 0,
            "cursor_y": 0,
        },
    )
    with pytest.raises(RuntimeError, match="read back as 0,0"):
        backend.scroll(7, 8, 0, 2)


def test_type_text_uses_clipboard_restores_it_and_pastes(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    clipboard: list[str] = []
    combos: list[str] = []

    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: "previous")
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: clipboard.append(text) or True)
    monkeypatch.setattr(
        input_mod,
        "_send_combo",
        lambda combo, repeat: combos.append(combo) or {"ok": True, "sent": ["Ctrl", "V"]},
    )
    backend = win_backend.WindowsBackend()

    message = backend.type_text("hello")

    assert clipboard == ["hello", "previous"]
    assert combos == ["Ctrl+V"]
    assert message == "Typed 5 characters into the focused window."
    assert backend.type_text("") == "No text to type."
    assert clipboard == ["hello", "previous"]
    assert combos == ["Ctrl+V"]


def test_type_text_notes_when_clipboard_cannot_be_restored(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    calls: list[str] = []

    def fake_set(text: str) -> bool:
        calls.append(text)
        return text != "previous"

    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: "previous")
    monkeypatch.setattr(win_backend, "_set_clipboard", fake_set)
    monkeypatch.setattr(
        input_mod, "_send_combo", lambda combo, repeat: {"ok": True, "sent": ["Ctrl", "V"]}
    )

    message = win_backend.WindowsBackend().type_text("hello")

    assert calls == ["hello", "previous"]
    assert message.endswith("The previous clipboard could not be restored.")


def test_type_text_falls_back_to_direct_typing_without_clipboard(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    scripts: list[str] = []
    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: None)
    monkeypatch.setattr(win_backend, "_set_clipboard", _forbidden)
    monkeypatch.setattr(input_mod, "_send_combo", _forbidden)

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        scripts.append(script)
        assert payload == {"text": "hello"}
        return {"ok": True, "typed": 5}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)

    message = win_backend.WindowsBackend().type_text("hello")

    assert scripts == [win_backend._TYPE_TEXT_SCRIPT]
    assert message == "Typed 5 characters into the focused window."


def test_type_text_falls_back_when_clipboard_or_paste_fails(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    clipboard: list[str] = []
    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: "previous")
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: clipboard.append(text) or False)
    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {"ok": True, "typed": 5},
    )

    message = win_backend.WindowsBackend().type_text("hello")

    assert clipboard == ["hello"]
    assert message == "Typed 5 characters into the focused window."

    clipboard.clear()
    restored: list[str] = []
    monkeypatch.setattr(
        win_backend,
        "_set_clipboard",
        lambda text: restored.append(text) or (text == "hello"),
    )
    monkeypatch.setattr(
        input_mod,
        "_send_combo",
        lambda combo, repeat: {"ok": False, "error": "unsupported_key", "token": "V"},
    )

    message = win_backend.WindowsBackend().type_text("hello")

    assert restored == ["hello", "previous"]
    assert message == "Typed 5 characters into the focused window."


def test_type_text_reports_failure_when_clipboard_and_typing_fail(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: "previous")
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: False)
    monkeypatch.setattr(
        win_backend,
        "_run_ps_json",
        lambda script, payload, timeout: {"ok": False, "error": "sendinput_failed"},
    )
    backend = win_backend.WindowsBackend()

    with pytest.raises(RuntimeError, match="could not type the text"):
        backend.type_text("hello")


def test_clipboard_helpers_use_fixed_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    def fake_ps(script: str, *, timeout: float = 0.0, stdin_text: str | None = None) -> Any:
        calls.update({"script": script, "timeout": timeout, "stdin_text": stdin_text})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(common_mod, "run_powershell", fake_ps)
    assert win_backend._set_clipboard("hi there") is True
    assert calls["script"] == win_backend._SET_CLIPBOARD_SCRIPT
    assert calls["stdin_text"] == "hi there"
    assert "Set-Clipboard -Value" in calls["script"]

    monkeypatch.setattr(
        common_mod,
        "run_powershell_json",
        lambda script, *, timeout=0.0, stdin_text=None: {
            "ok": True,
            "text": "old text",
        },
    )
    assert win_backend._get_clipboard_text() == "old text"

    monkeypatch.setattr(
        common_mod,
        "run_powershell_json",
        lambda script, *, timeout=0.0, stdin_text=None: {"ok": False, "text": ""},
    )
    assert win_backend._get_clipboard_text() is None


def test_press_keys_validates_and_maps_aliases(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    combos: list[str] = []

    def fake_combo(combo: str, repeat: int) -> dict[str, Any]:
        combos.append(combo)
        return {"ok": True, "sent": list(combo.split("+"))}

    monkeypatch.setattr(input_mod, "_send_combo", fake_combo)
    backend = win_backend.WindowsBackend()

    message = backend.press_keys(["ctrl", "shift", "s"])
    assert combos == ["Ctrl+Shift+S"]
    assert message == "Pressed Ctrl+Shift+S."

    backend.press_keys(["meta", "tab"])
    assert combos[-1] == "Win+Tab"

    with pytest.raises(RuntimeError, match="No keys"):
        backend.press_keys([])
    with pytest.raises(RuntimeError, match="not a key"):
        backend.press_keys(["ctrl", "notakey"])
    assert combos == ["Ctrl+Shift+S", "Win+Tab"]


def test_press_keys_failure_is_reported(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    monkeypatch.setattr(
        input_mod,
        "_send_combo",
        lambda combo, repeat: {"ok": False, "error": "unsupported_key", "token": "Q"},
    )

    with pytest.raises(RuntimeError, match="refused the shortcut"):
        win_backend.WindowsBackend().press_keys(["ctrl", "q"])


def test_hold_and_release_send_canonical_key(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        calls.append({"script": script, "payload": payload})
        return {"ok": True}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)
    backend = win_backend.WindowsBackend()

    assert backend.hold_key("ctrl") == "Holding Ctrl."
    assert backend.release_key("f5") == "Released F5."
    assert calls == [
        {"script": win_backend._HOLD_SCRIPT, "payload": {"key": "Ctrl", "down": True}},
        {"script": win_backend._HOLD_SCRIPT, "payload": {"key": "F5", "down": False}},
    ]

    monkeypatch.setattr(win_backend, "_run_ps_json", _forbidden)
    with pytest.raises(RuntimeError, match="not a key"):
        backend.hold_key("definitely-not-a-key")


def test_hold_key_accepts_cmd_and_meta_aliases(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    keys: list[str] = []

    def fake_ps(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        assert payload is not None
        keys.append(str(payload["key"]))
        return {"ok": True}

    monkeypatch.setattr(win_backend, "_run_ps_json", fake_ps)
    backend = win_backend.WindowsBackend()

    assert backend.hold_key("cmd") == "Holding Win."
    assert backend.release_key("meta") == "Released Win."
    assert keys == ["Win", "Win"]


def test_hold_script_supports_every_allowlisted_key() -> None:
    script = win_backend._HOLD_SCRIPT
    names = set(input_mod._NAMED_KEYS.values()) | set(input_mod._MODIFIERS.values())
    missing = [name for name in sorted(names) if f"'{name}'" not in script]
    assert missing == []


# ── open_target ─────────────────────────────────────────────────────────


def test_open_target_handles_web_and_mailto_links(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    opened: list[str] = []

    def fake_browser(target: str) -> bool:
        opened.append(target)
        return True

    monkeypatch.setattr(win_backend, "_open_in_browser", fake_browser)
    backend = win_backend.WindowsBackend()

    assert backend.open_target("https://example.com/a?b=1").startswith("Opened https://")
    assert backend.open_target("mailto:user@example.com").startswith("Opened mailto:")
    assert opened == ["https://example.com/a?b=1", "mailto:user@example.com"]


def test_open_target_rejects_unsafe_schemes_and_control_chars(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_open_in_browser", _forbidden)
    monkeypatch.setattr(win_backend, "_startfile", _forbidden)
    monkeypatch.setattr(win_backend, "_launch_app_by_name", _forbidden)
    backend = win_backend.WindowsBackend()

    for target in ("javascript:alert(1)", "data:text/html,x", "shell:startup"):
        with pytest.raises(RuntimeError, match="not allowed"):
            backend.open_target(target)
    with pytest.raises(RuntimeError, match="control characters"):
        backend.open_target("https://example.com/\ncalc")


def test_open_target_rejects_incomplete_links(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_open_in_browser", _forbidden)

    backend = win_backend.WindowsBackend()
    with pytest.raises(RuntimeError, match="needs a web address"):
        backend.open_target("https://")
    with pytest.raises(RuntimeError, match="no recipient"):
        backend.open_target("mailto:")


def test_open_target_fails_when_browser_refuses(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_open_in_browser", lambda target: False)

    with pytest.raises(RuntimeError, match="did not accept"):
        win_backend.WindowsBackend().open_target("https://example.com")


def test_open_target_opens_existing_path_via_startfile(
    monkeypatch: pytest.MonkeyPatch, windows: None, tmp_path: Path
) -> None:
    target = tmp_path / "report.txt"
    target.write_text("hello", encoding="utf-8")
    opened: list[str] = []

    def fake_startfile(path: str) -> None:
        opened.append(path)

    monkeypatch.setattr(win_backend, "_open_in_browser", _forbidden)
    monkeypatch.setattr(win_backend, "_startfile", fake_startfile)

    message = win_backend.WindowsBackend().open_target(str(target))

    assert opened == [str(target)]
    assert message.startswith("Opened ")


def test_open_target_rejects_missing_windows_path(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_launch_app_by_name", _forbidden)

    with pytest.raises(RuntimeError, match="does not exist"):
        win_backend.WindowsBackend().open_target(r"C:\definitely\missing\file.txt")


def test_open_target_normalizes_bare_drive_and_drive_phrase(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(win_backend.os.path, "exists", lambda path: path == "C:\\")
    monkeypatch.setattr(win_backend, "_startfile", opened.append)
    monkeypatch.setattr(win_backend, "_launch_app_by_name", _forbidden)
    backend = win_backend.WindowsBackend()

    assert backend.open_target("C:") == "Opened C:\\."
    assert backend.open_target("C:/") == "Opened C:\\."
    assert backend.open_target("c drive") == "Opened C:\\."
    assert backend.open_target("drive C") == "Opened C:\\."
    assert backend.open_target("the C drive") == "Opened C:\\."
    assert opened == ["C:\\"] * 5


def test_open_target_resolves_app_name_dynamically(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    launched: list[str] = []
    monkeypatch.setattr(
        win_backend, "_launch_app_by_name", lambda query: launched.append(query) or "Started."
    )

    message = win_backend.WindowsBackend().open_target("  Notepad  ")

    assert launched == ["Notepad"]
    assert message == "Started."


def test_launch_app_by_name_uses_apps_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apps_mod, "_load_catalog", lambda: ([_NOTEPAD_ENTRY], True))
    monkeypatch.setattr(
        apps_mod,
        "_resolve_app",
        lambda query, catalog: SimpleNamespace(
            app=_NOTEPAD_ENTRY,
            candidates=[],
            reason=None,
        ),
    )
    monkeypatch.setattr(apps_mod, "_launch_script", lambda target, source: f"launch {target}")
    ran: list[str] = []

    def fake_ps(script: str, timeout: float = 0.0) -> Any:
        ran.append(script)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(common_mod, "run_powershell", fake_ps)

    assert win_backend._launch_app_by_name("Notepad") == "Started Notepad."
    assert ran == ["launch n.exe"]


def test_launch_app_by_name_reports_not_found_ambiguous_and_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apps_mod, "_load_catalog", lambda: ([], True))
    monkeypatch.setattr(
        apps_mod,
        "_resolve_app",
        lambda query, catalog: SimpleNamespace(
            app=None, candidates=["Notepad"], reason="not_found"
        ),
    )
    with pytest.raises(RuntimeError, match="Closest matches: Notepad"):
        win_backend._launch_app_by_name("Nope")

    monkeypatch.setattr(
        apps_mod,
        "_resolve_app",
        lambda query, catalog: SimpleNamespace(
            app=None, candidates=["Alpha", "Beta"], reason="ambiguous"
        ),
    )
    with pytest.raises(RuntimeError, match="More than one app"):
        win_backend._launch_app_by_name("A")

    monkeypatch.setattr(
        apps_mod,
        "_resolve_app",
        lambda query, catalog: SimpleNamespace(
            app=_NOTEPAD_ENTRY,
            candidates=[],
            reason=None,
        ),
    )
    monkeypatch.setattr(apps_mod, "_launch_script", lambda target, source: "launch")
    monkeypatch.setattr(
        common_mod,
        "run_powershell",
        lambda script, timeout=0.0: SimpleNamespace(returncode=1, stdout="", stderr="denied"),
    )
    with pytest.raises(RuntimeError, match="Windows refused to start Notepad: denied"):
        win_backend._launch_app_by_name("Notepad")


# ── inspect and copy_region ─────────────────────────────────────────────


def _fake_vision(
    monkeypatch: pytest.MonkeyPatch,
    *,
    image: dict[str, Any] | None,
    error: str | None,
    text: str = "hello screen",
    engine: str = "windows",
) -> dict[str, Any]:
    calls: dict[str, Any] = {}

    def fake_capture(
        monitor: int, region: tuple[int, int, int, int], path: str, timeout: float
    ) -> tuple[dict[str, Any] | None, str | None]:
        calls.update({"monitor": monitor, "region": region, "path": path, "timeout": timeout})
        return image, error

    monkeypatch.setattr(vision_mod, "_capture_verified", fake_capture)
    monkeypatch.setattr(vision_mod, "_read_text", lambda image_path: (text, engine))
    return calls


def test_inspect_region_returns_recognized_text(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    calls = _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
    )

    result = win_backend.WindowsBackend().inspect(10, 20, 100, 50)

    assert result["ok"] is True
    assert result["text"] == "hello screen"
    assert result["engine"] == "windows"
    assert result["chars"] == len("hello screen")
    assert result["width"] == _INSPECT_WIDTH
    assert result["height"] == _INSPECT_HEIGHT
    assert result["region"] == {
        "x": 10,
        "y": 20,
        "width": _INSPECT_WIDTH,
        "height": _INSPECT_HEIGHT,
    }
    assert calls["monitor"] == -1
    assert calls["region"] == (10, 20, 100, 50)
    assert calls["path"].endswith(".png")
    assert not Path(calls["path"]).exists()


def test_inspect_region_reports_capture_and_ocr_failures(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    _fake_vision(monkeypatch, image=None, error="the screen capture failed")
    failed = win_backend.WindowsBackend().inspect(10, 20, 100, 50)
    assert failed["ok"] is False
    assert "capture failed" in failed["error"]

    _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
        text="",
        engine="",
    )
    no_ocr = win_backend.WindowsBackend().inspect(10, 20, 100, 50)
    assert no_ocr["ok"] is False
    assert "OCR" in no_ocr["error"]

    bad_region = win_backend.WindowsBackend().inspect(10, 20, 0, 50)
    assert bad_region["ok"] is False
    assert "positive width" in bad_region["error"]


def test_copy_region_copies_text_to_clipboard(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
    )
    clipboard: list[str] = []
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: clipboard.append(text) or True)

    result = win_backend.WindowsBackend().copy_region(10, 20, 100, 50)

    assert result["ok"] is True
    assert result["copied"] is True
    assert clipboard == ["hello screen"]


def test_inspect_truncates_but_copy_region_copies_full_text(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    long_text = "x" * (win_backend._MAX_INSPECT_CHARS + 500)
    _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
        text=long_text,
        engine="windows",
    )
    clipboard: list[str] = []
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: clipboard.append(text) or True)
    backend = win_backend.WindowsBackend()

    inspected = backend.inspect(10, 20, 100, 50)
    assert inspected["ok"] is True
    assert len(inspected["text"]) == win_backend._MAX_INSPECT_CHARS
    assert inspected["truncated"] is True

    copied = backend.copy_region(10, 20, 100, 50)
    assert copied["ok"] is True
    assert copied["copied"] is True
    assert clipboard == [long_text]


def test_copy_region_reports_empty_and_clipboard_failures(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
        text="",
        engine="windows",
    )
    monkeypatch.setattr(win_backend, "_set_clipboard", _forbidden)
    empty = win_backend.WindowsBackend().copy_region(10, 20, 100, 50)
    assert empty["ok"] is False
    assert empty["copied"] is False
    assert "No text" in empty["error"]

    _fake_vision(
        monkeypatch,
        image={"bytes": 2048, "width": 100, "height": 50},
        error=None,
    )
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: False)
    failed = win_backend.WindowsBackend().copy_region(10, 20, 100, 50)
    assert failed["ok"] is False
    assert failed["copied"] is False
    assert "clipboard" in failed["error"]


# ── UI Automation elements ──────────────────────────────────────────────


def test_uia_focus_targets_named_element_and_calls_setfocus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    def fake_uia(script: str, timeout: float, payload: str) -> dict[str, Any]:
        calls.update({"script": script, "timeout": timeout, "payload": json.loads(payload)})
        return {"ok": True, "focused": True, "element": "File", "role": "tab"}

    monkeypatch.setattr(win_backend, "_uia_json", fake_uia)

    data = win_backend._uia_focus({"name": "File", "role": "TabItem"})

    assert data["focused"] is True
    assert calls["payload"] == {"name": "File", "role": "tab", "window": ""}
    assert "SetFocus()" in calls["script"]


def test_focus_element_uses_uia_and_falls_back_to_bounds(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    focused: list[dict[str, Any]] = []

    def fake_focus(element: dict[str, Any]) -> dict[str, Any]:
        focused.append(element)
        return {"ok": True, "focused": True, "element": "Save"}

    monkeypatch.setattr(win_backend, "_uia_focus", fake_focus)
    backend = win_backend.WindowsBackend()

    assert backend.focus_element({"name": "Save", "role": "button"}) == "Focused Save."
    assert len(focused) == 1

    monkeypatch.setattr(
        win_backend,
        "_uia_focus",
        lambda element: {"ok": True, "focused": False, "element": "Save"},
    )
    clicks: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks_count: int) -> dict[str, Any]:
        clicks.append((x, y, button, clicks_count))
        return {
            "ok": True,
            "clicks": clicks_count,
            "moved": True,
            "cursor_x": x,
            "cursor_y": y,
        }

    monkeypatch.setattr(input_mod, "_send_click", fake_click)
    element = {
        "name": "Save",
        "role": "button",
        "bounds": {"x": 10, "y": 20, "width": 100, "height": 40},
    }
    assert backend.focus_element(element) == "Focused Save at 60,40."
    assert clicks == [(60, 40, "left", 1)]


def test_focus_element_falls_back_to_bounds_when_uia_fails(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    def broken_focus(element: dict[str, Any]) -> dict[str, Any]:
        message = "element not found"
        raise win_backend.BackendError(message)

    clicks: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks_count: int) -> dict[str, Any]:
        clicks.append((x, y, button, clicks_count))
        return {
            "ok": True,
            "clicks": clicks_count,
            "moved": True,
            "cursor_x": x,
            "cursor_y": y,
        }

    monkeypatch.setattr(win_backend, "_uia_focus", broken_focus)
    monkeypatch.setattr(input_mod, "_send_click", fake_click)
    backend = win_backend.WindowsBackend()
    element = {"name": "Save", "bounds": [10, 20, 100, 40]}

    assert backend.focus_element(element) == "Focused Save at 60,40."
    assert clicks == [(60, 40, "left", 1)]

    with pytest.raises(win_backend.BackendError, match="element not found"):
        backend.focus_element({"name": "Save"})


def test_focus_element_requires_name_or_bounds(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(win_backend, "_uia_focus", _forbidden)

    with pytest.raises(RuntimeError, match="no name or bounds"):
        win_backend.WindowsBackend().focus_element({"role": "button"})


def test_click_element_prefers_uia_and_repeats_for_count(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_uia_click(element: dict[str, Any]) -> dict[str, Any]:
        calls.append(element)
        return {"ok": True, "clicked": "Save", "how": "invoke"}

    monkeypatch.setattr(win_backend, "_uia_click", fake_uia_click)
    backend = win_backend.WindowsBackend()

    assert backend.click_element({"name": "Save", "role": "button"}) == "Clicked Save (invoke)."
    assert (
        backend.click_element({"name": "Save", "role": "button"}, "left", 2)
        == "Clicked Save 2 times (invoke)."
    )
    assert len(calls) == _THREE_CLICKS


def test_click_element_uses_bounds_for_non_left_or_non_selector(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    clicks: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks_count: int) -> dict[str, Any]:
        clicks.append((x, y, button, clicks_count))
        return {
            "ok": True,
            "clicks": clicks_count,
            "moved": True,
            "cursor_x": x,
            "cursor_y": y,
        }

    monkeypatch.setattr(input_mod, "_send_click", fake_click)
    monkeypatch.setattr(win_backend, "_uia_click", _forbidden)
    element = {
        "name": "Save",
        "role": "button",
        "rect": {"left": 10, "top": 20, "width": 100, "height": 40},
    }
    backend = win_backend.WindowsBackend()

    assert backend.click_element(element, "right", 1) == "Clicked Save at 60,40."
    assert clicks == [(60, 40, "right", 1)]

    with pytest.raises(RuntimeError, match="has no bounds"):
        backend.click_element({"role": "button"}, "right", 1)


def test_click_element_falls_back_to_bounds_when_uia_click_fails(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    def broken_click(element: dict[str, Any]) -> dict[str, Any]:
        message = "element not found"
        raise win_backend.BackendError(message)

    clicks: list[tuple[int, int, str, int]] = []

    def fake_click(x: int, y: int, button: str, clicks_count: int) -> dict[str, Any]:
        clicks.append((x, y, button, clicks_count))
        return {
            "ok": True,
            "clicks": clicks_count,
            "moved": True,
            "cursor_x": x,
            "cursor_y": y,
        }

    monkeypatch.setattr(win_backend, "_uia_click", broken_click)
    monkeypatch.setattr(input_mod, "_send_click", fake_click)
    backend = win_backend.WindowsBackend()
    element = {"name": "Save", "bounds": "10,20,100,40"}

    assert backend.click_element(element) == "Clicked Save at 60,40."
    assert clicks == [(60, 40, "left", 1)]

    with pytest.raises(win_backend.BackendError, match="element not found"):
        backend.click_element({"name": "Save"})


def test_type_into_element_focuses_then_pastes(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    focused: list[dict[str, Any]] = []
    clipboard: list[str] = []
    monkeypatch.setattr(
        win_backend,
        "_uia_focus",
        lambda element: (
            focused.append(element) or {"ok": True, "focused": True, "element": "Search"}
        ),
    )
    monkeypatch.setattr(win_backend, "_get_clipboard_text", lambda: "previous")
    monkeypatch.setattr(win_backend, "_set_clipboard", lambda text: clipboard.append(text) or True)
    monkeypatch.setattr(
        input_mod, "_send_combo", lambda combo, repeat: {"ok": True, "sent": ["Ctrl", "V"]}
    )
    backend = win_backend.WindowsBackend()
    element = {"name": "Search", "role": "text_field"}

    assert backend.type_into_element(element, "cats") == "Typed 4 characters into Search."
    assert len(focused) == 1
    assert clipboard == ["cats", "previous"]
    assert backend.type_into_element(element, "") == "Nothing to type into Search."
    assert clipboard == ["cats", "previous"]


def test_list_elements_normalizes_uia_rows(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    calls: dict[str, Any] = {}

    def fake_uia(script: str, timeout: float, payload: str) -> dict[str, Any]:
        calls.update({"script": script, "timeout": timeout, "payload": json.loads(payload)})
        return {
            "ok": True,
            "elements": [
                {"index": 7, "name": "Save", "role": "button"},
                {"index": 8, "name": "Cancel", "role": "button"},
            ],
        }

    monkeypatch.setattr(win_backend, "_uia_json", fake_uia)

    rows = win_backend.WindowsBackend().list_elements()

    assert calls["payload"] == {"window": "", "role": "auto", "limit": 50}
    assert [row["index"] for row in rows] == [1, 2]
    assert [row["name"] for row in rows] == ["Save", "Cancel"]
    assert all(row["value"] == "" for row in rows)


def test_list_elements_keeps_bounds_value_and_sensitive_flags(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(
        win_backend,
        "_uia_json",
        lambda script, timeout, payload: {
            "ok": True,
            "elements": [
                {
                    "index": 4,
                    "name": "Password",
                    "role": "text_field",
                    "value": "",
                    "bounds": {"x": 10, "y": 20, "width": 100, "height": 30},
                    "sensitive": True,
                }
            ],
        },
    )

    rows = win_backend.WindowsBackend().list_elements()

    assert len(rows) == 1
    row = rows[0]
    assert row["index"] == 1
    assert row["name"] == "Password"
    assert row["role"] == "text_field"
    assert row["value"] == ""
    assert row["bounds"] == {"x": 10, "y": 20, "width": 100, "height": 30}
    assert row["sensitive"] is True
    assert win_backend._element_point(rows[0]) == (60, 35)
    assert win_backend._element_bounds({"bounds": "1,2,30,40"}) == (1, 2, 30, 40)
    assert win_backend._element_bounds({"rect": [1, 2, 30, 40]}) == (1, 2, 30, 40)
    assert win_backend._element_bounds({"left": 1, "top": 2, "right": 31, "bottom": 42}) == (
        1,
        2,
        30,
        40,
    )
    assert win_backend._element_point({"center": {"x": 5, "y": 6}}) == (5, 6)


def test_list_elements_reports_failures(monkeypatch: pytest.MonkeyPatch, windows: None) -> None:
    monkeypatch.setattr(
        win_backend,
        "_uia_json",
        lambda script, timeout, payload: {"ok": False, "detail": "element_query_failed"},
    )
    with pytest.raises(RuntimeError, match="element_query_failed"):
        win_backend.WindowsBackend().list_elements()

    monkeypatch.setattr(
        win_backend,
        "_uia_json",
        lambda script, timeout, payload: {"ok": False, "detail": "no_uia"},
    )
    with pytest.raises(RuntimeError, match="does not expose"):
        win_backend.WindowsBackend().list_elements()


# ── foreground app ──────────────────────────────────────────────────────


def test_front_app_reads_foreground_window_title(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    monkeypatch.setattr(browser_mod, "_foreground_title", lambda timeout: "  Notes - Notepad  ")

    assert win_backend.WindowsBackend().front_app() == "Notes - Notepad"


def test_front_app_returns_none_when_unreadable(
    monkeypatch: pytest.MonkeyPatch, windows: None
) -> None:
    def broken(timeout: float) -> str:
        message = "no foreground window"
        raise OSError(message)

    monkeypatch.setattr(browser_mod, "_foreground_title", broken)
    backend = win_backend.WindowsBackend()

    assert backend.front_app() is None

    monkeypatch.setattr(browser_mod, "_foreground_title", lambda timeout: "   ")
    assert backend.front_app() is None
    assert uia_mod._ROLES  # the uia module imported safely on this host
