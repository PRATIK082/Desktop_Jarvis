"""Generic control for the browser window the user already has open.

``browse_to`` only navigates to an address. This module adds the rest of what a
person does in a browser: open, close, switch and reopen tabs, go back/forward,
reload, scroll, click a link, read the visible page, search, and open a URL.
It works with any browser on Windows and deliberately has no site-specific
tables or rules.

Safety shape (same as the rest of the Windows action layer):

* Every helper is reused lazily from ``win.input`` (keys/text/scroll),
  ``win.browser`` (URL validation/navigation), ``win.uia`` (clicking/reading)
  and ``win.windows`` (window enumeration). Nothing runs until an action needs
  it, which also keeps tests fully hermetic.
* Model text is only ever a *value*: it travels as JSON on stdin to a fixed
  script, never as script text. Shortcuts come from a fixed constant table and
  tab numbers are validated before a ``Ctrl+N`` shortcut is built.
* Verification is honest. Keyboard and scroll actions are fire-and-forget and
  say so; failures name the exact reason; non-Windows hosts refuse before any
  bridge is called.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any, cast

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult, ToolVerdict
from jarvis.tools.win.common import PowerShellError, run_powershell_json

__all__ = ["BrowserControl", "register"]


# Tests flip this to exercise the non-Windows path without pretending the whole
# process is Windows.
def _is_windows() -> bool:
    return os.name == "nt"


_ACTIONS = (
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
)

# Shortcut table for the fire-and-forget browser actions. These constants are
# the only strings that ever reach the keyboard bridge for these actions.
_KEY_ACTIONS: dict[str, str] = {
    "new_tab": "Ctrl+T",
    "close_tab": "Ctrl+W",
    "next_tab": "Ctrl+Tab",
    "prev_tab": "Ctrl+Shift+Tab",
    "reopen_tab": "Ctrl+Shift+T",
    "back": "Alt+Left",
    "forward": "Alt+Right",
    "reload": "F5",
}

_KEY_MESSAGES: dict[str, str] = {
    "new_tab": "Sent Ctrl+T to open a new tab in {window}.",
    "close_tab": "Sent Ctrl+W to close the current tab in {window}.",
    "next_tab": "Sent Ctrl+Tab to switch to the next tab in {window}.",
    "prev_tab": "Sent Ctrl+Shift+Tab to switch to the previous tab in {window}.",
    "reopen_tab": "Sent Ctrl+Shift+T to reopen the last closed tab in {window}.",
    "back": "Sent Alt+Left to go back in {window}.",
    "forward": "Sent Alt+Right to go forward in {window}.",
    "reload": "Sent F5 to reload {window}.",
}

_DIRECTIONS = ("up", "down")
_DEFAULT_SCROLL_AMOUNT = 3
_MAX_SCROLL_AMOUNT = 20

# Typed/passed text stays short and printable: a newline or control character
# in a search query would press Enter early instead of being searched for.
_MAX_QUERY_CHARS = 500
_MAX_LINK_TEXT_CHARS = 300
_MIN_TAB_NUMBER = 1
_MAX_TAB_NUMBER = 9
_CONTROL_LIMIT = 0x20
_DELETE_CODE = 0x7F

_READ_PAGE_LIMIT = 4000

_LAUNCH_TIMEOUT_S = 15.0
_UIA_TIMEOUT_S = 20.0
_WINDOW_TIMEOUT_S = 8.0

# Generic browser process names and title words only; no site tables.
_BROWSER_PROCESS_NAMES: dict[str, str] = {
    "chrome": "chrome",
    "msedge": "edge",
    "firefox": "firefox",
    "brave": "brave",
    "opera": "opera",
    "vivaldi": "vivaldi",
}
_BROWSER_PROCESSES = frozenset(_BROWSER_PROCESS_NAMES)
_BROWSER_TITLE_WORDS = ("chrome", "edge", "firefox", "brave", "opera", "vivaldi")

# Error codes and verdicts are constants so exception construction stays uniform.
_ERR_INVALID_ARGUMENTS = "invalid_arguments"
_ERR_UNSUPPORTED_PLATFORM = "unsupported_platform"
_ERR_NO_BROWSER = "no_browser_window"
_ERR_BROWSER_UNAVAILABLE = "browser_unavailable"
_ERR_FOCUS_FAILED = "focus_failed"
_ERR_INVALID_URL = "invalid_url"
_ERR_INPUT_BLOCKED = "input_blocked"
_ERR_POWERSHELL = "powershell_error"
_ERR_SCROLL_FAILED = "scroll_failed"
_ERR_CLICK_FAILED = "click_failed"
_ERR_ELEMENT_NOT_FOUND = "element_not_found"
_ERR_WINDOW_NOT_FOUND = "window_not_found"
_ERR_UIA_UNAVAILABLE = "uia_unavailable"
_ERR_READ_FAILED = "read_failed"
_ERR_NO_PAGE_TEXT = "no_page_text"
_ERR_TEXT_TOO_LONG = "text_too_long"
_ERR_NAVIGATION_UNVERIFIED = "navigation_unverified"
_ERR_LAUNCH_FAILED = "launch_failed"
_ERR_TOOL_ERROR = "tool_error"

_VERDICT_ASK: ToolVerdict = "ask"
_VERDICT_FAILED: ToolVerdict = "failed"
_VERDICT_UNVERIFIED: ToolVerdict = "unverified"

# Errors the PowerShell input bridge can raise (PowerShellError is a RuntimeError).
_INPUT_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
_BRIDGE_ERRORS = (PowerShellError, OSError, ValueError, subprocess.SubprocessError)


class _ActionError(Exception):
    """A request that stops before or during the browser action, with its verdict."""

    def __init__(
        self,
        error_code: str,
        message: str,
        verdict: ToolVerdict = _VERDICT_FAILED,
        result: dict[str, Any] | None = None,
    ) -> None:
        self.error_code = error_code
        self.message = message
        self.verdict = verdict
        self.result = result or {}
        super().__init__(message)


# -- lazy bridges (module-level so tests can monkeypatch them) -------------


def _input_module() -> Any:
    from jarvis.tools.win import input as input_mod  # noqa: PLC0415

    return input_mod


def _browser_module() -> Any:
    from jarvis.tools.win import browser as browser_mod  # noqa: PLC0415

    return browser_mod


def _uia_module() -> Any:
    from jarvis.tools.win import uia as uia_mod  # noqa: PLC0415

    return uia_mod


def _send_combo(combo: str, repeat: int = 1) -> dict[str, Any]:
    return cast("dict[str, Any]", _input_module()._send_combo(combo, repeat))


def _send_text(text: str) -> dict[str, Any]:
    return cast("dict[str, Any]", _input_module()._send_text(text))


def _send_scroll(x: int, y: int, dx: int, dy: int) -> dict[str, Any]:
    return cast("dict[str, Any]", _input_module()._send_scroll(x, y, dx, dy))


def _normalize_url(raw: str) -> tuple[str, str]:
    return cast("tuple[str, str]", _browser_module()._normalize_url(raw))


def _browse_to_window(
    url: str,
    title: str,
    host: str,
    *,
    timeout: float,
    new_tab: bool = False,
) -> dict[str, Any]:
    return cast(
        "dict[str, Any]",
        _browser_module()._browse_to_window(url, title, host, timeout=timeout, new_tab=new_tab),
    )


def _launch_url(url: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    return cast(
        "subprocess.CompletedProcess[str]", _browser_module()._launch_url(url, timeout=timeout)
    )


def _await_title(url: str, *, before_title: str = "") -> str | None:
    return cast("str | None", _browser_module()._await_title(url, before_title=before_title))


def _display_host(host: str) -> str:
    return str(_browser_module()._display_host(host))


def _browser_name(title: str, process: str) -> str:
    """Return the browser name for a window, or '' for a non-browser app."""
    proc = process.strip().lower()
    if proc in _BROWSER_PROCESSES:
        return _BROWSER_PROCESS_NAMES.get(proc, proc)
    if proc:
        # A known non-browser process must never be mistaken for a browser just
        # because its document title happens to contain a browser word.
        return ""
    lower = title.strip().lower()
    for word in _BROWSER_TITLE_WORDS:
        pattern = rf"(^|[^a-z0-9]){re.escape(word)}([^a-z0-9]|$)"
        if re.search(pattern, lower):
            return word
    return ""


def _focus_browser_window() -> dict[str, Any]:
    """Find the topmost browser window in z-order and bring it to the front.

    Enumeration reuses the ``win.windows`` script (so process names and the
    window rectangle are already available); focusing reuses the same User32
    helpers as ``editor_control``.
    """
    from jarvis.tools import registry as registry_mod  # noqa: PLC0415
    from jarvis.tools.win import windows as windows_mod  # noqa: PLC0415

    try:
        data = run_powershell_json(
            windows_mod._FIND_SCRIPT,
            timeout=_WINDOW_TIMEOUT_S,
        )
    except _INPUT_ERRORS as exc:
        return {"ok": False, "detail": "window_query_failed", "error": str(exc)}
    rows = [windows_mod._window_row(entry) for entry in windows_mod._dict_list(data.get("windows"))]
    saw_browser = False
    for row in rows:
        title = str(row.get("title") or "")
        process = str(row.get("process") or "")
        browser = _browser_name(title, process)
        if not browser:
            continue
        saw_browser = True
        window = registry_mod._find_window(title)
        if not isinstance(window, dict):
            continue
        try:
            handle = int(window.get("handle", 0))
        except (TypeError, ValueError):
            handle = 0
        if handle <= 0:
            continue
        try:
            focused = bool(registry_mod._focus_window(handle))
        except Exception:  # noqa: BLE001 - one bad window must not abort the scan
            focused = False
        if focused:
            return {
                "ok": True,
                "window": title,
                "browser": browser,
                "rect": row.get("rect") or {},
            }
    if saw_browser:
        return {"ok": False, "detail": "focus_failed"}
    return {"ok": False, "detail": "no_browser_window"}


def _uia_click(
    name: str,
    *,
    role: str = "link",
    window: str = "",
    index: int = 1,
) -> dict[str, Any]:
    """Click a named UI Automation control through the existing UIA script."""
    uia_mod = _uia_module()
    payload = json.dumps({"name": name, "role": role, "index": index, "window": window})
    return cast(
        "dict[str, Any]",
        uia_mod.run_powershell_json(
            uia_mod._CLICK_SCRIPT,
            timeout=_UIA_TIMEOUT_S,
            stdin_text=payload,
        ),
    )


# Fixed script fragment appended to the UIA script's own Add-Type/helper block.
# The payload contains only window and limit values; no page text or user query
# is embedded in script source.
_READ_PAGE_SCRIPT_BODY = r"""
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$wantWindow = ([string]$payload.window).Trim()
$script:wantLimit = [int]$payload.limit
if ($script:wantLimit -lt 1) { $script:wantLimit = 4000 }
$root = Resolve-JarvisWindow $wantWindow
if ($null -eq $root) {
    [ordered]@{
        ok = $false
        detail = 'window_not_found'
        window = ''
        text = ''
        count = 0
        characters = 0
        truncated = $false
    } | ConvertTo-Json -Compress -Depth 4
    return
}
$windowTitle = Get-JarvisWindowTitle $root
$script:chunks = New-Object System.Collections.ArrayList
$script:total = 0
$script:truncated = $false

