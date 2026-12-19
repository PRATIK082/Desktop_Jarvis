"""Act on what is on screen through Windows UI Automation.

Keyboard emulation can type into a window but cannot choose *which* thing on the
page to press. "Open the second search result", "click Indian Cricket", "go to
the File tab" all need the accessibility tree, which Chromium/Edge/Firefox,
Word, Excel, Photoshop, VS Code and Explorer all expose to Windows.

Two tools live here:

* ``click_element`` — find a clickable element by name and/or position, then
  invoke it, select it, or click its centre with a real mouse event.
* ``list_elements`` — read out the clickable elements of a window so the
  assistant can offer choices instead of guessing.

Safety rule, same as the sibling modules: every script is fixed text written
here. The name, role, index and window title travel as one JSON object on stdin
and are only ever *values* inside the script, so nothing a user says can become
code.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError, run_powershell_json


# Tests flip this to exercise the non-Windows path without pretending the whole
# process is Windows.
def _is_windows() -> bool:
    return os.name == "nt"


_ROLES = ("auto", "link", "button", "menu_item", "tab", "list_item", "text_field")

_DEFAULT_INDEX = 1
_DEFAULT_LIST_LIMIT = 20
_MAX_LIST_LIMIT = 50

# Candidates are a question, not a catalogue: five names is enough for the user
# to pick from without the assistant reading out half a web page.
_MAX_CANDIDATES = 5

_ADD_TYPE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
} catch {
    [ordered]@{ ok = $false; detail = 'no_uia' } | ConvertTo-Json -Compress
    return
}
if (-not ('JarvisUiaApi' -as [type])) {
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public class JarvisUiaApi
{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder text, int count);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool SetCursorPos(int x, int y);

    [DllImport("user32.dll")]
    public static extern void mouse_event(uint flags, uint dx, uint dy, uint data,
        UIntPtr extraInfo);

    public static string TitleOf(IntPtr hWnd)
    {
        StringBuilder buffer = new StringBuilder(1024);
        GetWindowTextW(hWnd, buffer, buffer.Capacity);
        return buffer.ToString();
    }

    public static IntPtr FindForeground()
    {
        // Keep going even when the title is temporarily empty: some hosts
        // (UWP frames, splash screens) expose controls before their title.
        return GetForegroundWindow();
    }

    public static IntPtr FindByTitle(string query)
    {
        IntPtr exact = IntPtr.Zero;
        IntPtr prefix = IntPtr.Zero;
        IntPtr contains = IntPtr.Zero;
        string needle = (query ?? string.Empty).Trim().ToLowerInvariant();
        if (needle.Length == 0) { return IntPtr.Zero; }
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
        {
            if (!IsWindowVisible(hWnd)) { return true; }
            string title = TitleOf(hWnd);
            if (title.Length == 0) { return true; }
            string lower = title.Trim().ToLowerInvariant();
            if (lower == needle)
            {
                exact = hWnd;
                return false;
            }
            if (prefix == IntPtr.Zero && lower.StartsWith(needle)) { prefix = hWnd; }
            if (contains == IntPtr.Zero && lower.Contains(needle)) { contains = hWnd; }
            return true;
        }, IntPtr.Zero);
        if (exact != IntPtr.Zero) { return exact; }
        if (prefix != IntPtr.Zero) { return prefix; }
        return contains;
    }

    public static void LeftClick(int x, int y)
    {
        SetCursorPos(x, y);
        const uint down = 0x0002;
        const uint up = 0x0004;
        mouse_event(down, 0, 0, 0, UIntPtr.Zero);
        mouse_event(up, 0, 0, 0, UIntPtr.Zero);
    }
}
"@
}
"""

