"""Volume, brightness, lock, sleep and battery: the controls nobody looks at.

Every tool here obeys the action layer's honesty rule: a script that returns
without error is a *request*, not a result. Volume and brightness are read back
through the same API that set them, so ``done`` means the new value was seen.
Media-key stepping, locking and sleeping cannot be observed from here, so they
report ``unverified`` or ``started`` instead of pretending otherwise.

Model text never reaches a script. Levels and virtual-key codes travel as JSON
on stdin; each script itself is a fixed constant in this file.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from typing import Any

import psutil  # type: ignore[import-untyped]

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult
from jarvis.tools.win.common import PowerShellError, run_powershell_json, windowless_popen

# A level is a percentage the user spoke ("seventy"). Values outside the range
# are a question, not something to clamp silently: pressing on with 150 would
# be a guess about what they meant.
_PERCENT_MIN = 0
_PERCENT_MAX = 100

# Reading a level back is not bit-exact: the audio endpoint rounds to its own
# step size, and panels report their nearest backlight step.
_VOLUME_TOLERANCE = 2
_BRIGHTNESS_TOLERANCE = 2

# change_volume: two presses is one comfortable notch for most people.
_MIN_STEPS = 1
_MAX_STEPS = 10
_DEFAULT_STEPS = 2

# set_volume fallback: with no readable level, steer from the midpoint rather
# than blast the volume in one direction.
_FALLBACK_PIVOT = 50
_FALLBACK_STEP_SIZE = 5

# Media virtual-key codes (VK_VOLUME_UP / VK_VOLUME_DOWN / VK_VOLUME_MUTE).
_VK_VOLUME_UP = 0xAF
_VK_VOLUME_DOWN = 0xAE
_VK_VOLUME_MUTE = 0xAD

_LEVEL_MESSAGE = "I need a level between 0 and 100."
_STEPS_MESSAGE = "I can press the volume key between 1 and 10 times."
_ACTION_MESSAGE = "I can turn the volume up, down, mute, unmute or toggle mute."

_ACTION_VK: dict[str, int] = {
    "up": _VK_VOLUME_UP,
    "down": _VK_VOLUME_DOWN,
    "mute": _VK_VOLUME_MUTE,
    "unmute": _VK_VOLUME_MUTE,
    "toggle_mute": _VK_VOLUME_MUTE,
}

# Mute is a single toggle key, so the wording never claims a known mute state.
_ACTION_MESSAGE_BY_NAME: dict[str, str] = {
    "up": "Turned the volume up.",
    "down": "Turned the volume down.",
    "mute": "Pressed the mute key.",
    "unmute": "Pressed the mute key to unmute.",
    "toggle_mute": "Toggled mute.",
}

# ── fixed scripts ───────────────────────────────────────────────────────
#
# The C# block is the classic CoreAudio interop: MMDeviceEnumerator's CLSID,
# IMMDevice.Activate, then IAudioEndpointVolume's scalar setter and getter.
# Slot order matters: the three unused leading members keep the vtable aligned.
_VOLUME_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$target = [int]$payload.level
$source = @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
internal class MMDeviceEnumeratorComObject { }

[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IMMDeviceEnumerator {
    int NotImpl1();
    int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice endpoint);
}

[Guid("D666063F-1587-4E43-81F1-B948E807363F")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IMMDevice {
    int Activate(
        ref Guid iid,
        int dwClsCtx,
        IntPtr pActivationParams,
        [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface);
}

[Guid("5CDF2C82-841E-4546-9722-0CF74078229A")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IAudioEndpointVolume {
    int NotImpl0();
    int NotImpl1();
    int NotImpl2();
    int SetMasterVolumeLevel(float level, Guid eventContext);
    int SetMasterVolumeLevelScalar(float level, Guid eventContext);
    int GetMasterVolumeLevel(out float level);
    int GetMasterVolumeLevelScalar(out float level);
}

public static class JarvisVolume {
    public static int SetMasterVolume(int percent) {
        var enumerator = (IMMDeviceEnumerator)new MMDeviceEnumeratorComObject();
        IMMDevice device;
        enumerator.GetDefaultAudioEndpoint(0, 1, out device);
        Guid iid = typeof(IAudioEndpointVolume).GUID;
        object raw;
        device.Activate(ref iid, 23, IntPtr.Zero, out raw);
        var volume = (IAudioEndpointVolume)raw;
        volume.SetMasterVolumeLevelScalar(percent / 100f, Guid.Empty);
        float read;
        volume.GetMasterVolumeLevelScalar(out read);
        Marshal.ReleaseComObject(volume);
        Marshal.ReleaseComObject(device);
        Marshal.ReleaseComObject(enumerator);
        return (int)Math.Round(read * 100);
    }
}
'@
$compiled = $true
try {
    Add-Type -TypeDefinition $source -Language CSharp -ErrorAction Stop
} catch {
    $compiled = $false
    $failure = $_.Exception.Message
}
if (-not $compiled) {
    [pscustomobject]@{
        ok = $false; engine = 'coreaudio'; error = 'compile_failed'; detail = $failure
    } | ConvertTo-Json -Compress
    return
}
try {
    $applied = [JarvisVolume]::SetMasterVolume($target)
    [pscustomobject]@{
        ok = $true; engine = 'coreaudio'; requested = $target; applied = $applied
    } | ConvertTo-Json -Compress
} catch {
    [pscustomobject]@{
        ok = $false; engine = 'coreaudio'; error = 'coreaudio_failed'
        detail = $_.Exception.Message
    } | ConvertTo-Json -Compress
}
"""