function Add-PageChunk([string]$value) {
    if ([string]::IsNullOrWhiteSpace($value)) { return }
    $clean = ($value -replace '\s+', ' ').Trim()
    if ($clean.Length -eq 0) { return }
    if ($script:total -ge $script:wantLimit) {
        $script:truncated = $true
        return
    }
    $remaining = $script:wantLimit - $script:total
    if ($clean.Length -gt $remaining) {
        $clean = $clean.Substring(0, $remaining)
        $script:truncated = $true
    }
    [void]$script:chunks.Add($clean)
    $script:total += $clean.Length
}

# Document text first: browsers expose the rendered page through TextPattern.
$docCondition = [System.Windows.Automation.PropertyCondition]::new(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Document)
$docs = $null
try {
    $docs = $root.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants, $docCondition)
} catch {
    $docs = $null
}
if ($null -ne $docs) {
    foreach ($doc in $docs) {
        try {
            $pattern = $doc.GetCurrentPattern(
                [System.Windows.Automation.TextPattern]::Pattern)
            if ($null -ne $pattern) {
                Add-PageChunk ([string]$pattern.DocumentRange.GetText($script:wantLimit))
            }
        } catch { }
    }
}

# Fallback for pages/canvas views that expose text nodes instead of a Document.
if ($script:total -eq 0) {
    $textCondition = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Text)
    $texts = $null
    try {
        $texts = $root.FindAll(
            [System.Windows.Automation.TreeScope]::Descendants, $textCondition)
    } catch {
        $texts = $null
    }
    if ($null -ne $texts) {
        foreach ($node in $texts) {
            try {
                Add-PageChunk ([string]$node.Current.Name)
            } catch { }
            if ($script:truncated) { break }
        }
    }
}

