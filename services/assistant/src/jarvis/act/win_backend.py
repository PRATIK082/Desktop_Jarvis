"""Windows implementation of the desktop action backend.

Every OS call happens inside a method: importing this module or constructing
:class:`WindowsBackend` touches no Windows API, so it is safe to import and
test on Linux.  The work is delegated to the fixed PowerShell programs already
used by ``jarvis.tools.win`` with user-supplied values sent as JSON on stdin.
Nothing here builds a shell command from user text.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlsplit

from jarvis.act.targets import normalize_elements
from jarvis.tools.win.common import PowerShellError

if TYPE_CHECKING:
    from jarvis.act.executor import ActionBackend

WINDOWS_ONLY_MESSAGE = "This action is only available on Windows."

_BUTTONS = frozenset({"left", "right", "middle"})
_MAX_CLICKS = 3
_MAX_SCROLL_NOTCHES = 20
_CURSOR_TOLERANCE_PX = 2
_MAX_INSPECT_CHARS = 8000
_SCRIPT_TIMEOUT_S = 15.0
_CLIPBOARD_TIMEOUT_S = 10.0
_CLIPBOARD_RESTORE_DELAY_S = 0.15
_CAPTURE_TIMEOUT_S = 25.0
_UIA_CLICK_TIMEOUT_S = 25.0
_UIA_LIST_TIMEOUT_S = 25.0
_LIST_LIMIT = 50
_PAIR_LEN = 2
_RECT_LEN = 4
_BRIDGE_ERRORS = (PowerShellError, subprocess.SubprocessError, OSError, ValueError)
_DRIVE_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_DRIVE_ROOT_RE = re.compile(r"^([a-zA-Z]):[\\/]*$")
_DRIVE_PHRASE_RE = re.compile(
    r"^(?:(?:the|my|a)\s+)?(?:"
    r"([a-zA-Z])\s*:?\s+drive"
    r"|drive\s+([a-zA-Z])"
    r"|local\s+disk\s*\(?\s*([a-zA-Z])\s*:?\s*\)?"
    r")$",
    re.IGNORECASE,
)
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
_URI_SCHEMES = frozenset({"http", "https", "mailto"})

_ROLE_ALIASES: dict[str, str] = {
    "auto": "auto",
    "element": "auto",
    "link": "link",
    "hyperlink": "link",
    "button": "button",
    "menu_item": "menu_item",
    "menuitem": "menu_item",
    "tab": "tab",
    "tab_item": "tab",
    "tabitem": "tab",
    "list_item": "list_item",
    "listitem": "list_item",
    "text_field": "text_field",
    "textfield": "text_field",
    "edit": "text_field",
}


class BackendError(RuntimeError):
    """A guarded backend call failed; the executor turns this into a failure."""


def _fail(message: str) -> NoReturn:
    raise BackendError(message)


def _is_windows() -> bool:
    """Dynamic platform check so tests can flip it without touching the host."""
    return os.name == "nt"


def _require_windows() -> None:
    if not _is_windows():
        _fail(WINDOWS_ONLY_MESSAGE)


def _int_arg(value: Any, name: str) -> int:
    if isinstance(value, bool):
        _fail(f"{name} must be a whole number.")
    try:
        return int(value)
    except (TypeError, ValueError):
        _fail(f"{name} must be a whole number.")


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any, default: int) -> int:
    number = _as_int(value, default)
    return number if number >= 1 else default


def _as_point(x_value: Any, y_value: Any) -> tuple[int, int] | None:
    if x_value is None or y_value is None:
        return None
    x = _as_int(x_value, -(10**9))
    y = _as_int(y_value, -(10**9))
    if x == -(10**9) or y == -(10**9):
        return None
    return x, y


def _clean_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


# ── fixed PowerShell programs (all user values arrive as stdin JSON) ────

_MOVE_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisMove',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct Point { public int X; public int Y; }',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDPIAware();',
  '    public static void EnableDpiAwareness()',
  '    {',
  '        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { }',
  '        try { SetProcessDPIAware(); } catch { }',
  '    }',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    public static int[] Cursor()',
  '    {',
  '        Point point;',
  '        if (!GetCursorPos(out point)) { return new int[0]; }',
  '        return new int[] { point.X, point.Y };',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src
[JarvisMove]::EnableDpiAwareness()
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$x = [int]$payload.x
$y = [int]$payload.y
$moved = [JarvisMove]::Move($x, $y)
$pos = [JarvisMove]::Cursor()
[pscustomobject]@{
  ok = $true;
  moved = [bool]$moved;
  cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
} | ConvertTo-Json -Compress
"""

