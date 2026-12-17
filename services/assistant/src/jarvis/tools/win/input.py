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
_CODE_CONFIRMATION_REQUIRED = "confirmation_required"

# Modifier aliases a person actually says out loud.
_MODIFIERS: dict[str, str] = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "ctl": "Ctrl",
    "alt": "Alt",
    "option": "Alt",
    "shift": "Shift",
    "win": "Win",
    "windows": "Win",
    "meta": "Win",
    "cmd": "Win",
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
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "page up": "PageUp",
    "page_up": "PageUp",
    "pagedown": "PageDown",
    "page down": "PageDown",
    "page_down": "PageDown",
    "up": "Up",
    "arrowup": "Up",
    "down": "Down",
    "arrowdown": "Down",
    "left": "Left",
    "arrowleft": "Left",
    "right": "Right",
    "arrowright": "Right",
    "printscreen": "PrintScreen",
    "print_screen": "PrintScreen",
    "capslock": "CapsLock",
    "caps_lock": "CapsLock",
    "numlock": "NumLock",
    "num_lock": "NumLock",
    "scrolllock": "ScrollLock",
    "scroll_lock": "ScrollLock",
    "pause": "Pause",
    "menu": "Menu",
    "apps": "Menu",
}

# Extra limits for the pointer/keyboard helper bridges.
_MAX_SCROLL_NOTCHES = 20
_MAX_DRAG_STEPS = 40
_MAX_TYPE_CHARS = 4000

# Single letters and digits are keys too; not a lookup table, a range check.
_SINGLE_LETTER = re.compile(r"[a-z]")
_SINGLE_DIGIT = re.compile(r"[0-9]")
_FUNCTION_KEY = re.compile(r"f([1-9]|1[0-9]|2[0-4])")


# ── fixed PowerShell scripts (never model-provided code) ────────────────


# The virtual desktop, so a click can be checked against real screen bounds.
# GetSystemMetrics with the virtual-screen indices avoids loading WinForms (and
# keeps this script usable in PowerShell editions that do not ship it).
_SCREEN_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisScreen',
  '{',
  '    [DllImport("user32.dll")]',
  '    private static extern int GetSystemMetrics(int index);',
  '    public static int[] Bounds()',
  '    {',
  '        int left = GetSystemMetrics(76);',
  '        int top = GetSystemMetrics(77);',
  '        int width = GetSystemMetrics(78);',
  '        int height = GetSystemMetrics(79);',
  '        return new int[] { left, top, width, height };',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src

