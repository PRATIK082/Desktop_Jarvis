"""Keyboard shortcuts and mouse clicks for the Windows action layer.

``type_text`` already covers typing. What a person also does inside Photoshop,
Excel, VS Code or a browser — Ctrl+S, Alt+Tab, Win+D, a right-click on a menu —
needs real key events and a real pointer, which is what this module adds.

The safety shape of every tool here:

* The model supplies *values* (a shortcut string, a coordinate). Those values
  are validated against a fixed allowlist in Python and then travel to a fixed
  PowerShell script as JSON on stdin — never as script text.
* A shortcut that is not on the allowlist is refused with ``ask`` instead of a
  best-effort translation, so the OS never receives something we did not fully
  understand.
* Verification is honest. A keypress is fire-and-forget, so the message says
  what was sent, never that the app reacted. A click is verified by reading the
  pointer back and comparing it with the point that was requested.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from abc import abstractmethod
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult, ToolVerdict
from jarvis.tools.win.common import PowerShellError, run_powershell_json

_IS_WINDOWS = os.name == "nt"

# Shortcut payload limits: a person holds a key down a few times, not twenty.
_MAX_REPEAT = 20
_MAX_CLICKS = 3
# A SetCursorPos can land a pixel or two off after DPI scaling; 2 px is "there".
_CURSOR_TOLERANCE_PX = 2

# The tool budget is 20 s; leave room for the sidecar to answer before that.
_SCRIPT_TIMEOUT_S = 15.0
_READ_TIMEOUT_S = 8.0

_BUTTONS = frozenset({"left", "right", "middle"})

# Rejection codes shared by the Python gate and the script's own gate.
_CODE_UNSUPPORTED_KEY = "unsupported_key"
_CODE_INVALID_COMBINATION = "invalid_combination"

# Modifier aliases a person actually says out loud.
_MODIFIERS: dict[str, str] = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "windows": "Win",
}

# Named keys. This is the whole allowlist: anything absent is refused.
_NAMED_KEYS: dict[str, str] = {
    "enter": "Enter",
    "return": "Enter",
    "escape": "Escape",
    "esc": "Escape",
    "tab": "Tab",
    "space": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "page up": "PageUp",
    "pagedown": "PageDown",
    "page down": "PageDown",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "printscreen": "PrintScreen",
    "capslock": "CapsLock",
    "numlock": "NumLock",
}

# Single letters and digits are keys too; not a lookup table, a range check.
_SINGLE_LETTER = re.compile(r"[a-z]")
_SINGLE_DIGIT = re.compile(r"[0-9]")
_FUNCTION_KEY = re.compile(r"f([1-9]|1[0-9]|2[0-4])")


# ── fixed PowerShell scripts (never model-provided code) ────────────────


# The virtual desktop, so a click can be checked against real screen bounds.
_SCREEN_SCRIPT = """
Add-Type -AssemblyName System.Windows.Forms
$vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
[pscustomobject]@{
  left = $vs.Left;
  top = $vs.Top;
  width = $vs.Width;
  height = $vs.Height;
  right = $vs.Left + $vs.Width - 1;
  bottom = $vs.Top + $vs.Height - 1
} | ConvertTo-Json -Compress
"""

# keybd_event + MapVirtualKey. SendKeys is deliberately not used: it cannot
# express Win-key combinations reliably and it treats {} + ^ % as control
# characters, so a model-supplied "shortcut" would become script syntax.
_KEYS_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisKeys',
  '{',
  '    [DllImport("user32.dll")]',
  '    private static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    public static void Down(int vk) { Send(vk, false); }',
  '    public static void Up(int vk) { Send(vk, true); }',
  '    private static void Send(int vk, bool up)',
  '    {',
  '        uint flags = IsExtended(vk) ? 0x0001u : 0u;',
  '        if (up) { flags |= 0x0002u; }',
  '        keybd_event((byte)vk, (byte)MapVirtualKey((uint)vk, 0u), flags, UIntPtr.Zero);',
  '    }',
  '    private static bool IsExtended(int vk)',
  '    {',
  '        switch (vk)',
  '        {',
  '            case 0x21: case 0x22: case 0x23: case 0x24:',
  '            case 0x25: case 0x26: case 0x27: case 0x28:',
  '            case 0x2C: case 0x2D: case 0x2E: case 0x5B: case 0x5C:',
  '            case 0x90: case 0xA3: case 0xA5:',
  '                return true;',
  '            default:',
  '                return false;',
  '        }',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src

$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$combo = ([string]$payload.keys).ToLowerInvariant()
$repeat = 1
if ($null -ne $payload.repeat) { $repeat = [int]$payload.repeat }
if ($repeat -lt 1) { $repeat = 1 }
if ($repeat -gt 20) { $repeat = 20 }

$modifiers = @{
  'ctrl' = @{ name = 'Ctrl'; vk = 0x11 }
  'control' = @{ name = 'Ctrl'; vk = 0x11 }
  'alt' = @{ name = 'Alt'; vk = 0x12 }
  'shift' = @{ name = 'Shift'; vk = 0x10 }
  'win' = @{ name = 'Win'; vk = 0x5B }
  'windows' = @{ name = 'Win'; vk = 0x5B }
}

$named = @{
  'enter' = @{ name = 'Enter'; vk = 0x0D }
  'return' = @{ name = 'Enter'; vk = 0x0D }
  'escape' = @{ name = 'Escape'; vk = 0x1B }
  'esc' = @{ name = 'Escape'; vk = 0x1B }
  'tab' = @{ name = 'Tab'; vk = 0x09 }
  'space' = @{ name = 'Space'; vk = 0x20 }
  'backspace' = @{ name = 'Backspace'; vk = 0x08 }
  'delete' = @{ name = 'Delete'; vk = 0x2E }
  'del' = @{ name = 'Delete'; vk = 0x2E }
  'insert' = @{ name = 'Insert'; vk = 0x2D }
  'home' = @{ name = 'Home'; vk = 0x24 }
  'end' = @{ name = 'End'; vk = 0x23 }
  'pageup' = @{ name = 'PageUp'; vk = 0x21 }
  'page up' = @{ name = 'PageUp'; vk = 0x21 }
  'pagedown' = @{ name = 'PageDown'; vk = 0x22 }
  'page down' = @{ name = 'PageDown'; vk = 0x22 }
  'up' = @{ name = 'Up'; vk = 0x26 }
  'down' = @{ name = 'Down'; vk = 0x28 }
  'left' = @{ name = 'Left'; vk = 0x25 }
  'right' = @{ name = 'Right'; vk = 0x27 }
  'printscreen' = @{ name = 'PrintScreen'; vk = 0x2C }
  'capslock' = @{ name = 'CapsLock'; vk = 0x14 }
  'numlock' = @{ name = 'NumLock'; vk = 0x90 }
}

function Fail([string]$code, [string]$offending) {
  [pscustomobject]@{ ok = $false; error = $code; token = $offending } | ConvertTo-Json -Compress
  exit 0
}

function Resolve-Key([string]$token) {
  if ($token -match '^[a-z]$') {
    $name = $token.ToUpperInvariant()
    return @{ name = $name; vk = [int][char]$name }
  }
  if ($token -match '^[0-9]$') {
    return @{ name = $token; vk = [int][char]$token }
  }
  if ($token -match '^f([1-9]|1[0-9]|2[0-4])$') {
    $n = [int]$token.Substring(1)
    return @{ name = ('F' + $n); vk = 0x70 + $n - 1 }
  }
  if ($named.ContainsKey($token)) {
    return $named[$token]
  }
  return $null
}

$modVks = New-Object System.Collections.Generic.List[int]
$modNames = New-Object System.Collections.Generic.List[string]
$keyInfo = $null

foreach ($raw in $combo.Split('+')) {
  $token = $raw.Trim()
  if ($token.Length -eq 0) { Fail 'unsupported_key' $raw }
  if ($modifiers.ContainsKey($token)) {
    $info = $modifiers[$token]
    if (-not $modNames.Contains($info.name)) {
      $modNames.Add([string]$info.name)
      $modVks.Add([int]$info.vk)
    }
    continue
  }
  $info = Resolve-Key $token
  if ($null -eq $info) { Fail 'unsupported_key' $token }
  if ($null -ne $keyInfo) { Fail 'invalid_combination' $token }
  $keyInfo = $info
}

if ($null -eq $keyInfo) { Fail 'invalid_combination' $combo }

$sentNames = @($modNames) + @([string]$keyInfo.name)
$keyVk = [int]$keyInfo.vk

foreach ($vk in $modVks) { [JarvisKeys]::Down($vk) }
try {
  for ($i = 0; $i -lt $repeat; $i++) {
    [JarvisKeys]::Down($keyVk)
    [JarvisKeys]::Up($keyVk)
    if ($i -lt ($repeat - 1)) { Start-Sleep -Milliseconds 40 }
  }
}
finally {
  for ($i = $modVks.Count - 1; $i -ge 0; $i--) { [JarvisKeys]::Up($modVks[$i]) }
}

[pscustomobject]@{
  ok = $true;
  sent = $sentNames;
  repeat = $repeat;
  count = $repeat
} | ConvertTo-Json -Compress
"""