# Shared helpers. Reading `.Current` on a stale element throws, so every access
# is wrapped: one dead node must not sink the whole listing.
_PS_HELPERS = r"""
$script:JarvisSensitivePattern = '(?i)(password|passwd|passcode|passphrase|secret|token|secure|' + `
    'api[\s_-]?key|(?<![a-z])(pin|cvv|otp)(?![a-z]))'

function Test-JarvisSensitiveText([string]$text) {
    if ([string]::IsNullOrEmpty($text)) { return $false }
    return [bool]($text -match $script:JarvisSensitivePattern)
}

function Get-JarvisControlTypes([string]$role) {
    switch ($role) {
        'link' { return @([System.Windows.Automation.ControlType]::Hyperlink) }
        'button' { return @([System.Windows.Automation.ControlType]::Button) }
        'menu_item' { return @([System.Windows.Automation.ControlType]::MenuItem) }
        'tab' { return @([System.Windows.Automation.ControlType]::TabItem) }
        'list_item' { return @([System.Windows.Automation.ControlType]::ListItem) }
        'text_field' { return @([System.Windows.Automation.ControlType]::Edit) }
        default {
            return @(
                [System.Windows.Automation.ControlType]::Hyperlink,
                [System.Windows.Automation.ControlType]::Button,
                [System.Windows.Automation.ControlType]::MenuItem,
                [System.Windows.Automation.ControlType]::TabItem,
                [System.Windows.Automation.ControlType]::ListItem,
                [System.Windows.Automation.ControlType]::Edit
            )
        }
    }
}

function Get-JarvisRoleName($type) {
    if ($type -eq [System.Windows.Automation.ControlType]::Hyperlink) { return 'link' }
    if ($type -eq [System.Windows.Automation.ControlType]::Button) { return 'button' }
    if ($type -eq [System.Windows.Automation.ControlType]::MenuItem) { return 'menu_item' }
    if ($type -eq [System.Windows.Automation.ControlType]::TabItem) { return 'tab' }
    if ($type -eq [System.Windows.Automation.ControlType]::ListItem) { return 'list_item' }
    if ($type -eq [System.Windows.Automation.ControlType]::Edit) { return 'text_field' }
    return 'element'
}

function Get-JarvisWindowTitle($root) {
    $title = ''
    try { $title = ([string]$root.Current.Name).Trim() } catch { $title = '' }
    if ($title.Length -eq 0) {
        try {
            $handle = [IntPtr]$root.Current.NativeWindowHandle
            if ($handle -ne [IntPtr]::Zero) {
                $title = [JarvisUiaApi]::TitleOf($handle).Trim()
            }
        } catch {
            $title = ''
        }
    }
    return $title
}

function Resolve-JarvisWindow([string]$query) {
    $query = ([string]$query).Trim()
    if ($query.Length -gt 0) {
        $handle = [JarvisUiaApi]::FindByTitle($query)
        if ($handle -eq [IntPtr]::Zero) { return $null }
        try {
            return [System.Windows.Automation.AutomationElement]::FromHandle($handle)
        } catch {
            return $null
        }
    }

    $focused = $null
    try {
        $focused = [System.Windows.Automation.AutomationElement]::FocusedElement
    } catch {
        $focused = $null
    }
    if ($null -ne $focused) {
        $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
        $current = $focused
        $guard = 0
        while ($null -ne $current -and $guard -lt 50) {
            try {
                if ($current.Current.ControlType -eq `
                        [System.Windows.Automation.ControlType]::Window) {
                    return $current
                }
                $current = $walker.GetParent($current)
            } catch {
                $current = $null
                break
            }
            $guard++
        }
    }

    # No focused element (or no Window ancestor): use the window in front rather
    # than the desktop root, which would list every window at once.
    $handle = [JarvisUiaApi]::FindForeground()
    if ($handle -eq [IntPtr]::Zero) { return $null }
    try {
        return [System.Windows.Automation.AutomationElement]::FromHandle($handle)
    } catch {
        return $null
    }
}

function Get-JarvisRecords($root, [string]$role) {
    $records = New-Object System.Collections.ArrayList
    $types = @(Get-JarvisControlTypes $role)
    $order = 0
    foreach ($type in $types) {
        $condition = [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $type)
        $found = $null
        try {
            $found = $root.FindAll(
                [System.Windows.Automation.TreeScope]::Descendants, $condition)
        } catch {
            continue
        }
        if ($null -eq $found) { continue }
        foreach ($element in $found) {
            $name = ''
            $automationId = ''
            $helpText = ''
            $roleName = ''
            $value = ''
            $rect = $null
            $isPassword = $false
            $focused = $false
            $offscreen = $false
            try {
                $current = $element.Current
                $name = ([string]$current.Name).Trim()
                $automationId = ([string]$current.AutomationId).Trim()
                $helpText = ([string]$current.HelpText).Trim()
                $rect = $current.BoundingRectangle
                $roleName = Get-JarvisRoleName $current.ControlType
                try { $isPassword = [bool]$current.IsPassword } catch { $isPassword = $false }
                try { $focused = [bool]$current.HasKeyboardFocus } catch { $focused = $false }
                try { $offscreen = [bool]$current.IsOffscreen } catch { $offscreen = $false }
            } catch {
                continue
            }
            if ($offscreen) { continue }
            if ($null -eq $rect) { continue }
            $rw = [double]$rect.Width
            $rh = [double]$rect.Height
            if ([double]::IsNaN($rw) -or [double]::IsNaN($rh)) { continue }
            if ($rw -le 0 -or $rh -le 0) { continue }

            $sensitive = $isPassword
            if (-not $sensitive -and $roleName -eq 'text_field') {
                $hints = (@($name, $automationId, $helpText) -join ' ')
                $sensitive = Test-JarvisSensitiveText $hints
            }

            # Never read .Value for password/hint-sensitive fields: decide
            # sensitivity from metadata first, then only read the value of
            # fields confirmed non-sensitive (and whose pattern says so).
            if ($roleName -eq 'text_field' -and -not $sensitive) {
                try {
                    $valuePattern = $element.GetCurrentPattern(
                        [System.Windows.Automation.ValuePattern]::Pattern)
                    if ($null -ne $valuePattern) {
                        $patternInfo = $valuePattern.Current
                        try {
                            if ([bool]$patternInfo.IsPassword) {
                                $isPassword = $true
                                $sensitive = $true
                            } else {
                                $value = [string]$patternInfo.Value
                            }
                        } catch {
                            # IsPassword could not be checked; do not read the value.
                            $value = ''
                        }
                    }
                } catch {
                    $value = ''
                }
            }
            if ($sensitive) {
                # Never carry a secret's contents out of the UI Automation tree.
                $value = ''
            }

            if ($name.Length -eq 0) {
                if ($sensitive) {
                    if ($helpText.Length -gt 0) {
                        $name = $helpText
                    } else {
                        $name = 'Password field'
                    }
                } elseif ($helpText.Length -gt 0) {
                    $name = $helpText
                } elseif ($automationId.Length -gt 0) {
                    $name = $automationId
                } else {
                    continue
                }
            }

            $placeholder = ''
            if ($roleName -eq 'text_field' -and $helpText.Length -gt 0) {
                $placeholder = $helpText
            }
            $label = $helpText
            if ($label.Length -eq 0) { $label = $name }

            $order++
            [void]$records.Add([pscustomobject]@{
                Element = $element
                Name = $name
                Role = $roleName
                Value = $value
                AutomationId = $automationId
                Label = $label
                Placeholder = $placeholder
                IsPassword = [bool]$isPassword
                Sensitive = [bool]$sensitive
                Focused = [bool]$focused
                Top = [double]$rect.Top
                Left = [double]$rect.Left
                Width = $rw
                Height = $rh
                Rect = $rect
                Order = $order
            })
        }
    }
    # Reading order: top of the rectangle first, then left to right, so "the
    # second result" means the second one the user sees. Order makes ties
    # deterministic so indices stay stable between listing and clicking.
    return @($records | Sort-Object -Property Top, Left, Order)
}
"""

