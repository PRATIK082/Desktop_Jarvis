"""Hermetic tests for ``jarvis.diagnostics.run_doctor``.

Every check is exercised without touching the real user home, the sibling
user-data/act services, or the network. Modules are stubbed via ``sys.modules``
and network calls via a fake ``urlopen``.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import platform
import shutil
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast

import pytest

from jarvis import diagnostics

CHECK_KEYS = {"id", "label", "status", "detail", "fix"}
VALID_STATUSES = {"ok", "warn", "fail"}
MAX_OLLAMA_TIMEOUT_S = 2.0


class _Store:
    def __init__(
        self,
        snapshot: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._snapshot = snapshot if snapshot is not None else {}
        self._error = error

    def snapshot(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return self._snapshot


class _ActService:
    def __init__(
        self,
        state: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._state = state if state is not None else {}
        self._error = error

    def state(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return self._state


class _FakeResponse:
    status = 200

    def __init__(self, payload: Any) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> Literal[False]:
        return False


def _install_store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    snapshot: dict[str, Any] | None = None,
    error: Exception | None = None,
) -> None:
    module = ModuleType("jarvis.userdata.store")
    store = _Store(snapshot, error)
    module.get_user_data_store = lambda: store  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.userdata.store", module)


def _install_act(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state: dict[str, Any] | None = None,
    error: Exception | None = None,
) -> None:
    module = ModuleType("jarvis.act.service")
    service = _ActService(state, error)
    module.get_act_service = lambda: service  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.act.service", module)


def _fake_which(name: str) -> str | None:
    return f"/usr/bin/{name}" if name == "pwsh" else None


@pytest.fixture()
def stable_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("JARVIS_OLLAMA_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(diagnostics, "_data_dir", lambda: tmp_path / ".jarvis")
    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    _install_store(
        monkeypatch,
        snapshot={
            "bookmarks": [],
            "shortcuts": [],
            "apps": [],
            "app_notes": {},
            "preferences": {},
        },
    )
    _install_act(
        monkeypatch,
        state={"mode": "dry_run", "pending": None, "tasks": [], "notes": []},
    )


def _by_id(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    matches = [check for check in report["checks"] if check["id"] == check_id]
    assert len(matches) == 1, f"expected one check {check_id!r}, got {matches}"
    return cast("dict[str, Any]", matches[0])


def test_run_doctor_shape_and_default_checks(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden_urlopen(*_args: object, **_kwargs: object) -> Any:
        msg = "Ollama must not be probed by default"
        raise AssertionError(msg)

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)

    report = diagnostics.run_doctor()

    assert set(report) == {"healthy", "checks", "generated_at", "platform"}
    assert isinstance(report["healthy"], bool)
    assert report["platform"] == f"{sys.platform}/{platform.system()}"
    generated = datetime.fromisoformat(report["generated_at"])
    assert generated.tzinfo is not None

    assert isinstance(report["checks"], list)
    ids = [check["id"] for check in report["checks"]]
    assert len(ids) == len(set(ids))
    assert set(ids) == {
        "platform",
        "python",
        "powershell",
        "optional_dependencies",
        "windows_optional_dependencies",
        "data_dir",
        "userdata",
        "act_service",
        "environment",
    }
    assert "ollama" not in ids
    assert report["healthy"] is True
    assert all(check["status"] != "fail" for check in report["checks"])
    for check in report["checks"]:
        assert set(check) == CHECK_KEYS
        assert check["status"] in VALID_STATUSES
        for field in ("id", "label", "detail", "fix"):
            assert isinstance(check[field], str)
        if check["status"] == "ok":
            assert check["fix"] == ""


def test_ollama_check_only_when_requested(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, float | None]] = []

    def _fake_urlopen(url: str, timeout: float | None = None) -> _FakeResponse:
        calls.append((url, timeout))
        return _FakeResponse({"models": [{"name": "qwen2.5:3b"}, {"name": "bge-m3"}]})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    report = diagnostics.run_doctor(include_ollama=True)
    check = _by_id(report, "ollama")
    assert check["status"] == "ok"
    assert "2 model" in check["detail"]
    assert calls == [("http://127.0.0.1:11434/api/tags", diagnostics.OLLAMA_TIMEOUT_S)]
    assert diagnostics.OLLAMA_TIMEOUT_S <= MAX_OLLAMA_TIMEOUT_S

    monkeypatch.setenv("JARVIS_OLLAMA_URL", "http://localhost:9999/")
    report = diagnostics.run_doctor(include_ollama=True)
    assert _by_id(report, "ollama")["status"] == "ok"
    assert calls[-1][0] == "http://localhost:9999/api/tags"


def test_ollama_unreachable_and_empty_models_warn_without_raising(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _timeout(*_args: object, **_kwargs: object) -> Any:
        msg = "timed out"
        raise TimeoutError(msg)

    monkeypatch.setattr(urllib.request, "urlopen", _timeout)
    report = diagnostics.run_doctor(include_ollama=True)
    check = _by_id(report, "ollama")
    assert check["status"] == "warn"
    assert "not reachable" in check["detail"]
    assert check["fix"]
    assert report["healthy"] is True

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _FakeResponse({"models": []}),
    )
    report = diagnostics.run_doctor(include_ollama=True)
    check = _by_id(report, "ollama")
    assert check["status"] == "warn"
    assert "no models" in check["detail"]
    assert report["healthy"] is True


def test_ollama_invalid_scheme_warns_without_network(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden_urlopen(*_args: object, **_kwargs: object) -> Any:
        msg = "invalid URL must not be fetched"
        raise AssertionError(msg)

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    monkeypatch.setenv("JARVIS_OLLAMA_URL", "file:///etc/passwd")

    report = diagnostics.run_doctor(include_ollama=True)
    check = _by_id(report, "ollama")
    assert check["status"] == "warn"
    assert "Invalid Ollama URL" in check["detail"]
    assert report["healthy"] is True


def test_platform_check_windows_vs_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    status, detail, fix = diagnostics._check_platform()
    assert status == "ok"
    assert fix == ""
    assert detail

    monkeypatch.setattr(sys, "platform", "linux")
    status, detail, fix = diagnostics._check_platform()
    assert status == "warn"
    assert "Windows" in fix
    assert detail


def test_python_check_ok_and_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "version_info", (3, 11, 4))
    status, detail, fix = diagnostics._check_python()
    assert status == "ok"
    assert "3.11.4" in detail
    assert fix == ""

    monkeypatch.setattr(sys, "version_info", (3, 10, 9))
    status, detail, fix = diagnostics._check_python()
    assert status == "fail"
    assert "3.10.9" in detail
    assert "3.11" in fix


def test_powershell_check_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        if name == "powershell"
        else None,
    )
    status, detail, fix = diagnostics._check_powershell()
    assert status == "ok"
    assert "powershell=" in detail
    assert fix == ""

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    status, detail, fix = diagnostics._check_powershell()
    assert status == "warn"
    assert "Neither powershell nor pwsh" in detail
    assert "PATH" in fix


def test_optional_dependencies_warn_never_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def _partial(name: str) -> object | None:
        return None if name == "faster_whisper" else object()

    monkeypatch.setattr(importlib.util, "find_spec", _partial)
    status, detail, fix = diagnostics._check_optional_dependencies()
    assert status == "warn"
    assert "missing: faster_whisper" in detail
    assert "pypdf" in detail
    assert "pip install" in fix

    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    status, detail, fix = diagnostics._check_optional_dependencies()
    assert status == "ok"
    assert "pypdf" in detail
    assert "numpy" in detail
    assert "faster_whisper" in detail
    assert fix == ""

    def _raises(name: str) -> object | None:
        if name == "numpy":
            msg = "broken metadata"
            raise ValueError(msg)
        return object()

    monkeypatch.setattr(importlib.util, "find_spec", _raises)
    status, detail, fix = diagnostics._check_optional_dependencies()
    assert status == "warn"
    assert "missing: numpy" in detail
    assert fix


def test_windows_optional_dependencies_warn_with_pip_install_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages = {package for package, _module, _purpose in diagnostics.WINDOWS_OPTIONAL_MODULES}
    assert packages == {
        "pywin32",
        "uiautomation",
        "pyautogui",
        "pyperclip",
        "Pillow",
        "pygetwindow",
        "comtypes",
    }

    missing_modules = {"uiautomation", "PIL"}
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: None if name in missing_modules else object(),
    )
    status, detail, fix = diagnostics._check_windows_optional_dependencies()
    assert status == "warn"
    assert "Installed: pywin32" in detail
    assert "missing: uiautomation, Pillow" in detail
    assert "pip install uiautomation Pillow" in fix

    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    status, detail, fix = diagnostics._check_windows_optional_dependencies()
    assert status == "ok"
    assert fix == ""
    for package in packages:
        assert package in detail

    def _raises(name: str) -> object | None:
        if name == "win32api":
            msg = "broken metadata"
            raise ValueError(msg)
        return object()

    monkeypatch.setattr(importlib.util, "find_spec", _raises)
    status, detail, fix = diagnostics._check_windows_optional_dependencies()
    assert status == "warn"
    assert "missing: pywin32" in detail
    assert "pip install pywin32" in fix


def test_windows_optional_dependencies_check_in_report(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_modules = {
        module_name for _package, module_name, _purpose in diagnostics.WINDOWS_OPTIONAL_MODULES
    }

    def _find_spec(name: str) -> object | None:
        return None if name in missing_modules else object()

    def _forbidden_urlopen(*_args: object, **_kwargs: object) -> Any:
        msg = "doctor must not use the network for module checks"
        raise AssertionError(msg)

    monkeypatch.setattr(importlib.util, "find_spec", _find_spec)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)

    report = diagnostics.run_doctor()
    check = _by_id(report, "windows_optional_dependencies")
    assert set(check) == CHECK_KEYS
    assert check["status"] == "warn"
    assert "missing: pywin32" in check["detail"]
    assert "Pillow" in check["detail"]
    assert "pip install pywin32" in check["fix"]
    assert report["healthy"] is True

    def _boom() -> diagnostics.CheckResult:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(diagnostics, "_check_windows_optional_dependencies", _boom)
    report = diagnostics.run_doctor()
    check = _by_id(report, "windows_optional_dependencies")
    assert set(check) == CHECK_KEYS
    assert check["status"] == "warn"
    assert "RuntimeError" in check["detail"]
    assert check["fix"]
    assert report["healthy"] is True


def test_data_dir_writable_and_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    status, detail, fix = diagnostics._check_data_dir()
    expected = tmp_path / ".jarvis"
    assert status == "ok"
    assert str(expected) in detail
    assert fix == ""
    assert expected.is_dir()
    assert list(expected.glob(".doctor-*.tmp")) == []

    blocked_home = tmp_path / "blocked"
    blocked_home.mkdir()
    (blocked_home / ".jarvis").write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("HOME", str(blocked_home))
    monkeypatch.setenv("USERPROFILE", str(blocked_home))
    status, detail, fix = diagnostics._check_data_dir()
    assert status == "fail"
    assert "not writable" in detail
    assert fix


def test_data_dir_failure_marks_report_unhealthy(
    stable_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocked = tmp_path / "blocked-data"
    blocked.write_text("file in the way", encoding="utf-8")
    monkeypatch.setattr(diagnostics, "_data_dir", lambda: blocked / ".jarvis")

    report = diagnostics.run_doctor()
    check = _by_id(report, "data_dir")
    assert check["status"] == "fail"
    assert report["healthy"] is False


def test_userdata_check_ok_counts_and_failure(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_store(
        monkeypatch,
        snapshot={
            "bookmarks": [{"name": "a"}, {"name": "b"}],
            "shortcuts": [{"phrase": "c"}],
            "apps": [{"name": "x"}, {"name": "y"}, {"name": "z"}],
            "app_notes": {},
            "preferences": {},
        },
    )
    report = diagnostics.run_doctor()
    check = _by_id(report, "userdata")
    assert check["status"] == "ok"
    assert "2 bookmarks" in check["detail"]
    assert "1 shortcuts" in check["detail"]
    assert "3 apps" in check["detail"]

    _install_store(monkeypatch, error=ValueError("corrupt json"))
    report = diagnostics.run_doctor()
    check = _by_id(report, "userdata")
    assert check["status"] == "fail"
    assert "ValueError" in check["detail"]
    assert "corrupt json" in check["detail"]
    assert check["fix"]
    assert report["healthy"] is False


def test_userdata_missing_module_fails_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _missing_module(name: str) -> ModuleType:
        msg = f"No module named {name!r}"
        raise ModuleNotFoundError(msg)

    monkeypatch.setattr(importlib, "import_module", _missing_module)
    status, detail, fix = diagnostics._check_userdata()
    assert status == "fail"
    assert "ModuleNotFoundError" in detail
    assert fix


def test_act_check_ok_and_warn(stable_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_act(
        monkeypatch,
        state={
            "mode": "drive",
            "pending": {"id": "abc"},
            "tasks": [{"title": "one"}, {"title": "two"}],
            "notes": ["remember this"],
        },
    )
    report = diagnostics.run_doctor()
    check = _by_id(report, "act_service")
    assert check["status"] == "ok"
    assert "mode=drive" in check["detail"]
    assert "pending=yes" in check["detail"]
    assert "tasks=2" in check["detail"]
    assert "notes=1" in check["detail"]
    assert report["healthy"] is True

    _install_act(monkeypatch, error=RuntimeError("service unavailable"))
    report = diagnostics.run_doctor()
    check = _by_id(report, "act_service")
    assert check["status"] == "warn"
    assert "RuntimeError" in check["detail"]
    assert "service unavailable" in check["detail"]
    assert check["fix"]
    assert report["healthy"] is True


def test_environment_check_url_hints(stable_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    report = diagnostics.run_doctor()
    check = _by_id(report, "environment")
    assert check["status"] == "ok"
    assert check["fix"] == ""

    monkeypatch.setenv("JARVIS_OLLAMA_URL", "ftp://example.invalid")
    report = diagnostics.run_doctor()
    check = _by_id(report, "environment")
    assert check["status"] == "warn"
    assert "JARVIS_OLLAMA_URL=ftp://example.invalid" in check["detail"]
    assert "http://" in check["fix"]
    assert report["healthy"] is True

    monkeypatch.setenv("JARVIS_OLLAMA_URL", "http://localhost:11434")
    report = diagnostics.run_doctor()
    check = _by_id(report, "environment")
    assert check["status"] == "ok"
    assert "JARVIS_OLLAMA_URL=http://localhost:11434" in check["detail"]


def test_checks_never_raise_when_runner_crashes(
    stable_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom() -> diagnostics.CheckResult:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(diagnostics, "_check_platform", _boom)
    monkeypatch.setattr(diagnostics, "_check_act_service", _boom)
    monkeypatch.setattr(diagnostics, "_check_environment", _boom)

    report = diagnostics.run_doctor()

    platform_check = _by_id(report, "platform")
    assert platform_check["status"] == "fail"
    assert "RuntimeError" in platform_check["detail"]
    assert "boom" in platform_check["detail"]
    assert platform_check["fix"]

    for warn_id in ("act_service", "environment"):
        check = _by_id(report, warn_id)
        assert check["status"] == "warn"
        assert "RuntimeError" in check["detail"]
        assert check["fix"]

    assert report["healthy"] is False
    assert all(set(check) == CHECK_KEYS for check in report["checks"])
