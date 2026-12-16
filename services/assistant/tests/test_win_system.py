"""Hermetic tests for the Windows system-control tools.

Every PowerShell call, process launch and psutil read is faked here: these
tests never change the real volume, brightness or power state. They pin the
honesty rules that matter for voice output — a level is only ``done`` when it
was read back, and a keypress is never described as a measured change.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.win.system as system_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry

# Literals that would trip PLR2004 in comparisons live here instead.
_REQUESTED_LEVEL = 70
_WRONG_LEVEL = 20
_CLOSE_LEVEL = 69
_MAX_LEVEL = 100
_OUT_OF_RANGE_LEVEL = 150
_FRACTIONAL_LEVEL = 100.4
_FRACTIONAL_OVER = 100.6
_BRIGHTNESS_LEVEL = 60
_BRIGHTNESS_READ_BACK = 62
_BATTERY_PERCENT = 82
_BATTERY_SECONDS = 3600
_STEP_COUNT = 3
_FALLBACK_STEPS = 5  # (70 - 50) // 5 + 1
_DEFAULT_PRESSES = 2
_RECYCLE_TIMEOUT = 30.0

Responder = Callable[[str, dict[str, Any]], dict[str, Any]]


class _PowerShellRecorder:
    """Stand-in for run_powershell_json that records script and stdin payload."""

    def __init__(self, responder: Responder) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responder = responder

    def __call__(
        self,
        script: str,
        *,
        timeout: float = 20.0,
        stdin_text: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = json.loads(stdin_text) if stdin_text else {}
        self.calls.append({"script": script, "timeout": timeout, "payload": payload})
        return self._responder(script, payload)


@pytest.fixture(autouse=True)
def _pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every PowerShell and process call is faked; run the Windows paths anywhere."""
    monkeypatch.setattr(system_mod, "_is_windows", lambda: True)


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    system_mod.register(registry)
    return registry


def _run(tool_id: str, args: dict[str, Any]) -> Any:
    return _registry().execute(tool_id, args)


# ── set_volume ──────────────────────────────────────────────────────────


def test_set_volume_is_done_only_after_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(_script: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "engine": "coreaudio", "applied": payload["level"]}

    recorder = _PowerShellRecorder(respond)
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _REQUESTED_LEVEL})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {
        "engine": "coreaudio",
        "requested_level": _REQUESTED_LEVEL,
        "applied_level": _REQUESTED_LEVEL,
        "verified": True,
    }
    assert result.message == f"Volume set to {_REQUESTED_LEVEL}%."
    assert recorder.calls[0]["payload"] == {"level": _REQUESTED_LEVEL}


def test_set_volume_within_tolerance_is_done(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, payload: {
            "ok": True,
            "engine": "coreaudio",
            "applied": _CLOSE_LEVEL,
        }
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _REQUESTED_LEVEL})

    assert result.verdict == "done"
    assert result.result["applied_level"] == _CLOSE_LEVEL


def test_set_volume_is_unverified_when_read_back_does_not_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {"ok": True, "engine": "coreaudio", "applied": _WRONG_LEVEL}
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _REQUESTED_LEVEL})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["verified"] is False
    assert result.message is not None
    assert str(_REQUESTED_LEVEL) in result.message
    assert str(_WRONG_LEVEL) in result.message


def test_set_volume_falls_back_to_media_keys_on_compile_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(script: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if "IAudioEndpointVolume" in script:
            detail = "Add-Type failed"
            raise system_mod.PowerShellError(detail)
        return {"ok": True, "engine": "media_key"}

    recorder = _PowerShellRecorder(respond)
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _REQUESTED_LEVEL})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["engine"] == "media_key"
    assert result.result["direction"] == "up"
    assert result.result["steps"] == _FALLBACK_STEPS
    assert recorder.calls[1]["payload"] == {
        "vk": system_mod._VK_VOLUME_UP,
        "steps": _FALLBACK_STEPS,
    }
    # The message may not claim a level nobody read.
    assert result.message is not None
    assert not any(char.isdigit() for char in result.message)


def test_set_volume_falls_back_on_compile_failed_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(script: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if "IAudioEndpointVolume" in script:
            return {"ok": False, "engine": "coreaudio", "error": "compile_failed"}
        return {"ok": True, "engine": "media_key"}

    recorder = _PowerShellRecorder(respond)
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _WRONG_LEVEL})

    assert result.verdict == "unverified"
    assert result.result["engine"] == "media_key"
    assert result.result["direction"] == "down"


def test_set_volume_fails_when_no_engine_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {"ok": False, "engine": "coreaudio", "error": "no_device"}
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _REQUESTED_LEVEL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "volume_unavailable"
    assert len(recorder.calls) == 1


