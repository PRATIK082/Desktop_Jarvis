"""Hermetic tests for the screen-vision tools (capture, OCR, layout).

Every PowerShell and subprocess call is faked here: these tests never capture
the real screen and never depend on a display being attached. What they pin is
the honesty rule -- a script that says "ok" is not evidence; the PNG on disk is.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry
from jarvis.tools.win import vision

_CAPTURE_TOOL = "capture_screen"
_CAPTURE_BYTES = 4096
_CAPTURE_WIDTH = 1920
_CAPTURE_HEIGHT = 1080
_REGION = "10,20,300,400"
_REGION_VALUES = [10, 20, 300, 400]
_REGION_WIDTH = 300
_REGION_HEIGHT = 400
_CHAR_LIMIT = 200
_MONITOR_COUNT = 2
_DISPLAY_SCALE = 1.5
_SECOND_MONITOR_WIDTH = 2560
_EXPECTED_TIMEOUTS = {
    "capture_screen": 30.0,
    "read_screen_text": 45.0,
    "get_screen_layout": 20.0,
}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    vision.register(registry)
    return registry


class _FakeScripts:
    """Stands in for run_powershell_json; routes by the script it was handed."""

    def __init__(
        self, *, ocr_text: str = "hello from ocr", layout: dict[str, Any] | None = None
    ) -> None:
        self.ocr_text = ocr_text
        self.layout = layout
        self.capture_paths: list[str] = []
        self.ocr_calls = 0
        self.capture_calls = 0
        self.write_capture = True
        self.capture_bytes = _CAPTURE_BYTES
        self.capture_json: dict[str, Any] | None = None

    def __call__(
        self, script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        del timeout
        if script == vision._CAPTURE_SCRIPT:
            self.capture_calls += 1
            payload = json.loads(stdin_text or "{}")
            path = str(payload["path"])
            self.capture_paths.append(path)
            if self.write_capture:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"P" * self.capture_bytes)
            if self.capture_json is not None:
                return self.capture_json
            return {
                "ok": True,
                "path": path,
                "width": _CAPTURE_WIDTH,
                "height": _CAPTURE_HEIGHT,
            }
        if script == vision._WINDOWS_OCR_SCRIPT:
            self.ocr_calls += 1
            return {"ok": True, "text": self.ocr_text}
        if script == vision._LAYOUT_SCRIPT:
            return self.layout or _layout_payload()
        message = f"unexpected script: {script[:80]}"
        raise AssertionError(message)


def _layout_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "monitors": [
            {
                "index": 0,
                "device": r"\\.\DISPLAY1",
                "primary": True,
                "bounds": {"x": 0, "y": 0, "width": _CAPTURE_WIDTH, "height": _CAPTURE_HEIGHT},
                "resolution": "1920x1080",
                "scale": _DISPLAY_SCALE,
            },
            {
                "index": 1,
                "device": r"\\.\DISPLAY2",
                "primary": False,
                "bounds": {"x": 1920, "y": 0, "width": _SECOND_MONITOR_WIDTH, "height": 1440},
                "resolution": "2560x1440",
                "scale": _DISPLAY_SCALE,
            },
        ],
        "count": _MONITOR_COUNT,
        "scale": _DISPLAY_SCALE,
        "virtual_screen": {"x": 0, "y": 0, "width": 4480, "height": 1440},
    }


def _nt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision, "_IS_WINDOWS", True)


def _no_tesseract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision.shutil, "which", lambda _name: None)


def _tesseract_at(
    monkeypatch: pytest.MonkeyPatch, path: str = r"C:\Tools\tesseract.exe"
) -> None:
    monkeypatch.setattr(vision.shutil, "which", lambda _name: path)


# --- capture_screen -----------------------------------------------------


def test_capture_rejects_bad_region_before_running_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        message = "no capture script may run for an invalid region"
        raise AssertionError(message)

    monkeypatch.setattr(vision, "run_powershell_json", fail)

    result = _registry().execute(_CAPTURE_TOOL, {"region": "0,0,0,100"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "bad_region"
    assert result.message


@pytest.mark.parametrize("region", ["1,2,3", "a,b,c,d", "-5,0,100,100", "0,0,30000,100"])
def test_capture_rejects_malformed_regions(
    monkeypatch: pytest.MonkeyPatch, region: str
) -> None:
    _nt(monkeypatch)
    monkeypatch.setattr(
        vision,
        "run_powershell_json",
        lambda *_a, **_k: pytest.fail("PowerShell must not run for a bad region"),
    )

    result = _registry().execute(_CAPTURE_TOOL, {"region": region})

    assert result.error_code == "bad_region"
    assert result.verdict == "ask"


def test_capture_verified_file_reports_done_with_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    target = tmp_path / "shot.png"

    result = _registry().execute(_CAPTURE_TOOL, {"monitor": 1, "path": str(target)})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["path"] == str(target)
    assert result.result["bytes"] == _CAPTURE_BYTES
    assert result.result["width"] == _CAPTURE_WIDTH
    assert result.result["height"] == _CAPTURE_HEIGHT
    assert target.is_file()
    assert fake.capture_calls == 1


def test_capture_passes_region_as_values_on_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    seen: list[dict[str, Any]] = []

    def fake(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        del timeout
        assert script == vision._CAPTURE_SCRIPT
        payload = json.loads(stdin_text or "{}")
        seen.append(payload)
        Path(payload["path"]).write_bytes(b"P" * _CAPTURE_BYTES)
        return {
            "ok": True,
            "path": payload["path"],
            "width": _REGION_WIDTH,
            "height": _REGION_HEIGHT,
        }

    monkeypatch.setattr(vision, "run_powershell_json", fake)
    target = tmp_path / "region.png"

    result = _registry().execute(
        _CAPTURE_TOOL,
        {"monitor": 2, "region": _REGION, "path": str(target)},
    )

    assert result.ok is True
    assert seen == [{"monitor": 2, "region": _REGION_VALUES, "path": str(target)}]
    assert result.result["width"] == _REGION_WIDTH
    assert result.result["height"] == _REGION_HEIGHT


def test_capture_missing_file_is_capture_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    fake.write_capture = False
    monkeypatch.setattr(vision, "run_powershell_json", fake)

    result = _registry().execute(_CAPTURE_TOOL, {"path": str(tmp_path / "missing.png")})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "capture_failed"
    assert result.message


def test_capture_tiny_file_is_capture_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    fake.capture_bytes = 10
    monkeypatch.setattr(vision, "run_powershell_json", fake)

    result = _registry().execute(_CAPTURE_TOOL, {"path": str(tmp_path / "tiny.png")})

    assert result.ok is False
    assert result.error_code == "capture_failed"


def test_capture_script_error_is_capture_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    fake.capture_json = {"ok": False, "error": "monitor index 9 does not exist"}
    monkeypatch.setattr(vision, "run_powershell_json", fake)

    result = _registry().execute(
        _CAPTURE_TOOL, {"monitor": 9, "path": str(tmp_path / "x.png")}
    )

    assert result.ok is False
    assert result.error_code == "capture_failed"
    assert "monitor index 9" in (result.message or "")


def test_capture_defaults_under_jarvis_screenshots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    monkeypatch.setattr(vision.os.path, "expanduser", lambda _p: str(tmp_path))

    result = _registry().execute(_CAPTURE_TOOL, {})

    assert result.ok is True
    path = Path(str(result.result["path"]))
    assert path.parent == tmp_path / ".jarvis" / "screenshots"
    assert path.name.startswith("screen-")
    assert path.suffix == ".png"


# --- read_screen_text ---------------------------------------------------


def test_read_screen_text_uses_tesseract_when_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _tesseract_at(monkeypatch)
    commands: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        return subprocess.CompletedProcess(
            args=args, returncode=0, stdout="the error says: disk full\n", stderr=""
        )

    monkeypatch.setattr(vision.subprocess, "run", fake_run)

    result = _registry().execute("read_screen_text", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["engine"] == "tesseract"
    assert result.result["text"] == "the error says: disk full"
    assert result.result["chars"] == len("the error says: disk full")
    assert result.result["truncated"] is False
    assert fake.ocr_calls == 0
    assert len(commands) == 1
    assert commands[0][0] == r"C:\Tools\tesseract.exe"
    assert commands[0][2:] == ["stdout", "--psm", "6"]


def test_read_screen_text_falls_back_to_windows_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts(ocr_text="Error 0x80070005: access denied")
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)
    monkeypatch.setattr(
        vision.subprocess,
        "run",
        lambda *_a, **_k: pytest.fail("tesseract must not run when it is not installed"),
    )

    result = _registry().execute("read_screen_text", {"monitor": 0})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["engine"] == "windows"
    assert result.result["text"] == "Error 0x80070005: access denied"
    assert fake.ocr_calls == 1


def test_read_screen_text_without_any_engine_is_ocr_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)

    def no_windows_ocr(
        script: str, *, timeout: float = 20.0, stdin_text: str | None = None
    ) -> dict[str, Any]:
        del timeout
        if script == vision._CAPTURE_SCRIPT:
            payload = json.loads(stdin_text or "{}")
            Path(payload["path"]).write_bytes(b"P" * _CAPTURE_BYTES)
            return {"ok": True, "path": payload["path"], "width": 100, "height": 100}
        return {"ok": False, "error": "WinRT types are not available"}

    monkeypatch.setattr(vision, "run_powershell_json", no_windows_ocr)
    _no_tesseract(monkeypatch)

    result = _registry().execute("read_screen_text", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "ocr_unavailable"
    assert result.message == (
        "I can take a screenshot but no text-recognition engine is installed."
    )


def test_read_screen_text_with_empty_ocr_is_no_text_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts(ocr_text="   \n  ")
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)

    result = _registry().execute("read_screen_text", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "no_text_found"
    assert result.message == "I could not read any text on the screen."


def test_read_screen_text_clamps_max_chars_and_flags_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts(ocr_text="x" * 500)
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)

    result = _registry().execute("read_screen_text", {"max_chars": _CHAR_LIMIT})

    assert result.result["chars"] == _CHAR_LIMIT
    assert result.result["truncated"] is True
    assert len(str(result.result["text"])) == _CHAR_LIMIT


def test_read_screen_text_deletes_its_temp_png(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)

    result = _registry().execute("read_screen_text", {})

    assert result.ok is True
    assert len(fake.capture_paths) == 1
    temp_png = Path(fake.capture_paths[0])
    assert temp_png.suffix == ".png"
    assert not temp_png.exists()
    # The tool reports OCR output, never the throwaway screenshot path.
    assert "path" not in result.result


def test_read_screen_text_deletes_temp_file_on_early_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts(ocr_text="  ")
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)

    result = _registry().execute("read_screen_text", {})

    assert result.error_code == "no_text_found"
    assert len(fake.capture_paths) == 1
    assert not Path(fake.capture_paths[0]).exists()


def test_read_screen_text_never_raises_and_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nt(monkeypatch)
    fake = _FakeScripts()
    monkeypatch.setattr(vision, "run_powershell_json", fake)
    _no_tesseract(monkeypatch)

    def broken(_path: str) -> tuple[str, str]:
        message = "OCR exploded"
        raise RuntimeError(message)

    monkeypatch.setattr(vision, "_read_text", broken)

    result = _registry().execute("read_screen_text", {})

    assert result.ok is False
    assert result.error_code == "tool_error"
    assert len(fake.capture_paths) == 1
    assert not Path(fake.capture_paths[0]).exists()


def test_read_screen_text_rejects_bad_region(monkeypatch: pytest.MonkeyPatch) -> None:
    _nt(monkeypatch)
    monkeypatch.setattr(
        vision,
        "run_powershell_json",
        lambda *_a, **_k: pytest.fail("PowerShell must not run for a bad region"),
    )

    result = _registry().execute("read_screen_text", {"region": "nope"})

    assert result.error_code == "bad_region"
    assert result.verdict == "ask"


# --- get_screen_layout --------------------------------------------------


def test_get_screen_layout_reports_monitors(monkeypatch: pytest.MonkeyPatch) -> None:
    _nt(monkeypatch)
    monkeypatch.setattr(vision, "run_powershell_json", _FakeScripts())

    result = _registry().execute("get_screen_layout", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["count"] == _MONITOR_COUNT
    assert result.result["scale"] == _DISPLAY_SCALE
    assert result.result["monitors"][1]["bounds"]["width"] == _SECOND_MONITOR_WIDTH
    assert result.result["monitors"][1]["primary"] is False


def test_get_screen_layout_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _nt(monkeypatch)
    monkeypatch.setattr(
        vision,
        "run_powershell_json",
        lambda *_a, **_k: {"ok": False, "error": "no display attached"},
    )

    result = _registry().execute("get_screen_layout", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "screen_layout_failed"


# --- platform + metadata ------------------------------------------------


@pytest.mark.parametrize(
    "tool_id", ["capture_screen", "read_screen_text", "get_screen_layout"]
)
def test_tools_refuse_to_guess_on_non_windows(
    monkeypatch: pytest.MonkeyPatch, tool_id: str
) -> None:
    monkeypatch.setattr(vision, "_IS_WINDOWS", False)
    monkeypatch.setattr(
        vision,
        "run_powershell_json",
        lambda *_a, **_k: pytest.fail("no screen script may run off Windows"),
    )

    result = _registry().execute(tool_id, {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"


def test_screen_tool_metadata_is_scoped() -> None:
    definitions = {tool.id: tool for tool in _registry().list_tools()}

    assert definitions["capture_screen"].risk_level == RiskLevel.LEVEL_2
    assert definitions["capture_screen"].permission_category == "screen:capture"
    assert definitions["capture_screen"].timeout_s == _EXPECTED_TIMEOUTS["capture_screen"]

    assert definitions["read_screen_text"].risk_level == RiskLevel.LEVEL_1
    assert definitions["read_screen_text"].permission_category == "screen:read"
    assert definitions["read_screen_text"].timeout_s == _EXPECTED_TIMEOUTS["read_screen_text"]

    assert definitions["get_screen_layout"].risk_level == RiskLevel.LEVEL_1
    assert definitions["get_screen_layout"].permission_category == "screen:read"
    assert definitions["get_screen_layout"].timeout_s == _EXPECTED_TIMEOUTS["get_screen_layout"]