# The fallback for machines where the interop block does not compile: send the
# media keys themselves. It works, but nothing here can read the result back.
_MEDIA_KEY_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$source = @'
using System;
using System.Runtime.InteropServices;

public static class JarvisMediaKeys {
    [DllImport("user32.dll")]
    public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr extra);

    public static void Press(int vk, int times) {
        for (int i = 0; i < times; i++) {
            keybd_event((byte)vk, 0, 0, UIntPtr.Zero);
            keybd_event((byte)vk, 0, 2, UIntPtr.Zero);
        }
    }
}
'@
Add-Type -TypeDefinition $source -Language CSharp -ErrorAction Stop
[JarvisMediaKeys]::Press([int]$payload.vk, [int]$payload.steps)
[pscustomobject]@{
    ok = $true; engine = 'media_key'; vk = [int]$payload.vk; presses = [int]$payload.steps
} | ConvertTo-Json -Compress
"""

# WmiSetBrightness(Timeout, Brightness) on WmiMonitorBrightnessMethods, then a
# re-read of WmiMonitorBrightness. An external-only desktop has no such class,
# which is a capability answer, not a failure to try harder.
_BRIGHTNESS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$target = [int]$payload.level
$methods = @()
try {
    $methods = @(Get-CimInstance -Namespace 'root\wmi' `
        -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop)
} catch {
    $methods = @()
}
if ($methods.Count -eq 0) {
    [pscustomobject]@{ ok = $false; error = 'unsupported' } | ConvertTo-Json -Compress
    return
}
try {
    foreach ($method in $methods) {
        $null = Invoke-CimMethod -InputObject $method -MethodName WmiSetBrightness `
            -Arguments @{ Timeout = 1; Brightness = [byte]$target } -ErrorAction Stop
    }
    $state = @(Get-CimInstance -Namespace 'root\wmi' `
        -ClassName WmiMonitorBrightness -ErrorAction Stop)
    $applied = if ($state.Count -gt 0) { [int]$state[0].CurrentBrightness } else { -1 }
    [pscustomobject]@{
        ok = $true; requested = $target; applied = $applied
    } | ConvertTo-Json -Compress
} catch {
    [pscustomobject]@{
        ok = $false; error = 'set_failed'; detail = $_.Exception.Message
    } | ConvertTo-Json -Compress
}
"""