$b = [JarvisScreen]::Bounds()
if ($b[2] -le 0 -or $b[3] -le 0) {
  [pscustomobject]@{
    left = 0; top = 0; width = 0; height = 0; right = -1; bottom = -1
  } | ConvertTo-Json -Compress
  exit 0
}
[pscustomobject]@{
  left = $b[0];
  top = $b[1];
  width = $b[2];
  height = $b[3];
  right = $b[0] + $b[2] - 1;
  bottom = $b[1] + $b[3] - 1
} | ConvertTo-Json -Compress
"""

# SendInput + MapVirtualKey. SendKeys is deliberately not used: it cannot
# express Win-key combinations reliably and it treats {} + ^ % as control
# characters, so a model-supplied "shortcut" would become script syntax.
# SendInput is also checked: a blocked injection (for example an elevated
# window has focus) returns 0, and that is reported honestly instead of
# pretending the shortcut was sent.
_KEYS_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisKeys',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct KEYBDINPUT',
  '    {',
  '        public ushort wVk;',
  '        public ushort wScan;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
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
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    public static bool Down(int vk) { return Send(vk, false); }',
  '    public static bool Up(int vk) { return Send(vk, true); }',
  '    private static bool Send(int vk, bool up)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 1u;',
  '        input.u.ki.wVk = (ushort)vk;',
  '        input.u.ki.wScan = (ushort)MapVirtualKey((uint)vk, 0u);',
  '        uint flags = IsExtended(vk) ? 0x0001u : 0u;',
  '        if (up) { flags |= 0x0002u; }',
  '        input.u.ki.dwFlags = flags;',
  '        input.u.ki.time = 0u;',
  '        input.u.ki.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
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
$combo = ([string]$payload.keys).ToLowerInvariant()
$repeat = 1
if ($null -ne $payload.repeat) { $repeat = [int]$payload.repeat }
if ($repeat -lt 1) { $repeat = 1 }
if ($repeat -gt 20) { $repeat = 20 }

$modifiers = @{
  'ctrl' = @{ name = 'Ctrl'; vk = 0x11 }
  'control' = @{ name = 'Ctrl'; vk = 0x11 }
  'ctl' = @{ name = 'Ctrl'; vk = 0x11 }
  'alt' = @{ name = 'Alt'; vk = 0x12 }
  'option' = @{ name = 'Alt'; vk = 0x12 }
  'shift' = @{ name = 'Shift'; vk = 0x10 }
  'win' = @{ name = 'Win'; vk = 0x5B }
  'windows' = @{ name = 'Win'; vk = 0x5B }
  'meta' = @{ name = 'Win'; vk = 0x5B }
  'cmd' = @{ name = 'Win'; vk = 0x5B }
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
  'ins' = @{ name = 'Insert'; vk = 0x2D }
  'home' = @{ name = 'Home'; vk = 0x24 }
  'end' = @{ name = 'End'; vk = 0x23 }
  'pageup' = @{ name = 'PageUp'; vk = 0x21 }
  'page up' = @{ name = 'PageUp'; vk = 0x21 }
  'page_up' = @{ name = 'PageUp'; vk = 0x21 }
  'pagedown' = @{ name = 'PageDown'; vk = 0x22 }
  'page down' = @{ name = 'PageDown'; vk = 0x22 }
  'page_down' = @{ name = 'PageDown'; vk = 0x22 }
  'up' = @{ name = 'Up'; vk = 0x26 }
  'arrowup' = @{ name = 'Up'; vk = 0x26 }
  'down' = @{ name = 'Down'; vk = 0x28 }
  'arrowdown' = @{ name = 'Down'; vk = 0x28 }
  'left' = @{ name = 'Left'; vk = 0x25 }
  'arrowleft' = @{ name = 'Left'; vk = 0x25 }
  'right' = @{ name = 'Right'; vk = 0x27 }
  'arrowright' = @{ name = 'Right'; vk = 0x27 }
  'printscreen' = @{ name = 'PrintScreen'; vk = 0x2C }
  'print_screen' = @{ name = 'PrintScreen'; vk = 0x2C }
  'capslock' = @{ name = 'CapsLock'; vk = 0x14 }
  'caps_lock' = @{ name = 'CapsLock'; vk = 0x14 }
  'numlock' = @{ name = 'NumLock'; vk = 0x90 }
  'num_lock' = @{ name = 'NumLock'; vk = 0x90 }
  'scrolllock' = @{ name = 'ScrollLock'; vk = 0x91 }
  'scroll_lock' = @{ name = 'ScrollLock'; vk = 0x91 }
  'pause' = @{ name = 'Pause'; vk = 0x13 }
  'menu' = @{ name = 'Menu'; vk = 0x5D }
  'apps' = @{ name = 'Menu'; vk = 0x5D }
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

$pressedMods = New-Object System.Collections.Generic.List[int]
$blocked = $false
$blockedToken = ''
$completed = 0
$keyIsDown = $false

for ($mi = 0; $mi -lt $modVks.Count; $mi++) {
  if ([JarvisKeys]::Down([int]$modVks[$mi])) {
    $pressedMods.Add([int]$modVks[$mi])
  } else {
    $blocked = $true
    $blockedToken = [string]$modNames[$mi]
    break
  }
}
if (-not $blocked) {
  for ($i = 0; $i -lt $repeat; $i++) {
    if (-not ([JarvisKeys]::Down($keyVk))) {
      $blocked = $true
      $blockedToken = [string]$keyInfo.name
      break
    }
    $keyIsDown = $true
    if (-not ([JarvisKeys]::Up($keyVk))) {
      $blocked = $true
      $blockedToken = [string]$keyInfo.name
      break
    }
    $keyIsDown = $false
    $completed += 1
    if ($i -lt ($repeat - 1)) { Start-Sleep -Milliseconds 40 }
  }
}
if ($keyIsDown) { [void][JarvisKeys]::Up($keyVk) }
for ($i = $pressedMods.Count - 1; $i -ge 0; $i--) {
  [void][JarvisKeys]::Up([int]$pressedMods[$i])
}

if ($blocked) {
  [pscustomobject]@{
    ok = $false;
    error = 'input_blocked';
    token = $blockedToken;
    count = $completed;
    repeat = $repeat
  } | ConvertTo-Json -Compress
  exit 0
}

[pscustomobject]@{
  ok = $true;
  sent = $sentNames;
  repeat = $repeat;
  count = $completed
} | ConvertTo-Json -Compress
"""