# SetCursorPos + mouse_event, then GetCursorPos so the caller can check it.
_CLICK_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisClick',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct Point { public int X; public int Y; }',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll")]',
  '    private static extern void mouse_event(',
  '        uint flags, uint dx, uint dy, uint data, UIntPtr extra);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    public static void Click(uint down, uint up)',
  '    {',
  '        mouse_event(down, 0u, 0u, 0u, UIntPtr.Zero);',
  '        mouse_event(up, 0u, 0u, 0u, UIntPtr.Zero);',
  '    }',
  '    public static int[] Cursor()',
  '    {',
  '        Point point;',
  '        if (!GetCursorPos(out point)) { return new int[0]; }',
  '        return new int[] { point.X, point.Y };',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src

$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$x = [int]$payload.x
$y = [int]$payload.y
$button = ([string]$payload.button).ToLowerInvariant()
$clicks = 1
if ($null -ne $payload.clicks) { $clicks = [int]$payload.clicks }
if ($clicks -lt 1) { $clicks = 1 }
if ($clicks -gt 3) { $clicks = 3 }

# Validate before touching the pointer: an unknown button must move nothing.
$buttons = @{
  'left' = @{ down = 0x0002; up = 0x0004 }
  'right' = @{ down = 0x0008; up = 0x0010 }
  'middle' = @{ down = 0x0020; up = 0x0040 }
}
if (-not $buttons.ContainsKey($button)) {
  [pscustomobject]@{ ok = $false; error = 'invalid_button'; token = $button } |
    ConvertTo-Json -Compress
  exit 0
}

