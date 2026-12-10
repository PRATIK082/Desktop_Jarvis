"""Arrange windows and inspect monitors on a Windows desktop.

The registry already answers "what is open" (``list_windows``) and "bring that
forward" (``focus_window``). This module adds the arranging half of a person's
day: snap two apps side by side, throw a window at the other monitor, maximise,
minimise, put it back.

Model text never becomes code. Every tool is one fixed PowerShell program, and
the window title travels as JSON on stdin, so a title containing a quote or a
semicolon is still only ever a string.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError, run_powershell_json

_IS_WINDOWS = os.name == "nt"

# DPI rounding and window frames can be a pixel off; 2 px is tight enough that
# a window which did not move still fails the check.
_RECT_TOLERANCE_PX = 2

_ACTIONS = (
    "maximize",
    "minimize",
    "restore",
    "left",
    "right",
    "top_left",
    "top_right",
    "center",
    "monitor",
)
_POSITION_ACTIONS = frozenset({"left", "right", "top_left", "top_right", "center", "monitor"})

# "The other screen" is not a number, so the script resolves it at run time to
# the monitor after the one the window currently sits on.
_MONITOR_OTHER = -2

_ACTION_PHRASES = {
    "maximize": "maximised",
    "minimize": "minimised",
    "restore": "restored",
    "left": "snapped to the left half",
    "right": "snapped to the right half",
    "top_left": "snapped to the top left quarter",
    "top_right": "snapped to the top right quarter",
    "center": "centred",
    "monitor": "moved to the requested monitor",
}

_MONITORS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$screens = [System.Windows.Forms.Screen]::AllScreens
$monitors = @()
for ($i = 0; $i -lt $screens.Count; $i++) {
    $screen = $screens[$i]
    $bounds = $screen.Bounds
    $work = $screen.WorkingArea
    $monitors += [ordered]@{
        index = $i
        device = $screen.DeviceName
        primary = [bool]$screen.Primary
        bounds = [ordered]@{
            x = $bounds.X
            y = $bounds.Y
            width = $bounds.Width
            height = $bounds.Height
        }
        working_area = [ordered]@{
            x = $work.X
            y = $work.Y
            width = $work.Width
            height = $work.Height
        }
    }
}
[ordered]@{
    monitors = $monitors
    count = $screens.Count
} | ConvertTo-Json -Compress -Depth 5
"""

# One C# block shared by arranging and listing: user32 is the only way to read
# the real window rectangle or move a window that the app itself did not size.
_ADD_TYPE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
if (-not ('JarvisWindowApi' -as [type])) {
Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public class JarvisWindowApi
{
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct MONITORINFO
    {
        public int cbSize;
        public RECT rcMonitor;
        public RECT rcWork;
        public uint dwFlags;
    }

    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool IsZoomed(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder text, int count);

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);

    [DllImport("user32.dll")]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr insertAfter,
        int x, int y, int cx, int cy, uint flags);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int cmdShow);

    [DllImport("user32.dll")]
    public static extern IntPtr MonitorFromWindow(IntPtr hWnd, uint flags);

    [DllImport("user32.dll")]
    public static extern bool GetMonitorInfo(IntPtr monitor, ref MONITORINFO info);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    public static string TitleOf(IntPtr hWnd)
    {
        StringBuilder buffer = new StringBuilder(1024);
        GetWindowTextW(hWnd, buffer, buffer.Capacity);
        return buffer.ToString();
    }

    public static IntPtr FindForeground()
    {
        IntPtr hWnd = GetForegroundWindow();
        if (hWnd == IntPtr.Zero) { return IntPtr.Zero; }
        if (TitleOf(hWnd).Length == 0) { return IntPtr.Zero; }
        return hWnd;
    }

    public static IntPtr FindByTitle(string query)
    {
        IntPtr found = IntPtr.Zero;
        string needle = (query ?? string.Empty).ToLowerInvariant();
        if (needle.Length == 0) { return IntPtr.Zero; }
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
        {
            if (!IsWindowVisible(hWnd)) { return true; }
            string title = TitleOf(hWnd);
            if (title.Length > 0 && title.ToLowerInvariant().Contains(needle))
            {
                found = hWnd;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    public static IntPtr[] VisibleWindows()
    {
        List<IntPtr> handles = new List<IntPtr>();
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
        {
            if (IsWindowVisible(hWnd) && TitleOf(hWnd).Length > 0)
            {
                handles.Add(hWnd);
            }
            return true;
        }, IntPtr.Zero);
        return handles.ToArray();
    }
}
"@
}
"""

_PS_HELPERS = r"""
function Get-JarvisRect([IntPtr]$handle) {
    $rect = New-Object -TypeName 'JarvisWindowApi+RECT'
    [void][JarvisWindowApi]::GetWindowRect($handle, [ref]$rect)
    return [ordered]@{
        x = $rect.Left
        y = $rect.Top
        width = $rect.Right - $rect.Left
        height = $rect.Bottom - $rect.Top
    }
}

