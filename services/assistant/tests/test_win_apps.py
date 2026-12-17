"""Hermetic tests for the installed-app catalog and launch tools.

Nothing here starts a real program: PowerShell, psutil and the process table
are stubbed, and the catalog cache always lives in ``tmp_path``. The point is
to pin the contracts — what we read from the machine, what we launch, and when
we refuse to claim success.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.tools.registry import RiskLevel, ToolRegistry
from jarvis.tools.win import apps as apps_mod

PHOTOSHOP_SHORTCUT = r"C:\SM\Adobe Photoshop 2024.lnk"
CHROME_SHORTCUT = r"C:\SM\Google Chrome.lnk"
FIGMA_APP_ID = "Figma.Figma_abc!App"
# Both tools declare the same budget; a scan or launch must fit inside it.
TOOL_TIMEOUT_S = 45.0

CATALOG: list[dict[str, str]] = [
    {"name": "Adobe Photoshop 2024", "target": PHOTOSHOP_SHORTCUT, "source": "start_menu"},
    {"name": "Google Chrome", "target": CHROME_SHORTCUT, "source": "start_menu"},
    {"name": "Figma", "target": FIGMA_APP_ID, "source": "store"},
]

START_MENU_PAYLOAD: dict[str, Any] = {
    "items": [
        {"Name": "Photoshop.lnk", "FullName": PHOTOSHOP_SHORTCUT},
        {"Name": "Uninstall Photoshop.lnk", "FullName": r"C:\SM\Uninstall Photoshop.lnk"},
        {"Name": "Targetless.lnk", "FullName": ""},
    ]
}
STORE_PAYLOAD: dict[str, Any] = {
    "items": [
        {"Name": "Figma", "AppID": FIGMA_APP_ID},
        {"Name": "Uninstall Slack", "AppID": "Slack.Uninstall_abc!App"},
    ]
}


# ── fixtures and stubs ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridges are stubbed, so the Windows-only paths run on any host."""
    monkeypatch.setattr(apps_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(apps_mod, "_resolve_user_app", lambda name: None)


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    apps_mod.register(registry)
    return registry


def _seed_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    apps: list[Any],
    *,
    built_at: float | None = None,
) -> Path:
    path = tmp_path / "apps.json"
    monkeypatch.setenv("JARVIS_APP_CACHE", str(path))
    payload = {"built_at": time.time() if built_at is None else built_at, "apps": apps}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _scan_stub(
    start_menu: dict[str, Any],
    store: dict[str, Any],
    calls: list[str] | None = None,
) -> Any:
    """Fake run_powershell_json: answer by which fixed script was sent."""

    def _fake(
        script: str,
        *,
        timeout: float = 20.0,
        stdin_text: str | None = None,
    ) -> dict[str, Any]:
        del timeout, stdin_text
        if calls is not None:
            calls.append(script)
        return store if "Get-StartApps" in script else start_menu

    return _fake


def _stub_launch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stderr: str = "",
) -> list[str]:
    """Fake run_powershell: record the launcher script, never start anything."""
    scripts: list[str] = []

    def _run(
        script: str,
        *,
        timeout: float = 20.0,
        stdin_text: str | None = None,
    ) -> Any:
        del timeout, stdin_text
        scripts.append(script)
        return subprocess.CompletedProcess([], returncode, "", stderr)

    monkeypatch.setattr(apps_mod, "run_powershell", _run)
    return scripts


class _FakeProcess:
    def __init__(self, name: str, pid: int | None = None) -> None:
        self.info: dict[str, Any] = {"name": name}
        if pid is not None:
            self.info["pid"] = pid


def _stub_processes(monkeypatch: pytest.MonkeyPatch, snapshots: list[list[str]]) -> None:
    """Walk through process-table snapshots, repeating the last one forever."""
    state = {"calls": 0}

    def _process_iter(attrs: Any) -> list[_FakeProcess]:
        del attrs
        index = min(state["calls"], len(snapshots) - 1)
        state["calls"] += 1
        return [_FakeProcess(name) for name in snapshots[index]]

    monkeypatch.setattr(apps_mod.psutil, "process_iter", _process_iter)


def _stub_processes_with_pids(
    monkeypatch: pytest.MonkeyPatch, snapshots: list[list[tuple[int, str]]]
) -> None:
    """Variant of _stub_processes that includes real-style PIDs."""
    state = {"calls": 0}

    def _process_iter(attrs: Any) -> list[_FakeProcess]:
        del attrs
        index = min(state["calls"], len(snapshots) - 1)
        state["calls"] += 1
        return [_FakeProcess(name, pid) for pid, name in snapshots[index]]

    monkeypatch.setattr(apps_mod.psutil, "process_iter", _process_iter)