_CLICK_SCRIPT = (
    _ADD_TYPE_SCRIPT
    + _PS_HELPERS
    + r"""
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$wantName = ([string]$payload.name).Trim()
$wantRole = [string]$payload.role
$wantIndex = [int]$payload.index
$wantWindow = ([string]$payload.window).Trim()
if ($wantIndex -lt 1) { $wantIndex = 1 }

$root = Resolve-JarvisWindow $wantWindow
if ($null -eq $root) {
    [ordered]@{
        ok = $false
        detail = 'window_not_found'
        count = 0
        candidates = @()
    } | ConvertTo-Json -Compress -Depth 4
    return
}

$windowTitle = Get-JarvisWindowTitle $root
$records = @(Get-JarvisRecords $root $wantRole)

# An empty needle is not a match filter: "the second result" has no name, and
# filtering every element against '' would be pointless work, so skip it.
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

if ($hits.Count -lt $wantIndex) {
    $candidates = @()
    $seen = @{}
    $pool = @($hits) + @($records)
    foreach ($record in $pool) {
        if ($candidates.Count -ge 5) { break }
        $label = [string]$record.Name
        if ($label.Length -eq 0) { continue }
        $key = $label.ToLowerInvariant()
        if (-not $seen.ContainsKey($key)) {
            $seen[$key] = $true
            $candidates += $label
        }
    }
    [ordered]@{
        ok = $false
        detail = 'element_not_found'
        count = $records.Count
        candidates = $candidates
    } | ConvertTo-Json -Compress -Depth 4
    return
}

$target = $hits[$wantIndex - 1]
$name = $target.Name
$roleName = $target.Role
$rect = $target.Rect
$bounds = ('{0},{1},{2},{3}' -f [int]$rect.Left, [int]$rect.Top, `
    [int]$rect.Width, [int]$rect.Height)

# Real mouse clicks are only meaningful when the owning window is in front.
try {
    $handle = [IntPtr]$root.Current.NativeWindowHandle
    if ($handle -ne [IntPtr]::Zero -and `
            [JarvisUiaApi]::GetForegroundWindow() -ne $handle) {
        [void][JarvisUiaApi]::SetForegroundWindow($handle)
        Start-Sleep -Milliseconds 80
    }
} catch {
    # Pattern invocation can still work without activating the window.
}

$how = 'click'
$acted = $false
try {
    $pattern = $target.Element.GetCurrentPattern(
        [System.Windows.Automation.InvokePattern]::Pattern)
    if ($null -ne $pattern) {
        $pattern.Invoke()
        $how = 'invoke'
        $acted = $true
    }
} catch {
    $acted = $false
}
if (-not $acted) {
    try {
        $pattern = $target.Element.GetCurrentPattern(
            [System.Windows.Automation.SelectionItemPattern]::Pattern)
        if ($null -ne $pattern) {
            $pattern.Select()
            $how = 'select'
            $acted = $true
        }
    } catch {
        $acted = $false
    }
}
if (-not $acted) {
    # Some controls (canvas-drawn hit targets, browser PDF viewers, text
    # fields) expose no invoke pattern but do respond to focus plus a real
    # mouse click at their centre.
    $focused = $false
    try {
        $target.Element.SetFocus()
        $focused = $true
    } catch {
        $focused = $false
    }
    $clicked = $false
    try {
        $liveRect = $target.Element.Current.BoundingRectangle
        $w = [double]$liveRect.Width
        $h = [double]$liveRect.Height
        if (-not [double]::IsNaN($w) -and -not [double]::IsNaN($h) -and `
                $w -gt 0 -and $h -gt 0) {
            $x = [int]($liveRect.Left + $w / 2)
            $y = [int]($liveRect.Top + $h / 2)
            [JarvisUiaApi]::LeftClick($x, $y)
            $clicked = $true
        }
    } catch {
        $clicked = $false
    }
    if ($clicked) {
        $how = 'click'
        $acted = $true
    } elseif ($focused) {
        $how = 'focus'
        $acted = $true
    }
}
if (-not $acted) {
    [ordered]@{
        ok = $false
        detail = 'element_not_actionable'
        count = $records.Count
        candidates = @()
    } | ConvertTo-Json -Compress -Depth 4
    return
}

[ordered]@{
    ok = $true
    clicked = $name
    role = $roleName
    window = $windowTitle
    count = $hits.Count
    bounds = $bounds
    how = $how
    sensitive = [bool]$target.Sensitive
} | ConvertTo-Json -Compress -Depth 4
"""
)