function Get-JarvisWorkArea([IntPtr]$handle) {
    $info = New-Object -TypeName 'JarvisWindowApi+MONITORINFO'
    $info.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf($info)
    # MONITOR_DEFAULTTONEAREST: the monitor the window actually lives on.
    $monitorHandle = [JarvisWindowApi]::MonitorFromWindow($handle, 2)
    if ([JarvisWindowApi]::GetMonitorInfo($monitorHandle, [ref]$info)) {
        return [ordered]@{
            x = $info.rcWork.Left
            y = $info.rcWork.Top
            width = $info.rcWork.Right - $info.rcWork.Left
            height = $info.rcWork.Bottom - $info.rcWork.Top
        }
    }
    $area = [System.Windows.Forms.Screen]::FromHandle($handle).WorkingArea
    return [ordered]@{
        x = $area.X
        y = $area.Y
        width = $area.Width
        height = $area.Height
    }
}
"""

_ARRANGE_SCRIPT = (
    _ADD_TYPE_SCRIPT
    + _PS_HELPERS
    + r"""
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$query = [string]$payload.title
$action = [string]$payload.action
$monitorIndex = [int]$payload.monitor

# No title means "the window the user is looking at": a spoken "move this to
# the other screen" has no name to say, and asking for one made the assistant
# reply "which window?" instead of moving it.
if ($query.Length -gt 0) {
    $handle = [JarvisWindowApi]::FindByTitle($query)
} else {
    $handle = [JarvisWindowApi]::FindForeground()
}
if ($handle -eq [IntPtr]::Zero) {
    [ordered]@{ found = $false } | ConvertTo-Json -Compress -Depth 4
    return
}

$before = Get-JarvisRect $handle
$work = Get-JarvisWorkArea $handle
$screens = [System.Windows.Forms.Screen]::AllScreens
$expected = $null
$applied = $false
$error = ''

