"""Hermetic tests for the editor/IDE control tool.

Nothing here touches a real editor, window, keyboard or filesystem launch:
every bridge in ``jarvis.tools.win.editor`` is replaced with a recording stub.
What is pinned is the contract — registration/schema shape, the exact shortcut
and typing sequence for each action, honest validation and failure results,
non-Windows refusal, and that model-supplied text never becomes shell or
shortcut syntax.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import jarvis.tools.win.editor as editor_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError

_EXPECTED_ACTIONS = [
    "open_file",
    "quick_open",
    "find_text",
    "switch_tab",
    "save",
    "new_file",
    "close_tab",
    "run_command",
]
_EDITOR_TITLE = "main.py - demo - Visual Studio Code"
_WINDOW_HANDLE = 41
_EDITOR_TIMEOUT_S = 30.0
_DIRECT_ARGV_COUNT = 2


class _Stub:
    """Records every bridge call instead of sending any OS input or launch."""

    def __init__(self) -> None:
        self.combos: list[tuple[str, int]] = []
        self.texts: list[str] = []
        self.window_queries: list[str] = []
        self.focus_handles: list[int] = []
        self.launches: list[list[str]] = []
        self.started: list[str] = []
        self.which_calls: list[str] = []
        self.window: dict[str, Any] | None = {
            "handle": _WINDOW_HANDLE,
            "title": _EDITOR_TITLE,
        }
        self.focus_result = True
        self.code_path: str | None = None

    def assert_no_input_sent(self) -> None:
        assert self.combos == []
        assert self.texts == []
        assert self.launches == []
        assert self.started == []


@pytest.fixture(autouse=True)
def _pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the Windows branch everywhere; bridges are mocked by ``stub``."""
    monkeypatch.setattr(editor_mod, "_IS_WINDOWS", True)


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> _Stub:
    state = _Stub()

    def fake_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
        state.combos.append((combo, repeat))
        return {"ok": True, "sent": [combo], "count": repeat}

    def fake_text(text: str) -> dict[str, Any]:
        state.texts.append(text)
        return {"ok": True, "typed": len(text)}

    def fake_find(query: str) -> dict[str, Any] | None:
        state.window_queries.append(query)
        return state.window

    def fake_focus(handle: int) -> bool:
        state.focus_handles.append(handle)
        return state.focus_result

    def fake_which(name: str) -> str | None:
        state.which_calls.append(name)
        if name == "code":
            return state.code_path
        return None

    def fake_popen(command: list[str]) -> None:
        state.launches.append(list(command))

    def fake_startfile(path: str) -> None:
        state.started.append(path)

    monkeypatch.setattr(editor_mod, "_send_combo", fake_combo)
    monkeypatch.setattr(editor_mod, "_send_text", fake_text)
    monkeypatch.setattr(editor_mod, "_find_window", fake_find)
    monkeypatch.setattr(editor_mod, "_focus_window", fake_focus)
    monkeypatch.setattr(editor_mod, "_which", fake_which)
    monkeypatch.setattr(editor_mod, "_popen", fake_popen)
    monkeypatch.setattr(editor_mod, "_startfile", fake_startfile)
    return state


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    editor_mod.register(registry)
    return registry


def _run(args: dict[str, Any]) -> ToolResult:
    return _registry().execute("editor_control", args)


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    message = "no OS bridge should be called"
    raise AssertionError(message)


# ── registration and schema ─────────────────────────────────────────────