_LIST_SCRIPT = (
    _ADD_TYPE_SCRIPT
    + _PS_HELPERS
    + r"""
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$wantRole = [string]$payload.role
$wantWindow = ([string]$payload.window).Trim()
$wantLimit = [int]$payload.limit
if ($wantLimit -lt 1) { $wantLimit = 20 }

$root = Resolve-JarvisWindow $wantWindow
if ($null -eq $root) {
    [ordered]@{
        ok = $false
        detail = 'window_not_found'
        count = 0
        candidates = @()
    } | ConvertTo-Json -Compress -Depth 4
    return
}

$windowTitle = Get-JarvisWindowTitle $root
$records = @(Get-JarvisRecords $root $wantRole)
$elements = @()
$position = 0
foreach ($record in $records) {
    if ($position -ge $wantLimit) { break }
    $position++
    $row = [ordered]@{
        index = $position
        name = $record.Name
        role = $record.Role
        value = $record.Value
        bounds = [ordered]@{
            x = [int][math]::Round([double]$record.Left)
            y = [int][math]::Round([double]$record.Top)
            width = [int][math]::Round([double]$record.Width)
            height = [int][math]::Round([double]$record.Height)
        }
        sensitive = [bool]$record.Sensitive
        password = [bool]$record.IsPassword
        focused = [bool]$record.Focused
        automation_id = [string]$record.AutomationId
    }
    if ($record.Placeholder.Length -gt 0) {
        $row['placeholder'] = [string]$record.Placeholder
    }
    if ($record.IsPassword) {
        $row['autocomplete'] = 'current-password'
    }
    $elements += $row
}

[ordered]@{
    ok = $true
    elements = $elements
    count = $elements.Count
    window = $windowTitle
} | ConvertTo-Json -Compress -Depth 4
"""
)