# Clear-RecycleBin throws on an already-empty bin. That specific message is
# still a success for the caller: the requested end state already holds.
_RECYCLE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    Clear-RecycleBin -Force -ErrorAction Stop
    [pscustomobject]@{ ok = $true; already_empty = $false } | ConvertTo-Json -Compress
} catch {
    $detail = $_.Exception.Message
    if ($detail -match 'already empty|is empty') {
        [pscustomobject]@{
            ok = $true; already_empty = $true; detail = $detail
        } | ConvertTo-Json -Compress
    } else {
        [pscustomobject]@{
            ok = $false; error = 'clear_failed'; detail = $detail
        } | ConvertTo-Json -Compress
    }
}
"""


# ── argument and platform helpers ───────────────────────────────────────


def _is_windows() -> bool:
    """Kept as a function so the platform guard is testable without a fake OS."""
    return os.name == "nt"


def _unsupported(tool_id: str) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=False,
        error_code="unsupported_platform",
        message="This control is Windows-only; nothing was attempted on this host.",
        verdict="failed",
    )


def _parse_percent(raw: object) -> tuple[int | None, str | None]:
    """Return a whole percentage in 0..100, or the reason it is unusable.

    Fractional values are rounded, not truncated, so 100.2 still means 100.
    Anything that rounds outside the range is a question for the user.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None, _LEVEL_MESSAGE
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, _LEVEL_MESSAGE
    if not math.isfinite(value):
        return None, _LEVEL_MESSAGE
    level = int(round(value))
    if level < _PERCENT_MIN or level > _PERCENT_MAX:
        return None, _LEVEL_MESSAGE
    return level, None


def _parse_steps(raw: object) -> tuple[int | None, str | None]:
    """Return a step count in 1..10, defaulting to two presses."""
    if raw is None:
        return _DEFAULT_STEPS, None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None, _STEPS_MESSAGE
    try:
        steps = int(round(float(raw)))
    except (TypeError, ValueError):
        return None, _STEPS_MESSAGE
    if steps < _MIN_STEPS or steps > _MAX_STEPS:
        return None, _STEPS_MESSAGE
    return steps, None


def _press_media_key(vk: int, steps: int, timeout: float) -> bool:
    """Send a media key press ``steps`` times; False when the script failed."""
    payload = json.dumps({"vk": vk, "steps": steps})
    try:
        data = run_powershell_json(
            _MEDIA_KEY_SCRIPT,
            timeout=timeout,
            stdin_text=payload,
        )
    except (PowerShellError, OSError, subprocess.SubprocessError):
        return False
    return data.get("ok") is True


# ── tools ───────────────────────────────────────────────────────────────


class SetVolume(Tool):
    """Set the master output volume to an exact level and read it back."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        if not _is_windows():
            return _unsupported(self.definition.id)
        level, problem = _parse_percent(args.get("level"))
        if level is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="level_out_of_range",
                message=problem,
                verdict="ask",
            )
        return self._apply(level)

    def _apply(self, level: int) -> ToolResult:
        """Set ``level`` through CoreAudio, or step media keys if it will not build."""
        try:
            data = run_powershell_json(
                _VOLUME_SCRIPT,
                timeout=self.definition.timeout_s,
                stdin_text=json.dumps({"level": level}),
            )
        except PowerShellError:
            # Add-Type's compile error can swallow stdout, so the script's own
            # compile_failed marker is not always readable: treat it as such.
            return self._fallback(level)
        except (OSError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="volume_unavailable",
                message="PowerShell could not run, so the volume was not changed.",
                result={"requested_level": level, "detail": str(exc)},
                verdict="failed",
            )
        if data.get("ok") is not True:
            if data.get("error") == "compile_failed":
                return self._fallback(level)
            detail = str(data.get("detail") or data.get("error") or "unknown error")
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="volume_unavailable",
                message="The audio output would not accept a volume change.",
                result={"requested_level": level, "engine": "coreaudio", "detail": detail},
                verdict="failed",
            )
        applied = data.get("applied")
        if isinstance(applied, int) and abs(applied - level) <= _VOLUME_TOLERANCE:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={
                    "engine": "coreaudio",
                    "requested_level": level,
                    "applied_level": applied,
                    "verified": True,
                },
                message=f"Volume set to {applied}%.",
                verdict="done",
            )
        message = (
            f"The volume was set toward {level}%, but it reads {applied}%."
            if isinstance(applied, int)
            else f"The volume was set toward {level}%, but I could not read it back."
        )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "engine": "coreaudio",
                "requested_level": level,
                "applied_level": applied,
                "verified": False,
            },
            message=message,
            verdict="unverified",
        )

    def _fallback(self, level: int) -> ToolResult:
        """Step the volume with media keys when the interop block will not compile."""
        direction = "up" if level >= _FALLBACK_PIVOT else "down"
        distance = abs(level - _FALLBACK_PIVOT)
        steps = min(_MAX_STEPS, distance // _FALLBACK_STEP_SIZE + 1)
        vk = _VK_VOLUME_UP if direction == "up" else _VK_VOLUME_DOWN
        if not _press_media_key(vk, steps, self.definition.timeout_s):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="volume_unavailable",
                message="The volume keys could not be sent either, so nothing changed.",
                result={"requested_level": level, "engine": "media_key"},
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "engine": "media_key",
                "requested_level": level,
                "direction": direction,
                "steps": steps,
                "verified": False,
            },
            message=(
                "The exact volume API is unavailable on this machine, so I stepped "
                f"the volume {direction}. Check the level."
            ),
            verdict="unverified",
        )


class ChangeVolume(Tool):
    """Nudge, mute or unmute the volume with the media keys."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        if not _is_windows():
            return _unsupported(self.definition.id)
        action = args.get("action")
        if not isinstance(action, str) or action not in _ACTION_VK:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_action",
                message=_ACTION_MESSAGE,
                verdict="ask",
            )
        steps, problem = _parse_steps(args.get("steps"))
        if steps is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_steps",
                message=problem,
                verdict="ask",
            )
        # Mute is a toggle, not a level: one press, regardless of ``steps``.
        presses = steps if action in ("up", "down") else 1
        if not _press_media_key(_ACTION_VK[action], presses, self.definition.timeout_s):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="media_key_failed",
                message="The volume key could not be sent.",
                result={"action": action, "steps": presses, "engine": "media_key"},
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"action": action, "steps": presses, "engine": "media_key"},
            message=_ACTION_MESSAGE_BY_NAME[action],
            # A keypress is not a level: nothing here can confirm the outcome.
            verdict="unverified",
        )