if ($action -eq 'maximize') {
    [void][JarvisWindowApi]::ShowWindow($handle, 3)
    $expected = $work
    $applied = $true
} elseif ($action -eq 'minimize') {
    [void][JarvisWindowApi]::ShowWindow($handle, 6)
    $applied = $true
} elseif ($action -eq 'restore') {
    [void][JarvisWindowApi]::ShowWindow($handle, 9)
    $expected = $before
    $applied = $true
} else {
    # A maximised window ignores SetWindowPos until it is restored first.
    [void][JarvisWindowApi]::ShowWindow($handle, 9)
    $halfWidth = [int][Math]::Floor($work.width / 2)
    $halfHeight = [int][Math]::Floor($work.height / 2)
    switch ($action) {
        'left' {
            $expected = [ordered]@{
                x = $work.x
                y = $work.y
                width = $halfWidth
                height = $work.height
            }
        }
        'right' {
            $expected = [ordered]@{
                x = $work.x + $halfWidth
                y = $work.y
                width = $work.width - $halfWidth
                height = $work.height
            }
        }
        'top_left' {
            $expected = [ordered]@{
                x = $work.x
                y = $work.y
                width = $halfWidth
                height = $halfHeight
            }
        }
        'top_right' {
            $expected = [ordered]@{
                x = $work.x + $halfWidth
                y = $work.y
                width = $work.width - $halfWidth
                height = $halfHeight
            }
        }
        'center' {
            $width = [Math]::Min([int]$before.width, [int]$work.width)
            $height = [Math]::Min([int]$before.height, [int]$work.height)
            $expected = [ordered]@{
                x = [int]($work.x + [Math]::Floor(($work.width - $width) / 2))
                y = [int]($work.y + [Math]::Floor(($work.height - $height) / 2))
                width = $width
                height = $height
            }
        }
        'monitor' {
            # -2 means "the other screen": the user says "the other screen"
            # without knowing its number, so pick the next one after the
            # monitor the window currently sits on.
            if ($monitorIndex -eq -2) {
                $current = [System.Windows.Forms.Screen]::FromHandle($handle)
                $currentIndex = 0
                for ($i = 0; $i -lt $screens.Count; $i++) {
                    if ($screens[$i].DeviceName -eq $current.DeviceName) {
                        $currentIndex = $i
                        break
                    }
                }
                $monitorIndex = ($currentIndex + 1) % $screens.Count
            }
            if ($monitorIndex -lt 0 -or $monitorIndex -ge $screens.Count) {
                $error = 'monitor_out_of_range'
            } else {
                $area = $screens[$monitorIndex].WorkingArea
                $expected = [ordered]@{
                    x = $area.X
                    y = $area.Y
                    width = $before.width
                    height = $before.height
                }
            }
        }
        default {
            $error = 'unknown_action'
        }
    }
    if ($error -eq '') {
        # SWP_NOZORDER | SWP_NOACTIVATE: move without stealing focus.
        $flags = 0x0004 -bor 0x0010
        $applied = [JarvisWindowApi]::SetWindowPos(
            $handle, [IntPtr]::Zero, [int]$expected.x, [int]$expected.y,
            [int]$expected.width, [int]$expected.height, $flags)
    }
}

# Give the shell a moment to settle before reading the real rectangle back.
Start-Sleep -Milliseconds 150
$after = Get-JarvisRect $handle

[ordered]@{
    found = $true
    title = [JarvisWindowApi]::TitleOf($handle)
    action = $action
    monitor = $monitorIndex
    monitor_count = $screens.Count
    before = $before
    expected = $expected
    after = $after
    applied = [bool]$applied
    maximized = [bool][JarvisWindowApi]::IsZoomed($handle)
    minimized = [bool][JarvisWindowApi]::IsIconic($handle)
    error = $error
} | ConvertTo-Json -Compress -Depth 5
"""
)

_FIND_SCRIPT = (
    _ADD_TYPE_SCRIPT
    + _PS_HELPERS
    + r"""