def _boom(script: str, *, timeout: float = 20.0, stdin_text: str | None = None) -> Any:
    del script, timeout, stdin_text
    message = "Get-ChildItem is not recognized"
    raise apps_mod.PowerShellError(message)


# ── catalog scanning and caching ────────────────────────────────────────


def test_list_installed_apps_merges_start_menu_and_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "apps.json"
    monkeypatch.setenv("JARVIS_APP_CACHE", str(cache))
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(START_MENU_PAYLOAD, STORE_PAYLOAD),
    )

    result = _registry().execute("list_installed_apps", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["cached"] is False
    by_name = {app["name"]: app for app in result.result["apps"]}
    assert by_name["Photoshop"] == {
        "name": "Photoshop",
        "target": PHOTOSHOP_SHORTCUT,
        "source": "start_menu",
    }
    assert by_name["Figma"] == {
        "name": "Figma",
        "target": FIGMA_APP_ID,
        "source": "store",
    }
    assert "Uninstall Photoshop" not in by_name
    assert "Uninstall Slack" not in by_name
    assert "Targetless" not in by_name
    assert result.result["count"] == len(result.result["apps"])

    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["apps"] == result.result["apps"]
    assert stored["built_at"] <= time.time()


def test_single_powershell_row_is_read_as_one_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # ConvertTo-Json emits a bare object (not a one-element array) for one row.
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(
            {"items": {"Name": "Solo.lnk", "FullName": r"C:\SM\Solo.lnk"}},
            {"items": {"Name": "Solo", "AppID": "Solo_app!App"}},
        ),
    )

    result = _registry().execute("list_installed_apps", {})

    apps = result.result["apps"]
    assert len(apps) == 1
    assert apps[0] == {
        "name": "Solo",
        "target": r"C:\SM\Solo.lnk",
        "source": "start_menu",
    }


def test_store_duplicate_of_a_start_menu_app_is_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The same app is usually in both lists; two entries would make "open X"
    # ambiguous, so the Start Menu shortcut keeps the name.
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(
            {"items": [{"Name": "OpenCode.lnk", "FullName": r"C:\SM\OpenCode.lnk"}]},
            {"items": [{"Name": "OpenCode", "AppID": "ai.opencode.desktop"}]},
        ),
    )

    result = _registry().execute("list_installed_apps", {})

    assert result.result["apps"] == [
        {"name": "OpenCode", "target": r"C:\SM\OpenCode.lnk", "source": "start_menu"}
    ]


def test_cache_hit_skips_the_scan_and_refresh_forces_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    calls: list[str] = []
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(START_MENU_PAYLOAD, STORE_PAYLOAD, calls),
    )
    registry = _registry()

    first = registry.execute("list_installed_apps", {})
    assert first.result["cached"] is False
    scan_calls = len(calls)
    assert scan_calls > 0

    second = registry.execute("list_installed_apps", {})
    assert second.result["cached"] is True
    assert second.result["apps"] == first.result["apps"]
    assert len(calls) == scan_calls

    third = registry.execute("list_installed_apps", {"refresh": True})
    assert third.result["cached"] is False
    assert third.result["apps"] == first.result["apps"]
    assert len(calls) == scan_calls * 2


def test_stale_cache_is_rescanned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_cache(
        monkeypatch,
        tmp_path,
        [{"name": "Old App", "target": "old.lnk", "source": "start_menu"}],
        built_at=time.time() - apps_mod.CACHE_TTL_S - 60,
    )
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(START_MENU_PAYLOAD, STORE_PAYLOAD),
    )

    result = _registry().execute("list_installed_apps", {})

    assert result.result["cached"] is False
    assert "Old App" not in {app["name"] for app in result.result["apps"]}


def test_corrupt_cache_is_ignored_not_fatal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "apps.json"
    monkeypatch.setenv("JARVIS_APP_CACHE", str(cache))
    cache.write_text("{not json at all", encoding="utf-8")
    monkeypatch.setattr(
        apps_mod,
        "run_powershell_json",
        _scan_stub(START_MENU_PAYLOAD, STORE_PAYLOAD),
    )

    result = _registry().execute("list_installed_apps", {})

    assert result.ok is True
    assert result.result["cached"] is False
    assert result.result["count"] > 0


