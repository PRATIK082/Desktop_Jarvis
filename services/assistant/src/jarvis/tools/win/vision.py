"""Screen vision for the Windows action layer (Agent.md §10).

Three capabilities, one module, because capture is the shared primitive:

* ``capture_screen``   — write one monitor, a region, or the whole desktop to PNG.
* ``read_screen_text`` — capture to a temp PNG and OCR it.
* ``get_screen_layout`` — describe the monitors so "the second screen" resolves.

Safety rule for everything below: the scripts are fixed text written here. The
monitor index, the region and the output path travel as one JSON object on
stdin and are only ever *values* inside the script, so nothing a user says can
become code.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult
from jarvis.tools.win.common import NO_WINDOW, PowerShellError, run_powershell_json

# Derived once, like registry.py: tests flip it to exercise the non-Windows path
# without pretending to be Windows for every other module in the process.
_IS_WINDOWS = os.name == "nt"

# A region is x,y,width,height. Bounds chosen to reject typos (a 2-pixel or a
# 90000-pixel capture) before PowerShell allocates anything.
_MAX_REGION_SIDE = 20000
_REGION_PART_COUNT = 4

# A "successful" Save that leaves a tiny file is not a screenshot; it is a
# truncated or blank write. 1024 bytes is the smallest plausible PNG header
# plus one scanline for any real screen.
_MIN_CAPTURE_BYTES = 1024

_DEFAULT_MAX_CHARS = 4000
_MIN_MAX_CHARS = 200
_MAX_MAX_CHARS = 12000

# Kept under each tool's ToolDefinition timeout so the tool answers with a
# result instead of being killed by the policy engine.
_CAPTURE_TIMEOUT_S = 25.0
_READ_CAPTURE_TIMEOUT_S = 20.0
_OCR_TIMEOUT_S = 20.0
_LAYOUT_TIMEOUT_S = 15.0

_SCREENSHOT_SUBDIR = (".jarvis", "screenshots")

_CAPTURE_SCRIPT = """
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Drawing
    Add-Type -AssemblyName System.Windows.Forms
    $payload = [Console]::In.ReadToEnd() | ConvertFrom-Json

    $region = $payload.region
    if ($null -ne $region) {
        $bounds = [System.Drawing.Rectangle]::new(
            [int]$region[0], [int]$region[1], [int]$region[2], [int]$region[3])
    } elseif ([int]$payload.monitor -lt 0) {
        $bounds = [System.Windows.Forms.SystemInformation]::VirtualScreen
    } else {
        $screens = [System.Windows.Forms.Screen]::AllScreens
        $index = [int]$payload.monitor
        if ($index -ge $screens.Length) {
            @{ ok = $false; error = "monitor index $index does not exist" } |
                ConvertTo-Json -Compress
            exit 0
        }
        $bounds = $screens[$index].Bounds
    }

    $width = [int]$bounds.Width
    $height = [int]$bounds.Height
    if ($width -le 0 -or $height -le 0) {
        @{ ok = $false; error = 'the screen reported empty bounds' } |
            ConvertTo-Json -Compress
        exit 0
    }

    $bitmap = [System.Drawing.Bitmap]::new($width, $height)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    $graphics.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)

    $directory = [System.IO.Path]::GetDirectoryName($payload.path)
    if (-not [string]::IsNullOrEmpty($directory)) {
        [System.IO.Directory]::CreateDirectory($directory) | Out-Null
    }
    $bitmap.Save($payload.path, [System.Drawing.Imaging.ImageFormat]::Png)

    $graphics.Dispose()
    $bitmap.Dispose()
    @{ ok = $true; path = $payload.path; width = $width; height = $height } |
        ConvertTo-Json -Compress
} catch {
    @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
}
""".strip()

# WinRT OCR from Windows PowerShell 5.1. There is no native await for
# IAsyncOperation<T>, so one generic AsTask helper is built from the runtime
# extensions, then each step is awaited through it. The image path arrives on
# stdin; the script itself never contains user text.
_WINDOWS_OCR_SCRIPT = """
$ErrorActionPreference = 'Stop'
try {
    $payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime] |
        Out-Null
    [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime] |
        Out-Null
    [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType=WindowsRuntime] |
        Out-Null

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]

    function Await($operation, $resultType) {
        $asTask = $asTaskGeneric.MakeGenericMethod($resultType)
        $netTask = $asTask.Invoke($null, @($operation))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }

    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) {
        @{ ok = $false; error = 'no OCR language pack is installed' } |
            ConvertTo-Json -Compress
        exit 0
    }

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($payload.path)) `
        ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) `
        ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) `
        ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) `
        ([Windows.Graphics.Imaging.SoftwareBitmap])
    $ocr = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

    @{ ok = $true; text = $ocr.Text } | ConvertTo-Json -Compress
} catch {
    @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
}
""".strip()

_LAYOUT_SCRIPT = """
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing

    $scale = 1.0
    try {
        $graphics = [System.Drawing.Graphics]::FromHwnd([IntPtr]::Zero)
        $scale = [math]::Round($graphics.DpiX / 96.0, 2)
        $graphics.Dispose()
    } catch {
        $scale = 1.0
    }

    $screens = [System.Windows.Forms.Screen]::AllScreens
    $monitors = @()
    for ($i = 0; $i -lt $screens.Length; $i++) {
        $screen = $screens[$i]
        $monitors += @{
            index = $i
            device = $screen.DeviceName
            primary = [bool]$screen.Primary
            bounds = @{
                x = [int]$screen.Bounds.X
                y = [int]$screen.Bounds.Y
                width = [int]$screen.Bounds.Width
                height = [int]$screen.Bounds.Height
            }
            working_area = @{
                x = [int]$screen.WorkingArea.X
                y = [int]$screen.WorkingArea.Y
                width = [int]$screen.WorkingArea.Width
                height = [int]$screen.WorkingArea.Height
            }
            resolution = ('{0}x{1}' -f $screen.Bounds.Width, $screen.Bounds.Height)
            scale = $scale
        }
    }

    $virtual = [System.Windows.Forms.SystemInformation]::VirtualScreen
    @{
        ok = $true
        monitors = $monitors
        count = $monitors.Count
        scale = $scale
        virtual_screen = @{
            x = [int]$virtual.X
            y = [int]$virtual.Y
            width = [int]$virtual.Width
            height = [int]$virtual.Height
        }
    } | ConvertTo-Json -Depth 6 -Compress
} catch {
    @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
}
""".strip()


def _unsupported(tool_id: str) -> ToolResult:
    return ToolResult(
        tool_id=tool_id,
        ok=False,
        error_code="unsupported_platform",
        message="Looking at the screen needs Windows; this host cannot capture it.",
        verdict="failed",
    )


def _run_tool(tool_id: str, action: Callable[[], ToolResult]) -> ToolResult:
    """Run one tool body: the ``Tool`` contract is that execute never raises."""
    try:
        return action()
    except Exception as exc:  # noqa: BLE001 - a tool reports failure, it never raises
        message = f"{tool_id} failed unexpectedly: {exc}"
        return ToolResult(
            tool_id=tool_id,
            ok=False,
            error_code="tool_error",
            message=message,
            verdict="failed",
        )


def _parse_region(raw: Any) -> tuple[int, int, int, int] | None:
    """Parse ``"x,y,width,height"``; None when no region was asked for.

    Raises ValueError with a spoken-ready message when the string cannot be a
    real desktop rectangle. Bounds are validated here, before PowerShell ever
    allocates a bitmap.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != _REGION_PART_COUNT:
        message = "the region needs four numbers: x,y,width,height"
        raise ValueError(message)
    try:
        x, y, width, height = (int(part, 10) for part in parts)
    except ValueError as exc:
        message = "the region values must be whole numbers: x,y,width,height"
        raise ValueError(message) from exc
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        message = "the region needs a non-negative x and y, and a positive width and height"
        raise ValueError(message)
    if width > _MAX_REGION_SIDE or height > _MAX_REGION_SIDE:
        message = f"the region is larger than {_MAX_REGION_SIDE} pixels on a side"
        raise ValueError(message)
    return x, y, width, height