_DRAG_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisDrag',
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
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDPIAware();',
  '    public static void EnableDpiAwareness()',
  '    {',
  '        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { }',
  '        try { SetProcessDPIAware(); } catch { }',
  '    }',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    public static void Send(uint flags)',
  '    {',
  '        mouse_event(flags, 0u, 0u, 0u, UIntPtr.Zero);',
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
[JarvisDrag]::EnableDpiAwareness()
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$x1 = [int]$payload.x1
$y1 = [int]$payload.y1
$x2 = [int]$payload.x2
$y2 = [int]$payload.y2
$started = [JarvisDrag]::Move($x1, $y1)
if (-not $started) {
  [pscustomobject]@{
    ok = $false;
    error = 'move_failed';
    moved = $false;
    cursor_x = $null;
    cursor_y = $null
  } | ConvertTo-Json -Compress
  return
}
Start-Sleep -Milliseconds 40
[JarvisDrag]::Send(0x0002)
$movedAll = $true
try {
  $steps = 12
  for ($i = 1; $i -le $steps; $i++) {
    $nx = [int]($x1 + ($x2 - $x1) * $i / $steps)
    $ny = [int]($y1 + ($y2 - $y1) * $i / $steps)
    if (-not [JarvisDrag]::Move($nx, $ny)) { $movedAll = $false }
    Start-Sleep -Milliseconds 15
  }
} finally {
  [JarvisDrag]::Send(0x0004)
}
$pos = [JarvisDrag]::Cursor()
[pscustomobject]@{
  ok = [bool]$movedAll;
  error = if ($movedAll) { '' } else { 'move_failed' };
  moved = [bool]$movedAll;
  cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
} | ConvertTo-Json -Compress
"""

_SCROLL_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisScroll',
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
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDpiAwarenessContext(IntPtr value);',
  '    [DllImport("user32.dll")]',
  '    private static extern bool SetProcessDPIAware();',
  '    public static void EnableDpiAwareness()',
  '    {',
  '        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { }',
  '        try { SetProcessDPIAware(); } catch { }',
  '    }',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    public static void Wheel(uint flags, uint data)',
  '    {',
  '        mouse_event(flags, 0u, 0u, data, UIntPtr.Zero);',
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
[JarvisScroll]::EnableDpiAwareness()
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$x = [int]$payload.x
$y = [int]$payload.y
$dx = [int]$payload.dx
$dy = [int]$payload.dy
if ($dx -gt 20) { $dx = 20 } elseif ($dx -lt -20) { $dx = -20 }
if ($dy -gt 20) { $dy = 20 } elseif ($dy -lt -20) { $dy = -20 }
$moved = [JarvisScroll]::Move($x, $y)
if (-not $moved) {
  [pscustomobject]@{
    ok = $false;
    error = 'move_failed';
    moved = $false;
    cursor_x = $null;
    cursor_y = $null;
    x = $x;
    y = $y;
    dx = $dx;
    dy = $dy
  } | ConvertTo-Json -Compress
  return
}
if ($dy -ne 0) {
  $delta = [BitConverter]::ToUInt32(
    [BitConverter]::GetBytes([int32](-120 * $dy)), 0)
  [JarvisScroll]::Wheel(0x0800, $delta)
}
if ($dx -ne 0) {
  $delta = [BitConverter]::ToUInt32(
    [BitConverter]::GetBytes([int32](120 * $dx)), 0)
  [JarvisScroll]::Wheel(0x01000, $delta)
}
$pos = [JarvisScroll]::Cursor()
[pscustomobject]@{
  ok = $true;
  moved = $true;
  cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null };
  x = $x;
  y = $y;
  dx = $dx;
  dy = $dy
} | ConvertTo-Json -Compress
"""

_HOLD_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisHold',
  '{',
  '    [DllImport("user32.dll")]',
  '    private static extern void keybd_event(',
  '        byte vk, byte scan, uint flags, UIntPtr extra);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    public static void Down(int vk) { Send(vk, false); }',
  '    public static void Up(int vk) { Send(vk, true); }',
  '    private static void Send(int vk, bool up)',
  '    {',
  '        uint flags = IsExtended(vk) ? 0x0001u : 0u;',
  '        if (up) { flags |= 0x0002u; }',
  '        keybd_event((byte)vk, (byte)MapVirtualKey((uint)vk, 0u), flags,',
  '            UIntPtr.Zero);',
  '    }',
  '    private static bool IsExtended(int vk)',
  '    {',
  '        switch (vk)',
  '        {',
  '            case 0x21: case 0x22: case 0x23: case 0x24:',
  '            case 0x25: case 0x26: case 0x27: case 0x28:',
  '            case 0x2C: case 0x2D: case 0x2E: case 0x5B: case 0x5C: case 0x5D:',
  '            case 0x90: case 0x91: case 0xA3: case 0xA5:',
  '                return true;',
  '            default:',
  '                return false;',
  '        }',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$keyName = [string]$payload.key
$mods = @{ 'Ctrl' = 0x11; 'Alt' = 0x12; 'Shift' = 0x10; 'Win' = 0x5B }
$named = @{
  'Enter' = 0x0D; 'Escape' = 0x1B; 'Tab' = 0x09; 'Space' = 0x20;
  'Backspace' = 0x08; 'Delete' = 0x2E; 'Insert' = 0x2D; 'Home' = 0x24;
  'End' = 0x23; 'PageUp' = 0x21; 'PageDown' = 0x22; 'Up' = 0x26;
  'Down' = 0x28; 'Left' = 0x25; 'Right' = 0x27; 'PrintScreen' = 0x2C;
  'CapsLock' = 0x14; 'NumLock' = 0x90; 'ScrollLock' = 0x91;
  'Pause' = 0x13; 'Menu' = 0x5D
}
if ($mods.ContainsKey($keyName)) { $vk = [int]$mods[$keyName] }
elseif ($named.ContainsKey($keyName)) { $vk = [int]$named[$keyName] }
elseif ($keyName -match '^[A-Z0-9]$') { $vk = [int][char]$keyName }
elseif ($keyName -match '^F([1-9]|1[0-9]|2[0-4])$') {
  $vk = 0x70 + [int]$Matches[1] - 1
}
else {
  [pscustomobject]@{ ok = $false; error = 'unsupported_key'; token = $keyName } |
    ConvertTo-Json -Compress
  return
}
$down = [bool]$payload.down
if ($down) { [JarvisHold]::Down($vk) } else { [JarvisHold]::Up($vk) }
[pscustomobject]@{ ok = $true; key = $keyName; down = $down } |
  ConvertTo-Json -Compress