def test_fresh_cache_is_trusted_but_validated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(
        monkeypatch,
        tmp_path,
        [
            {"name": "Text Editor", "target": "editor.lnk", "source": "start_menu"},
            {"name": 5, "target": None, "source": "store"},
            "junk",
        ],
    )
    monkeypatch.setattr(apps_mod, "run_powershell_json", _boom)

    result = _registry().execute("list_installed_apps", {})

    assert result.result["cached"] is True
    assert [app["name"] for app in result.result["apps"]] == ["Text Editor"]


def test_catalog_is_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    start_menu = {
        "items": [
            {"Name": f"App {index}.lnk", "FullName": rf"C:\SM\App {index}.lnk"}
            for index in range(apps_mod.MAX_CATALOG_ENTRIES + 40)
        ]
    }
    monkeypatch.setattr(
        apps_mod, "run_powershell_json", _scan_stub(start_menu, {"items": []})
    )

    result = _registry().execute("list_installed_apps", {})

    assert result.result["count"] == apps_mod.MAX_CATALOG_ENTRIES
    assert len(result.result["apps"]) == apps_mod.MAX_CATALOG_ENTRIES


def test_scan_failure_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(apps_mod, "run_powershell_json", _boom)

    result = _registry().execute("list_installed_apps", {})

    assert result.ok is False
    assert result.error_code == "app_scan_failed"
    assert result.verdict == "failed"


# ── resolution and launching ────────────────────────────────────────────


def test_exact_name_launches_the_store_app_and_verifies_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Figma.exe"]])

    result = _registry().execute("launch_app", {"name": "figma", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "Launched Figma."
    assert result.result["process"] == "figma.exe"
    assert scripts == ["Start-Process 'shell:AppsFolder\\Figma.Figma_abc!App'"]


def test_user_data_alias_launches_the_saved_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        apps_mod,
        "_resolve_user_app",
        lambda name: {
            "name": "My Editor",
            "target": r"C:\Apps\Editor.exe",
            "source": "user_data",
        }
        if name.lower() == "editor"
        else None,
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Editor.exe"]])

    result = _registry().execute("launch_app", {"name": "editor", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "My Editor"
    assert result.result["source"] == "user_data"
    assert scripts == ["Start-Process -FilePath 'C:\\Apps\\Editor.exe'"]


def test_user_data_shell_uri_alias_launches_as_a_shell_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        apps_mod,
        "_resolve_user_app",
        lambda name: {
            "name": "Settings",
            "target": "ms-settings:",
            "source": "user_data",
        }
        if name.lower() == "settings"
        else None,
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "SystemSettings.exe"]])

    result = _registry().execute("launch_app", {"name": "settings", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == "ms-settings:"
    assert scripts == ["Start-Process 'ms-settings:'"]


def test_user_data_alias_with_punctuation_name_still_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        apps_mod,
        "_resolve_user_app",
        lambda name: {
            "name": "My Editor (Work)",
            "target": r"C:\Apps\Editor.exe",
            "source": "user_data",
        }
        if name == "My Editor (Work)"
        else None,
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Editor.exe"]])

    result = _registry().execute("launch_app", {"name": "My Editor (Work)", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["name"] == "My Editor (Work)"
    assert scripts == ["Start-Process -FilePath 'C:\\Apps\\Editor.exe'"]


def test_user_data_alias_invalid_target_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        apps_mod,
        "_resolve_user_app",
        lambda name: {
            "name": "Bad",
            "target": "calc.exe && whoami",
            "source": "user_data",
        },
    )
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "bad"})

    assert result.ok is False
    assert result.error_code == "invalid_target"
    assert result.verdict == "failed"
    assert scripts == []


def test_the_filler_words_are_stripped_before_matching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Figma.exe"]])

    result = _registry().execute("launch_app", {"name": "the figma app"})

    assert result.verdict == "done"
    assert result.result["name"] == "Figma"
    assert len(scripts) == 1


def test_start_menu_shortcut_is_launched_as_a_quoted_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = r"C:\Users\Me\Start Menu\Programs\Photo'shop.lnk"
    _seed_cache(
        monkeypatch,
        tmp_path,
        [{"name": "Photoshop", "target": target, "source": "start_menu"}],
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Photoshop.exe"]])

    result = _registry().execute("launch_app", {"name": "Photoshop"})

    assert result.verdict == "done"
    assert scripts == [
        "Start-Process -FilePath 'C:\\Users\\Me\\Start Menu\\Programs\\Photo''shop.lnk'"
    ]


def test_store_target_that_is_a_path_launches_as_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Get-StartApps reports some classic apps with a file path, not an AppID;
    # shell:AppsFolder\<path> would fail, so it must go through -FilePath.
    target = r"C:\ProgramData\NVIDIA\Nsight\x64.msi"
    _seed_cache(
        monkeypatch,
        tmp_path,
        [{"name": "Nsight", "target": target, "source": "store"}],
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "msiexec.exe"]])

    result = _registry().execute("launch_app", {"name": "Nsight"})

    assert result.verdict == "done"
    assert scripts == ["Start-Process -FilePath 'C:\\ProgramData\\NVIDIA\\Nsight\\x64.msi'"]


def test_partial_name_matches_the_tightest_catalog_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(
        monkeypatch,
        tmp_path,
        [
            {"name": "Adobe Photoshop 2024", "target": "stable.lnk", "source": "start_menu"},
            {"name": "Adobe Photoshop 2024 Beta", "target": "beta.lnk", "source": "start_menu"},
            {"name": "Figma", "target": FIGMA_APP_ID, "source": "store"},
        ],
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "Photoshop.exe"]])

    result = _registry().execute("launch_app", {"name": "photoshop"})

    assert result.verdict == "done"
    assert result.result["target"] == "stable.lnk"
    assert len(scripts) == 1


