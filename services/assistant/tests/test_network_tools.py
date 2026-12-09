"""Hermetic tests for the Wi-Fi/network tools (Windows netsh, stdlib only).

Every netsh invocation is mocked: these tests never touch the real network
stack. They pin the honesty rules that matter for voice output — a return code
of 0 is never spoken as success unless a re-read confirms the requested state.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

import jarvis.tools.registry as registry_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    MAX_SSID_LENGTH,
    MAX_WIFI_NETWORKS,
    build_default_registry,
)

_EXPECTED_SIGNAL = 82

_CONNECTED = """\
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel Wireless
    State                  : connected
    SSID                   : HomeNet
    BSSID                  : 00:11:22:33:44:55
    Signal                 : 82%
"""

_DISCONNECTED = """\
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel Wireless
    State                  : disconnected
    SSID                   :
    Signal                 : 0%
"""

_VISIBLE = "SSID 1 : HomeNet\n    Network type : Infrastructure\nSSID 2 : Cafe Guest\n"
_PROFILES = "    All User Profile     : HomeNet\n    All User Profile     : OldWork\n"


def _completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _fake_netsh(
    *,
    networks: str = _VISIBLE,
    profiles: str = _PROFILES,
    interfaces: str = _DISCONNECTED,
    connect_code: int = 0,
    disconnect_code: int = 0,
) -> Any:
    """Return a subprocess.run stand-in that routes by fixed netsh arguments."""

    def run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = " ".join(str(arg) for arg in args)
        if "show networks" in command:
            return _completed(networks)
        if "show profiles" in command:
            return _completed(profiles)
        if "show interfaces" in command:
            return _completed(interfaces)
        if " connect " in command:
            return _completed("Connection request was completed successfully.", connect_code)
        if " disconnect" in command:
            return _completed("Disconnect command completed.", disconnect_code)
        return _completed(returncode=1, stderr="unexpected netsh call: " + command)

    return run


def test_connect_wifi_does_not_report_done_when_recheck_shows_disconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    commands: list[str] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(" ".join(str(arg) for arg in args))
        return _fake_netsh(interfaces=_DISCONNECTED)(args, **kwargs)

    monkeypatch.setattr(registry_mod.subprocess, "run", run)

    result = build_default_registry().execute("connect_wifi", {"ssid": "HomeNet"})

    assert result.verdict != "done"
    assert result.verdict in ("failed", "unverified")
    assert result.ok is False
    assert any(" connect " in command for command in commands)
    assert any("show interfaces" in command for command in commands)
    assert result.result.get("connected") is False


def test_disconnect_wifi_does_not_report_done_when_status_still_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    commands: list[str] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(" ".join(str(arg) for arg in args))
        return _fake_netsh(interfaces=_CONNECTED)(args, **kwargs)

    monkeypatch.setattr(registry_mod.subprocess, "run", run)

    result = build_default_registry().execute("disconnect_wifi", {})

    assert result.verdict != "done"
    assert result.verdict in ("failed", "unverified")
    assert result.ok is False
    assert any(command.endswith("disconnect") for command in commands)
    assert result.result.get("connected") is True


@pytest.mark.parametrize(
    "ssid",
    [
        "Home&calc",
        "Home|Net",
        "a;b",
        "<script>",
        "a>b",
        "a'b",
        'a"b',
        "a\nb",
        "a`b",
        "$HOME",
        "100%",
    ],
)
def test_connect_wifi_rejects_shell_metacharacters_before_any_command(
    monkeypatch: pytest.MonkeyPatch, ssid: str
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    calls: list[Any] = []

    def run(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return _completed()

    monkeypatch.setattr(registry_mod.subprocess, "run", run)

    result = build_default_registry().execute("connect_wifi", {"ssid": ssid})

    assert result.ok is False
    assert result.error_code == "invalid_ssid"
    assert result.verdict == "failed"
    assert calls == []


def test_get_network_status_on_non_windows_is_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", False)

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no netsh command may run on a non-Windows host"
        raise AssertionError(message)

    monkeypatch.setattr(registry_mod.subprocess, "run", fail_if_called)

    result = build_default_registry().execute("get_network_status", {})

    assert result.ok is False
    assert result.verdict in ("ask", "failed")
    assert result.error_code == "unsupported_platform"
    assert result.message
    assert result.result.get("connected") is not True


def test_get_network_status_parses_connected_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        registry_mod.subprocess, "run", _fake_netsh(interfaces=_CONNECTED)
    )

    result = build_default_registry().execute("get_network_status", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["connected"] is True
    assert result.result["ssid"] == "HomeNet"
    assert result.result["signal_percent"] == _EXPECTED_SIGNAL
    assert result.result["interface"] == "Wi-Fi"


def test_get_network_status_without_wlan_service_is_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)

    def fail(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        del args
        return _completed(
            "The WLAN service is not running.",
            returncode=1,
            stderr="The WLAN service is not running.",
        )

    monkeypatch.setattr(registry_mod.subprocess, "run", fail)

    result = build_default_registry().execute("get_network_status", {})

    assert result.ok is False
    assert result.verdict in ("ask", "failed")
    assert result.error_code == "wlan_unavailable"
    assert result.result.get("connected") is not True


def test_list_wifi_networks_marks_saved_profiles_and_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    many = "\n".join(f"SSID {i} : Net{i}" for i in range(60))
    monkeypatch.setattr(
        registry_mod.subprocess,
        "run",
        _fake_netsh(networks=many, profiles="    All User Profile     : Net3\n"),
    )

    result = build_default_registry().execute("list_wifi_networks", {})

    assert result.ok is True
    assert result.verdict == "done"
    networks = result.result["networks"]
    assert len(networks) <= MAX_WIFI_NETWORKS
    assert result.result["truncated"] is True
    assert all(len(item["ssid"]) <= MAX_SSID_LENGTH for item in networks)
    net3 = [item for item in networks if item["ssid"] == "Net3"]
    assert net3 and net3[0]["saved"] is True
    net4 = [item for item in networks if item["ssid"] == "Net4"]
    assert net4 and net4[0]["saved"] is False


def test_connect_wifi_requires_visible_or_saved_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    commands: list[str] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(" ".join(str(arg) for arg in args))
        return _fake_netsh(networks="SSID 1 : Cafe Guest\n", profiles="")(args, **kwargs)

    monkeypatch.setattr(registry_mod.subprocess, "run", run)

    result = build_default_registry().execute("connect_wifi", {"ssid": "HiddenNet"})

    assert result.ok is False
    assert result.error_code == "ssid_not_available"
    assert result.verdict == "ask"
    assert not any(" connect " in command for command in commands)
    assert "profile" in (result.message or "").lower()


def test_connect_wifi_reports_done_only_after_confirmed_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        registry_mod.subprocess,
        "run",
        _fake_netsh(interfaces=_CONNECTED),
    )

    result = build_default_registry().execute("connect_wifi", {"ssid": "HomeNet"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["connected"] is True
    assert result.result["ssid"] == "HomeNet"


def test_disconnect_wifi_reports_done_only_after_confirmed_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry_mod, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        registry_mod.subprocess,
        "run",
        _fake_netsh(interfaces=_DISCONNECTED),
    )

    result = build_default_registry().execute("disconnect_wifi", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["connected"] is False


def test_network_tool_metadata_is_scoped() -> None:
    definitions = {tool.id: tool for tool in build_default_registry().list_tools()}
    assert definitions["get_network_status"].risk_level == RiskLevel.LEVEL_1
    assert definitions["get_network_status"].permission_category == "network:read"
    assert definitions["list_wifi_networks"].risk_level == RiskLevel.LEVEL_1
    assert definitions["list_wifi_networks"].permission_category == "network:read"
    assert definitions["connect_wifi"].risk_level == RiskLevel.LEVEL_2
    assert definitions["connect_wifi"].permission_category == "network:write"
    assert definitions["disconnect_wifi"].risk_level == RiskLevel.LEVEL_2
    assert definitions["disconnect_wifi"].permission_category == "network:write"