def _monitor_index(raw: Any) -> int:
    """Coerce the monitor argument; -1 means "every screen"."""
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


def _clamp_chars(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_CHARS
    return max(_MIN_MAX_CHARS, min(_MAX_MAX_CHARS, value))


def _output_path(raw: Any) -> str:
    """Resolve the PNG destination, defaulting under ~/.jarvis/screenshots."""
    text = "" if raw is None else str(raw).strip()
    if text:
        return os.path.abspath(os.path.expanduser(text))
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    directory = os.path.join(os.path.expanduser("~"), *_SCREENSHOT_SUBDIR)
    return os.path.join(directory, f"screen-{stamp}.png")


def _image_bytes(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _capture_png(
    monitor: int,
    region: tuple[int, int, int, int] | None,
    path: str,
    timeout: float,
) -> dict[str, Any]:
    """Run the fixed capture script; the request is JSON on stdin."""
    payload = json.dumps(
        {
            "monitor": monitor,
            "region": list(region) if region is not None else None,
            "path": path,
        }
    )
    return run_powershell_json(_CAPTURE_SCRIPT, timeout=timeout, stdin_text=payload)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _capture_verified(
    monitor: int,
    region: tuple[int, int, int, int] | None,
    path: str,
    timeout: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Capture to ``path``; return ``(facts, error)``.

    A script exit code is not evidence: the file on disk is. On success
    ``facts`` holds the bytes actually written plus the size the script claims,
    so callers never report a number they did not verify.
    """
    try:
        data = _capture_png(monitor, region, path, timeout)
    except (OSError, subprocess.SubprocessError, PowerShellError) as exc:
        return None, f"the screen capture failed: {exc}"
    if data.get("ok") is not True:
        return None, str(data.get("error") or "the screen capture failed")
    size = _image_bytes(path)
    if size is None:
        return None, "the screenshot file was not written"
    if size <= _MIN_CAPTURE_BYTES:
        return None, "the screenshot file came out empty"
    return {
        "bytes": size,
        "width": _as_int(data.get("width")),
        "height": _as_int(data.get("height")),
    }, None


def _tesseract_text(executable: str, image_path: str) -> str:
    """OCR one PNG with tesseract on PATH; empty string means nothing readable."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv; exe resolved from PATH
            [executable, image_path, "stdout", "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=_OCR_TIMEOUT_S,
            creationflags=NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout or ""


def _windows_ocr_text(image_path: str) -> str | None:
    """OCR through Windows' built-in engine; None means the engine is missing."""
    payload = json.dumps({"path": image_path})
    try:
        data = run_powershell_json(
            _WINDOWS_OCR_SCRIPT, timeout=_OCR_TIMEOUT_S, stdin_text=payload
        )
    except (OSError, subprocess.SubprocessError, PowerShellError):
        return None
    if data.get("ok") is not True:
        return None
    text = data.get("text")
    return text if isinstance(text, str) else ""


def _read_text(image_path: str) -> tuple[str, str]:
    """Return ``(text, engine)``; engine is "" when no engine could run.

    Tesseract is preferred when installed (it is faster and does not need a
    language pack). Windows OCR is the fallback, so a machine with neither still
    gets an honest "I cannot read the screen" instead of a fake answer.
    """
    attempted = ""
    tesseract = shutil.which("tesseract")
    if tesseract is not None:
        attempted = "tesseract"
        text = _tesseract_text(tesseract, image_path)
        if text.strip():
            return text.strip(), "tesseract"
    windows_text = _windows_ocr_text(image_path)
    if windows_text is not None:
        attempted = "windows"
        if windows_text.strip():
            return windows_text.strip(), "windows"
    return "", attempted


class CaptureScreen(Tool):
    """Level 2: write the screen to a PNG and verify the file on disk."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return _run_tool(self.definition.id, lambda: self._capture(args))

    def _capture(self, args: dict[str, Any]) -> ToolResult:
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id)
        try:
            region = _parse_region(args.get("region"))
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="bad_region",
                message=str(exc),
                verdict="ask",
            )
        path = _output_path(args.get("path"))
        image, error = _capture_verified(
            _monitor_index(args.get("monitor", -1)),
            region,
            path,
            _CAPTURE_TIMEOUT_S,
        )
        if image is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="capture_failed",
                message=error or "the screen capture failed",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "path": path,
                "width": image["width"],
                "height": image["height"],
                "bytes": image["bytes"],
            },
            verdict="done",
        )


class ReadScreenText(Tool):
    """Level 1: read the words on screen with tesseract or Windows OCR."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return _run_tool(self.definition.id, lambda: self._read(args))

    def _read(self, args: dict[str, Any]) -> ToolResult:
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id)
        try:
            region = _parse_region(args.get("region"))
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="bad_region",
                message=str(exc),
                verdict="ask",
            )
        limit = _clamp_chars(args.get("max_chars", _DEFAULT_MAX_CHARS))
        handle, temp_path = tempfile.mkstemp(prefix="jarvis-screen-", suffix=".png")
        os.close(handle)
        try:
            image, error = _capture_verified(
                _monitor_index(args.get("monitor", -1)),
                region,
                temp_path,
                _READ_CAPTURE_TIMEOUT_S,
            )
            if image is None:
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="capture_failed",
                    message=error or "the screen capture failed",
                    verdict="failed",
                )
            text, engine = _read_text(temp_path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
        if not engine:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="ocr_unavailable",
                message="I can take a screenshot but no text-recognition engine is installed.",
                verdict="failed",
            )
        if not text:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="no_text_found",
                message="I could not read any text on the screen.",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "text": text[:limit],
                "chars": len(text[:limit]),
                "engine": engine,
                "truncated": len(text) > limit,
            },
            verdict="done",
        )