@pytest.mark.parametrize(
    "level",
    [
        _OUT_OF_RANGE_LEVEL,
        -1,
        _FRACTIONAL_OVER,
        "loud",
        None,
        True,
    ],
)
def test_set_volume_out_of_range_asks_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch, level: object
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True, "applied": 0})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": level})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "level_out_of_range"
    assert result.message == system_mod._LEVEL_MESSAGE
    assert recorder.calls == []


def test_set_volume_rounds_fractional_level_at_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(_script: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "applied": payload["level"]}

    recorder = _PowerShellRecorder(respond)
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_volume", {"level": _FRACTIONAL_LEVEL})

    assert result.verdict == "done"
    assert recorder.calls[0]["payload"] == {"level": _MAX_LEVEL}


# ── change_volume ───────────────────────────────────────────────────────


def test_change_volume_up_presses_media_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("change_volume", {"action": "up", "steps": _STEP_COUNT})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.message == "Turned the volume up."
    assert recorder.calls[0]["payload"] == {
        "vk": system_mod._VK_VOLUME_UP,
        "steps": _STEP_COUNT,
    }


def test_change_volume_defaults_to_two_presses(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("change_volume", {"action": "down"})

    assert result.message == "Turned the volume down."
    assert recorder.calls[0]["payload"] == {
        "vk": system_mod._VK_VOLUME_DOWN,
        "steps": _DEFAULT_PRESSES,
    }


def test_change_volume_mute_is_a_single_toggle_press(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("change_volume", {"action": "mute", "steps": _STEP_COUNT})

    assert result.message == "Pressed the mute key."
    assert recorder.calls[0]["payload"] == {"vk": system_mod._VK_VOLUME_MUTE, "steps": 1}


@pytest.mark.parametrize("action", ["shuffle", "", None])
def test_change_volume_rejects_unknown_actions(
    monkeypatch: pytest.MonkeyPatch, action: object
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("change_volume", {"action": action})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_action"
    assert recorder.calls == []


@pytest.mark.parametrize("steps", [0, 11, "many"])
def test_change_volume_rejects_impossible_step_counts(
    monkeypatch: pytest.MonkeyPatch, steps: object
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("change_volume", {"action": "up", "steps": steps})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_steps"
    assert recorder.calls == []


def test_change_volume_reports_failure_when_keys_cannot_be_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(_script: str, _payload: dict[str, Any]) -> dict[str, Any]:
        detail = "Add-Type failed"
        raise system_mod.PowerShellError(detail)

    monkeypatch.setattr(system_mod, "run_powershell_json", _PowerShellRecorder(respond))

    result = _run("change_volume", {"action": "up"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "media_key_failed"


# ── set_brightness ──────────────────────────────────────────────────────


def test_set_brightness_is_done_after_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {
            "ok": True,
            "requested": _BRIGHTNESS_LEVEL,
            "applied": _BRIGHTNESS_READ_BACK,
        }
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_brightness", {"level": _BRIGHTNESS_LEVEL})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["applied_level"] == _BRIGHTNESS_READ_BACK
    assert recorder.calls[0]["payload"] == {"level": _BRIGHTNESS_LEVEL}


def test_set_brightness_is_unverified_when_panel_disagrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True, "applied": 0})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_brightness", {"level": _BRIGHTNESS_LEVEL})

    assert result.verdict == "unverified"
    assert result.result["verified"] is False


def test_set_brightness_unsupported_display_is_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": False, "error": "unsupported"})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_brightness", {"level": _BRIGHTNESS_LEVEL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "brightness_unsupported"
    assert result.message == "This display does not support brightness control from software."


def test_set_brightness_query_failure_is_not_reported_as_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(_script: str, _payload: dict[str, Any]) -> dict[str, Any]:
        detail = "Invalid class"
        raise system_mod.PowerShellError(detail)

    monkeypatch.setattr(system_mod, "run_powershell_json", _PowerShellRecorder(respond))

    result = _run("set_brightness", {"level": _BRIGHTNESS_LEVEL})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "brightness_control_failed"


@pytest.mark.parametrize("level", [_OUT_OF_RANGE_LEVEL, "bright", None])
def test_set_brightness_out_of_range_asks(
    monkeypatch: pytest.MonkeyPatch, level: object
) -> None:
    recorder = _PowerShellRecorder(lambda _script, _payload: {"ok": True, "applied": 0})
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("set_brightness", {"level": level})

    assert result.verdict == "ask"
    assert result.error_code == "level_out_of_range"
    assert recorder.calls == []


# ── lock_workstation / sleep_pc ─────────────────────────────────────────


def _record_popen(commands: list[list[str]]) -> Callable[..., object]:
    def fake(command: list[str], **_kwargs: Any) -> object:
        commands.append(command)
        return object()

    return fake


def test_lock_workstation_uses_rundll32(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(system_mod, "windowless_popen", _record_popen(commands))

    result = _run("lock_workstation", {})

    assert commands == [["rundll32.exe", "user32.dll,LockWorkStation"]]
    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "Locking the screen."


def test_lock_workstation_reports_launch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_command: list[str], **_kwargs: Any) -> object:
        detail = "rundll32 missing"
        raise OSError(detail)

    monkeypatch.setattr(system_mod, "windowless_popen", fail)

    result = _run("lock_workstation", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "lock_failed"


def test_sleep_pc_is_started_not_done(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(system_mod, "windowless_popen", _record_popen(commands))

    result = _run("sleep_pc", {})

    assert commands == [["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]]
    assert result.ok is True
    assert result.verdict == "started"


# ── battery_status ──────────────────────────────────────────────────────


def test_battery_status_reports_a_present_battery(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = SimpleNamespace(
        percent=_BATTERY_PERCENT,
        power_plugged=False,
        secsleft=_BATTERY_SECONDS,
    )
    monkeypatch.setattr(system_mod.psutil, "sensors_battery", lambda: fake)

    result = _run("battery_status", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {
        "present": True,
        "percent": _BATTERY_PERCENT,
        "plugged_in": False,
        "seconds_left": _BATTERY_SECONDS,
    }
    assert result.message == f"Battery is at {_BATTERY_PERCENT}%, on battery."


def test_battery_status_on_a_desktop_is_done_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_mod.psutil, "sensors_battery", lambda: None)

    result = _run("battery_status", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {"present": False}
    assert result.message == "This machine has no battery."


# ── empty_recycle_bin ───────────────────────────────────────────────────


def test_empty_recycle_bin_reports_emptied(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {"ok": True, "already_empty": False}
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("empty_recycle_bin", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {"emptied": True, "already_empty": False}
    assert result.message == "Emptied the Recycle Bin."


def test_empty_recycle_bin_treats_the_already_empty_error_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {
            "ok": True,
            "already_empty": True,
            "detail": "The Recycle Bin is already empty.",
        }
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("empty_recycle_bin", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result == {"emptied": False, "already_empty": True}
    assert result.message == "The Recycle Bin was already empty."


def test_empty_recycle_bin_reports_a_real_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _PowerShellRecorder(
        lambda _script, _payload: {"ok": False, "error": "access_denied"}
    )
    monkeypatch.setattr(system_mod, "run_powershell_json", recorder)

    result = _run("empty_recycle_bin", {})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "recycle_bin_failed"


# ── platform guard and registration ─────────────────────────────────────


@pytest.mark.parametrize(
    ("tool_id", "args"),
    [
        ("set_volume", {"level": _REQUESTED_LEVEL}),
        ("change_volume", {"action": "up"}),
        ("set_brightness", {"level": _BRIGHTNESS_LEVEL}),
        ("lock_workstation", {}),
        ("sleep_pc", {}),
        ("battery_status", {}),
        ("empty_recycle_bin", {}),
    ],
)
def test_every_tool_refuses_a_non_windows_host(
    monkeypatch: pytest.MonkeyPatch, tool_id: str, args: dict[str, Any]
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        message = "no Windows action may run on a non-Windows host"
        raise AssertionError(message)

    monkeypatch.setattr(system_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(system_mod, "run_powershell_json", forbidden)
    monkeypatch.setattr(system_mod, "windowless_popen", forbidden)
    monkeypatch.setattr(system_mod.psutil, "sensors_battery", forbidden)

    result = _run(tool_id, args)

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"


def test_registered_metadata_matches_the_policy_contract() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    assert set(definitions) == {
        "set_volume",
        "change_volume",
        "set_brightness",
        "lock_workstation",
        "sleep_pc",
        "battery_status",
        "empty_recycle_bin",
    }
    for tool_id in ("set_volume", "change_volume", "set_brightness", "lock_workstation"):
        assert definitions[tool_id].risk_level == RiskLevel.LEVEL_2
        assert definitions[tool_id].permission_category == "system:control"
    assert definitions["sleep_pc"].risk_level == RiskLevel.LEVEL_3
    assert definitions["sleep_pc"].permission_category == "system:power"
    assert definitions["battery_status"].risk_level == RiskLevel.LEVEL_1
    assert definitions["battery_status"].permission_category == "system:read"
    assert definitions["empty_recycle_bin"].risk_level == RiskLevel.LEVEL_3
    assert definitions["empty_recycle_bin"].permission_category == "files:delete"
    assert definitions["set_volume"].input_schema["additionalProperties"] is False
    assert definitions["empty_recycle_bin"].timeout_s == _RECYCLE_TIMEOUT