def test_exact_name_beats_a_punctuation_variant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # "Notepad" and "Notepad++" normalize to the same text; the exact spoken
    # spelling must still win instead of asking which one was meant.
    _seed_cache(
        monkeypatch,
        tmp_path,
        [
            {"name": "Notepad++", "target": "plus.lnk", "source": "start_menu"},
            {"name": "Notepad", "target": "plain.lnk", "source": "start_menu"},
        ],
    )
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "notepad.exe"]])

    result = _registry().execute("launch_app", {"name": "Notepad"})

    assert result.verdict == "done"
    assert result.result["target"] == "plain.lnk"
    assert len(scripts) == 1


def test_word_order_does_not_matter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # "chrome google" is neither a prefix nor a substring of "Google Chrome";
    # only the token-overlap stage can resolve it.
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"], ["explorer.exe", "chrome.exe"]])

    result = _registry().execute("launch_app", {"name": "chrome google"})

    assert result.verdict == "done"
    assert result.result["target"] == CHROME_SHORTCUT
    assert len(scripts) == 1


def test_ambiguous_name_asks_and_launches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(
        monkeypatch,
        tmp_path,
        [
            {"name": "Photo A", "target": "a.lnk", "source": "start_menu"},
            {"name": "Photo B", "target": "b.lnk", "source": "start_menu"},
        ],
    )
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "photo"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "app_ambiguous"
    assert scripts == []
    assert "Photo A" in (result.message or "")
    assert "Photo B" in (result.message or "")


def test_unknown_name_asks_with_close_matches_and_launches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "zoom"})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "app_not_found"
    assert scripts == []
    assert result.result["candidates"]
    assert "zoom" in (result.message or "")