"""

_SET_CLIPBOARD_SCRIPT = """
$ErrorActionPreference = 'Stop'
$text = [Console]::In.ReadToEnd()
Set-Clipboard -Value $text
"""

_GET_CLIPBOARD_SCRIPT = """
$ErrorActionPreference = 'Stop'
try {
  $text = Get-Clipboard -Raw -ErrorAction Stop
  if ($null -eq $text) { $text = '' }
  [pscustomobject]@{ ok = $true; text = [string]$text } |
    ConvertTo-Json -Compress
} catch {
  [pscustomobject]@{ ok = $false; text = '' } | ConvertTo-Json -Compress
}
"""

_TYPE_TEXT_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisType',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx; public int dy; public uint mouseData;',
  '        public uint dwFlags; public uint time; public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct KEYBDINPUT',
  '    {',
  '        public ushort wVk; public ushort wScan; public uint dwFlags;',
  '        public uint time; public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Explicit)]',
  '    private struct INPUTUNION',
  '    {',
  '        [FieldOffset(0)] public MOUSEINPUT mi;',
  '        [FieldOffset(0)] public KEYBDINPUT ki;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct INPUT',
  '    {',
  '        public uint type; public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint count, INPUT[] inputs, int size);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    private static INPUT Key(ushort vk, ushort scan, uint flags)',
  '    {',
  '        INPUT item = new INPUT();',
  '        item.type = 1u;',
  '        item.u.ki.wVk = vk;',
  '        item.u.ki.wScan = scan;',
  '        item.u.ki.dwFlags = flags;',
  '        return item;',
  '    }',
  '    private static bool Tap(ushort vk)',
  '    {',
  '        ushort scan = (ushort)MapVirtualKey((uint)vk, 0u);',
  '        INPUT[] pair = new INPUT[2];',
  '        pair[0] = Key(vk, scan, 0u);',
  '        pair[1] = Key(vk, scan, 0x0002u);',
  '        return SendInput(2u, pair, Marshal.SizeOf(typeof(INPUT))) == 2u;',
  '    }',
  '    private static bool Char(char ch)',
  '    {',
  '        INPUT[] pair = new INPUT[2];',
  '        pair[0] = Key((ushort)0, (ushort)ch, 0x0004u);',
  '        pair[1] = Key((ushort)0, (ushort)ch, 0x0004u | 0x0002u);',
  '        return SendInput(2u, pair, Marshal.SizeOf(typeof(INPUT))) == 2u;',
  '    }',
  '    public static int TypeAll(string text, ref bool ok)',
  '    {',
  '        ok = true;',
  '        int count = 0;',
  '        for (int i = 0; i < text.Length; i++)',
  '        {',
  '            char ch = text[i];',
  '            if (ch == (char)13)',
  '            {',
  '                if (i + 1 < text.Length && text[i + 1] == (char)10) { continue; }',
  '                ch = (char)10;',
  '            }',
  '            bool sent;',
  '            if (ch == (char)10) { sent = Tap(0x0Du); }',
  '            else if (ch == (char)9) { sent = Tap(0x09u); }',
  '            else { sent = Char(ch); }',
  '            if (!sent) { ok = false; return count; }',
  '            count++;',
  '        }',
  '        return count;',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$text = [string]$payload.text
$ok = $false
$typed = [JarvisType]::TypeAll($text, [ref]$ok)
[pscustomobject]@{
  ok = [bool]$ok;
  typed = [int]$typed;
  chars = [int]$text.Length
} | ConvertTo-Json -Compress
"""

_FOCUS_BODY = r"""
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$wantName = [string]$payload.name
$wantRole = [string]$payload.role
$wantWindow = [string]$payload.window
$root = Resolve-JarvisWindow $wantWindow
if ($null -eq $root) {
    [ordered]@{ ok = $false; detail = 'window_not_found' } |
        ConvertTo-Json -Compress
    return
}
$windowTitle = ''
try { $windowTitle = [string]$root.Current.Name } catch { $windowTitle = '' }
$records = @(Get-JarvisRecords $root $wantRole)
if ($wantName.Length -eq 0) {
    $hits = @($records)
} else {
    $needle = $wantName.ToLowerInvariant()
    $hits = @()
    foreach ($record in $records) {
        if ($record.Name.ToLowerInvariant().Contains($needle)) {
            $hits += $record
        }
    }
}
if ($hits.Count -eq 0) {
    [ordered]@{ ok = $false; detail = 'element_not_found' } |
        ConvertTo-Json -Compress
    return
}
$target = $hits[0]
$focused = $false
try {
    $target.Element.SetFocus()
    $focused = $true
} catch {
    $focused = $false
}
[ordered]@{
    ok = $true
    focused = $focused
    element = $target.Name
    role = $target.Role
    window = $windowTitle
    count = $hits.Count
} | ConvertTo-Json -Compress -Depth 4
"""


# ── lazy bridges to the existing win tool modules ───────────────────────