$screens = [System.Windows.Forms.Screen]::AllScreens
$windows = @()
foreach ($handle in [JarvisWindowApi]::VisibleWindows()) {
    $processName = ''
    try {
        $processId = [uint32]0
        [void][JarvisWindowApi]::GetWindowThreadProcessId($handle, [ref]$processId)
        if ($processId -gt 0) {
            $processName = (Get-Process -Id $processId -ErrorAction Stop).ProcessName
        }
    } catch {
        $processName = ''
    }
    $screen = [System.Windows.Forms.Screen]::FromHandle($handle)
    $monitorIndex = -1
    for ($i = 0; $i -lt $screens.Count; $i++) {
        if ($screens[$i].DeviceName -eq $screen.DeviceName) {
            $monitorIndex = $i
            break
        }
    }
    $rect = Get-JarvisRect $handle
    $windows += [ordered]@{
        title = [JarvisWindowApi]::TitleOf($handle)
        process = $processName
        rect = $rect
        monitor = $monitorIndex
    }
}
[ordered]@{
    windows = $windows
    count = $windows.Count
} | ConvertTo-Json -Compress -Depth 5
"""
)

# Result rows are not trusted blindly: a script can emit one object for one
# monitor/window, so both shapes are normalized to a list.
_EMPTY_RECT: dict[str, int] = {"x": 0, "y": 0, "width": 0, "height": 0}


def _dict_list(value: Any) -> list[dict[str, Any]]:
    """Normalize a JSON array-or-object into a list of objects."""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_rect(value: Any) -> dict[str, int] | None:
    """Read ``{x, y, width, height}`` from PowerShell, or None when malformed."""
    if not isinstance(value, dict):
        return None
    try:
        return {
            "x": int(value["x"]),
            "y": int(value["y"]),
            "width": int(value["width"]),
            "height": int(value["height"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _rects_match(
    expected: dict[str, int] | None,
    actual: dict[str, int] | None,
    tolerance: int = _RECT_TOLERANCE_PX,
) -> bool:
    """True when every edge is within ``tolerance`` pixels."""
    if expected is None or actual is None:
        return False
    return all(abs(expected[key] - actual[key]) <= tolerance for key in expected)


def _monitor_row(entry: dict[str, Any], fallback_index: int) -> dict[str, Any]:
    return {
        "index": _as_int(entry.get("index"), fallback_index),
        "device": str(entry.get("device") or ""),
        "primary": bool(entry.get("primary")),
        "bounds": _read_rect(entry.get("bounds")) or dict(_EMPTY_RECT),
        "working_area": _read_rect(entry.get("working_area")) or dict(_EMPTY_RECT),
    }


def _window_row(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": str(entry.get("title") or ""),
        "process": str(entry.get("process") or ""),
        "rect": _read_rect(entry.get("rect")) or dict(_EMPTY_RECT),
        "monitor": _as_int(entry.get("monitor"), -1),
    }


def _unsupported(tool_id: str, what: str) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=False,
        error_code="unsupported_platform",
        message=f"I can only {what} on Windows.",
        verdict="failed",
    )


def _verified_from_state(action: str, data: dict[str, Any], matched: bool) -> bool:
    """Decide whether the window really ended up where the action asked.

    Position actions are checked by rectangle. Maximise/minimise/restore are
    checked by window state: a maximised window's frame extends a few pixels
    past the work area, so a rectangle comparison would lie.
    """
    if action in _POSITION_ACTIONS:
        return matched
    if action == "maximize":
        return bool(data.get("maximized"))
    if action == "minimize":
        return bool(data.get("minimized"))
    return not bool(data.get("minimized")) and not bool(data.get("maximized"))


class ListMonitors(Tool):
    """Level 1: list monitors, their bounds and their taskbar-free work area."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id, "list monitors")
        try:
            data = run_powershell_json(_MONITORS_SCRIPT, timeout=self.definition.timeout_s)
        except (OSError, PowerShellError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="monitor_query_failed",
                message=f"Windows could not report the monitors: {exc}",
                verdict="failed",
            )
        rows = _dict_list(data.get("monitors"))
        monitors = [_monitor_row(entry, index) for index, entry in enumerate(rows)]
        if not monitors:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="no_monitors",
                message="Windows did not report any monitors.",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"monitors": monitors, "count": len(monitors)},
            message=f"I can see {len(monitors)} monitor(s).",
            verdict="done",
        )