def _unsupported(tool_id: str, what: str) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=False,
        error_code="unsupported_platform",
        message=f"I can only {what} on Windows.",
        verdict="failed",
    )


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _string_list(value: Any, limit: int = _MAX_CANDIDATES) -> list[str]:
    """Normalize an array-or-scalar of names from PowerShell."""
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    names: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            names.append(text)
        if len(names) >= limit:
            break
    return names


_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(password|passwd|passcode|passphrase|secret|token|secure|api[\s_-]?key|"
    r"(?<![a-z])(?:pin|cvv|otp)(?![a-z]))"
)
_PASSWORD_FIELD_RE = re.compile(r"(?i)(password|passwd|passcode|passphrase)")
_SENSITIVE_INPUT_ROLES = frozenset(
    {"text_field", "edit", "password", "textbox", "secure_text_field"}
)
_PASSWORD_AUTOCOMPLETE = "current-password"  # noqa: S105 - UI metadata marker, not a secret
_BOUNDS_KEYS = ("x", "y", "width", "height")


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _coord(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = mapping.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            continue
    return None


def _bounds_mapping(value: Any) -> dict[str, int] | None:
    raw: dict[str, Any]
    if isinstance(value, dict):
        raw = value
    elif isinstance(value, str):
        parts = [part for part in re.split(r"[,\s]+", value.strip()) if part]
        if len(parts) != len(_BOUNDS_KEYS):
            return None
        raw = dict(zip(_BOUNDS_KEYS, parts, strict=True))
    elif isinstance(value, (list, tuple)) and len(value) == len(_BOUNDS_KEYS):
        raw = dict(zip(_BOUNDS_KEYS, value, strict=True))
    else:
        return None
    left = _coord(raw, ("x", "left"))
    top = _coord(raw, ("y", "top"))
    width = _coord(raw, ("width", "w"))
    height = _coord(raw, ("height", "h"))
    if left is None or top is None or width is None or height is None:
        return None
    if width <= 0 or height <= 0:
        return None
    return {"x": left, "y": top, "width": width, "height": height}


def _parse_bounds(entry: dict[str, Any]) -> dict[str, int] | None:
    """Normalize bounds from the script or a flat x/y/width/height row."""
    for key in ("bounds", "rect"):
        parsed = _bounds_mapping(entry.get(key))
        if parsed is not None:
            return parsed
    flat = {
        key: entry[shorthand]
        for shorthand, key in (
            ("x", "x"),
            ("left", "left"),
            ("y", "y"),
            ("top", "top"),
            ("width", "width"),
            ("w", "w"),
            ("height", "height"),
            ("h", "h"),
        )
        if shorthand in entry
    }
    return _bounds_mapping(flat) if flat else None


def _element_rows(value: Any) -> list[dict[str, Any]]:
    """Normalize accessibility rows with stable 1-based indices and safety flags.

    Indices are always assigned in reading order (1..N) instead of trusting the
    script's ``index`` field, so list/click/find agree on which element is #N.
    Any value on a sensitive or password field is blanked as defence in depth.
    """
    if isinstance(value, dict):
        items: list[Any] = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    rows: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        role = str(entry.get("role") or "element").strip() or "element"
        automation_id = str(entry.get("automation_id") or entry.get("automationId") or "").strip()
        label = str(entry.get("label") or "").strip()
        help_text = str(entry.get("help_text") or entry.get("helpText") or "").strip()
        placeholder = str(entry.get("placeholder") or help_text).strip()
        autocomplete = str(entry.get("autocomplete") or "").strip()

        input_like = role.lower() in _SENSITIVE_INPUT_ROLES
        hints = " ".join(
            part for part in (name, automation_id, label, placeholder, autocomplete) if part
        )
        password = _as_bool(entry.get("password")) or _as_bool(entry.get("is_password"))
        if not password and input_like and _PASSWORD_FIELD_RE.search(hints):
            password = True
        sensitive = (
            _as_bool(entry.get("sensitive"))
            or _as_bool(entry.get("is_sensitive"))
            or password
            or (input_like and bool(_SENSITIVE_FIELD_RE.search(hints)))
        )
        if password and not autocomplete:
            autocomplete = _PASSWORD_AUTOCOMPLETE
        value_text = "" if sensitive else str(entry.get("value") or "")

        row: dict[str, Any] = {
            "index": len(rows) + 1,
            "name": name,
            "role": role,
            "value": value_text,
            "bounds": _parse_bounds(entry),
            "sensitive": bool(sensitive),
            "password": bool(password),
            "focused": _as_bool(entry.get("focused")),
            "automation_id": automation_id,
        }
        if label:
            row["label"] = label
        if placeholder:
            row["placeholder"] = placeholder
        if autocomplete:
            row["autocomplete"] = autocomplete
        rows.append(row)
    return rows


# The bridge can fail as PowerShellError, a subprocess timeout, or an OSError.
_BRIDGE_ERRORS = (PowerShellError, subprocess.SubprocessError, OSError)


class ClickElement(Tool):
    """Level 2: click a named or nth clickable element through UI Automation."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._click(args)
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            message = f"{self.definition.id} failed unexpectedly: {exc}"
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="tool_error",
                message=message,
                verdict="failed",
            )

    def _click(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - one per outcome
        name = _text(args.get("name"))
        role = _text(args.get("role")).lower() or "auto"
        raw_index = args.get("index")
        window = _text(args.get("window"))

        if role not in _ROLES:
            choices = ", ".join(_ROLES)
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=f"I can click a {choices}.",
                verdict="ask",
            )
        if raw_index is None:
            # No name and no position is a guess in either direction.
            if not name:
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="invalid_arguments",
                    message="Which item should I click?",
                    verdict="ask",
                )
            index = _DEFAULT_INDEX
        else:
            index = max(1, _as_int(raw_index, _DEFAULT_INDEX))
        if not _is_windows():
            return _unsupported(self.definition.id, "click things on screen")

        # The name and window title are data, never code: they reach the fixed
        # script as JSON on stdin. index 0 is not sent; clamping happened above.
        payload = json.dumps({"name": name, "role": role, "index": index, "window": window})
        try:
            data = run_powershell_json(
                _CLICK_SCRIPT,
                timeout=self.definition.timeout_s,
                stdin_text=payload,
            )
        except _BRIDGE_ERRORS as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="click_failed",
                message=f"I could not click {name or 'that'}: {exc}",
                verdict="failed",
            )

        if data.get("ok") is True:
            clicked = str(data.get("clicked") or name or f"item {index}")
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={
                    "clicked": clicked,
                    "role": str(data.get("role") or role),
                    "window": str(data.get("window") or window),
                    "how": str(data.get("how") or "click"),
                    "count": _as_int(data.get("count"), index),
                },
                message=f"Clicked {clicked}.",
                verdict="done",
            )

        detail = str(data.get("detail") or "")
        if detail == "element_not_found":
            label = f"anything called {name}" if name else f"item {index}"
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="element_not_found",
                message=f"I could not find {label} to click.",
                result={"candidates": _string_list(data.get("candidates"))},
                verdict="ask",
            )
        if detail == "window_not_found":
            label = window or "the current window"
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_not_found",
                message=f"I could not find a window called {label}.",
                verdict="failed",
            )
        if detail == "no_uia":
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="uia_unavailable",
                message="This program does not expose its controls to Windows automation.",
                verdict="failed",
            )
        if detail == "element_not_actionable":
            target_label = name or f"item {index}"
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="click_failed",
                message=f"I found {target_label} but Windows would not let me activate it.",
                verdict="failed",
            )
        reason = detail or "Windows did not click anything."
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            error_code="click_failed",
            message=f"I could not click {name or f'item {index}'}: {reason}",
            verdict="failed",
        )


class ListElements(Tool):
    """Level 1: read out the clickable elements of a window."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._list(args)
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            message = f"{self.definition.id} failed unexpectedly: {exc}"
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="tool_error",
                message=message,
                verdict="failed",
            )

    def _list(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - one per outcome
        window = _text(args.get("window"))
        role = _text(args.get("role")).lower() or "auto"
        if role not in _ROLES:
            choices = ", ".join(_ROLES)
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=f"I can list a {choices}.",
                verdict="ask",
            )
        limit = max(1, min(_MAX_LIST_LIMIT, _as_int(args.get("limit"), _DEFAULT_LIST_LIMIT)))
        if not _is_windows():
            return _unsupported(self.definition.id, "read a window's controls")

        payload = json.dumps({"window": window, "role": role, "limit": limit})
        try:
            data = run_powershell_json(
                _LIST_SCRIPT,
                timeout=self.definition.timeout_s,
                stdin_text=payload,
            )
        except _BRIDGE_ERRORS as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="element_query_failed",
                message=f"I could not read that window's controls: {exc}",
                verdict="failed",
            )

        if data.get("ok") is not True:
            detail = str(data.get("detail") or "")
            if detail == "window_not_found":
                label = window or "the current window"
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="window_not_found",
                    message=f"I could not find a window called {label}.",
                    verdict="failed",
                )
            if detail == "no_uia":
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="uia_unavailable",
                    message="This program does not expose its controls to Windows automation.",
                    verdict="failed",
                )
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="element_query_failed",
                message=detail or "Windows did not report any controls.",
                verdict="failed",
            )

        elements = _element_rows(data.get("elements"))
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "elements": elements,
                "count": len(elements),
                "window": str(data.get("window") or window),
            },
            message=f"I can see {len(elements)} clickable items.",
            verdict="done",
        )