def test_registration_publishes_the_editor_control_contract() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {"editor_control"}
    definition = definitions["editor_control"]
    assert definition.risk_level is RiskLevel.LEVEL_2
    assert definition.permission_category == "input:control"
    assert definition.timeout_s == _EDITOR_TIMEOUT_S
    assert definition.description == (
        "Control the active editor/IDE: open files, quick-open a file, find text, "
        "switch tabs, save, new file, run command."
    )
    schema = definition.input_schema
    assert schema["required"] == ["action"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["action"]["enum"] == _EXPECTED_ACTIONS
    assert set(schema["properties"]) == {"action", "path", "query", "text", "title"}
    for field in ("path", "query", "text", "title"):
        assert schema["properties"][field]["type"] == "string"


def test_editor_control_can_be_constructed_without_arguments() -> None:
    tool = editor_mod.EditorControl()

    assert isinstance(tool, editor_mod.EditorControl)
    assert tool.definition.id == "editor_control"


# ── open_file ───────────────────────────────────────────────────────────


def test_open_file_prefers_vscode_cli_with_safe_argv(stub: _Stub, tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("# Notes", encoding="utf-8")
    stub.code_path = "/usr/local/bin/code"

    result = _run({"action": "open_file", "path": str(target)})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["launcher"] == "vscode"
    assert result.result["path"] == str(target.resolve())
    assert stub.launches == [["/usr/local/bin/code", str(target.resolve())]]
    assert stub.started == []
    assert "notes.md" in (result.message or "")
    assert stub.combos == []


def test_open_file_uses_cmd_shim_on_windows(
    stub: _Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "readme.txt"
    target.write_text("hello", encoding="utf-8")
    stub.code_path = r"C:\Tools\code.cmd"
    monkeypatch.setattr(editor_mod, "COMSPEC", "cmd.exe")

    result = _run({"action": "open_file", "path": str(target)})

    assert result.ok is True
    assert stub.launches == [["cmd.exe", "/c", r"C:\Tools\code.cmd", str(target.resolve())]]


def test_open_file_falls_back_to_default_application(stub: _Stub, tmp_path: Path) -> None:
    target = tmp_path / "readme.txt"
    target.write_text("hello", encoding="utf-8")

    result = _run({"action": "open_file", "path": str(target)})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["launcher"] == "default"
    assert stub.started == [str(target.resolve())]
    assert stub.launches == []
    assert "default application" in (result.message or "")


def test_open_file_accepts_quoted_absolute_path(stub: _Stub, tmp_path: Path) -> None:
    target = tmp_path / "my notes.md"
    target.write_text("notes", encoding="utf-8")
    stub.code_path = "/usr/bin/code"

    result = _run({"action": "open_file", "path": f'"{target}"'})

    assert result.ok is True
    assert stub.launches == [["/usr/bin/code", str(target.resolve())]]


def test_open_file_reports_missing_file_honestly(stub: _Stub, tmp_path: Path) -> None:
    missing = tmp_path / "gone.md"
    stub.code_path = "/usr/bin/code"

    result = _run({"action": "open_file", "path": str(missing)})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "not_found"
    assert "does not exist" in (result.message or "")
    stub.assert_no_input_sent()


def test_open_file_without_path_asks(stub: _Stub) -> None:
    result = _run({"action": "open_file"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    stub.assert_no_input_sent()


def test_open_file_rejects_control_characters_in_path(stub: _Stub, tmp_path: Path) -> None:
    target = tmp_path / "bad.txt"
    target.write_text("x", encoding="utf-8")

    result = _run({"action": "open_file", "path": f"{target}\nwhoami"})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    stub.assert_no_input_sent()


def test_open_file_reports_vscode_launch_failure(
    stub: _Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "notes.md"
    target.write_text("x", encoding="utf-8")
    stub.code_path = "/usr/bin/code"

    def boom(command: list[str]) -> None:
        message = "code not found"
        raise OSError(message)

    monkeypatch.setattr(editor_mod, "_popen", boom)

    result = _run({"action": "open_file", "path": str(target)})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "launch_failed"
    assert "code not found" in (result.message or "")


def test_open_file_reports_default_launch_failure(
    stub: _Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "notes.md"
    target.write_text("x", encoding="utf-8")

    def boom(path: str) -> None:
        del path
        message = "no association"
        raise OSError(message)

    monkeypatch.setattr(editor_mod, "_startfile", boom)

    result = _run({"action": "open_file", "path": str(target)})

    assert result.ok is False
    assert result.error_code == "launch_failed"
    assert "no association" in (result.message or "")


# ── keyboard actions ────────────────────────────────────────────────────


def test_quick_open_focuses_editor_then_types_path_and_enter(stub: _Stub) -> None:
    result = _run({"action": "quick_open", "path": "src/jarvis/main.py"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["fire_and_forget"] is True
    assert result.result["target"] == "src/jarvis/main.py"
    assert stub.window_queries == ["Visual Studio Code"]
    assert stub.focus_handles == [_WINDOW_HANDLE]
    assert stub.combos == [("Ctrl+P", 1), ("Enter", 1)]
    assert stub.texts == ["src/jarvis/main.py"]


def test_quick_open_accepts_query_alias_and_custom_title(stub: _Stub) -> None:
    result = _run({"action": "quick_open", "query": "app.ts", "title": "Cursor"})

    assert result.ok is True
    assert stub.window_queries == ["Cursor"]
    assert stub.combos == [("Ctrl+P", 1), ("Enter", 1)]
    assert stub.texts == ["app.ts"]


def test_find_text_uses_ctrl_f_text_enter_escape(stub: _Stub) -> None:
    result = _run({"action": "find_text", "query": "clean_spoken_text"})

    assert result.ok is True
    assert result.verdict == "done"
    assert stub.focus_handles == [_WINDOW_HANDLE]
    assert stub.combos == [("Ctrl+F", 1), ("Enter", 1), ("Escape", 1)]
    assert stub.texts == ["clean_spoken_text"]
    assert result.result["query"] == "clean_spoken_text"
    assert result.result["typed_chars"] == len("clean_spoken_text")


def test_find_text_accepts_text_alias(stub: _Stub) -> None:
    result = _run({"action": "find_text", "text": "needle"})

    assert result.ok is True
    assert stub.combos == [("Ctrl+F", 1), ("Enter", 1), ("Escape", 1)]
    assert stub.texts == ["needle"]


def test_switch_tab_without_path_cycles_with_ctrl_tab(stub: _Stub) -> None:
    result = _run({"action": "switch_tab"})

    assert result.ok is True
    assert result.result["mode"] == "next_tab"
    assert stub.combos == [("Ctrl+Tab", 1)]
    assert stub.texts == []
    assert stub.focus_handles == [_WINDOW_HANDLE]


def test_switch_tab_with_path_uses_ctrl_p(stub: _Stub) -> None:
    result = _run({"action": "switch_tab", "path": "src/app.py", "title": "app.py"})

    assert result.ok is True
    assert result.result["mode"] == "quick_open"
    assert stub.window_queries == ["app.py"]
    assert stub.combos == [("Ctrl+P", 1), ("Enter", 1)]
    assert stub.texts == ["src/app.py"]


def test_switch_tab_with_query_uses_ctrl_p(stub: _Stub) -> None:
    result = _run({"action": "switch_tab", "query": "README.md"})

    assert result.ok is True
    assert stub.combos == [("Ctrl+P", 1), ("Enter", 1)]
    assert stub.texts == ["README.md"]


@pytest.mark.parametrize(
    ("action", "combo"),
    [("save", "Ctrl+S"), ("new_file", "Ctrl+N"), ("close_tab", "Ctrl+W")],
)
def test_simple_actions_send_one_shortcut(stub: _Stub, action: str, combo: str) -> None:
    result = _run({"action": action})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["action"] == action
    assert result.result["keys"] == combo
    assert result.result["fire_and_forget"] is True
    assert stub.combos == [(combo, 1)]
    assert stub.texts == []
    assert stub.focus_handles == [_WINDOW_HANDLE]


def test_run_command_uses_command_palette(stub: _Stub) -> None:
    result = _run({"action": "run_command", "query": "Python: Select Interpreter"})

    assert result.ok is True
    assert result.result["command"] == "Python: Select Interpreter"
    assert stub.combos == [("Ctrl+Shift+P", 1), ("Enter", 1)]
    assert stub.texts == ["Python: Select Interpreter"]


def test_run_command_accepts_text_alias(stub: _Stub) -> None:
    result = _run({"action": "run_command", "text": "Format Document"})

    assert result.ok is True
    assert result.result["command"] == "Format Document"
    assert stub.combos == [("Ctrl+Shift+P", 1), ("Enter", 1)]
    assert stub.texts == ["Format Document"]


# ── validation ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [{}, {"action": ""}, {"action": "explode"}])
def test_missing_or_unknown_action_asks(stub: _Stub, args: dict[str, Any]) -> None:
    result = _run(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert "open_file" in (result.message or "")
    stub.assert_no_input_sent()


@pytest.mark.parametrize(
    "args",
    [
        {"action": "quick_open"},
        {"action": "quick_open", "path": "   "},
        {"action": "find_text"},
        {"action": "find_text", "query": ""},
        {"action": "run_command"},
        {"action": "run_command", "text": "  "},
    ],
)
def test_required_action_inputs_ask_before_touching_editor(
    stub: _Stub, args: dict[str, Any]
) -> None:
    result = _run(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert stub.window_queries == []
    assert stub.focus_handles == []
    stub.assert_no_input_sent()


# ── window focus failures ───────────────────────────────────────────────


def test_missing_editor_window_fails_honestly(stub: _Stub) -> None:
    stub.window = None

    result = _run({"action": "save"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "window_not_found"
    assert "Visual Studio Code" in (result.message or "")
    stub.assert_no_input_sent()


def test_focus_refusal_fails_without_sending_keys(stub: _Stub) -> None:
    stub.focus_result = False

    result = _run({"action": "save"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "focus_failed"
    assert stub.focus_handles == [_WINDOW_HANDLE]
    stub.assert_no_input_sent()


def test_window_query_error_is_reported(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub

    def boom(query: str) -> dict[str, Any] | None:
        del query
        message = "ctypes unavailable"
        raise OSError(message)

    monkeypatch.setattr(editor_mod, "_find_window", boom)

    result = _run({"action": "save"})

    assert result.ok is False
    assert result.error_code == "window_query_failed"
    assert "ctypes unavailable" in (result.message or "")


# ── input bridge failures ───────────────────────────────────────────────


def test_blocked_combo_is_failed(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub
    monkeypatch.setattr(
        editor_mod,
        "_send_combo",
        lambda combo, repeat=1: {
            "ok": False,
            "error": "input_blocked",
            "token": combo,
        },
    )

    result = _run({"action": "save"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "input_blocked"


def test_refused_combo_is_ask(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub
    monkeypatch.setattr(
        editor_mod,
        "_send_combo",
        lambda combo, repeat=1: {
            "ok": False,
            "error": "unsupported_key",
            "token": "Ctrl+P",
        },
    )

    result = _run({"action": "quick_open", "path": "a.py"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "unsupported_key"


def test_powershell_error_becomes_failed_result(
    stub: _Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    del stub

    def boom(combo: str, repeat: int = 1) -> dict[str, Any]:
        del combo, repeat
        message = "PowerShell produced no output"
        raise PowerShellError(message)

    monkeypatch.setattr(editor_mod, "_send_combo", boom)

    result = _run({"action": "new_file"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "powershell_error"


def test_text_too_long_is_ask(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub
    monkeypatch.setattr(
        editor_mod,
        "_send_text",
        lambda text: {"ok": False, "error": "text_too_long", "token": str(len(text))},
    )

    result = _run({"action": "find_text", "query": "x" * 5000})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "text_too_long"


def test_text_type_failure_is_failed(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub
    monkeypatch.setattr(
        editor_mod,
        "_send_text",
        lambda text: {"ok": False, "error": "input_blocked", "token": "text"},
    )

    result = _run({"action": "find_text", "query": "needle"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "input_blocked"


def test_unexpected_exception_never_escapes(stub: _Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    del stub

    def boom(path: str) -> None:
        del path
        message = "unexpected"
        raise ValueError(message)

    monkeypatch.setattr(editor_mod, "_startfile", boom)
    # Force the open_file path to take the default-application branch: _which
    # already returns None for both code names in the fixture.

    result = _run({"action": "open_file", "path": __file__})

    assert result.ok is False
    assert result.error_code == "tool_error"
    assert "unexpected" in (result.message or "")


# ── non-Windows honesty ─────────────────────────────────────────────────


def test_non_windows_refuses_every_action_without_os_calls(
    stub: _Stub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(editor_mod, "_IS_WINDOWS", False)
    for name in (
        "_send_combo",
        "_send_text",
        "_find_window",
        "_focus_window",
        "_which",
        "_popen",
        "_startfile",
    ):
        monkeypatch.setattr(editor_mod, name, _forbidden)
    monkeypatch.setattr(editor_mod, "_IS_WINDOWS", False)

    target = tmp_path / "notes.md"
    target.write_text("notes", encoding="utf-8")
    for action in _EXPECTED_ACTIONS:
        args: dict[str, Any] = {"action": action, "path": str(target), "query": "x"}
        result = _run(args)
        assert result.ok is False
        assert result.verdict == "failed"
        assert result.error_code == "unsupported_platform"
        assert "Windows-only" in (result.message or "")
    del stub


# ── no shell injection ──────────────────────────────────────────────────


def test_open_file_with_direct_cli_keeps_special_path_as_one_argv(
    stub: _Stub, tmp_path: Path
) -> None:
    special = tmp_path / "a $(calc) & b; c.md"
    special.write_text("safe", encoding="utf-8")
    stub.code_path = "/usr/local/bin/code"

    result = _run({"action": "open_file", "path": str(special)})

    assert result.ok is True
    assert len(stub.launches) == 1
    command = stub.launches[0]
    assert isinstance(command, list)
    assert len(command) == _DIRECT_ARGV_COUNT
    assert command[1] == str(special.resolve())


def test_open_file_with_cmd_shim_refuses_unsafe_metacharacters(
    stub: _Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    special = tmp_path / "a&b.txt"
    special.write_text("safe", encoding="utf-8")
    stub.code_path = r"C:\Tools\code.cmd"
    monkeypatch.setattr(editor_mod, "COMSPEC", "cmd.exe")

    result = _run({"action": "open_file", "path": str(special)})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    stub.assert_no_input_sent()


def test_model_text_is_passed_only_as_typed_value_not_shortcut(
    stub: _Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    del stub
    combos_seen: list[str] = []
    texts_seen: list[str] = []

    def fake_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
        del repeat
        combos_seen.append(combo)
        return {"ok": True, "sent": [combo]}

    def fake_text(text: str) -> dict[str, Any]:
        texts_seen.append(text)
        return {"ok": True, "typed": len(text)}

    monkeypatch.setattr(editor_mod, "_send_combo", fake_combo)
    malicious = 'x"; Start-Process calc; #'
    monkeypatch.setattr(editor_mod, "_send_text", fake_text)
    monkeypatch.setattr(
        editor_mod,
        "_find_window",
        lambda query: {"handle": _WINDOW_HANDLE, "title": _EDITOR_TITLE},
    )
    monkeypatch.setattr(editor_mod, "_focus_window", lambda handle: True)

    result = _run({"action": "run_command", "query": malicious})

    assert result.ok is True
    assert texts_seen == [malicious]
    assert combos_seen == ["Ctrl+Shift+P", "Enter"]
    assert all(
        combo
        in {
            "Ctrl+P",
            "Ctrl+F",
            "Ctrl+Tab",
            "Ctrl+S",
            "Ctrl+N",
            "Ctrl+W",
            "Ctrl+Shift+P",
            "Enter",
            "Escape",
        }
        for combo in combos_seen
    )
