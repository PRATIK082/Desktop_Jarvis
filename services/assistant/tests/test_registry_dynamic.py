"""Hermetic tests for dynamic app launch/close, news search and registration.

Nothing here starts a real program, reads a real catalog or touches the
network: the dynamic helpers are monkeypatched with fakes so the contracts —
alias resolution, metacharacter rejection, safety refusals and honest verdicts
— are pinned without side effects.
"""

from __future__ import annotations

import io
import subprocess
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.registry as reg
from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel
from jarvis.tools.registry import (
    GOOGLE_NEWS_RSS_SEARCH,
    MAX_NEWS_ITEMS,
    MAX_NEWS_ITEMS_REQUEST,
    NEWS_FETCH_TIMEOUT_S,
    build_default_registry,
)
from jarvis.tools.win import apps as win_apps
from jarvis.userdata.store import UserDataStore


def _rss(count: int) -> bytes:
    items = "".join(
        f"<item><title>Story {i} - Example News</title>"
        f"<link>https://example.invalid/{i}</link>"
        f"<pubDate>Mon, 09 Dec 2026 10:00:00 GMT</pubDate>"
        f"<source url='https://example.invalid'>Example News</source></item>"
        for i in range(count)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>Feed</title>' + items + "</channel></rss>"
    ).encode("utf-8")


class _FakeProcess:
    def __init__(self, pid: int, name: str) -> None:
        self.info = {"pid": pid, "name": name}


def _completed(returncode: int = 0, stderr: str = "", stdout: str = "") -> Any:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# ── user-data alias resolution ──────────────────────────────────────────


def test_resolve_user_app_uses_user_data_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = UserDataStore(tmp_path / "userdata.json")
    store.add_app("My Editor", "code.exe", aliases=["editor"])
    store.add_app("Notes", "notepad.exe", aliases=["sticky notes"])
    monkeypatch.setattr(reg, "_get_user_data_store", lambda: store)

    entry = reg._resolve_user_app("editor")
    assert entry == {
        "name": "My Editor",
        "target": "code.exe",
        "source": "user_data",
    }
    assert reg._resolve_user_app("unknown-app") is None


# ── OpenApplication: dynamic resolution & verdicts ──────────────────────


def test_open_application_launches_user_data_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {"name": "Notepad", "target": "notepad.exe", "source": "user_data"},
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda target: r"C:\Windows\notepad.exe")
    launched: list[list[str]] = []
    expected_pid = 4242

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=expected_pid, poll=lambda: None)

    monkeypatch.setattr(reg.subprocess, "Popen", fake_popen)

    result = build_default_registry().execute("open_application", {"name": "my notes"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "Notepad"
    assert result.result["pid"] == expected_pid
    assert launched == [[r"C:\Windows\notepad.exe"]]


def test_open_application_accepts_user_data_shell_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {"name": "Settings", "target": "ms-settings:", "source": "user_data"},
    )
    launched: list[str] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute("open_application", {"name": "settings"})

    assert result.ok is True
    assert result.verdict == "done"
    assert launched == ["ms-settings:"]
    assert result.result["verified"] is False


@pytest.mark.parametrize(
    ("args", "expected_name"),
    [
        ({"application": "Excel", "mode": "new_window"}, "Excel"),
        ({"app": "Excel", "mode": "new_window"}, "Excel"),
        ({"target": "Excel", "mode": "new_window"}, "Excel"),
        ({"name": "Excel", "mode": "new_window"}, "Excel"),
    ],
)
def test_open_application_accepts_model_shaped_args_with_mode(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    expected_name: str,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {
            "name": expected_name,
            "target": "excel.exe",
            "source": "user_data",
        },
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda target: r"C:\Office\excel.exe")
    launched: list[list[str]] = []
    expected_pid = 321

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=expected_pid, poll=lambda: None)

    monkeypatch.setattr(reg.subprocess, "Popen", fake_popen)

    result = build_default_registry().execute("open_application", args)

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == expected_name
    assert result.result["pid"] == expected_pid
    assert launched == [[r"C:\Office\excel.exe"]]