class SetBrightness(Tool):
    """Set the built-in display backlight and read the panel state back."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        if not _is_windows():
            return _unsupported(self.definition.id)
        level, problem = _parse_percent(args.get("level"))
        if level is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="level_out_of_range",
                message=problem,
                verdict="ask",
            )
        return self._apply(level)

    def _apply(self, level: int) -> ToolResult:
        try:
            data = run_powershell_json(
                _BRIGHTNESS_SCRIPT,
                timeout=self.definition.timeout_s,
                stdin_text=json.dumps({"level": level}),
            )
        except (PowerShellError, OSError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="brightness_control_failed",
                message="Windows could not read or change the display brightness.",
                result={"requested_level": level, "detail": str(exc)},
                verdict="failed",
            )
        if data.get("ok") is not True:
            if data.get("error") == "unsupported":
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="brightness_unsupported",
                    message="This display does not support brightness control from software.",
                    result={"requested_level": level},
                    verdict="failed",
                )
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="brightness_control_failed",
                message="This display refused the brightness change.",
                result={
                    "requested_level": level,
                    "detail": str(data.get("detail") or data.get("error") or "unknown"),
                },
                verdict="failed",
            )
        applied = data.get("applied")
        if (
            isinstance(applied, int)
            and applied >= 0
            and abs(applied - level) <= _BRIGHTNESS_TOLERANCE
        ):
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"requested_level": level, "applied_level": applied, "verified": True},
                message=f"Brightness set to {applied}%.",
                verdict="done",
            )
        message = (
            f"The brightness was set toward {level}%, but the display reads {applied}%."
            if isinstance(applied, int) and applied >= 0
            else f"The brightness was set toward {level}%, but I could not read it back."
        )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"requested_level": level, "applied_level": applied, "verified": False},
            message=message,
            verdict="unverified",
        )


class LockWorkstation(Tool):
    """Lock the session; a clean rundll32 return is the only confirmation there is."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _is_windows():
            return _unsupported(self.definition.id)
        try:
            windowless_popen(["rundll32.exe", "user32.dll,LockWorkStation"])
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="lock_failed",
                message="Windows did not accept the lock request.",
                result={"detail": str(exc)},
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"locking": True},
            message="Locking the screen.",
            verdict="done",
        )