def _run_ps_json(script: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    from jarvis.tools.win.common import run_powershell_json  # noqa: PLC0415

    stdin_text = None if payload is None else json.dumps(payload)
    return run_powershell_json(script, timeout=timeout, stdin_text=stdin_text)


def _uia_json(script: str, timeout: float, payload: str) -> dict[str, Any]:
    """Call uia's PowerShell bridge through its module attribute (patchable)."""
    from jarvis.tools.win import uia as uia_mod  # noqa: PLC0415

    runner: Any = uia_mod.__dict__["run_powershell_json"]
    return cast("dict[str, Any]", runner(script, timeout=timeout, stdin_text=payload))


def _set_clipboard(text: str) -> bool:
    from jarvis.tools.win.common import run_powershell  # noqa: PLC0415

    try:
        completed = run_powershell(
            _SET_CLIPBOARD_SCRIPT, timeout=_CLIPBOARD_TIMEOUT_S, stdin_text=text
        )
    except (PowerShellError, OSError, subprocess.SubprocessError, ValueError):
        return False
    return completed.returncode == 0


def _get_clipboard_text() -> str | None:
    """Return the clipboard's text, or None when it holds something else."""
    from jarvis.tools.win.common import run_powershell_json  # noqa: PLC0415

    try:
        data = run_powershell_json(_GET_CLIPBOARD_SCRIPT, timeout=_CLIPBOARD_TIMEOUT_S)
    except (PowerShellError, OSError, subprocess.SubprocessError, ValueError):
        return None
    if data.get("ok") is not True:
        return None
    value = data.get("text")
    return value if isinstance(value, str) else None


def _restore_clipboard_after_paste(text: str) -> bool:
    """Give the foreground app a moment to read the clipboard, then restore it."""
    if _CLIPBOARD_RESTORE_DELAY_S > 0:
        time.sleep(_CLIPBOARD_RESTORE_DELAY_S)
    return _set_clipboard(text)


def _send_shortcut(combo: str) -> dict[str, Any]:
    from jarvis.tools.win import input as input_mod  # noqa: PLC0415

    try:
        modifiers, key = input_mod._parse_combo(combo)
    except input_mod._KeyRejectedError as exc:
        message = exc.describe()
        _fail(message)
    canonical = "+".join([*modifiers, key])
    return input_mod._send_combo(canonical, 1)


def _canonical_key(raw: str) -> str:
    from jarvis.tools.win import input as input_mod  # noqa: PLC0415

    key_text = raw.strip().lower()
    if not key_text:
        _fail("A key name is required.")
    if key_text in {"meta", "cmd"}:
        key_text = "win"
    if key_text in input_mod._MODIFIERS:
        return str(input_mod._MODIFIERS[key_text])
    resolved = input_mod._resolve_key(key_text)
    if resolved is None:
        _fail(f"{raw!r} is not a key I am allowed to press.")
    return str(resolved)


def _rewrite_special_keys(keys: list[str]) -> list[str]:
    tokens: list[str] = []
    for raw in keys:
        key_text = str(raw).strip().lower()
        if key_text in {"meta", "cmd"}:
            key_text = "win"
        if not key_text:
            _fail("A key in the shortcut was empty.")
        tokens.append(key_text)
    return tokens


def _open_in_browser(target: str) -> bool:
    import webbrowser  # noqa: PLC0415 - imported lazily to avoid import-time OS probes

    try:
        if bool(webbrowser.open(target, new=2)):
            return True
    except (OSError, webbrowser.Error):
        pass
    try:
        _startfile(target)
    except (OSError, BackendError):
        return False
    return True


def _startfile(path: str) -> None:
    opener: Any = getattr(os, "startfile", None)
    if opener is None:
        _fail("Opening local files and folders requires Windows.")
    opener(path)


def _unsupported_scheme(target: str) -> str | None:
    if _DRIVE_PATH_RE.match(target) or target.startswith("\\\\"):
        return None
    match = _SCHEME_RE.match(target)
    if match is None:
        return None
    scheme = match.group(1).lower()
    if scheme in _URI_SCHEMES:
        return None
    return scheme


def _launch_app_by_name(query: str) -> str:
    from jarvis.tools.win import apps as apps_mod  # noqa: PLC0415
    from jarvis.tools.win import common as common_mod  # noqa: PLC0415

    try:
        catalog, _cached = apps_mod._load_catalog()
    except (PowerShellError, OSError, subprocess.SubprocessError) as exc:
        _fail(f"Could not read the installed-app catalog: {exc}")
    match = apps_mod._resolve_app(query, catalog)
    if match.app is None:
        candidates = ", ".join(match.candidates)
        if match.reason == "ambiguous" and candidates:
            _fail(f"More than one app matches {query}: {candidates}.")
        if candidates:
            _fail(f"Could not find an app called {query}. Closest matches: {candidates}.")
        _fail(f"Could not find an app called {query}.")
    display = str(match.app.get("name") or query)
    target = str(match.app.get("target") or "")
    if not target.strip():
        _fail(f"The app entry for {display} has no launch target.")
    script = apps_mod._launch_script(
        target=target,
        source=str(match.app.get("source") or ""),
    )
    try:
        completed = common_mod.run_powershell(script, timeout=apps_mod.LAUNCH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        _fail(f"Could not start {display}: {exc}")
    if completed.returncode != 0:
        lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = lines[-1] if lines else "no detail"
        _fail(f"Windows refused to start {display}: {tail[:300]}")
    return f"Started {display}."


def _front_app_title() -> str | None:
    from jarvis.tools.win import browser as browser_mod  # noqa: PLC0415

    try:
        title = browser_mod._foreground_title(timeout=browser_mod._READ_TIMEOUT_S)
    except _BRIDGE_ERRORS:
        return None
    cleaned = title.strip()
    return cleaned or None


def _uia_role(element: dict[str, Any]) -> str:
    raw = str(element.get("role") or "").strip().lower().replace(" ", "_")
    return _ROLE_ALIASES.get(raw, "auto")


def _uia_click(element: dict[str, Any]) -> dict[str, Any]:
    from jarvis.tools.win import uia as uia_mod  # noqa: PLC0415

    name = _clean_text(element.get("name"))
    role = _uia_role(element)
    raw_index = element.get("index")
    if name:
        index = 1
    else:
        if raw_index is None:
            _fail("That element has no name or index to click.")
        index = _positive_int(raw_index, 1)
    payload = json.dumps({"name": name, "role": role, "index": index, "window": ""})
    try:
        data = _uia_json(uia_mod._CLICK_SCRIPT, _UIA_CLICK_TIMEOUT_S, payload)
    except _BRIDGE_ERRORS as exc:
        _fail(f"Windows could not click that control: {exc}")
    if data.get("ok") is not True:
        detail = str(data.get("detail") or "")
        if detail == "element_not_found":
            label = repr(name) if name else f"item {index}"
            _fail(f"Could not find an element called {label} to click.")
        if detail == "window_not_found":
            _fail("Could not find a window to read controls from.")
        if detail == "no_uia":
            _fail("This program does not expose its controls to Windows automation.")
        _fail(f"Windows could not click that control: {detail or 'unknown error'}")
    return data


def _uia_focus(element: dict[str, Any]) -> dict[str, Any]:
    from jarvis.tools.win import uia as uia_mod  # noqa: PLC0415

    name = _clean_text(element.get("name"))
    if not name:
        _fail("That element has no accessible name to focus.")
    payload = json.dumps({"name": name, "role": _uia_role(element), "window": ""})
    script = uia_mod._ADD_TYPE_SCRIPT + uia_mod._PS_HELPERS + _FOCUS_BODY
    try:
        data = _uia_json(script, _UIA_CLICK_TIMEOUT_S, payload)
    except _BRIDGE_ERRORS as exc:
        _fail(f"Windows could not focus that control: {exc}")
    if data.get("ok") is not True:
        detail = str(data.get("detail") or "")
        if detail == "element_not_found":
            _fail(f"Could not find an element called {name!r} to focus.")
        if detail == "window_not_found":
            _fail("Could not find a window to focus controls in.")
        if detail == "no_uia":
            _fail("This program does not expose its controls to Windows automation.")
        _fail(f"Windows could not focus that control: {detail or 'unknown error'}")
    return data


def _list_uia_elements() -> list[dict[str, Any]]:
    from jarvis.tools.win import uia as uia_mod  # noqa: PLC0415

    payload = json.dumps({"window": "", "role": "auto", "limit": _LIST_LIMIT})
    try:
        data = _uia_json(uia_mod._LIST_SCRIPT, _UIA_LIST_TIMEOUT_S, payload)
    except _BRIDGE_ERRORS as exc:
        _fail(f"Could not read the current window's controls: {exc}")
    if data.get("ok") is not True:
        detail = str(data.get("detail") or "")
        if detail == "no_uia":
            _fail("This program does not expose its controls to Windows automation.")
        if detail == "window_not_found":
            _fail("Could not find a window to read controls from.")
        _fail(detail or "Windows did not report any controls.")
    rows = uia_mod._element_rows(data.get("elements"))
    return normalize_elements(rows)


def _inspect_region(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    limit: int | None = _MAX_INSPECT_CHARS,
) -> dict[str, Any]:
    region = {"x": x, "y": y, "width": w, "height": h}
    if w <= 0 or h <= 0:
        return {
            "ok": False,
            "error": "The region needs a positive width and height.",
            "text": "",
            "engine": "",
            "chars": 0,
            "region": region,
        }
    from jarvis.tools.win import vision as vision_mod  # noqa: PLC0415

    try:
        handle, path = tempfile.mkstemp(prefix="jarvis-act-inspect-", suffix=".png")
    except OSError as exc:
        return {
            "ok": False,
            "error": f"Could not prepare the screen capture file: {exc}",
            "text": "",
            "engine": "",
            "chars": 0,
            "region": region,
        }
    os.close(handle)
    try:
        try:
            image, error = vision_mod._capture_verified(
                -1, (x, y, w, h), path, _CAPTURE_TIMEOUT_S
            )
            if image is None:
                return {
                    "ok": False,
                    "error": error or "The screen capture failed.",
                    "text": "",
                    "engine": "",
                    "chars": 0,
                    "region": region,
                }
            text, engine = vision_mod._read_text(path)
        except _BRIDGE_ERRORS as exc:
            return {
                "ok": False,
                "error": f"The screen capture or text reader failed: {exc}",
                "text": "",
                "engine": "",
                "chars": 0,
                "region": region,
            }
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    width = _as_int(image.get("width"), 0)
    height = _as_int(image.get("height"), 0)
    if not engine:
        return {
            "ok": False,
            "error": "No OCR engine is available to read the screen.",
            "text": "",
            "engine": "",
            "chars": 0,
            "width": width,
            "height": height,
            "region": region,
        }
    shown = text[:limit] if limit is not None else text
    return {
        "ok": True,
        "text": shown,
        "engine": engine,
        "chars": len(shown),
        "truncated": limit is not None and len(text) > limit,
        "width": width,
        "height": height,
        "region": region,
    }


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_bounds(raw: Any) -> tuple[int, int, int, int] | None:  # noqa: PLR0911
    if isinstance(raw, dict):
        left = _first_int(raw, ("x", "left"))
        top = _first_int(raw, ("y", "top"))
        width = _first_int(raw, ("width", "w"))
        height = _first_int(raw, ("height", "h"))
        if left is not None and top is not None and width is not None and height is not None:
            return (left, top, width, height) if width > 0 and height > 0 else None
        right = _first_int(raw, ("right",))
        bottom = _first_int(raw, ("bottom",))
        if (
            left is not None
            and top is not None
            and right is not None
            and bottom is not None
            and right > left
            and bottom > top
        ):
            return left, top, right - left, bottom - top
        return None
    if isinstance(raw, (list, tuple)):
        if len(raw) < _RECT_LEN:
            return None
        values = [_coerce_int(item) for item in raw[:_RECT_LEN]]
        if any(value is None for value in values):
            return None
        left_v, top_v, width_v, height_v = (int(value) for value in values if value is not None)
        return (left_v, top_v, width_v, height_v) if width_v > 0 and height_v > 0 else None
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) < _RECT_LEN:
            return None
        try:
            left_v, top_v, width_v, height_v = (int(part, 10) for part in parts[:_RECT_LEN])
        except ValueError:
            return None
        return (left_v, top_v, width_v, height_v) if width_v > 0 and height_v > 0 else None
    return None


def _element_bounds(element: dict[str, Any]) -> tuple[int, int, int, int] | None:
    for key in ("bounds", "rect", "bbox"):
        bounds = _coerce_bounds(element.get(key))
        if bounds is not None:
            return bounds
    return _coerce_bounds(element)


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = _coerce_int(mapping.get(key))
        if value is not None:
            return value
    return None


def _element_point(element: dict[str, Any]) -> tuple[int, int] | None:
    bounds = _element_bounds(element)
    if bounds is not None:
        return _center_of(bounds)
    for key in ("center", "midpoint"):
        raw = element.get(key)
        if isinstance(raw, dict):
            x = _first_int(raw, ("x", "cx"))
            y = _first_int(raw, ("y", "cy"))
        elif isinstance(raw, (list, tuple)) and len(raw) >= _PAIR_LEN:
            x = _coerce_int(raw[0])
            y = _coerce_int(raw[1])
        elif isinstance(raw, str):
            parts = [part.strip() for part in raw.split(",")]
            if len(parts) < _PAIR_LEN:
                continue
            x = _coerce_int(parts[0])
            y = _coerce_int(parts[1])
        else:
            continue
        if x is not None and y is not None:
            return x, y
    x = _first_int(element, ("x", "left"))
    y = _first_int(element, ("y", "top"))
    if x is not None and y is not None:
        return x, y
    return None


def _center_of(bounds: tuple[int, int, int, int]) -> tuple[int, int]:
    left, top, width, height = bounds
    return left + width // 2, top + height // 2


def _element_label(element: dict[str, Any]) -> str:
    name = _clean_text(element.get("name"))
    if name:
        return name
    index = element.get("index")
    if index is not None:
        return f"item {index}"
    return "that element"


class WindowsBackend:
    """ActionBackend that drives Windows through the existing win tool scripts."""

    @staticmethod
    def _ensure_windows() -> None:
        _require_windows()

    def move_pointer(self, x: int, y: int) -> str:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        try:
            data = _run_ps_json(_MOVE_SCRIPT, {"x": px, "y": py}, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not move the pointer: {exc}")
        if data.get("ok") is not True or data.get("moved") is not True:
            _fail(f"Windows refused to move the pointer to {px},{py}.")
        cursor = _as_point(data.get("cursor_x"), data.get("cursor_y"))
        if (
            cursor is None
            or abs(cursor[0] - px) > _CURSOR_TOLERANCE_PX
            or abs(cursor[1] - py) > _CURSOR_TOLERANCE_PX
        ):
            observed = f"{cursor[0]},{cursor[1]}" if cursor is not None else "unreadable"
            _fail(f"Could not confirm the pointer at {px},{py}; it read back as {observed}.")
        return f"Moved the pointer to {px},{py}."

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> str:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        chosen = str(button or "left").strip().lower()
        if chosen not in _BUTTONS:
            _fail(f"{chosen!r} is not one of left, right, middle.")
        raw_count = _int_arg(count, "count")
        if raw_count < 1:
            _fail("Click count must be at least 1.")
        clicks = min(_MAX_CLICKS, raw_count)
        from jarvis.tools.win import input as input_mod  # noqa: PLC0415

        try:
            data = input_mod._send_click(px, py, chosen, clicks)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not click at {px},{py}: {exc}")
        if data.get("ok") is not True:
            reason = str(data.get("token") or data.get("error") or "unknown error")
            _fail(f"Windows refused the click: {reason}")
        if data.get("moved") is not True:
            _fail(f"Windows could not move the pointer to {px},{py} for the click.")
        cursor = _as_point(data.get("cursor_x"), data.get("cursor_y"))
        if (
            cursor is None
            or abs(cursor[0] - px) > _CURSOR_TOLERANCE_PX
            or abs(cursor[1] - py) > _CURSOR_TOLERANCE_PX
        ):
            observed = f"{cursor[0]},{cursor[1]}" if cursor is not None else "unreadable"
            _fail(
                f"Could not confirm the pointer at {px},{py} for the click; "
                f"it read back as {observed}."
            )
        actual = max(1, min(_MAX_CLICKS, _as_int(data.get("clicks"), clicks)))
        if actual > 1:
            return f"Clicked {chosen} at {px},{py} ({actual} clicks)."
        return f"Clicked {chosen} at {px},{py}."

    def double_click(self, x: int, y: int) -> str:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        self.click(px, py, "left", 2)
        return f"Double-clicked at {px},{py}."

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        self._ensure_windows()
        start_x = _int_arg(x1, "x1")
        start_y = _int_arg(y1, "y1")
        end_x = _int_arg(x2, "x2")
        end_y = _int_arg(y2, "y2")
        payload = {"x1": start_x, "y1": start_y, "x2": end_x, "y2": end_y}
        try:
            data = _run_ps_json(_DRAG_SCRIPT, payload, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not drag the pointer: {exc}")
        if data.get("ok") is not True:
            if str(data.get("error") or "") == "move_failed":
                _fail(
                    f"Windows could not move the pointer to {start_x},{start_y} to start the drag."
                )
            _fail("Windows did not complete the drag.")
        cursor = _as_point(data.get("cursor_x"), data.get("cursor_y"))
        if (
            cursor is None
            or abs(cursor[0] - end_x) > _CURSOR_TOLERANCE_PX
            or abs(cursor[1] - end_y) > _CURSOR_TOLERANCE_PX
        ):
            observed = f"{cursor[0]},{cursor[1]}" if cursor is not None else "unreadable"
            _fail(
                f"Windows did not confirm the drag ended at {end_x},{end_y}; "
                f"the pointer read back as {observed}."
            )
        return f"Dragged from {start_x},{start_y} to {end_x},{end_y}."

    def scroll(self, x: int, y: int, dx: int, dy: int) -> str:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        h_delta = max(-_MAX_SCROLL_NOTCHES, min(_MAX_SCROLL_NOTCHES, _int_arg(dx, "dx")))
        v_delta = max(-_MAX_SCROLL_NOTCHES, min(_MAX_SCROLL_NOTCHES, _int_arg(dy, "dy")))
        if h_delta == 0 and v_delta == 0:
            return "Nothing to scroll."
        payload = {"x": px, "y": py, "dx": h_delta, "dy": v_delta}
        try:
            data = _run_ps_json(_SCROLL_SCRIPT, payload, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not scroll: {exc}")
        if data.get("ok") is not True:
            if str(data.get("error") or "") == "move_failed":
                _fail(f"Windows could not move the pointer to {px},{py} before scrolling.")
            _fail("Windows did not accept the scroll request.")
        cursor = _as_point(data.get("cursor_x"), data.get("cursor_y"))
        if (
            cursor is None
            or abs(cursor[0] - px) > _CURSOR_TOLERANCE_PX
            or abs(cursor[1] - py) > _CURSOR_TOLERANCE_PX
        ):
            observed = f"{cursor[0]},{cursor[1]}" if cursor is not None else "unreadable"
            _fail(
                f"Could not confirm the pointer at {px},{py} for the scroll; "
                f"it read back as {observed}."
            )
        return f"Scrolled by {h_delta},{v_delta} at {px},{py}."

    def type_text(self, text: str) -> str:
        self._ensure_windows()
        value = str(text)
        if not value:
            return "No text to type."
        previous = _get_clipboard_text()
        paste_error = ""
        if previous is not None and _set_clipboard(value):
            data: dict[str, Any] = {}
            try:
                data = _send_shortcut("ctrl+v")
            except _BRIDGE_ERRORS as exc:
                paste_error = str(exc)
            finally:
                restored = _restore_clipboard_after_paste(previous)
            if not paste_error and data.get("ok") is True:
                suffix = "" if restored else " The previous clipboard could not be restored."
                return f"Typed {len(value)} characters into the focused window.{suffix}"
            if not paste_error:
                paste_error = str(
                    data.get("token") or data.get("error") or "the paste shortcut was refused"
                )
        elif previous is not None:
            paste_error = "the text could not be placed on the clipboard"
        # Clipboard unavailable (or holding non-text data): type directly instead,
        # leaving the user's clipboard untouched.
        try:
            typed_data = _run_ps_json(_TYPE_TEXT_SCRIPT, {"text": value}, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            detail = paste_error or str(exc)
            _fail(f"Windows could not type the text: {detail}")
        if typed_data.get("ok") is not True:
            detail = paste_error or str(typed_data.get("error") or "direct typing failed")
            _fail(f"Windows could not type the text: {detail}")
        typed_count = _as_int(typed_data.get("typed"), len(value))
        return f"Typed {typed_count} characters into the focused window."

    def press_keys(self, keys: list[str]) -> str:
        self._ensure_windows()
        if not keys:
            _fail("No keys were given to press.")
        tokens = _rewrite_special_keys(keys)
        try:
            data = _send_shortcut("+".join(tokens))
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not press that shortcut: {exc}")
        if data.get("ok") is not True:
            reason = str(data.get("token") or data.get("error") or "unknown error")
            _fail(f"Windows refused the shortcut: {reason}")
        from jarvis.tools.win import input as input_mod  # noqa: PLC0415

        sent = input_mod._as_names(data.get("sent"))
        label = "+".join(sent) if sent else "+".join(tokens)
        return f"Pressed {label}."

    def hold_key(self, key: str) -> str:
        self._ensure_windows()
        canonical = _canonical_key(str(key))
        payload = {"key": canonical, "down": True}
        try:
            data = _run_ps_json(_HOLD_SCRIPT, payload, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not hold {canonical}: {exc}")
        if data.get("ok") is not True:
            _fail(f"Windows refused to hold {canonical}.")
        return f"Holding {canonical}."

    def release_key(self, key: str) -> str:
        self._ensure_windows()
        canonical = _canonical_key(str(key))
        payload = {"key": canonical, "down": False}
        try:
            data = _run_ps_json(_HOLD_SCRIPT, payload, _SCRIPT_TIMEOUT_S)
        except _BRIDGE_ERRORS as exc:
            _fail(f"Windows could not release {canonical}: {exc}")
        if data.get("ok") is not True:
            _fail(f"Windows refused to release {canonical}.")
        return f"Released {canonical}."

    def inspect(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        width = _int_arg(w, "w")
        height = _int_arg(h, "h")
        return _inspect_region(px, py, width, height)

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        self._ensure_windows()
        px = _int_arg(x, "x")
        py = _int_arg(y, "y")
        width = _int_arg(w, "w")
        height = _int_arg(h, "h")
        info = _inspect_region(px, py, width, height, limit=None)
        if info.get("ok") is not True:
            return {**info, "ok": False, "copied": False}
        text = str(info.get("text") or "")
        if not text:
            return {
                **info,
                "ok": False,
                "copied": False,
                "error": "No text was recognized in that region.",
            }
        copied = _set_clipboard(text)
        if not copied:
            return {
                **info,
                "ok": False,
                "copied": False,
                "error": "Could not place the recognized text on the clipboard.",
            }
        return {**info, "ok": True, "copied": True}

    def open_target(self, target: str) -> str:
        self._ensure_windows()
        text = str(target or "").strip()
        if not text:
            _fail("Which target should be opened?")
        if any(char in text for char in ("\x00", "\r", "\n")):
            _fail("The target contains control characters.")
        drive_match = _DRIVE_ROOT_RE.match(text)
        if drive_match is not None:
            text = f"{drive_match.group(1).upper()}:\\"
        else:
            phrase_match = _DRIVE_PHRASE_RE.match(text)
            if phrase_match is not None:
                letter = next((group for group in phrase_match.groups() if group), "")
                if letter:
                    text = f"{letter.upper()}:\\"
        scheme = _unsupported_scheme(text)
        if scheme is not None:
            _fail(f"Opening {scheme}: targets is not allowed.")
        lower = text.lower()
        if any(lower.startswith(f"{allowed}:") for allowed in _URI_SCHEMES):
            return self._open_uri(text)
        path = os.path.expandvars(os.path.expanduser(text))
        if os.path.exists(path):
            return self._open_path(path)
        if _DRIVE_PATH_RE.match(text) or text.startswith("\\\\"):
            _fail(f"{text} does not exist.")
        return _launch_app_by_name(text)

    def _open_uri(self, target: str) -> str:
        try:
            parsed = urlsplit(target)
        except ValueError:
            _fail("That link is not a valid address.")
        scheme = parsed.scheme.lower()
        if scheme not in _URI_SCHEMES:
            _fail("Only http, https and mailto links can be opened.")
        if scheme in {"http", "https"} and not parsed.netloc:
            _fail("That link needs a web address, for example https://example.com.")
        if scheme == "mailto" and not parsed.path.strip():
            _fail("That mailto link has no recipient.")
        if not _open_in_browser(target):
            _fail("The system did not accept that link.")
        return f"Opened {target}."

    def _open_path(self, path: str) -> str:
        try:
            _startfile(path)
        except OSError as exc:
            _fail(f"Could not open {path}: {exc}")
        return f"Opened {path}."

    def focus_element(self, element: dict[str, Any]) -> str:
        self._ensure_windows()
        if not isinstance(element, dict):
            _fail("No element was provided to focus.")
        label = _element_label(element)
        if _clean_text(element.get("name")):
            try:
                data = _uia_focus(element)
            except BackendError:
                point = _element_point(element)
                if point is None:
                    raise
                cx, cy = point
                self.click(cx, cy, "left", 1)
                return f"Focused {label} at {cx},{cy}."
            if data.get("focused") is True:
                focused_label = str(data.get("element") or label)
                return f"Focused {focused_label}."
            point = _element_point(element)
            if point is not None:
                cx, cy = point
                self.click(cx, cy, "left", 1)
                return f"Focused {label} at {cx},{cy}."
            _fail(f"Windows found {label} but refused to focus it.")
        point = _element_point(element)
        if point is None:
            _fail("That element has no name or bounds to focus.")
        cx, cy = point
        self.click(cx, cy, "left", 1)
        return f"Focused {label} at {cx},{cy}."

    def click_element(self, element: dict[str, Any], button: str = "left", count: int = 1) -> str:
        self._ensure_windows()
        if not isinstance(element, dict):
            _fail("No element was provided to click.")
        chosen = str(button or "left").strip().lower()
        if chosen not in _BUTTONS:
            _fail(f"{chosen!r} is not one of left, right, middle.")
        raw_count = _int_arg(count, "count")
        if raw_count < 1:
            _fail("Click count must be at least 1.")
        clicks = min(_MAX_CLICKS, raw_count)
        label = _element_label(element)
        has_selector = bool(_clean_text(element.get("name"))) or element.get("index") is not None
        if chosen == "left" and has_selector:
            data: dict[str, Any] = {}
            try:
                for _ in range(clicks):
                    data = _uia_click(element)
            except BackendError:
                point = _element_point(element)
                if point is None:
                    raise
                cx, cy = point
                self.click(cx, cy, chosen, clicks)
                return f"Clicked {label} at {cx},{cy}."
            clicked = str(data.get("clicked") or label)
            how = str(data.get("how") or "click")
            if clicks > 1:
                return f"Clicked {clicked} {clicks} times ({how})."
            return f"Clicked {clicked} ({how})."
        point = _element_point(element)
        if point is None:
            _fail(f"{label} has no bounds, so a {chosen} click cannot be sent.")
        cx, cy = point
        self.click(cx, cy, chosen, clicks)
        return f"Clicked {label} at {cx},{cy}."

    def type_into_element(self, element: dict[str, Any], text: str) -> str:
        self._ensure_windows()
        if not isinstance(element, dict):
            _fail("No element was provided to type into.")
        value = str(text)
        label = _element_label(element)
        self.focus_element(element)
        if not value:
            return f"Nothing to type into {label}."
        self.type_text(value)
        return f"Typed {len(value)} characters into {label}."

    def list_elements(self) -> list[dict[str, Any]]:
        self._ensure_windows()
        return _list_uia_elements()

    def front_app(self) -> str | None:
        if not _is_windows():
            return None
        return _front_app_title()


class NullBackend:
    """Non-Windows backend: every action fails honestly instead of running."""

    def move_pointer(self, x: int, y: int) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def double_click(self, x: int, y: int) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def scroll(self, x: int, y: int, dx: int, dy: int) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def type_text(self, text: str) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def press_keys(self, keys: list[str]) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def hold_key(self, key: str) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def release_key(self, key: str) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def inspect(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        return {
            "ok": False,
            "error": WINDOWS_ONLY_MESSAGE,
            "text": "",
            "engine": "",
            "chars": 0,
            "region": {"x": x, "y": y, "width": w, "height": h},
        }

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]:
        return {
            "ok": False,
            "copied": False,
            "error": WINDOWS_ONLY_MESSAGE,
            "text": "",
            "engine": "",
            "chars": 0,
            "region": {"x": x, "y": y, "width": w, "height": h},
        }

    def open_target(self, target: str) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def focus_element(self, element: dict[str, Any]) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def click_element(self, element: dict[str, Any], button: str = "left", count: int = 1) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def type_into_element(self, element: dict[str, Any], text: str) -> str:
        _fail(WINDOWS_ONLY_MESSAGE)

    def list_elements(self) -> list[dict[str, Any]]:
        return []

    def front_app(self) -> str | None:
        return None


def build_windows_backend() -> ActionBackend:
    """Return the real Windows backend on Windows, else the honest NullBackend."""
    if _is_windows():
        return WindowsBackend()
    return NullBackend()