@pytest.mark.parametrize(
    "file_path",
    [r"C:\Users\Me\notes.md", r"C:\Users\Me\readme.txt", "C:/Users/Me/todo.md"],
)
def test_open_application_opens_markdown_and_text_files_via_shell(
    monkeypatch: pytest.MonkeyPatch, file_path: str
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    launched: list[str] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute("open_application", {"name": file_path})

    expected = file_path.replace("/", "\\") if ":" in file_path else file_path
    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == expected
    assert launched == [expected]


def test_open_application_alias_with_punctuation_name_still_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {
            "name": "My Editor (Work)",
            "target": "editor.exe",
            "source": "user_data",
        }
        if name == "My Editor (Work)"
        else None,
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda target: r"C:\Apps\editor.exe")
    launched: list[list[str]] = []

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=55, poll=lambda: None)

    monkeypatch.setattr(reg.subprocess, "Popen", fake_popen)

    result = build_default_registry().execute(
        "open_application", {"name": "My Editor (Work)"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "My Editor (Work)"
    assert launched == [[r"C:\Apps\editor.exe"]]


def test_open_application_uses_installed_catalog_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {
            "status": "found",
            "name": "Figma",
            "target": "Figma.Figma_abc!App",
            "source": "store",
        },
    )
    scripts: list[str] = []
    monkeypatch.setattr(win_apps, "_running_images", lambda: {"explorer.exe"})
    monkeypatch.setattr(
        win_apps,
        "_launch_script",
        lambda *, target, source: f"Start-Process '{source}:{target}'",
    )

    def fake_run(script: str, **_kwargs: Any) -> Any:
        scripts.append(script)
        return _completed(0)

    monkeypatch.setattr(win_apps, "run_powershell", fake_run)
    monkeypatch.setattr(win_apps, "_await_new_process", lambda before, wait: "figma.exe")

    result = build_default_registry().execute("open_application", {"name": "figma"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["process"] == "figma.exe"
    assert result.result["verified"] is True
    assert scripts == ["Start-Process 'store:Figma.Figma_abc!App'"]


def test_open_application_catalog_launch_without_new_process_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {
            "status": "found",
            "name": "Figma",
            "target": "Figma.Figma_abc!App",
            "source": "store",
        },
    )
    monkeypatch.setattr(win_apps, "_running_images", lambda: {"explorer.exe"})
    monkeypatch.setattr(win_apps, "_launch_script", lambda *, target, source: "Start-Process 'x'")
    monkeypatch.setattr(win_apps, "run_powershell", lambda script, **_kw: _completed(0))
    monkeypatch.setattr(win_apps, "_await_new_process", lambda before, wait: None)

    result = build_default_registry().execute("open_application", {"name": "figma"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["verified"] is False


def test_open_application_ambiguous_catalog_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {"status": "ambiguous", "candidates": ["Photo A", "Photo B"]},
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda name: None)

    result = build_default_registry().execute("open_application", {"name": "photo"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "app_ambiguous"
    assert result.result["candidates"] == ["Photo A", "Photo B"]


def test_open_application_unknown_app_asks_without_launching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {"status": "not_found", "candidates": ["Notepad"]},
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda name: None)

    result = build_default_registry().execute("open_application", {"name": "notpad"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "app_not_found"
    assert "Notepad" in (result.message or "")


@pytest.mark.parametrize(
    "bad_name",
    ["", "   ", "notepad & calc", "calc;whoami", "$(calc)", "a|b", "bad\nname", "a/b"],
)
def test_open_application_rejects_shell_metacharacters(bad_name: str) -> None:
    result = build_default_registry().execute("open_application", {"name": bad_name})

    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert result.verdict == "failed"


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"mode": "new_window"},
        {"application": "   ", "mode": "new_window"},
        {"name": "", "app": "   "},
    ],
)
def test_open_application_missing_target_fails_before_launching(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)

    def forbidden(*_a: Any, **_k: Any) -> Any:
        message = "no launch may run without a target"
        raise AssertionError(message)

    monkeypatch.setattr(reg, "_resolve_user_app", forbidden)
    monkeypatch.setattr(reg, "_launch_with_shell", forbidden)
    monkeypatch.setattr(reg.subprocess, "Popen", forbidden)

    result = build_default_registry().execute("open_application", args)

    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert result.verdict == "failed"
    assert "application name" in (result.message or "").lower()


def test_open_application_rejects_unsafe_user_data_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {"name": "Bad", "target": "calc.exe && whoami", "source": "user_data"},
    )
    launched: list[Any] = []
    monkeypatch.setattr(reg.subprocess, "Popen", lambda *a, **k: launched.append((a, k)))

    result = build_default_registry().execute("open_application", {"name": "bad"})

    assert result.ok is False
    assert result.error_code == "invalid_target"
    assert result.verdict == "failed"
    assert launched == []


@pytest.mark.parametrize(
    "target",
    [
        "javascript:alert(1)",
        "data:text/html,hi",
        "vbscript:msgbox(1)",
        "file:///C:/Windows/System32/cmd.exe",
        "shell:startup",
    ],
)
def test_open_application_rejects_dangerous_target_schemes(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {"name": "Bad", "target": target, "source": "user_data"},
    )
    launched: list[Any] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute("open_application", {"name": "bad"})

    assert result.ok is False
    assert result.error_code == "invalid_target"
    assert launched == []


def test_open_application_user_target_without_new_process_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        reg,
        "_resolve_user_app",
        lambda name: {"name": "Mystery", "target": "mystery-app", "source": "user_data"},
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda target: None)
    monkeypatch.setattr(reg, "_running_process_names", lambda: {"explorer.exe"})
    monkeypatch.setattr(reg, "_start_process_powershell", lambda target: _completed(0))
    monkeypatch.setattr(reg, "_await_new_process", lambda before, wait: None)

    result = build_default_registry().execute("open_application", {"name": "mystery"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["launched"] is True


# ── OpenApplication: direct drives, paths, URLs, URIs, PATH fallback ────


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("C:\\", "C:\\"),
        ("C:/", "C:\\"),
        ("C:", "C:\\"),
        ("C drive", "C:\\"),
        ("c drive", "C:\\"),
        ("drive C", "C:\\"),
        ("the C drive", "C:\\"),
        (r"C:\Users\Me", r"C:\Users\Me"),
        ("C:/Users/Me", r"C:\Users\Me"),
    ],
)
def test_open_application_opens_drive_and_folder_paths(
    monkeypatch: pytest.MonkeyPatch, spoken: str, expected: str
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    launched: list[str] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute("open_application", {"name": spoken})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == expected
    assert result.result["launched"] is True
    assert result.result["verified"] is False
    assert result.message == f"Opened {expected}."
    assert launched == [expected]


def test_open_application_opens_url_in_default_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    opened: list[tuple[str, int]] = []

    def fake_open(url: str, new: int = 0) -> bool:
        opened.append((url, new))
        return True

    monkeypatch.setattr(reg.webbrowser, "open", fake_open)
    url = "https://example.com/search?q=jarvis&lang=en"

    result = build_default_registry().execute("open_application", {"name": url})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["url"] == url
    assert result.result["hostname"] == "example.com"
    assert result.result["opened"] is True
    assert result.message == "Opened example.com in the default browser."
    assert opened == [(url, 2)]


def test_open_application_url_falls_back_to_shell_when_browser_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(reg.webbrowser, "open", lambda *a, **k: False)
    launched: list[str] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute(
        "open_application", {"name": "https://example.com"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert launched == ["https://example.com"]


def test_open_application_opens_direct_shell_uri(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    launched: list[str] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute(
        "open_application", {"name": "ms-settings:"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == "ms-settings:"
    assert result.result["kind"] == "uri"
    assert result.message == "Opened ms-settings:."
    assert launched == ["ms-settings:"]


@pytest.mark.parametrize(
    "target",
    ["javascript:alert(1)", "file:///C:/Windows/System32/cmd.exe", "shell:startup"],
)
def test_open_application_rejects_dangerous_direct_schemes(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    launched: list[Any] = []
    monkeypatch.setattr(reg, "_launch_with_shell", launched.append)

    result = build_default_registry().execute("open_application", {"name": target})

    assert result.ok is False
    assert result.error_code == "invalid_target"
    assert result.verdict == "failed"
    assert launched == []


def test_open_application_missing_path_fails_friendly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)

    def missing(path: str) -> None:
        raise FileNotFoundError(path)

    monkeypatch.setattr(reg, "_launch_with_shell", missing)

    result = build_default_registry().execute(
        "open_application", {"name": r"C:\DoesNotExist"}
    )

    assert result.ok is False
    assert result.error_code == "path_not_found"
    assert result.verdict == "failed"
    assert "could not find" in (result.message or "").lower()


def test_open_application_falls_back_to_path_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {"status": "not_found", "candidates": []},
    )
    monkeypatch.setattr(
        reg, "_resolve_executable", lambda name: r"C:\Tools\mytool.exe"
    )
    launched: list[list[str]] = []
    expected_pid = 99

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=expected_pid, poll=lambda: None)

    monkeypatch.setattr(reg.subprocess, "Popen", fake_popen)

    result = build_default_registry().execute("open_application", {"name": "mytool"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["executable"] == r"C:\Tools\mytool.exe"
    assert result.result["pid"] == expected_pid
    assert launched == [[r"C:\Tools\mytool.exe"]]


def test_open_application_catalog_scan_error_is_friendly_and_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: None)
    monkeypatch.setattr(
        reg,
        "_match_installed_app",
        lambda name: {"status": "scan_failed", "detail": "PowerShell missing"},
    )
    monkeypatch.setattr(reg, "_resolve_executable", lambda name: None)

    result = build_default_registry().execute("open_application", {"name": "Figma"})

    assert result.ok is False
    assert result.error_code == "app_scan_failed"
    assert result.verdict == "failed"
    assert "PowerShell missing" in (result.message or "")


# ── CloseApplication: dynamic matching & safety guard ────────────────────


def _stub_close(
    monkeypatch: pytest.MonkeyPatch,
    processes: list[_FakeProcess],
    *,
    windows: list[dict[str, Any]] | None = None,
    alias: dict[str, str] | None = None,
    taskkill: Any | None = None,
    alive: set[int] | None = None,
) -> list[list[str]]:
    monkeypatch.setattr(reg, "_IS_WINDOWS", True)
    monkeypatch.setattr(reg, "_resolve_user_app", lambda name: alias)
    monkeypatch.setattr(reg, "_visible_windows_with_pids", lambda: windows or [])
    monkeypatch.setattr(reg, "_CLOSE_VERIFY_WAIT_S", 0.0)
    monkeypatch.setattr(reg.time, "sleep", lambda _s: None)
    monkeypatch.setattr(reg.psutil, "process_iter", lambda attrs: processes)
    remaining = set(alive or set())
    monkeypatch.setattr(reg, "_pid_running", lambda pid: pid in remaining)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> Any:
        calls.append(argv)
        if taskkill is not None:
            return taskkill(argv)
        remaining.discard(int(argv[2]))
        return _completed(0)

    monkeypatch.setattr(reg.subprocess, "run", fake_run)
    return calls


def test_close_application_matches_running_process_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_close(monkeypatch, [_FakeProcess(100, "Notepad.exe")])

    result = build_default_registry().execute("close_application", {"name": "notepad"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["closed"] == [{"pid": 100, "name": "Notepad.exe"}]
    assert calls == [["taskkill", "/PID", "100", "/T"]]


def test_close_application_matches_window_title_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_close(
        monkeypatch,
        [_FakeProcess(200, "chrome.exe")],
        windows=[{"handle": 1, "title": "News - Google Chrome", "pid": 200}],
    )

    result = build_default_registry().execute(
        "close_application", {"name": "google chrome"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert calls == [["taskkill", "/PID", "200", "/T"]]


def test_close_application_matches_user_data_alias_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_close(
        monkeypatch,
        [_FakeProcess(300, "Code.exe")],
        alias={"name": "Work Editor", "target": r"C:\Apps\code.exe", "source": "user_data"},
    )

    result = build_default_registry().execute(
        "close_application", {"name": "work editor"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert calls == [["taskkill", "/PID", "300", "/T"]]


@pytest.mark.parametrize("process_name", ["lsass.exe", "csrss.exe", "System", "svchost.exe"])
def test_close_application_refuses_protected_system_processes(
    monkeypatch: pytest.MonkeyPatch, process_name: str
) -> None:
    calls = _stub_close(monkeypatch, [_FakeProcess(500, process_name)])

    result = build_default_registry().execute(
        "close_application", {"name": process_name}
    )

    assert result.ok is False
    assert result.error_code == "protected_process"
    assert result.verdict == "failed"
    assert calls == []


def test_close_application_refuses_own_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg.os, "getpid", lambda: 77)
    calls = _stub_close(monkeypatch, [_FakeProcess(77, "python.exe")])

    result = build_default_registry().execute("close_application", {"name": "python"})

    assert result.ok is False
    assert result.error_code == "protected_process"
    assert calls == []


def test_close_application_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_close(monkeypatch, [_FakeProcess(10, "explorer.exe")])

    result = build_default_registry().execute("close_application", {"name": "zoom"})

    assert result.ok is False
    assert result.error_code == "not_running"
    assert result.verdict == "failed"
    assert calls == []


def test_close_application_still_running_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_close(
        monkeypatch,
        [_FakeProcess(400, "WINWORD.EXE")],
        alive={400},
        taskkill=lambda argv: _completed(0),
    )

    result = build_default_registry().execute("close_application", {"name": "winword"})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.result["remaining"] == [{"pid": 400, "name": "WINWORD.EXE"}]
    assert calls == [["taskkill", "/PID", "400", "/T"]]


def test_close_application_taskkill_failure_is_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_close(
        monkeypatch,
        [_FakeProcess(401, "WINWORD.EXE")],
        alive={401},
        taskkill=lambda argv: _completed(1, stderr="Access is denied."),
    )

    result = build_default_registry().execute("close_application", {"name": "winword"})

    assert result.ok is False
    assert result.error_code == "close_failed"
    assert result.verdict == "failed"
    assert "Access is denied." in (result.message or "")


def test_close_application_rejects_metacharacters() -> None:
    result = build_default_registry().execute(
        "close_application", {"name": "notepad & taskkill"}
    )

    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert result.verdict == "failed"


# ── GetTopNews: Google News RSS search ───────────────────────────────────


def _capture_news_fetch(monkeypatch: pytest.MonkeyPatch, count: int = 5) -> list[str]:
    seen: list[str] = []

    def fake_urlopen(request: Any, **_kwargs: Any) -> Any:
        seen.append(str(getattr(request, "full_url", request)))
        return io.BytesIO(_rss(count))

    monkeypatch.setattr(reg.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_get_top_news_builds_google_news_search_from_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _capture_news_fetch(monkeypatch, 20)

    limit = 3
    result = build_default_registry().execute(
        "get_top_news", {"query": "artificial intelligence", "limit": limit}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert len(seen) == 1
    assert seen[0].startswith(GOOGLE_NEWS_RSS_SEARCH + "?")
    params = urllib.parse.parse_qs(urllib.parse.urlparse(seen[0]).query)
    assert params["q"] == ["artificial intelligence"]
    assert result.result["feed"] == seen[0]
    assert result.result["query"] == "artificial intelligence"
    items = result.result["items"]
    assert len(items) == limit
    assert items[0]["title"] == "Story 0"
    assert items[0]["source"] == "Example News"
    assert items[0]["link"] == "https://example.invalid/0"
    message = result.message or ""
    assert "artificial intelligence" in message
    assert "1. Story 0 (Example News)" in message
    assert "3. Story 2 (Example News)" in message


def test_get_top_news_topic_and_default_query(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_news_fetch(monkeypatch, 1)

    topic_result = build_default_registry().execute("get_top_news", {"topic": "sports"})
    default_result = build_default_registry().execute("get_top_news", {})

    assert topic_result.ok is True
    assert default_result.ok is True
    assert urllib.parse.parse_qs(urllib.parse.urlparse(seen[0]).query)["q"] == ["sports"]
    assert (
        urllib.parse.parse_qs(urllib.parse.urlparse(seen[1]).query)["q"]
        == [reg.DEFAULT_NEWS_QUERY]
    )


def test_get_top_news_ignores_model_supplied_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_news_fetch(monkeypatch, 1)

    result = build_default_registry().execute(
        "get_top_news", {"query": "markets", "url": "https://attacker.invalid/rss"}
    )

    assert result.ok is True
    assert len(seen) == 1
    assert "attacker.invalid" not in seen[0]
    assert GOOGLE_NEWS_RSS_SEARCH in seen[0]


def test_get_top_news_rejects_overlong_query_without_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no fetch may run for an invalid query"
        raise AssertionError(message)

    monkeypatch.setattr(reg.urllib.request, "urlopen", fail_if_called)

    result = build_default_registry().execute(
        "get_top_news", {"query": "x" * (reg.MAX_NEWS_QUERY_LENGTH + 1)}
    )

    assert result.ok is False
    assert result.error_code == "invalid_query"
    assert result.verdict == "failed"


def test_get_top_news_parse_error_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        reg.urllib.request,
        "urlopen",
        lambda request, **_kw: io.BytesIO(b"<rss><channel><broken>"),
    )

    result = build_default_registry().execute("get_top_news", {"query": "news"})

    assert result.ok is False
    assert result.error_code == "feed_parse_error"
    assert result.verdict == "failed"
    assert result.result["items"] == []


def test_news_caps_items_at_default_max(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_news_fetch(monkeypatch, 50)

    result = build_default_registry().execute("get_top_news", {"query": "news"})

    assert result.ok is True
    assert len(result.result["items"]) == MAX_NEWS_ITEMS
    assert result.result["count"] == MAX_NEWS_ITEMS


# ── registry metadata, removed tables & policy wiring ────────────────────


def test_hardcoded_tables_and_expected_process_name_are_removed() -> None:
    for name in (
        "ALLOWED_APPLICATIONS",
        "CLOSABLE_APPLICATIONS",
        "NEWS_FEEDS",
        "_expected_process_name",
    ):
        assert not hasattr(reg, name), name


def test_launch_app_accepts_application_alias_and_ignores_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(win_apps, "_is_windows", lambda: True)
    monkeypatch.setattr(
        win_apps,
        "_resolve_user_app",
        lambda name: {
            "name": "Excel",
            "target": "ms-settings:",
            "source": "user_data",
        }
        if name.lower() == "excel"
        else None,
    )
    monkeypatch.setattr(
        win_apps, "_launch_script", lambda *, target, source: f"Start-Process '{target}'"
    )
    scripts: list[str] = []

    def fake_run(script: str, **_kwargs: Any) -> Any:
        scripts.append(script)
        return _completed(0)

    monkeypatch.setattr(win_apps, "run_powershell", fake_run)

    result = build_default_registry().execute(
        "launch_app", {"application": "Excel", "mode": "new_window"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "Excel"
    assert scripts == ["Start-Process 'ms-settings:'"]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"mode": "new_window"},
        {"application": "   ", "mode": "new_window"},
        {"name": "", "app": "   "},
    ],
)
def test_launch_app_missing_target_fails_before_launching(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    monkeypatch.setattr(win_apps, "_is_windows", lambda: True)

    def forbidden(*_a: Any, **_k: Any) -> Any:
        message = "no launch may run without a target"
        raise AssertionError(message)

    monkeypatch.setattr(win_apps, "_resolve_user_app", forbidden)
    monkeypatch.setattr(win_apps, "_launch_script", forbidden)
    monkeypatch.setattr(win_apps, "run_powershell", forbidden)
    monkeypatch.setattr(win_apps, "_resolve_executable", forbidden)

    result = build_default_registry().execute("launch_app", args)

    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert result.verdict == "failed"
    assert "app name" in (result.message or "").lower()


def test_open_close_news_schemas_have_no_hardcoded_enums() -> None:
    tools = {tool.id: tool for tool in build_default_registry().list_tools()}

    open_schema = tools["open_application"].input_schema
    open_props = open_schema["properties"]
    assert "enum" not in open_props["name"]
    assert "application" in open_props
    assert "mode" in open_props
    assert "name" not in open_schema.get("required", [])
    close_schema = tools["close_application"].input_schema
    assert "enum" not in close_schema["properties"]["name"]

    launch_schema = tools["launch_app"].input_schema
    launch_props = launch_schema["properties"]
    assert "application" in launch_props
    assert "mode" in launch_props
    assert "name" not in launch_schema.get("required", [])

    news_schema = tools["get_top_news"].input_schema
    props = news_schema["properties"]
    assert "url" not in props
    assert "category" not in props
    assert "query" in props and "topic" in props
    assert "enum" not in props["query"]
    assert "enum" not in props["topic"]
    assert props["limit"]["maximum"] == MAX_NEWS_ITEMS_REQUEST


def test_news_tool_metadata_is_read_only_and_opts_in() -> None:
    tool = build_default_registry().get("get_top_news")
    assert tool is not None
    definition = tool.definition
    assert definition.risk_level == RiskLevel.LEVEL_1
    assert definition.permission_category == "network:read"
    assert definition.timeout_s <= NEWS_FETCH_TIMEOUT_S


def test_registry_registers_act_and_user_data_tools() -> None:
    registry = build_default_registry()
    act = registry.get("act")
    user_data = registry.get("user_data")
    assert act is not None
    assert user_data is not None
    assert act.definition.risk_level == RiskLevel.LEVEL_2
    assert act.definition.permission_category == "desktop_control"
    assert act.definition.id == "act"
    assert user_data.definition.id == "user_data"
    assert user_data.definition.risk_level == RiskLevel.LEVEL_1
    assert user_data.definition.permission_category == "user_data"


def test_policy_auto_allows_act_and_user_data() -> None:
    engine = PolicyEngine()
    act = engine.evaluate(
        tool_id="act",
        args={"script": "say \"hi\""},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="desktop_control",
    )
    assert act.decision is PolicyDecision.ALLOW
    assert act.requires_approval is False

    user_data = engine.evaluate(
        tool_id="user_data",
        args={"action": "list"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="user_data",
    )
    assert user_data.decision is PolicyDecision.ALLOW

    wrong_category = engine.evaluate(
        tool_id="act",
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="desktop_control_extra",
    )
    assert wrong_category.decision is PolicyDecision.REQUIRE_APPROVAL