[ordered]@{
    ok = $true
    window = $windowTitle
    text = ($script:chunks -join "`n")
    count = $script:chunks.Count
    characters = $script:total
    truncated = [bool]$script:truncated
} | ConvertTo-Json -Compress -Depth 4
"""


def _read_page_script() -> str:
    uia_mod = _uia_module()
    return str(uia_mod._ADD_TYPE_SCRIPT) + str(uia_mod._PS_HELPERS) + _READ_PAGE_SCRIPT_BODY


def _uia_read_page(*, window: str = "", limit: int = _READ_PAGE_LIMIT) -> dict[str, Any]:
    uia_mod = _uia_module()
    payload = json.dumps({"window": window, "limit": limit})
    return cast(
        "dict[str, Any]",
        uia_mod.run_powershell_json(
            _read_page_script(),
            timeout=_UIA_TIMEOUT_S,
            stdin_text=payload,
        ),
    )


# -- validation helpers ----------------------------------------------------


def _text_arg(args: dict[str, Any], *keys: str) -> str:
    """Return the first non-empty string (stripped) among ``keys``."""
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _validate_text(value: str, *, label: str, max_chars: int) -> str:
    if len(value) > max_chars:
        message = f"That {label} is longer than {max_chars} characters."
        raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
    if any(ord(ch) < _CONTROL_LIMIT or ord(ch) == _DELETE_CODE for ch in value):
        message = f"That {label} contains control characters."
        raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
    return value


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if number >= 1 else None
    return None


def _rect_center(rect: Any) -> tuple[int, int] | None:
    if not isinstance(rect, dict):
        return None
    try:
        x = int(rect.get("x", 0))
        y = int(rect.get("y", 0))
        width = int(rect.get("width", 0))
        height = int(rect.get("height", 0))
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return x + width // 2, y + height // 2


def _string_candidates(value: Any) -> list[str]:
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    return [str(item).strip() for item in items if str(item).strip()]


def _from_value(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# -- tool definition -------------------------------------------------------


def _browser_control_definition() -> ToolDefinition:
    return ToolDefinition(
        id="browser_control",
        description=(
            "Control the browser window that is already open: open, close, switch "
            "or reopen tabs; go back, forward or reload; scroll; click a link by "
            "its text; read the visible page text; search the web through the "
            "browser's own address bar; or open a URL. Generic browser control "
            "that works with any browser on Windows."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": "What to do in the browser.",
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Search text for search, tab name or number for select_tab, "
                        "or an alias for text with click_link."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": (
                        "Link text to click for click_link; alias for query for "
                        "search and select_tab."
                    ),
                },
                "direction": {
                    "type": "string",
                    "enum": list(_DIRECTIONS),
                    "default": "down",
                    "description": "Scroll direction for scroll.",
                },
                "amount": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_SCROLL_AMOUNT,
                    "default": _DEFAULT_SCROLL_AMOUNT,
                    "description": "How many wheel notches to scroll (1-20).",
                },
                "url": {
                    "type": "string",
                    "description": (
                        "Web address for open_url. An http or https scheme is "
                        "optional; query strings and fragments are preserved."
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


# -- tool ------------------------------------------------------------------


class BrowserControl(Tool):
    """Level 2: generic control of the browser window already on screen."""

    def __init__(self, definition: ToolDefinition | None = None) -> None:
        super().__init__(definition or _browser_control_definition())

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        try:
            if not _is_windows():
                message = "Browser control is Windows-only; nothing was done on this host."
                return _result(
                    self.definition.id,
                    start,
                    ok=False,
                    verdict=_VERDICT_FAILED,
                    message=message,
                    error_code=_ERR_UNSUPPORTED_PLATFORM,
                )
            result = self._run(args)
        except _ActionError as exc:
            return _result(
                self.definition.id,
                start,
                ok=False,
                verdict=exc.verdict,
                message=exc.message,
                error_code=exc.error_code,
                result=exc.result,
            )
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            message = f"browser_control failed unexpectedly: {exc}"
            return _result(
                self.definition.id,
                start,
                ok=False,
                verdict=_VERDICT_FAILED,
                message=message,
                error_code=_ERR_TOOL_ERROR,
            )
        return _result(
            self.definition.id,
            start,
            ok=result.ok,
            verdict=result.verdict or ("done" if result.ok else _VERDICT_FAILED),
            message=result.message or "",
            error_code=result.error_code,
            result=result.result,
        )

    def _run(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911
        raw_action = args.get("action")
        action = raw_action.strip().lower() if isinstance(raw_action, str) else ""
        if action not in _ACTIONS:
            choices = ", ".join(_ACTIONS)
            raise _ActionError(
                _ERR_INVALID_ARGUMENTS,
                f"Choose a browser action: {choices}.",
                _VERDICT_ASK,
            )
        if action in _KEY_ACTIONS:
            return self._key_action(action)
        if action == "scroll":
            return self._scroll(args)
        if action == "click_link":
            return self._click_link(args)
        if action == "read_page":
            return self._read_page()
        if action == "select_tab":
            return self._select_tab(args)
        if action == "search":
            return self._search(args)
        return self._open_url(args)

    # -- actions -----------------------------------------------------------

    def _key_action(self, action: str) -> ToolResult:
        info = self._focus_browser()
        window = str(info.get("window") or "the browser window")
        combo = _KEY_ACTIONS[action]
        self._combo(combo)
        message = _KEY_MESSAGES[action].format(window=window)
        return self._done(
            action,
            message=message,
            result={
                "window": window,
                "browser": str(info.get("browser") or ""),
                "keys": combo,
            },
            fire_and_forget=True,
        )

    def _scroll(self, args: dict[str, Any]) -> ToolResult:
        raw_direction = args.get("direction")
        if raw_direction is None or (isinstance(raw_direction, str) and not raw_direction.strip()):
            direction = "down"
        else:
            direction = str(raw_direction).strip().lower()
        if direction not in _DIRECTIONS:
            raise _ActionError(
                _ERR_INVALID_ARGUMENTS,
                "direction must be up or down.",
                _VERDICT_ASK,
            )
        raw_amount = args.get("amount")
        if raw_amount is None or raw_amount == "":
            amount = _DEFAULT_SCROLL_AMOUNT
        else:
            parsed = _positive_int(raw_amount)
            if parsed is None:
                raise _ActionError(
                    _ERR_INVALID_ARGUMENTS,
                    "amount must be a positive whole number.",
                    _VERDICT_ASK,
                )
            amount = min(parsed, _MAX_SCROLL_AMOUNT)
        info = self._focus_browser()
        window = str(info.get("window") or "the browser window")
        center = _rect_center(info.get("rect"))
        if center is None:
            message = f"I could not tell where the browser window {window!r} is on screen."
            raise _ActionError(_ERR_SCROLL_FAILED, message)
        x, y = center
        dy = amount if direction == "down" else -amount
        try:
            data = _send_scroll(x, y, 0, dy)
        except _INPUT_ERRORS as exc:
            message = f"Could not scroll the browser window: {exc}"
            raise _ActionError(_ERR_POWERSHELL, message) from exc
        if not isinstance(data, dict) or not data.get("ok"):
            payload = data if isinstance(data, dict) else {}
            code = str(payload.get("error") or _ERR_SCROLL_FAILED)
            if code == "move_failed":
                message = "The pointer could not be moved to the browser window."
                raise _ActionError(_ERR_SCROLL_FAILED, message)
            if code == "input_blocked":
                message = "Windows blocked the scroll input; nothing was scrolled."
                raise _ActionError(_ERR_INPUT_BLOCKED, message)
            message = f"The browser did not scroll ({code})."
            raise _ActionError(_ERR_SCROLL_FAILED, message)
        return self._done(
            "scroll",
            message=f"Scrolled {direction} in {window}.",
            result={
                "window": window,
                "browser": str(info.get("browser") or ""),
                "direction": direction,
                "amount": amount,
                "x": x,
                "y": y,
                "cursor_x": data.get("cursor_x"),
                "cursor_y": data.get("cursor_y"),
            },
            fire_and_forget=True,
        )

    def _click_link(self, args: dict[str, Any]) -> ToolResult:
        text = _text_arg(args, "text", "query")
        if not text:
            raise _ActionError(
                _ERR_INVALID_ARGUMENTS,
                "click_link needs the link text in text or query.",
                _VERDICT_ASK,
            )
        text = _validate_text(text, label="link text", max_chars=_MAX_LINK_TEXT_CHARS)
        info = self._focus_browser()
        window_title = str(info.get("window") or "")
        browser = str(info.get("browser") or "")
        try:
            data = _uia_click(text, role="link", window=window_title)
        except _BRIDGE_ERRORS as exc:
            message = f"I could not click {text!r}: {exc}"
            raise _ActionError(_ERR_CLICK_FAILED, message) from exc
        if data.get("ok") is True:
            clicked = str(data.get("clicked") or text)
            return self._done(
                "click_link",
                message=f"Clicked {clicked}.",
                result={
                    "clicked": clicked,
                    "role": str(data.get("role") or "link"),
                    "window": str(data.get("window") or window_title),
                    "browser": browser,
                    "how": str(data.get("how") or "click"),
                    "count": _from_value(data.get("count")) or 1,
                },
            )
        detail = str(data.get("detail") or "")
        candidates = _string_candidates(data.get("candidates"))
        if detail == "element_not_found":
            message = f"I could not find a link called {text!r} to click."
            raise _ActionError(
                _ERR_ELEMENT_NOT_FOUND,
                message,
                _VERDICT_ASK,
                result={"candidates": candidates},
            )
        if detail == "window_not_found":
            message = f"I could not find the browser window {window_title or 'in front'!r}."
            raise _ActionError(_ERR_WINDOW_NOT_FOUND, message)
        if detail == "no_uia":
            message = "This browser does not expose its links to Windows automation."
            raise _ActionError(_ERR_UIA_UNAVAILABLE, message)
        if detail == "element_not_actionable":
            message = f"I found {text!r} but Windows would not let me click it."
            raise _ActionError(_ERR_CLICK_FAILED, message)
        reason = detail or "Windows did not click anything."
        message = f"I could not click {text!r}: {reason}"
        raise _ActionError(_ERR_CLICK_FAILED, message)

    def _read_page(self) -> ToolResult:
        info = self._focus_browser()
        window_title = str(info.get("window") or "")
        browser = str(info.get("browser") or "")
        try:
            data = _uia_read_page(window=window_title, limit=_READ_PAGE_LIMIT)
        except _BRIDGE_ERRORS as exc:
            message = f"I could not read the page: {exc}"
            raise _ActionError(_ERR_READ_FAILED, message) from exc
        if data.get("ok") is not True:
            detail = str(data.get("detail") or "")
            if detail == "window_not_found":
                message = "I could not find the browser window to read."
                raise _ActionError(_ERR_WINDOW_NOT_FOUND, message)
            if detail == "no_uia":
                message = "This browser does not expose its page to Windows automation."
                raise _ActionError(_ERR_UIA_UNAVAILABLE, message)
            message = detail or "Windows did not return any page text."
            raise _ActionError(_ERR_READ_FAILED, message)
        text = str(data.get("text") or "").strip()
        window = str(data.get("window") or window_title or "the browser window")
        result = {
            "window": window,
            "browser": browser,
            "text": text,
            "characters": len(text),
            "truncated": bool(data.get("truncated")),
        }
        if not text:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"action": "read_page", **result},
                error_code=_ERR_NO_PAGE_TEXT,
                message=f"I could not read any text from {window}.",
                verdict=_VERDICT_UNVERIFIED,
            )
        return self._done(
            "read_page",
            message=f"Read {len(text)} characters from {window}.",
            result=result,
        )

    def _select_tab(self, args: dict[str, Any]) -> ToolResult:
        target = _text_arg(args, "query", "text")
        if not target:
            raise _ActionError(
                _ERR_INVALID_ARGUMENTS,
                "select_tab needs a tab name or number in query.",
                _VERDICT_ASK,
            )
        target = _validate_text(target, label="tab name", max_chars=_MAX_QUERY_CHARS)
        tab_index: int | None = None
        if target.isdigit():
            tab_index = int(target)
            if tab_index < _MIN_TAB_NUMBER or tab_index > _MAX_TAB_NUMBER:
                message = f"Tab number must be between {_MIN_TAB_NUMBER} and {_MAX_TAB_NUMBER}."
                raise _ActionError(_ERR_INVALID_ARGUMENTS, message, _VERDICT_ASK)
        info = self._focus_browser()
        window = str(info.get("window") or "the browser window")
        browser = str(info.get("browser") or "")
        if tab_index is not None:
            combo = f"Ctrl+{tab_index}"
            self._combo(combo)
            return self._done(
                "select_tab",
                message=f"Sent {combo} to select tab {tab_index} in {window}.",
                result={
                    "window": window,
                    "browser": browser,
                    "tab": tab_index,
                    "mode": "index",
                    "keys": combo,
                },
                fire_and_forget=True,
            )
        try:
            data = _uia_click(target, role="tab", window=window)
        except _BRIDGE_ERRORS as exc:
            message = f"I could not select the tab {target!r}: {exc}"
            raise _ActionError(_ERR_CLICK_FAILED, message) from exc
        if data.get("ok") is True:
            selected = str(data.get("clicked") or target)
            return self._done(
                "select_tab",
                message=f"Selected tab {selected}.",
                result={
                    "window": str(data.get("window") or window),
                    "browser": browser,
                    "tab": selected,
                    "mode": "title",
                    "role": str(data.get("role") or "tab"),
                    "how": str(data.get("how") or "click"),
                    "count": _from_value(data.get("count")) or 1,
                },
            )
        detail = str(data.get("detail") or "")
        candidates = _string_candidates(data.get("candidates"))
        if detail == "element_not_found":
            message = f"I could not find a tab called {target!r}."
            raise _ActionError(
                _ERR_ELEMENT_NOT_FOUND,
                message,
                _VERDICT_ASK,
                result={"candidates": candidates},
            )
        if detail == "window_not_found":
            message = "I could not find the browser window to select a tab in."
            raise _ActionError(_ERR_WINDOW_NOT_FOUND, message)
        if detail == "no_uia":
            message = "This browser does not expose its tabs to Windows automation."
            raise _ActionError(_ERR_UIA_UNAVAILABLE, message)
        if detail == "element_not_actionable":
            message = f"I found the tab {target!r} but Windows would not let me select it."
            raise _ActionError(_ERR_CLICK_FAILED, message)
        reason = detail or "Windows did not select any tab."
        message = f"I could not select the tab {target!r}: {reason}"
        raise _ActionError(_ERR_CLICK_FAILED, message)

    def _search(self, args: dict[str, Any]) -> ToolResult:
        query = _text_arg(args, "query", "text")
        if not query:
            raise _ActionError(
                _ERR_INVALID_ARGUMENTS,
                "search needs a search query in query or text.",
                _VERDICT_ASK,
            )
        query = _validate_text(query, label="search query", max_chars=_MAX_QUERY_CHARS)
        info = self._focus_browser()
        window = str(info.get("window") or "the browser window")
        browser = str(info.get("browser") or "")
        self._combo("Ctrl+L")
        typed = self._type_text(query)
        self._combo("Enter")
        return self._done(
            "search",
            message=f"Sent search for {query!r} to {window}.",
            result={
                "window": window,
                "browser": browser,
                "query": query,
                "typed_chars": typed,
                "keys": "Ctrl+L",
            },
            fire_and_forget=True,
        )

    def _open_url(self, args: dict[str, Any]) -> ToolResult:
        raw_url = str(args.get("url") or "").strip()
        try:
            url, host = _normalize_url(raw_url)
        except ValueError as exc:
            message = "I need a web address like example.com or https://example.com."
            raise _ActionError(_ERR_INVALID_URL, message, _VERDICT_ASK) from exc
        try:
            data = _browse_to_window(
                url,
                "",
                host,
                timeout=self.definition.timeout_s,
                new_tab=False,
            )
        except _BRIDGE_ERRORS as exc:
            message = "I could not reach the browser on this computer."
            raise _ActionError(_ERR_BROWSER_UNAVAILABLE, message) from exc
        if not data.get("ok"):
            detail = str(data.get("detail") or "")
            if detail in {"no_browser_window", "focus_failed"}:
                return self._launch(url, host)
            message = "I could not send that address to the browser."
            raise _ActionError(_ERR_BROWSER_UNAVAILABLE, message)
        return self._finish(url, host, data)

    def _launch(self, url: str, host: str) -> ToolResult:
        label = _display_host(host)
        try:
            completed = _launch_url(url, timeout=_LAUNCH_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            message = f"I could not open {label}."
            raise _ActionError(_ERR_LAUNCH_FAILED, message) from exc
        if getattr(completed, "returncode", 1) != 0:
            message = f"I could not open {label}."
            raise _ActionError(_ERR_LAUNCH_FAILED, message)
        return self._done(
            "open_url",
            message=f"Opened {label} in a new window.",
            result={
                "url": url,
                "hostname": host,
                "browser": "",
                "reused": False,
                "new_window": True,
                "new_tab": False,
            },
        )

    def _finish(self, url: str, host: str, data: dict[str, Any]) -> ToolResult:
        label = _display_host(host)
        before_title = str(data.get("before_title") or "")
        try:
            seen = _await_title(url, before_title=before_title)
        except _BRIDGE_ERRORS:
            seen = None
        fallback_title = str(data.get("after_title") or before_title)
        result: dict[str, Any] = {
            "url": url,
            "hostname": host,
            "browser": str(data.get("browser") or ""),
            "reused": True,
            "new_tab": False,
            "window_title": seen or fallback_title,
            "verified": seen is not None,
        }
        if seen is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"action": "open_url", **result},
                error_code=_ERR_NAVIGATION_UNVERIFIED,
                message=(f"I sent the address to {label} but could not confirm the page loaded."),
                verdict=_VERDICT_UNVERIFIED,
            )
        return self._done(
            "open_url",
            message=f"Opened {label} in the window you already had open.",
            result=result,
        )

    # -- primitives --------------------------------------------------------

    def _focus_browser(self) -> dict[str, Any]:
        try:
            data = _focus_browser_window()
        except _INPUT_ERRORS as exc:
            message = f"I could not look for the browser window: {exc}"
            raise _ActionError(_ERR_BROWSER_UNAVAILABLE, message) from exc
        if not isinstance(data, dict) or not data.get("ok"):
            payload = data if isinstance(data, dict) else {}
            detail = str(payload.get("detail") or "")
            if detail == "focus_failed":
                message = "Windows refused to bring the browser window to the front."
                raise _ActionError(_ERR_FOCUS_FAILED, message)
            if detail == "window_query_failed":
                reason = str(payload.get("error") or "")
                message = (
                    f"I could not look for the browser window: {reason}"
                    if reason
                    else "I could not look for the browser window."
                )
                raise _ActionError(_ERR_BROWSER_UNAVAILABLE, message)
            message = "I could not find an open browser window."
            raise _ActionError(_ERR_NO_BROWSER, message)
        return data

    def _combo(self, combo: str) -> None:
        try:
            data = _send_combo(combo, 1)
        except _INPUT_ERRORS as exc:
            message = f"Could not send {combo} to the browser: {exc}"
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
                    f"Windows blocked injecting {token!r} (an elevated window may be "
                    "in front); the shortcut was not delivered."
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
            message = f"Could not type into the browser: {exc}"
            raise _ActionError(_ERR_POWERSHELL, message) from exc
        if not isinstance(data, dict) or not data.get("ok"):
            payload = data if isinstance(data, dict) else {}
            code = str(payload.get("error") or "type_failed")
            if code == _ERR_TEXT_TOO_LONG:
                message = "That text is too long to type into the browser."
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


def _result(
    tool_id: str,
    start: float,
    *,
    ok: bool,
    verdict: ToolVerdict,
    message: str,
    error_code: str | None = None,
    result: dict[str, Any] | None = None,
) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=ok,
        result=result or {},
        error_code=error_code,
        message=message,
        duration_ms=(time.perf_counter() - start) * 1000.0,
        verdict=verdict,
    )


def register(registry: ToolRegistry) -> None:
    """Add the browser-control tool to a registry."""
    registry.register(BrowserControl())