# SetCursorPos + SendInput mouse flags, then GetCursorPos so the caller can
# check where the pointer really ended up. SendInput reports whether Windows
# actually injected the events; a blocked click is an honest failure, not a
# silent no-op that still claims success.
_CLICK_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisClick',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct Point { public int X; public int Y; }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Explicit)]',
  '    private struct INPUTUNION',
  '    {',
  '        [FieldOffset(0)] public MOUSEINPUT mi;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct INPUT',
  '    {',
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    private static bool Send(uint flags)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 0u;',
  '        input.u.mi.dx = 0;',
  '        input.u.mi.dy = 0;',
  '        input.u.mi.mouseData = 0u;',
  '        input.u.mi.dwFlags = flags;',
  '        input.u.mi.time = 0u;',
  '        input.u.mi.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
  '    }',
  '    public static bool Click(uint down, uint up)',
  '    {',
  '        bool pressed = Send(down);',
  '        bool released = Send(up);',
  '        return pressed && released;',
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
if (-not $moved) {
  $pos = [JarvisClick]::Cursor()
  [pscustomobject]@{
    ok = $false;
    error = 'move_failed';
    token = "$x,$y";
    moved = $false;
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}

Start-Sleep -Milliseconds 20
$sent = 0
$delivered = $true
for ($i = 0; $i -lt $clicks; $i++) {
  if (-not ([JarvisClick]::Click([uint32]$pair.down, [uint32]$pair.up))) {
    $delivered = $false
    break
  }
  $sent += 1
  if ($i -lt ($clicks - 1)) { Start-Sleep -Milliseconds 60 }
}

$pos = [JarvisClick]::Cursor()
if (-not $delivered) {
  [pscustomobject]@{
    ok = $false;
    error = 'input_blocked';
    token = $button;
    moved = $true;
    clicks = $sent;
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}

[pscustomobject]@{
  ok = $true;
  moved = $true;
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


# ── extra pointer / keyboard helper scripts (fixed, stdin JSON) ───────


_MOVE_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisMove',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct Point { public int X; public int Y; }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool GetCursorPos(out Point point);',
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
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$x = [int]$payload.x
$y = [int]$payload.y
$moved = [JarvisMove]::Move($x, $y)
$pos = [JarvisMove]::Cursor()
[pscustomobject]@{
  ok = [bool]$moved;
  moved = [bool]$moved;
  error = if ($moved) { $null } else { 'move_failed' };
  x = $x;
  y = $y;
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
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Explicit)]',
  '    private struct INPUTUNION',
  '    {',
  '        [FieldOffset(0)] public MOUSEINPUT mi;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct INPUT',
  '    {',
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    public static bool Send(uint flags)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 0u;',
  '        input.u.mi.dx = 0;',
  '        input.u.mi.dy = 0;',
  '        input.u.mi.mouseData = 0u;',
  '        input.u.mi.dwFlags = flags;',
  '        input.u.mi.time = 0u;',
  '        input.u.mi.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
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
$x1 = [int]$payload.x1
$y1 = [int]$payload.y1
$x2 = [int]$payload.x2
$y2 = [int]$payload.y2
$button = ([string]$payload.button).ToLowerInvariant()
$steps = 12
if ($null -ne $payload.steps) { $steps = [int]$payload.steps }
if ($steps -lt 1) { $steps = 1 }
if ($steps -gt 40) { $steps = 40 }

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

if (-not ([JarvisDrag]::Move($x1, $y1))) {
  [pscustomobject]@{
    ok = $false; error = 'move_failed'; token = "$x1,$y1"; button = $button
  } | ConvertTo-Json -Compress
  exit 0
}
Start-Sleep -Milliseconds 40
if (-not ([JarvisDrag]::Send([uint32]$pair.down))) {
  $pos = [JarvisDrag]::Cursor()
  [pscustomobject]@{
    ok = $false;
    error = 'input_blocked';
    token = $button;
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}

$moveFailed = $false
$released = $true
try {
  for ($step = 1; $step -le $steps; $step++) {
    $nx = [int]($x1 + ($x2 - $x1) * $step / $steps)
    $ny = [int]($y1 + ($y2 - $y1) * $step / $steps)
    if (-not ([JarvisDrag]::Move($nx, $ny))) {
      $moveFailed = $true
      break
    }
    Start-Sleep -Milliseconds 15
  }
}
finally {
  $released = [JarvisDrag]::Send([uint32]$pair.up)
}

$pos = [JarvisDrag]::Cursor()
if (-not $released) {
  [pscustomobject]@{
    ok = $false;
    error = 'input_blocked';
    token = $button;
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}
if ($moveFailed) {
  [pscustomobject]@{
    ok = $false;
    error = 'move_failed';
    token = "$x1,$y1->$x2,$y2";
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}
[pscustomobject]@{
  ok = $true;
  button = $button;
  steps = $steps;
  x1 = $x1;
  y1 = $y1;
  x2 = $x2;
  y2 = $y2;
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
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Explicit)]',
  '    private struct INPUTUNION',
  '    {',
  '        [FieldOffset(0)] public MOUSEINPUT mi;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct INPUT',
  '    {',
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool SetCursorPos(int x, int y);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern bool GetCursorPos(out Point point);',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    public static bool Move(int x, int y) { return SetCursorPos(x, y); }',
  '    private static bool Wheel(uint flags, int delta)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 0u;',
  '        input.u.mi.dx = 0;',
  '        input.u.mi.dy = 0;',
  '        input.u.mi.mouseData = unchecked((uint)delta);',
  '        input.u.mi.dwFlags = flags;',
  '        input.u.mi.time = 0u;',
  '        input.u.mi.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
  '    }',
  '    public static bool VScroll(int delta) { return Wheel(0x0800u, delta); }',
  '    public static bool HScroll(int delta) { return Wheel(0x1000u, delta); }',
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
$dx = [int]$payload.dx
$dy = [int]$payload.dy
if ($dx -gt 20) { $dx = 20 } elseif ($dx -lt -20) { $dx = -20 }
if ($dy -gt 20) { $dy = 20 } elseif ($dy -lt -20) { $dy = -20 }
if (-not ([JarvisScroll]::Move($x, $y))) {
  [pscustomobject]@{ ok = $false; error = 'move_failed'; token = "$x,$y" } |
    ConvertTo-Json -Compress
  exit 0
}
$delivered = $true
if ($dy -ne 0) {
  if (-not ([JarvisScroll]::VScroll(-120 * $dy))) { $delivered = $false }
}
if ($delivered -and ($dx -ne 0)) {
  if (-not ([JarvisScroll]::HScroll(120 * $dx))) { $delivered = $false }
}
$pos = [JarvisScroll]::Cursor()
if (-not $delivered) {
  [pscustomobject]@{
    ok = $false;
    error = 'input_blocked';
    token = "$dx,$dy";
    x = $x;
    y = $y;
    dx = $dx;
    dy = $dy;
    cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
    cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
  } | ConvertTo-Json -Compress
  exit 0
}
[pscustomobject]@{
  ok = $true;
  x = $x;
  y = $y;
  dx = $dx;
  dy = $dy;
  cursor_x = if ($pos.Length -eq 2) { $pos[0] } else { $null };
  cursor_y = if ($pos.Length -eq 2) { $pos[1] } else { $null }
} | ConvertTo-Json -Compress
"""


_KEY_EVENT_SCRIPT = """
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisKeyEvent',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct KEYBDINPUT',
  '    {',
  '        public ushort wVk;',
  '        public ushort wScan;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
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
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    public static bool Down(int vk) { return Send(vk, false); }',
  '    public static bool Up(int vk) { return Send(vk, true); }',
  '    private static bool Send(int vk, bool up)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 1u;',
  '        input.u.ki.wVk = (ushort)vk;',
  '        input.u.ki.wScan = (ushort)MapVirtualKey((uint)vk, 0u);',
  '        uint flags = IsExtended(vk) ? 0x0001u : 0u;',
  '        if (up) { flags |= 0x0002u; }',
  '        input.u.ki.dwFlags = flags;',
  '        input.u.ki.time = 0u;',
  '        input.u.ki.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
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
$down = [bool]$payload.down
$token = $keyName.Trim().ToLowerInvariant()

$modifiers = @{
  'ctrl' = 0x11
  'control' = 0x11
  'ctl' = 0x11
  'alt' = 0x12
  'option' = 0x12
  'shift' = 0x10
  'win' = 0x5B
  'windows' = 0x5B
  'meta' = 0x5B
  'cmd' = 0x5B
}
$named = @{
  'enter' = 0x0D
  'return' = 0x0D
  'escape' = 0x1B
  'esc' = 0x1B
  'tab' = 0x09
  'space' = 0x20
  'backspace' = 0x08
  'delete' = 0x2E
  'del' = 0x2E
  'insert' = 0x2D
  'ins' = 0x2D
  'home' = 0x24
  'end' = 0x23
  'pageup' = 0x21
  'page up' = 0x21
  'page_up' = 0x21
  'pagedown' = 0x22
  'page down' = 0x22
  'page_down' = 0x22
  'up' = 0x26
  'arrowup' = 0x26
  'down' = 0x28
  'arrowdown' = 0x28
  'left' = 0x25
  'arrowleft' = 0x25
  'right' = 0x27
  'arrowright' = 0x27
  'printscreen' = 0x2C
  'print_screen' = 0x2C
  'capslock' = 0x14
  'caps_lock' = 0x14
  'numlock' = 0x90
  'num_lock' = 0x90
  'scrolllock' = 0x91
  'scroll_lock' = 0x91
  'pause' = 0x13
  'menu' = 0x5D
  'apps' = 0x5D
}

$vk = -1
if ($modifiers.ContainsKey($token)) {
  $vk = [int]$modifiers[$token]
} elseif ($named.ContainsKey($token)) {
  $vk = [int]$named[$token]
} elseif ($token -match '^[a-z]$') {
  $vk = [int][char]$token.ToUpperInvariant()
} elseif ($token -match '^[0-9]$') {
  $vk = [int][char]$token
} elseif ($token -match '^f([1-9]|1[0-9]|2[0-4])$') {
  $vk = 0x70 + [int]$Matches[1] - 1
}
if ($vk -lt 0) {
  [pscustomobject]@{ ok = $false; error = 'unsupported_key'; token = $keyName } |
    ConvertTo-Json -Compress
  exit 0
}

$sent = $false
if ($down) {
  $sent = [JarvisKeyEvent]::Down($vk)
} else {
  $sent = [JarvisKeyEvent]::Up($vk)
}
if (-not $sent) {
  [pscustomobject]@{ ok = $false; error = 'input_blocked'; token = $keyName } |
    ConvertTo-Json -Compress
  exit 0
}
[pscustomobject]@{ ok = $true; key = $keyName; down = $down } |
  ConvertTo-Json -Compress
"""


_TYPE_SCRIPT = r"""
$src = @(
  'using System;',
  'using System.Runtime.InteropServices;',
  'public static class JarvisType',
  '{',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct MOUSEINPUT',
  '    {',
  '        public int dx;',
  '        public int dy;',
  '        public uint mouseData;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
  '    }',
  '    [StructLayout(LayoutKind.Sequential)]',
  '    private struct KEYBDINPUT',
  '    {',
  '        public ushort wVk;',
  '        public ushort wScan;',
  '        public uint dwFlags;',
  '        public uint time;',
  '        public IntPtr dwExtraInfo;',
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
  '        public uint type;',
  '        public INPUTUNION u;',
  '    }',
  '    [DllImport("user32.dll", SetLastError = true)]',
  '    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);',
  '    [DllImport("user32.dll")]',
  '    private static extern uint MapVirtualKey(uint code, uint mapType);',
  '    private static bool Send(ushort vk, ushort scan, uint flags)',
  '    {',
  '        INPUT input = new INPUT();',
  '        input.type = 1u;',
  '        input.u.ki.wVk = vk;',
  '        input.u.ki.wScan = scan;',
  '        input.u.ki.dwFlags = flags;',
  '        input.u.ki.time = 0u;',
  '        input.u.ki.dwExtraInfo = IntPtr.Zero;',
  '        INPUT[] inputs = new INPUT[] { input };',
  '        return SendInput(1u, inputs, Marshal.SizeOf(typeof(INPUT))) == 1u;',
  '    }',
  '    private static bool PressKey(int vk)',
  '    {',
  '        ushort scan = (ushort)MapVirtualKey((uint)vk, 0u);',
  '        return Send((ushort)vk, scan, 0u) && Send((ushort)vk, scan, 0x0002u);',
  '    }',
  '    private static bool SendUnicode(char ch)',
  '    {',
  '        return Send(0, (ushort)ch, 0x0004u) &&',
  '            Send(0, (ushort)ch, 0x0006u);',
  '    }',
  '    public static int Type(string text)',
  '    {',
  '        int count = 0;',
  '        for (int i = 0; i < text.Length; i++)',
  '        {',
  '            char ch = text[i];',
  '            if (ch == ''\r'')',
  '            {',
  '                if (i + 1 < text.Length && text[i + 1] == ''\n'') { continue; }',
  '                if (!PressKey(0x0D)) { return -1; }',
  '            }',
  '            else if (ch == ''\n'')',
  '            {',
  '                if (!PressKey(0x0D)) { return -1; }',
  '            }',
  '            else if (ch == ''\t'')',
  '            {',
  '                if (!PressKey(0x09)) { return -1; }',
  '            }',
  '            else',
  '            {',
  '                if (!SendUnicode(ch)) { return -1; }',
  '            }',
  '            count++;',
  '        }',
  '        return count;',
  '    }',
  '}'
) -join [Environment]::NewLine
Add-Type -TypeDefinition $src

$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$text = [string]$payload.text
if ($text.Length -gt 4000) {
  [pscustomobject]@{ ok = $false; error = 'text_too_long'; token = [string]$text.Length } |
    ConvertTo-Json -Compress
  exit 0
}
$typed = [JarvisType]::Type($text)
if ($typed -lt 0) {
  [pscustomobject]@{ ok = $false; error = 'input_blocked'; token = 'text' } |
    ConvertTo-Json -Compress
  exit 0
}
[pscustomobject]@{ ok = $true; typed = $typed; chars = $text.Length } |
  ConvertTo-Json -Compress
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


_SHORTCUT_CONFIRMATION_RULES: tuple[tuple[frozenset[str], str, str], ...] = (
    (
        frozenset({"Alt"}),
        "F4",
        "Alt+F4 closes the active window or opens shutdown",
    ),
    (
        frozenset({"Ctrl", "Alt"}),
        "Delete",
        "Ctrl+Alt+Delete is the secure-attention system shortcut",
    ),
    (
        frozenset({"Ctrl", "Shift"}),
        "Escape",
        "Ctrl+Shift+Esc opens Task Manager",
    ),
    (
        frozenset({"Ctrl", "Alt"}),
        "Escape",
        "Ctrl+Alt+Esc is a system-level shortcut",
    ),
    (frozenset({"Win"}), "L", "Win+L locks the workstation"),
    (
        frozenset({"Win"}),
        "R",
        "Win+R opens the Run dialog for arbitrary commands",
    ),
    (frozenset({"Win"}), "X", "Win+X opens the system power-user menu"),
    (frozenset({"Win"}), "U", "Win+U opens accessibility system settings"),
)


def _shortcut_confirmation_reason(modifiers: list[str], key: str) -> str | None:
    """Why a system-level shortcut needs explicit confirmation, or None.

    The direct ``press_keys`` tool is auto-allowed, so it must not silently
    fire shortcuts that close apps, open command/system surfaces, lock the
    session, or reach Task Manager / secure attention. Confirmed ``act``
    scripts go through the backend's shortcut bridge directly and are
    unaffected by this gate.
    """
    mods = frozenset(modifiers)
    for required, target_key, reason in _SHORTCUT_CONFIRMATION_RULES:
        if key == target_key and required <= mods:
            return reason
    if key == "B" and frozenset({"Win", "Ctrl", "Shift"}) <= mods:
        return "Win+Ctrl+Shift+B resets the graphics driver"
    return None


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
    if isinstance(value, float):
        if not value.is_integer():
            return None
        return int(value)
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


def _send_move(x: int, y: int) -> dict[str, Any]:
    return _ps_json(_MOVE_SCRIPT, payload={"x": int(x), "y": int(y)}, timeout=_SCRIPT_TIMEOUT_S)


def _send_drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: str = "left",
    steps: int = 12,
) -> dict[str, Any]:
    chosen = str(button or "left").strip().lower()
    clamped_steps = _clamp_int(steps, low=1, high=_MAX_DRAG_STEPS, default=12)
    return _ps_json(
        _DRAG_SCRIPT,
        payload={
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "button": chosen,
            "steps": clamped_steps,
        },
        timeout=_SCRIPT_TIMEOUT_S,
    )


def _send_scroll(x: int, y: int, dx: int, dy: int) -> dict[str, Any]:
    h_notches = _clamp_int(dx, low=-_MAX_SCROLL_NOTCHES, high=_MAX_SCROLL_NOTCHES, default=0)
    v_notches = _clamp_int(dy, low=-_MAX_SCROLL_NOTCHES, high=_MAX_SCROLL_NOTCHES, default=0)
    return _ps_json(
        _SCROLL_SCRIPT,
        payload={"x": int(x), "y": int(y), "dx": h_notches, "dy": v_notches},
        timeout=_SCRIPT_TIMEOUT_S,
    )


def _canonical_key_name(key: str) -> str:
    """Resolve one key or modifier name to its canonical name, or raise."""
    token = str(key or "").strip().lower()
    if not token:
        raise _KeyRejectedError(_CODE_UNSUPPORTED_KEY, token)
    if token in _MODIFIERS:
        return _MODIFIERS[token]
    resolved = _resolve_key(token)
    if resolved is None:
        raise _KeyRejectedError(_CODE_UNSUPPORTED_KEY, token)
    return resolved


def _send_key_event(key: str, *, down: bool) -> dict[str, Any]:
    canonical = _canonical_key_name(key)
    return _ps_json(
        _KEY_EVENT_SCRIPT,
        payload={"key": canonical, "down": bool(down)},
        timeout=_SCRIPT_TIMEOUT_S,
    )


def _send_key_down(key: str) -> dict[str, Any]:
    return _send_key_event(key, down=True)


def _send_key_up(key: str) -> dict[str, Any]:
    return _send_key_event(key, down=False)


def _send_text(text: str) -> dict[str, Any]:
    value = str(text)
    if not value:
        return {"ok": True, "typed": 0, "chars": 0}
    if len(value) > _MAX_TYPE_CHARS:
        return {"ok": False, "error": "text_too_long", "token": str(len(value))}
    return _ps_json(_TYPE_SCRIPT, payload={"text": value}, timeout=_SCRIPT_TIMEOUT_S)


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
        raw_keys = args.get("keys")
        if isinstance(raw_keys, (list, tuple)):
            combo_text = "+".join(str(part).strip() for part in raw_keys if str(part).strip())
        elif raw_keys is None:
            combo_text = ""
        else:
            combo_text = str(raw_keys).strip()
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
        reason = _shortcut_confirmation_reason(modifiers, key)
        if reason is not None:
            label = "+".join([*modifiers, key])
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="ask",
                error_code=_CODE_CONFIRMATION_REQUIRED,
                message=(
                    f"{label} is a system-level shortcut ({reason}); direct press_keys "
                    "does not run it silently. Use the act tool's confirmation flow or "
                    "an explicitly approved path."
                ),
            )
        return self._send_shortcut(tool_id, modifiers, key, repeat, start)

    def _send_shortcut(
        self,
        tool_id: str,
        modifiers: list[str],
        key: str,
        repeat: int,
        start: float,
    ) -> ToolResult:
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
            if code in {_CODE_UNSUPPORTED_KEY, _CODE_INVALID_COMBINATION}:
                verdict: ToolVerdict = "ask"
                message_text = f"The keyboard script refused {token!r} too; nothing was sent."
            elif code == "input_blocked":
                verdict = "failed"
                message_text = (
                    f"Windows blocked injecting {token!r} (an elevated window may be in "
                    "front); the shortcut was not delivered."
                )
            else:
                verdict = "failed"
                message_text = f"The keyboard script failed for {token!r}: {code}."
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict=verdict,
                error_code=code,
                message=message_text,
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
    """Level 2: click one validated point on the virtual desktop."""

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
            if code == "input_blocked":
                message = (
                    "Windows blocked injecting the mouse click (an elevated window may be "
                    "in front); the click was not delivered."
                )
            elif code == "move_failed":
                message = f"Windows could not move the pointer to {x},{y}; nothing was clicked."
            else:
                message = f"the click script refused this click: {data.get('token') or code}"
            return _build(
                tool_id,
                start=start,
                ok=False,
                verdict="failed",
                error_code=code,
                message=message,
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
                    "ctrl+s, ctrl+c, alt+tab, win+d, enter or f5. Dangerous system "
                    "shortcuts (Alt+F4, Win+L/R/X, Ctrl+Shift+Esc, Ctrl+Alt+Delete) "
                    "are refused here; use the act tool's confirmation flow instead. "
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
                risk_level=RiskLevel.LEVEL_2,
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