class ArrangeWindow(Tool):
    """Level 2: snap, move or resize the first visible window matching a title."""

    def execute(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - explicit fields
        title = str(args.get("title") or "").strip()
        action = str(args.get("action") or "").strip().lower()
        monitor = _as_int(args.get("monitor", 0), 0)
        label = title or "the active window"

        if action not in _ACTIONS:
            choices = ", ".join(_ACTIONS)
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=f"I can arrange a window with: {choices}.",
                verdict="ask",
            )
        if monitor < 0 and monitor != _MONITOR_OTHER:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="A monitor number cannot be negative.",
                verdict="ask",
            )
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id, "arrange windows")

        # Title is data, never code: it reaches the fixed script as JSON on stdin.
        payload = json.dumps({"title": title, "action": action, "monitor": monitor})
        try:
            data = run_powershell_json(
                _ARRANGE_SCRIPT,
                timeout=self.definition.timeout_s,
                stdin_text=payload,
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_move_timeout",
                message=f"Moving {label} took too long; the window may be busy.",
                verdict="unverified",
            )
        except (OSError, PowerShellError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_move_failed",
                message=f"I could not move that window: {exc}",
                verdict="failed",
            )

        if not data.get("found"):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_not_found",
                message=f"I could not find a window called {label}.",
                result={"title": label, "action": action},
                verdict="failed",
            )

        before = _read_rect(data.get("before"))
        expected = _read_rect(data.get("expected"))
        after = _read_rect(data.get("after"))
        matched = _rects_match(expected, after)
        result = {
            "title": label,
            "window_title": str(data.get("title") or label),
            "action": action,
            "monitor": monitor,
            "before": before,
            "expected": expected,
            "after": after,
            "matched": matched,
        }

        if data.get("error") == "monitor_out_of_range":
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="monitor_not_found",
                message=f"There is no monitor {monitor}.",
                result=result,
                verdict="failed",
            )

        verified = _verified_from_state(action, data, matched)
        result["verified"] = verified

        if not verified:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result=result,
                message="I asked Windows to move it, but it ended up somewhere else.",
                verdict="unverified",
            )
        window_title = str(data.get("title") or label)
        phrase = _ACTION_PHRASES[action]
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=result,
            message=f"{window_title}: {phrase}.",
            verdict="done",
        )


class FindWindow(Tool):
    """Level 1: list visible windows with their process, rect and monitor."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("title") or "").strip()
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id, "look for windows")
        try:
            data = run_powershell_json(_FIND_SCRIPT, timeout=self.definition.timeout_s)
        except (OSError, PowerShellError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_query_failed",
                message=f"Windows could not list the open windows: {exc}",
                verdict="failed",
            )
        windows = [_window_row(entry) for entry in _dict_list(data.get("windows"))]
        if query:
            needle = query.lower()
            windows = [window for window in windows if needle in window["title"].lower()]
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"windows": windows, "count": len(windows), "query": query or None},
            message=f"I found {len(windows)} open window(s).",
            verdict="done",
        )


def register(registry: ToolRegistry) -> None:
    """Register the monitor and window-arranging tools."""
    registry.register(
        ListMonitors(
            ToolDefinition(
                id="list_monitors",
                description=(
                    "List the monitors Windows sees, with bounds and taskbar-free "
                    "working area. Use before moving a window to another monitor."
                ),
                input_schema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="system:read",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        ArrangeWindow(
            ToolDefinition(
                id="arrange_window",
                description=(
                    "Arrange a window: maximise, minimise, restore, snap to a half or "
                    "quarter, centre it, or move it to another monitor. Omit the title to "
                    "act on the window the user is looking at, which is what 'move this to "
                    "the other screen' means. The final rectangle is checked after the move."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": (
                                "Substring of the window title (case-insensitive). Leave "
                                "empty for the window currently in front."
                            ),
                        },
                        "action": {
                            "type": "string",
                            "enum": list(_ACTIONS),
                            "description": "What to do with the matching window.",
                        },
                        "monitor": {
                            "type": "integer",
                            "default": 0,
                            "description": (
                                "Target monitor index (0-based); only used by action "
                                "'monitor'. Pass -2 for 'the other screen'."
                            ),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="window:control",
                timeout_s=25.0,
            )
        )
    )
    registry.register(
        FindWindow(
            ToolDefinition(
                id="find_window",
                description=(
                    "List visible top-level windows with their process, rectangle and "
                    "monitor index. Optionally filter by a title fragment."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "Optional substring of the window title.",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="window:read",
                timeout_s=20.0,
            )
        )
    )