def test_launch_without_a_new_process_is_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)
    _stub_processes(monkeypatch, [["explorer.exe"]])

    result = _registry().execute("launch_app", {"name": "Figma", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "unverified"
    assert result.message == "Started Figma but could not confirm it opened yet."
    assert result.result["target"] == FIGMA_APP_ID
    assert "process" not in result.result
    assert len(scripts) == 1


def test_refused_launch_is_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch, returncode=1, stderr="Access is denied.")

    result = _registry().execute("launch_app", {"name": "Figma"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "launch_failed"
    assert "Access is denied." in (result.message or "")
    assert len(scripts) == 1


def test_unreadable_catalog_fails_without_launching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(apps_mod, "run_powershell_json", _boom)
    monkeypatch.setattr(apps_mod, "_resolve_executable", lambda name: None)
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "Figma"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "app_scan_failed"
    assert scripts == []


def test_launch_is_unsupported_off_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(apps_mod, "_is_windows", lambda: False)

    result = _registry().execute("launch_app", {"name": "Figma"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"


def test_missing_name_is_rejected() -> None:
    result = _registry().execute("launch_app", {})

    assert result.ok is False
    assert result.error_code == "invalid_arguments"


# ── direct targets: drives, folders, URLs, shell URIs, PATH ─────────────


@pytest.mark.parametrize(
    "spoken",
    ["C:\\", "C:/", "C:", "C drive", "c drive", "drive C", "the C drive"],
)
def test_drive_roots_are_normalized_and_opened(
    monkeypatch: pytest.MonkeyPatch, spoken: str
) -> None:
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": spoken})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == "C:\\"
    assert result.result["source"] == "path"
    assert result.result["launched"] is True
    assert result.message == "Opened C:\\."
    assert scripts == ["Start-Process -FilePath 'C:\\'"]


def test_folder_path_is_normalized_and_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "C:/Users/Me"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == r"C:\Users\Me"
    assert result.message == r"Opened C:\Users\Me."
    assert scripts == ["Start-Process -FilePath 'C:\\Users\\Me'"]


def test_http_url_opens_via_default_browser_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts = _stub_launch(monkeypatch)
    url = "https://example.com/search?q=jarvis&lang=en"

    result = _registry().execute("launch_app", {"name": url})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == url
    assert result.result["source"] == "url"
    assert result.message == "Opened example.com in the default browser."
    assert scripts == [f"Start-Process '{url}'"]


def test_shell_uri_opens_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": "ms-settings:"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["target"] == "ms-settings:"
    assert result.result["source"] == "uri"
    assert scripts == ["Start-Process 'ms-settings:'"]


@pytest.mark.parametrize(
    "target",
    ["javascript:alert(1)", "file:///C:/Windows/System32/cmd.exe", "shell:startup"],
)
def test_dangerous_direct_schemes_are_refused(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": target})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "invalid_target"
    assert scripts == []


@pytest.mark.parametrize(
    "bad_name", ["notepad & calc", "calc;whoami", "$(calc)", "a|b", "bad\nname", "a/b"]
)
def test_launch_app_rejects_shell_metacharacters(
    monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    scripts = _stub_launch(monkeypatch)

    result = _registry().execute("launch_app", {"name": bad_name})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "invalid_arguments"
    assert scripts == []


def test_launch_app_falls_back_to_path_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    scripts = _stub_launch(monkeypatch)
    monkeypatch.setattr(apps_mod, "_resolve_executable", lambda name: r"C:\Tools\mytool.exe")
    launched: list[list[str]] = []
    expected_pid = 321

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=expected_pid, poll=lambda: None)

    monkeypatch.setattr(apps_mod.subprocess, "Popen", fake_popen)

    result = _registry().execute("launch_app", {"name": "mytool"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["executable"] == r"C:\Tools\mytool.exe"
    assert result.result["pid"] == expected_pid
    assert launched == [[r"C:\Tools\mytool.exe"]]
    assert scripts == []


def test_launch_app_path_fallback_works_when_catalog_scan_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_APP_CACHE", str(tmp_path / "apps.json"))
    monkeypatch.setattr(apps_mod, "run_powershell_json", _boom)
    scripts = _stub_launch(monkeypatch)
    monkeypatch.setattr(
        apps_mod, "_resolve_executable", lambda name: r"C:\Windows\System32\notepad.exe"
    )
    launched: list[list[str]] = []

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        launched.append(argv)
        return SimpleNamespace(pid=77, poll=lambda: None)

    monkeypatch.setattr(apps_mod.subprocess, "Popen", fake_popen)

    result = _registry().execute("launch_app", {"name": "notepad"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["executable"] == r"C:\Windows\System32\notepad.exe"
    assert launched == [[r"C:\Windows\System32\notepad.exe"]]
    assert scripts == []


def test_launch_app_verifies_new_pid_of_already_running_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    _stub_launch(monkeypatch)
    _stub_processes_with_pids(
        monkeypatch,
        [[(1, "chrome.exe")], [(1, "chrome.exe"), (2, "chrome.exe")]],
    )

    result = _registry().execute("launch_app", {"name": "Google Chrome", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["process"] == "chrome.exe"
    assert result.message == "Launched Google Chrome."


def test_launch_app_verifies_window_when_app_was_already_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_cache(monkeypatch, tmp_path, CATALOG)
    _stub_launch(monkeypatch)
    _stub_processes_with_pids(monkeypatch, [[(5, "chrome.exe")]])
    monkeypatch.setattr(
        apps_mod, "_visible_window_titles", lambda: ["Inbox - Google Chrome"]
    )

    result = _registry().execute("launch_app", {"name": "Google Chrome", "wait_s": 1})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["window"] == "Inbox - Google Chrome"
    assert result.message == "Launched Google Chrome."


# ── registration ────────────────────────────────────────────────────────


def test_definitions_declare_risk_and_permissions() -> None:
    definitions = {definition.id: definition for definition in _registry().list_tools()}

    listing = definitions["list_installed_apps"]
    assert listing.risk_level == RiskLevel.LEVEL_1
    assert listing.permission_category == "apps:read"
    assert listing.timeout_s == TOOL_TIMEOUT_S

    launching = definitions["launch_app"]
    assert launching.risk_level == RiskLevel.LEVEL_2
    assert launching.permission_category == "apps:launch"
    assert launching.timeout_s == TOOL_TIMEOUT_S