$pair = $buttons[$button]
$moved = [JarvisClick]::Move($x, $y)
for ($i = 0; $i -lt $clicks; $i++) {
  [JarvisClick]::Click([uint32]$pair.down, [uint32]$pair.up)
  if ($i -lt ($clicks - 1)) { Start-Sleep -Milliseconds 60 }
}

$pos = [JarvisClick]::Cursor()
[pscustomobject]@{
  ok = $true;
  moved = [bool]$moved;
  button = $button;
  clicks = $clicks;
  cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
} | ConvertTo-Json -Compress
"""

# Cheap read: where is the pointer right now.
_CURSOR_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisCursor',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct Point { public int X; public int Y; }',
  '    [DllImport("user32.dll")]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    public static int[] Read()',
  '    {',
  '        Point point;',
  '        if (!GetCursorPos(out point)) { return new int[0]; }',
  '        return new int[] { point.X, point.Y };',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src

$pos = [JarvisCursor]::Read()
[pscustomobject]@{
  ok = ($pos.Length -eq 2);
  x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
} | ConvertTo-Json -Compress
"""


# ── validation ──────────────────────────────────────────────────────────


class _KeyRejectedError(Exception):
    """A shortcut that is not on the allowlist; nothing was sent."""

    def __init__(self, error_code: str, token: str) -> None:
        self.error_code = error_code
        self.token = token
        super().__init__(token)

    def describe(self) -> str:
        if self.error_code == _CODE_UNSUPPORTED_KEY:
            return f"{self.token!r} is not a key I am allowed to press; nothing was sent."
        return f"{self.token!r} is not one shortcut; nothing was sent."