def register(registry: ToolRegistry) -> None:
    """Register the UI Automation tools (called by build_default_registry)."""
    registry.register(
        ClickElement(
            ToolDefinition(
                id="click_element",
                description=(
                    "Click a control by its accessible name and/or its position in the "
                    "window: a link, button, menu item, tab, list item or text field. "
                    "Works in browsers (so 'open the second search result' and 'click "
                    "Indian Cricket' work), Office, Explorer and editors. Omit the name "
                    "and pass index to pick the nth item in reading order. If nothing "
                    "matches, returns the nearby choices so you can ask which one."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "Case-insensitive substring of the element's accessible "
                                "name, for example 'Indian Cricket', 'Save As' or 'File'."
                            ),
                        },
                        "role": {
                            "type": "string",
                            "enum": list(_ROLES),
                            "default": "auto",
                            "description": (
                                "Kind of control to look for; 'auto' accepts link, "
                                "button, menu_item, tab, list_item and text_field."
                            ),
                        },
                        "index": {
                            "type": "integer",
                            "default": _DEFAULT_INDEX,
                            "minimum": 1,
                            "description": (
                                "Which match to click, 1-based, in reading order (top "
                                "then left). Use alone for 'the second result'."
                            ),
                        },
                        "window": {
                            "type": "string",
                            "description": (
                                "Substring of the window title to search inside. Omit "
                                "for the window currently in front."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="input:control",
                timeout_s=25.0,
            )
        )
    )
    registry.register(
        ListElements(
            ToolDefinition(
                id="list_elements",
                description=(
                    "List the clickable elements of a window (links, buttons, menu "
                    "items, tabs, list items, text fields) in reading order, so you can "
                    "read out what is available instead of guessing."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "window": {
                            "type": "string",
                            "description": (
                                "Substring of the window title to search inside. Omit "
                                "for the window currently in front."
                            ),
                        },
                        "role": {
                            "type": "string",
                            "enum": list(_ROLES),
                            "default": "auto",
                            "description": "Kind of control to list.",
                        },
                        "limit": {
                            "type": "integer",
                            "default": _DEFAULT_LIST_LIMIT,
                            "maximum": _MAX_LIST_LIMIT,
                            "description": "Maximum number of elements to return (1-50).",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="screen:read",
                timeout_s=25.0,
            )
        )
    )