class GetScreenLayout(Tool):
    """Level 1: report monitors, bounds, resolution and display scale."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return _run_tool(self.definition.id, self._layout)

    def _layout(self) -> ToolResult:
        if not _IS_WINDOWS:
            return _unsupported(self.definition.id)
        try:
            data = run_powershell_json(_LAYOUT_SCRIPT, timeout=_LAYOUT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError, PowerShellError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="screen_layout_failed",
                message=f"Windows could not report the display layout: {exc}",
                verdict="failed",
            )
        if data.get("ok") is not True:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="screen_layout_failed",
                message=str(data.get("error") or "Windows did not report the display layout."),
                verdict="failed",
            )
        raw_monitors = data.get("monitors")
        monitors: list[Any] = raw_monitors if isinstance(raw_monitors, list) else []
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "monitors": monitors,
                "count": len(monitors),
                "scale": data.get("scale"),
                "virtual_screen": data.get("virtual_screen"),
            },
            verdict="done",
        )


def register(registry: ToolRegistry) -> None:
    """Register the screen tools (called by build_default_registry)."""
    registry.register(
        CaptureScreen(
            ToolDefinition(
                id="capture_screen",
                description=(
                    "Take a screenshot of a monitor, a region, or every screen and "
                    "save it as a PNG."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "monitor": {
                            "type": "integer",
                            "description": "Monitor index; -1 captures every screen.",
                        },
                        "region": {
                            "type": "string",
                            "description": "Area to capture as x,y,width,height.",
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "Where to write the PNG (default: ~/.jarvis/screenshots)."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "width": {"type": "integer"},
                        "height": {"type": "integer"},
                        "bytes": {"type": "integer"},
                    },
                    "required": ["path", "bytes"],
                },
                risk_level=RiskLevel.LEVEL_2,
                permission_category="screen:capture",
                timeout_s=30.0,
            )
        )
    )
    registry.register(
        ReadScreenText(
            ToolDefinition(
                id="read_screen_text",
                description="Read the text currently visible on screen with OCR.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "monitor": {
                            "type": "integer",
                            "description": "Monitor index; -1 reads every screen.",
                        },
                        "region": {
                            "type": "string",
                            "description": "Area to read as x,y,width,height.",
                        },
                        "max_chars": {
                            "type": "integer",
                            "description": "Maximum characters to return (200-12000).",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "chars": {"type": "integer"},
                        "engine": {"type": "string", "enum": ["tesseract", "windows"]},
                        "truncated": {"type": "boolean"},
                    },
                    "required": ["text", "chars", "engine"],
                },
                risk_level=RiskLevel.LEVEL_1,
                permission_category="screen:read",
                timeout_s=45.0,
            )
        )
    )
    registry.register(
        GetScreenLayout(
            ToolDefinition(
                id="get_screen_layout",
                description="List the monitors with their bounds, resolution and scale.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="screen:read",
                timeout_s=20.0,
            )
        )
    )