def _resolve_key(token: str) -> str | None:
    """Map one non-modifier token to its canonical key name, or None."""
    named = _NAMED_KEYS.get(token)
    if named is not None:
        return named
    if _SINGLE_LETTER.fullmatch(token):
        return token.upper()
    if _SINGLE_DIGIT.fullmatch(token):
        return token
    match = _FUNCTION_KEY.fullmatch(token)
    if match is not None:
        return f"F{match.group(1)}"
    return None


def _parse_combo(combo: str) -> tuple[list[str], str]:
    """Split ``ctrl+shift+s`` into (["Ctrl", "Shift"], "S").

    Strict on purpose: every token must be a known modifier or a known key, and
    exactly one token must be the key. Anything else raises, so no unvalidated
    text can reach the keyboard script.
    """
    tokens = [part.strip().lower() for part in combo.split("+")]
    modifiers: list[str] = []
    key: str | None = None
    for token in tokens:
        if not token:
            raise _KeyRejectedError(_CODE_UNSUPPORTED_KEY, token)
        if token in _MODIFIERS:
            name = _MODIFIERS[token]
            if name not in modifiers:
                modifiers.append(name)
            continue
        resolved = _resolve_key(token)
        if resolved is None:
            raise _KeyRejectedError(_CODE_UNSUPPORTED_KEY, token)
        if key is not None:
            raise _KeyRejectedError(_CODE_INVALID_COMBINATION, token)
        key = resolved
    if key is None:
        raise _KeyRejectedError(_CODE_INVALID_COMBINATION, combo)
    return modifiers, key


def _clamp_int(value: Any, *, low: int, high: int, default: int) -> int:
    """Coerce a model-supplied count into range instead of failing the call."""
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, number))


def _as_coordinate(value: Any) -> int | None:
    """Whole-number screen coordinate, or None when it is not one."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_names(value: Any) -> list[str]:
    """Normalise the script's ``sent`` field (PS 5.1 unwraps one-element arrays)."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    return []


def _as_point(x_value: Any, y_value: Any) -> tuple[int, int] | None:
    x = _as_coordinate(x_value)
    y = _as_coordinate(y_value)
    if x is None or y is None:
        return None
    return x, y


def _screen_frame(bounds: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) from the virtual-screen payload, or None."""
    left = _as_coordinate(bounds.get("left"))
    top = _as_coordinate(bounds.get("top"))
    right = _as_coordinate(bounds.get("right"))
    bottom = _as_coordinate(bounds.get("bottom"))
    if left is None or top is None or right is None or bottom is None:
        return None
    if right < left or bottom < top:
        return None
    return left, top, right, bottom


# ── PowerShell bridges (each one is a fixed script) ─────────────────────


def _ps_json(script: str, *, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    """Run a fixed script, handing model-supplied values over as stdin JSON."""
    stdin_text = None if payload is None else json.dumps(payload)
    return run_powershell_json(script, timeout=timeout, stdin_text=stdin_text)


def _virtual_screen() -> dict[str, Any]:
    return _ps_json(_SCREEN_SCRIPT, payload=None, timeout=_READ_TIMEOUT_S)


def _send_combo(combo: str, repeat: int) -> dict[str, Any]:
    return _ps_json(
        _KEYS_SCRIPT,
        payload={"keys": combo, "repeat": repeat},
        timeout=_SCRIPT_TIMEOUT_S,
    )


def _send_click(x: int, y: int, button: str, clicks: int) -> dict[str, Any]:
    return _ps_json(
        _CLICK_SCRIPT,
        payload={"x": x, "y": y, "button": button, "clicks": clicks},
        timeout=_SCRIPT_TIMEOUT_S,
    )


def _read_cursor() -> dict[str, Any]:
    return _ps_json(_CURSOR_SCRIPT, payload=None, timeout=_READ_TIMEOUT_S)


# ── result helpers ──────────────────────────────────────────────────────


def _build(
    tool_id: str,
    *,
    start: float,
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


# ``_ps_json`` can raise PowerShellError, a subprocess timeout, or an OSError
# when the host refuses to start PowerShell at all.
_PS_ERRORS = (PowerShellError, subprocess.SubprocessError, OSError, ValueError)


# ── tools ───────────────────────────────────────────────────────────────


class _WindowsInputTool(Tool):
    """A tool that must always return a ToolResult, even when plumbing breaks."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        try:
            return self._run(args, start)
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            message = f"{self.definition.id} failed unexpectedly: {exc}"
            return _build(
                self.definition.id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="tool_error",
                message=message,
            )

    @abstractmethod
    def _run(self, args: dict[str, Any], start: float) -> ToolResult: ...