class SleepPc(Tool):
    """Suspend the machine; the outcome arrives as the screen going dark."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _is_windows():
            return _unsupported(self.definition.id)
        try:
            windowless_popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="sleep_failed",
                message="Windows did not accept the sleep request.",
                result={"detail": str(exc)},
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"requested": True},
            message="Putting the PC to sleep.",
            verdict="started",
        )


class BatteryStatus(Tool):
    """Report battery percentage, charging state and remaining time."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _is_windows():
            return _unsupported(self.definition.id)
        try:
            battery = psutil.sensors_battery()
        except Exception as exc:  # noqa: BLE001 - psutil raises backend-specific errors
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="battery_unavailable",
                message="The battery state could not be read.",
                result={"detail": str(exc)},
                verdict="failed",
            )
        if battery is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"present": False},
                message="This machine has no battery.",
                verdict="done",
            )
        percent = int(round(float(battery.percent)))
        plugged_in = bool(battery.power_plugged)
        # psutil uses negative sentinels for "unknown" and "charging forever".
        seconds_left = int(battery.secsleft) if isinstance(battery.secsleft, int) else None
        if seconds_left is not None and seconds_left < 0:
            seconds_left = None
        state = "plugged in" if plugged_in else "on battery"
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "present": True,
                "percent": percent,
                "plugged_in": plugged_in,
                "seconds_left": seconds_left,
            },
            message=f"Battery is at {percent}%, {state}.",
            verdict="done",
        )


class EmptyRecycleBin(Tool):
    """Empty the Recycle Bin; an already-empty bin is the requested end state."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _is_windows():
            return _unsupported(self.definition.id)
        try:
            data = run_powershell_json(
                _RECYCLE_SCRIPT,
                timeout=self.definition.timeout_s,
            )
        except (PowerShellError, OSError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="recycle_bin_failed",
                message="Windows could not empty the Recycle Bin.",
                result={"detail": str(exc)},
                verdict="failed",
            )
        if data.get("ok") is not True:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="recycle_bin_failed",
                message="Windows could not empty the Recycle Bin.",
                result={
                    "detail": str(data.get("detail") or data.get("error") or "unknown"),
                },
                verdict="failed",
            )
        already_empty = bool(data.get("already_empty"))
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"emptied": not already_empty, "already_empty": already_empty},
            message=(
                "The Recycle Bin was already empty."
                if already_empty
                else "Emptied the Recycle Bin."
            ),
            verdict="done",
        )


# ── registration ────────────────────────────────────────────────────────


def register(registry: ToolRegistry) -> None:
    """Register the system-control tools on ``registry``."""
    registry.register(
        SetVolume(
            ToolDefinition(
                id="set_volume",
                description="Set the master volume to an exact percentage and confirm it.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "level": {"type": "integer", "minimum": 0, "maximum": 100},
                    },
                    "required": ["level"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="system:control",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        ChangeVolume(
            ToolDefinition(
                id="change_volume",
                description="Turn the volume up or down, mute, unmute or toggle mute.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["up", "down", "mute", "unmute", "toggle_mute"],
                        },
                        "steps": {"type": "integer", "minimum": 1, "maximum": 10},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="system:control",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        SetBrightness(
            ToolDefinition(
                id="set_brightness",
                description="Set the built-in display brightness to a percentage.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "level": {"type": "integer", "minimum": 0, "maximum": 100},
                    },
                    "required": ["level"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="system:control",
                timeout_s=20.0,
            )
        )
    )
    registry.register(
        LockWorkstation(
            ToolDefinition(
                id="lock_workstation",
                description="Lock the Windows session immediately.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="system:control",
                timeout_s=15.0,
            )
        )
    )
    registry.register(
        SleepPc(
            ToolDefinition(
                id="sleep_pc",
                description="Put the computer to sleep.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="system:power",
                timeout_s=15.0,
            )
        )
    )
    registry.register(
        BatteryStatus(
            ToolDefinition(
                id="battery_status",
                description="Report battery percentage, charging state and time left.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="system:read",
                timeout_s=15.0,
            )
        )
    )
    registry.register(
        EmptyRecycleBin(
            ToolDefinition(
                id="empty_recycle_bin",
                description="Empty the Recycle Bin permanently.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="files:delete",
                timeout_s=30.0,
            )
        )
    )
