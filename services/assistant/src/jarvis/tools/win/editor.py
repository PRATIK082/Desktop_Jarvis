"""Control the active editor/IDE on Windows.

The user asked JARVIS to jump to a file, find code, switch tabs or run an
editor command inside an already-open editor.  This module turns those spoken
requests into a short, fixed sequence of keyboard shortcuts and typed text.

Safety shape:

* Every shortcut is a constant in this module and goes through the existing
  ``jarvis.tools.win.input`` validation/script bridge; model text is never part
  of a shortcut.
* Typed values (file names, search text, command names) travel to the fixed
  typing script as JSON on stdin, never as script text.
* ``open_file`` prefers the VS Code ``code``/``code.cmd`` CLI on PATH and
  passes the path as one argv element; when the CLI is missing it asks Windows
  to open the file with its default application.  No shell string is ever
  assembled from model text.
* Outside Windows every action fails honestly with ``unsupported_platform``.
* Keystrokes are fire-and-forget: the message reports what was sent, not that
  the application reacted.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Any, cast

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    ToolVerdict,
)
from jarvis.tools.win.common import COMSPEC, windowless_popen

_IS_WINDOWS = os.name == "nt"

_ACTIONS = (
    "open_file",
    "quick_open",
    "find_text",
    "switch_tab",
    "save",
    "new_file",
    "close_tab",
    "run_command",
)

# The title fragment used when the caller does not name an editor window.
# VS Code titles end with "Visual Studio Code"; callers can pass ``title`` for
# another editor or a specific window.
_DEFAULT_EDITOR_TITLE = "Visual Studio Code"

# Error codes and verdicts are constants so exception construction stays uniform.
_ERR_INVALID_ARGUMENTS = "invalid_arguments"
_ERR_NOT_FOUND = "not_found"
_ERR_LAUNCH_FAILED = "launch_failed"
_ERR_WINDOW_QUERY = "window_query_failed"
_ERR_WINDOW_NOT_FOUND = "window_not_found"
_ERR_FOCUS_FAILED = "focus_failed"
_ERR_POWERSHELL = "powershell_error"
_ERR_INPUT_BLOCKED = "input_blocked"
_ERR_TEXT_TOO_LONG = "text_too_long"
_VERDICT_ASK: ToolVerdict = "ask"
_VERDICT_FAILED: ToolVerdict = "failed"

# Characters cmd.exe treats specially.  When a .cmd/.bat shim sits between us
# and the editor, a path containing one of these cannot be passed safely as a
# separate cmd argument, so it is refused instead of risking interpretation.
_CMD_UNSAFE = frozenset("&|<>^%!\r\n\x00")

# Errors the PowerShell input bridge can raise (PowerShellError is a RuntimeError).
_INPUT_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


class _ActionError(Exception):
    """A request that stops before or during the editor action, with its verdict."""

    def __init__(
        self,
        error_code: str,
        message: str,
        verdict: ToolVerdict = _VERDICT_FAILED,
    ) -> None:
        self.error_code = error_code
        self.message = message
        self.verdict = verdict
        super().__init__(message)


# ── lazy bridges (module-level so tests can monkeypatch them) ───────────


def _input_module() -> Any:
    from jarvis.tools.win import input as input_mod  # noqa: PLC0415

    return input_mod


def _send_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
    return cast("dict[str, Any]", _input_module()._send_combo(combo, repeat))


def _send_text(text: str) -> dict[str, Any]:
    return cast("dict[str, Any]", _input_module()._send_text(text))


def _find_window(query: str) -> dict[str, Any] | None:
    from jarvis.tools import registry as registry_mod  # noqa: PLC0415

    return registry_mod._find_window(query)


def _focus_window(handle: int) -> bool:
    from jarvis.tools import registry as registry_mod  # noqa: PLC0415

    return bool(registry_mod._focus_window(handle))


def _which(name: str) -> str | None:
    return shutil.which(name)


def _popen(command: list[str]) -> None:
    windowless_popen(command)


def _startfile(path: str) -> None:
    opener: Any = getattr(os, "startfile", None)
    if not callable(opener):
        message = "os.startfile is unavailable on this host"
        raise OSError(message)
    opener(path)


def _comspec() -> str:
    return COMSPEC


# ── helpers ─────────────────────────────────────────────────────────────


def _text_arg(args: dict[str, Any], *keys: str) -> str:
    """Return the first non-empty string (stripped) among ``keys``."""
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _resolve_path(raw: Any) -> str:
    """Expand and absolutise a user-supplied file path, or ask for one."""
    text = str(raw or "").strip().strip('"')
    if not text:
        message = "Which file should I open? Give a file path."
        raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
    if any(char in text for char in ("\x00", "\r", "\n")):
        message = "That path contains control characters."
        raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
    expanded = os.path.expandvars(os.path.expanduser(text))
    return os.path.abspath(expanded)


def _vscode_argv(executable: str, target: str) -> list[str]:
    """Build a safe argv list for the resolved VS Code CLI and one path."""
    if executable.lower().endswith((".cmd", ".bat")):
        if any(char in target for char in _CMD_UNSAFE):
            message = (
                "That path contains characters that cannot be passed safely through "
                "the code command shim."
            )
            raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        return [_comspec(), "/c", executable, target]
    return [executable, target]


def _action_definitions() -> ToolDefinition:
    return ToolDefinition(
        id="editor_control",
        description=(
            "Control the active editor/IDE: open files, quick-open a file, find text, "
            "switch tabs, save, new file, run command."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": "What to do in the editor.",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "File path for open_file or quick_open; for switch_tab, a path "
                        "opens that tab instead of cycling tabs."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Search text for find_text, command for run_command, or file "
                        "name for quick_open/switch_tab."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "Alias for query: text to find or command to run.",
                },
                "title": {
                    "type": "string",
                    "description": (
                        "Optional editor window title fragment; defaults to Visual Studio Code."
                    ),
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="input:control",
        timeout_s=30.0,
    )


# ── tool ────────────────────────────────────────────────────────────────


class EditorControl(Tool):
    """Level 2: open files and send editor shortcuts to the active editor."""

    def __init__(self, definition: ToolDefinition | None = None) -> None:
        super().__init__(definition or _action_definitions())

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="Editor control is Windows-only; nothing was done on this host.",
                verdict="failed",
                duration_ms=(time.perf_counter() - start) * 1000.0,
            )
        try:
            result = self._run(args)
        except _ActionError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code=exc.error_code,
                message=exc.message,
                verdict=exc.verdict,
                duration_ms=(time.perf_counter() - start) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="tool_error",
                message=f"editor_control failed unexpectedly: {exc}",
                verdict="failed",
                duration_ms=(time.perf_counter() - start) * 1000.0,
            )
        return ToolResult(
            tool_id=result.tool_id,
            ok=result.ok,
            result=result.result,
            error_code=result.error_code,
            message=result.message,
            verdict=result.verdict,
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )

    def _run(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - one branch per action
        action = str(args.get("action") or "").strip().lower()
        if action not in _ACTIONS:
            choices = ", ".join(_ACTIONS)
            message = f"Choose an editor action: {choices}."
            raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        if action == "open_file":
            return self._open_file(args)
        if action == "quick_open":
            return self._quick_open(args)
        if action == "find_text":
            return self._find_text(args)
        if action == "switch_tab":
            return self._switch_tab(args)
        if action == "save":
            return self._simple_keys(args, action, "Ctrl+S")
        if action == "new_file":
            return self._simple_keys(args, action, "Ctrl+N")
        if action == "close_tab":
            return self._simple_keys(args, action, "Ctrl+W")
        return self._run_command(args)

    # ── actions ─────────────────────────────────────────────────────────

    def _open_file(self, args: dict[str, Any]) -> ToolResult:
        resolved = _resolve_path(args.get("path"))
        if not os.path.exists(resolved):
            message = f"{resolved} does not exist."
            raise _ActionError(_ERR_NOT_FOUND, message)
        code_path = _which("code") or _which("code.cmd")
        if code_path is not None:
            command = _vscode_argv(code_path, resolved)
            try:
                _popen(command)
            except OSError as exc:
                message = f"Could not start VS Code for {resolved}: {exc}"
                raise _ActionError(_ERR_LAUNCH_FAILED, message) from exc
            name = os.path.basename(resolved) or resolved
            return self._done(
                "open_file",
                message=f"Opened {name} in VS Code.",
                result={"path": resolved, "launcher": "vscode"},
            )
        try:
            _startfile(resolved)
        except OSError as exc:
            message = f"Could not open {resolved}: {exc}"
            raise _ActionError(_ERR_LAUNCH_FAILED, message) from exc
        return self._done(
            "open_file",
            message=f"Opened {resolved} with the default application.",
            result={"path": resolved, "launcher": "default"},
        )

    def _quick_open(self, args: dict[str, Any]) -> ToolResult:
        target = _text_arg(args, "path", "query", "text")
        if not target:
            message = "quick_open needs a file path or file name."
            raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        window = self._focus_editor(args)
        self._combo("Ctrl+P")
        typed = self._type_text(target)
        self._combo("Enter")
        return self._done(
            "quick_open",
            message=f"Sent quick-open for {target!r} to {window}.",
            result={"window": window, "target": target, "typed_chars": typed},
            fire_and_forget=True,
        )

    def _find_text(self, args: dict[str, Any]) -> ToolResult:
        text = _text_arg(args, "query", "text")
        if not text:
            message = "find_text needs query or text to search for."
            raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        window = self._focus_editor(args)
        self._combo("Ctrl+F")
        typed = self._type_text(text)
        self._combo("Enter")
        self._combo("Escape")
        return self._done(
            "find_text",
            message=f"Sent find {text!r} to {window}.",
            result={"window": window, "query": text, "typed_chars": typed},
            fire_and_forget=True,
        )

    def _switch_tab(self, args: dict[str, Any]) -> ToolResult:
        target = _text_arg(args, "path", "query")
        window = self._focus_editor(args)
        if target:
            self._combo("Ctrl+P")
            typed = self._type_text(target)
            self._combo("Enter")
            return self._done(
                "switch_tab",
                message=f"Sent quick-open for {target!r} to switch tabs in {window}.",
                result={
                    "window": window,
                    "target": target,
                    "typed_chars": typed,
                    "mode": "quick_open",
                },
                fire_and_forget=True,
            )
        self._combo("Ctrl+Tab")
        return self._done(
            "switch_tab",
            message=f"Sent Ctrl+Tab to {window}.",
            result={"window": window, "mode": "next_tab"},
            fire_and_forget=True,
        )

    def _run_command(self, args: dict[str, Any]) -> ToolResult:
        command = _text_arg(args, "query", "text")
        if not command:
            message = "run_command needs a command name in query or text."
            raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        window = self._focus_editor(args)
        self._combo("Ctrl+Shift+P")
        typed = self._type_text(command)
        self._combo("Enter")
        return self._done(
            "run_command",
            message=f"Sent command {command!r} to {window}.",
            result={"window": window, "command": command, "typed_chars": typed},
            fire_and_forget=True,
        )

    def _simple_keys(self, args: dict[str, Any], action: str, combo: str) -> ToolResult:
        window = self._focus_editor(args)
        self._combo(combo)
        return self._done(
            action,
            message=f"Sent {combo} to {window}.",
            result={"window": window, "keys": combo},
            fire_and_forget=True,
        )

    # ── primitives ──────────────────────────────────────────────────────

    def _focus_editor(self, args: dict[str, Any]) -> str:
        fragment = _text_arg(args, "title") or _DEFAULT_EDITOR_TITLE
        try:
            window = _find_window(fragment)
        except Exception as exc:  # noqa: BLE001 - window probing is best-effort
            message = f"Could not look for an editor window matching {fragment!r}: {exc}"
            raise _ActionError(_ERR_WINDOW_QUERY, message) from exc
        if window is None:
            message = (
                f"I could not find an editor window matching {fragment!r}. "
                "Open the editor first or pass its window title."
            )
            raise _ActionError(_ERR_WINDOW_NOT_FOUND, message)
        try:
            handle = int(window.get("handle", 0))
        except (TypeError, ValueError):
            handle = 0
        try:
            focused = _focus_window(handle)
        except Exception as exc:  # noqa: BLE001 - focus is best-effort
            message = f"Could not focus the editor window {fragment!r}: {exc}"
            raise _ActionError(_ERR_FOCUS_FAILED, message) from exc
        if not focused:
            title = str(window.get("title") or fragment)
            message = f"Windows refused to focus the window {title!r}."
            raise _ActionError(_ERR_FOCUS_FAILED, message)
        return str(window.get("title") or fragment)

    def _combo(self, combo: str) -> None:
        try:
            data = _send_combo(combo, 1)
        except _INPUT_ERRORS as exc:
            message = f"Could not send {combo} to the editor: {exc}"
            raise _ActionError(_ERR_POWERSHELL, message) from exc
        if not isinstance(data, dict) or not data.get("ok"):
            payload = data if isinstance(data, dict) else {}
            code = str(payload.get("error") or "input_failed")
            token = str(payload.get("token") or combo)
            if code in {"unsupported_key", "invalid_combination"}:
                message = f"The keyboard script refused {token!r}; nothing was sent."
                raise _ActionError(code, message, _VERDICT_ASK)
            if code == "input_blocked":
                message = (
                    f"Windows blocked injecting {token!r} (an elevated window may be in "
                    "front); the shortcut was not delivered."
                )
                raise _ActionError(_ERR_INPUT_BLOCKED, message)
            message = f"The keyboard script failed for {token!r}: {code}."
            raise _ActionError(code, message)

    def _type_text(self, text: str) -> int:
        if not text:
            return 0
        try:
            data = _send_text(text)
        except _INPUT_ERRORS as exc:
            message = f"Could not type into the editor: {exc}"
            raise _ActionError(_ERR_POWERSHELL, message) from exc
        if not isinstance(data, dict) or not data.get("ok"):
            payload = data if isinstance(data, dict) else {}
            code = str(payload.get("error") or "type_failed")
            if code == "text_too_long":
                message = "That text is too long to type into the editor."
                raise _ActionError(_ERR_TEXT_TOO_LONG, message, _VERDICT_ASK)
            message = f"The keyboard script could not type the text ({code})."
            raise _ActionError(code, message)
        typed = data.get("typed")
        if isinstance(typed, int) and not isinstance(typed, bool):
            return typed
        return len(text)

    def _done(
        self,
        action: str,
        *,
        message: str,
        result: dict[str, Any],
        fire_and_forget: bool = False,
    ) -> ToolResult:
        payload: dict[str, Any] = {"action": action, **result}
        if fire_and_forget:
            payload["fire_and_forget"] = True
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=payload,
            message=message,
            verdict="done",
        )


def register(registry: ToolRegistry) -> None:
    """Add the editor-control tool to a registry."""
    registry.register(EditorControl())