class PressKeysTool(_WindowsInputTool):
    """Level 2: press one validated keyboard shortcut in the focused window."""

    def _run(self, args: dict[str, Any], start: float) -> ToolResult:
        tool_id = self.definition.id
        if not _IS_WINDOWS:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="unsupported_platform",
                message="keyboard shortcuts need Windows",
            )
        combo_text = str(args.get("keys", "")).strip()
        if not combo_text:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="invalid_arguments",
                message="keys is required, for example ctrl+s",
            )
        try:
            modifiers, key = _parse_combo(combo_text)
        except _KeyRejectedError as exc:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code=exc.error_code,
                message=exc.describe(),
            )
        repeat = _clamp_int(args.get("repeat", 1), low=1, high=_MAX_REPEAT, default=1)
        combo = "+".join([*modifiers, key])
        try:
            data = _send_combo(combo, repeat)
        except _PS_ERRORS as exc:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="powershell_error",
                message=str(exc),
            )
        if not data.get("ok"):
            token = str(data.get("token") or combo)
            code = str(data.get("error") or "unsupported_key")
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code=code,
                message=f"The keyboard script refused {token!r} too; nothing was sent.",
            )
        sent = _as_names(data.get("sent")) or [*modifiers, key]
        label = "+".join(sent)
        message = f"Sent {label} {repeat} times." if repeat > 1 else f"Sent {label}."
        return _build(
            tool_id,
            start=start,
            ok=True,
            verdict="done",
            message=message,
            result={
                "keys": combo,
                "sent": sent,
                "repeat": repeat,
                "count": _clamp_int(data.get("count"), low=1, high=_MAX_REPEAT, default=repeat),
                "fire_and_forget": True,
            },
        )


class ClickAtTool(_WindowsInputTool):
    """Level 3: click one validated point on the virtual desktop."""

    def _run(self, args: dict[str, Any], start: float) -> ToolResult:
        tool_id = self.definition.id
        if not _IS_WINDOWS:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="unsupported_platform",
                message="mouse clicks need Windows",
            )
        point = _as_point(args.get("x"), args.get("y"))
        if point is None:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="invalid_arguments",
                message="x and y are required whole-number screen coordinates",
            )
        x, y = point
        button = str(args.get("button") or "left").strip().lower()
        if button not in _BUTTONS:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="invalid_arguments",
                message=f"{button!r} is not one of left, right, middle",
            )
        clicks = _clamp_int(args.get("clicks", 1), low=1, high=_MAX_CLICKS, default=1)
        return self._click(x, y, button, clicks, start)

    def _click(self, x: int, y: int, button: str, clicks: int, start: float) -> ToolResult:
        """Move, click, then read the pointer back to prove where it landed."""
        tool_id = self.definition.id
        refusal = self._screen_refusal(x, y, start)
        if refusal is not None:
            return refusal
        try:
            data = _send_click(x, y, button, clicks)
        except _PS_ERRORS as exc:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="powershell_error",
                message=str(exc),
            )
        if not data.get("ok"):
            code = str(data.get("error") or "click_rejected")
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code=code,
                message=f"the click script refused this click: {data.get('token') or code}",
            )
        cursor = _as_point(data.get("cursor_x"), data.get("cursor_y"))
        landed = (
            bool(data.get("moved"))
            and cursor is not None
            and abs(cursor[0] - x) <= _CURSOR_TOLERANCE_PX
            and abs(cursor[1] - y) <= _CURSOR_TOLERANCE_PX
        )
        result: dict[str, Any] = {
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "cursor": {"x": cursor[0], "y": cursor[1]} if cursor is not None else None,
            "verified": landed,
        }
        if landed:
            label = f"Clicked {button} at {x},{y}"
            message = f"{label} ({clicks} clicks)." if clicks > 1 else f"{label}."
            return _build(
                tool_id,
                start=start,
                ok=True,
                verdict="done",
                message=message,
                result=result,
            )
        observed = f"{cursor[0]},{cursor[1]}" if cursor is not None else "unreadable"
        return _build(
            tool_id,
            start=start,
            ok=True,
            verdict="unverified",
            error_code="cursor_mismatch",
            message=(
                f"Sent a {button} click at {x},{y}, but the pointer read back as "
                f"{observed} — treat the click as unconfirmed."
            ),
            result=result,
        )

    def _screen_refusal(self, x: int, y: int, start: float) -> ToolResult | None:
        """A ToolResult when the point cannot be validated on screen, else None."""
        tool_id = self.definition.id
        try:
            bounds = _virtual_screen()
        except _PS_ERRORS as exc:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="screen_bounds_unavailable",
                message=f"Could not read the screen bounds, so nothing was clicked: {exc}",
            )
        frame = _screen_frame(bounds)
        if frame is None:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code="screen_bounds_unavailable",
                message="Windows reported no usable screen bounds, so nothing was clicked.",
            )
        left, top, right, bottom = frame
        if left <= x <= right and top <= y <= bottom:
            return None
        return _build(
            tool_id,
            start=start,
            ok=False,
            verdict="ask",
            error_code="outside_screen",
            message=(
                f"{x},{y} is outside the screen area "
                f"({left},{top}) to ({right},{bottom}); nothing was clicked."
            ),
        )


class GetCursorPositionTool(_WindowsInputTool):
    """Level 1: where the pointer is, so the assistant can reason about it."""

    def _run(self, args: dict[str, Any], start: float) -> ToolResult:
        del args  # no arguments used
        tool_id = self.definition.id
        if not _IS_WINDOWS:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="unsupported_platform",
                message="reading the pointer needs Windows",
            )
        try:
            data = _read_cursor()
        except _PS_ERRORS as exc:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="powershell_error",
                message=str(exc),
            )
        cursor = _as_point(data.get("x"), data.get("y"))
        if not data.get("ok") or cursor is None:
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code="cursor_unavailable",
                message="Windows did not report the pointer position.",
            )
        return _build(
            tool_id,
            start=start,
            ok=True,
            verdict="done",
            message=f"Pointer is at {cursor[0]},{cursor[1]}.",
            result={"x": cursor[0], "y": cursor[1]},
        )


# ── registration ────────────────────────────────────────────────────────


def register(registry: ToolRegistry) -> None:
    """Add the keyboard and pointer tools to the registry."""
    registry.register(
        PressKeysTool(
            ToolDefinition(
                id="press_keys",
                description=(
                    "Press a keyboard shortcut in the focused window, such as "
                    "ctrl+s, alt+tab, win+d, ctrl+shift+esc, enter or f5. "
                    "Fire-and-forget: it reports what was sent, not whether the "
                    "application reacted."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "keys": {
                            "type": "string",
                            "description": "Shortcut, e.g. ctrl+s, alt+tab, win+d, page down.",
                        },
                        "repeat": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_REPEAT,
                            "default": 1,
                            "description": "How many times to press it (clamped to 1..20).",
                        },
                    },
                    "required": ["keys"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="input:control",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        ClickAtTool(
            ToolDefinition(
                id="click_at",
                description=(
                    "Click the mouse at a screen coordinate with the left, right or "
                    "middle button. The pointer position is read back to confirm the "
                    "click landed."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer", "description": "Screen x coordinate."},
                        "y": {"type": "integer", "description": "Screen y coordinate."},
                        "button": {
                            "type": "string",
                            "enum": ["left", "right", "middle"],
                            "default": "left",
                        },
                        "clicks": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_CLICKS,
                            "default": 1,
                        },
                    },
                    "required": ["x", "y"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="input:control",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        GetCursorPositionTool(
            ToolDefinition(
                id="get_cursor_position",
                description="Return the current mouse pointer position in screen coordinates.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="input:read",
                timeout_s=15.0,
            )
        )
    )
