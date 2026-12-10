"""Write-side file tools: create, copy, move, rename, recycle, inspect.

Every case runs against a real temporary folder that is granted first, so path
safety is exercised the same way production grants a workspace. Nothing here
touches the Recycle Bin: the PowerShell call is replaced by a fake that either
removes the target (simulating success) or leaves it in place.

Hermetic: no live PowerShell, no Explorer window, no files outside tmp_path.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from jarvis.tools import registry as registry_module
from jarvis.tools.registry import ToolRegistry, _grant_workspace
from jarvis.tools.win import files as files_module

EXPECTED_TOOL_COUNT = 7
EXPECTED_ITEMS = 2
WINDOWS_ONLY = pytest.mark.skipif(
    os.name != "nt", reason="delete_path and open_folder are Windows-only"
)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clean allowlist holding exactly one granted folder."""
    monkeypatch.setattr(registry_module, "_WORKSPACE_ROOTS", [])
    _grant_workspace(str(tmp_path))
    return tmp_path


@pytest.fixture
def registry(workspace: Path) -> ToolRegistry:
    instance = ToolRegistry()
    files_module.register(instance)
    return instance


def _outside(workspace: Path) -> str:
    """A sibling path that is inside no granted root."""
    return str(workspace.parent / "jarvis-not-granted")


def _patch_recycle(monkeypatch: pytest.MonkeyPatch, *, remove: bool) -> list[str]:
    """Replace PowerShell with a fake Recycle Bin; return the scripts it saw."""
    seen: list[str] = []

    def _fake(
        script: str,
        *,
        timeout: float = 20.0,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen.append(script)
        payload = json.loads(stdin_text or "{}")
        target = Path(str(payload["path"]))
        if remove:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        return subprocess.CompletedProcess(
            args=["powershell"], returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(files_module, "run_powershell", _fake)
    return seen


def test_the_module_registers_its_seven_tools(registry: ToolRegistry) -> None:
    registered = {definition.id for definition in registry.list_tools()}
    assert len(registered) == EXPECTED_TOOL_COUNT
    assert registered == {
        "create_folder",
        "copy_path",
        "move_path",
        "rename_path",
        "delete_path",
        "open_folder",
        "path_info",
    }


def test_create_folder_makes_missing_parents(registry: ToolRegistry, workspace: Path) -> None:
    target = workspace / "projects" / "new" / "app"

    result = registry.execute("create_folder", {"path": str(target)})

    assert result.ok is True
    assert result.verdict == "done"
    assert target.is_dir()


def test_creating_the_same_folder_twice_asks(registry: ToolRegistry, workspace: Path) -> None:
    target = workspace / "notes"
    target.mkdir()

    result = registry.execute("create_folder", {"path": str(target)})

    assert result.verdict == "ask"
    assert result.error_code == "already_exists"


def test_copy_file_lands_next_to_the_original(
    registry: ToolRegistry, workspace: Path
) -> None:
    source = workspace / "notes.txt"
    source.write_text("hello", encoding="utf-8")
    destination = workspace / "notes-copy.txt"

    result = registry.execute(
        "copy_path", {"source": str(source), "destination": str(destination)}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert destination.read_text(encoding="utf-8") == "hello"


def test_copy_folder_copies_its_contents(registry: ToolRegistry, workspace: Path) -> None:
    source = workspace / "project"
    source.mkdir()
    (source / "main.py").write_text("print('hi')", encoding="utf-8")
    (source / "docs").mkdir()
    (source / "docs" / "readme.md").write_text("docs", encoding="utf-8")

    result = registry.execute(
        "copy_path", {"source": str(source), "destination": str(workspace / "project-copy")}
    )

    assert result.verdict == "done"
    assert (workspace / "project-copy" / "main.py").is_file()
    assert (workspace / "project-copy" / "docs" / "readme.md").is_file()


def test_copy_onto_an_existing_name_asks_and_keeps_it(
    registry: ToolRegistry, workspace: Path
) -> None:
    source = workspace / "source.txt"
    source.write_text("new", encoding="utf-8")
    destination = workspace / "taken.txt"
    destination.write_text("old", encoding="utf-8")

    result = registry.execute(
        "copy_path", {"source": str(source), "destination": str(destination)}
    )

    assert result.verdict == "ask"
    assert result.error_code == "already_exists"
    assert result.message is not None and "Should I replace it?" in result.message
    assert destination.read_text(encoding="utf-8") == "old"


def test_move_takes_the_source_away(registry: ToolRegistry, workspace: Path) -> None:
    source = workspace / "draft.txt"
    source.write_text("draft", encoding="utf-8")
    destination = workspace / "archive" / "draft.txt"
    destination.parent.mkdir()

    result = registry.execute(
        "move_path", {"source": str(source), "destination": str(destination)}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert not source.exists()
    assert destination.read_text(encoding="utf-8") == "draft"


def test_rename_changes_the_name_in_place(registry: ToolRegistry, workspace: Path) -> None:
    source = workspace / "photo.jpg"
    source.write_text("pixels", encoding="utf-8")

    result = registry.execute(
        "rename_path", {"path": str(source), "new_name": "holiday.jpg"}
    )

    assert result.verdict == "done"
    assert not source.exists()
    assert (workspace / "holiday.jpg").read_text(encoding="utf-8") == "pixels"


def test_rename_with_a_path_separator_asks(registry: ToolRegistry, workspace: Path) -> None:
    source = workspace / "photo.jpg"
    source.write_text("pixels", encoding="utf-8")

    result = registry.execute(
        "rename_path", {"path": str(source), "new_name": "sub/holiday.jpg"}
    )

    assert result.verdict == "ask"
    assert result.error_code == "invalid_name"
    assert source.exists()


@WINDOWS_ONLY
def test_delete_sends_a_file_to_the_recycle_bin(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = workspace / "old.txt"
    target.write_text("gone soon", encoding="utf-8")
    scripts = _patch_recycle(monkeypatch, remove=True)

    result = registry.execute("delete_path", {"path": str(target)})

    assert result.ok is True
    assert result.verdict == "done"
    assert not target.exists()
    assert "SendToRecycleBin" in scripts[0]
    # The path arrives on stdin, never interpolated into the script.
    assert "old.txt" not in scripts[0]


@WINDOWS_ONLY
def test_delete_that_leaves_the_file_reports_unverified(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = workspace / "stubborn.txt"
    target.write_text("still here", encoding="utf-8")
    _patch_recycle(monkeypatch, remove=False)

    result = registry.execute("delete_path", {"path": str(target)})

    assert result.verdict == "unverified"
    assert target.exists()


@WINDOWS_ONLY
def test_delete_refuses_the_workspace_root_itself(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_recycle(monkeypatch, remove=True)

    result = registry.execute("delete_path", {"path": str(workspace)})

    assert result.verdict == "ask"
    assert result.error_code == "protected_path"
    assert workspace.is_dir()


def _outside_args(tool_id: str, outside: str, inside: str) -> dict[str, str]:
    if tool_id in {"create_folder", "delete_path", "path_info", "open_folder"}:
        return {"path": outside}
    if tool_id == "rename_path":
        return {"path": outside, "new_name": "renamed.txt"}
    if tool_id in {"copy_path", "move_path"}:
        return {"source": outside, "destination": inside}
    message = f"no argument template for {tool_id}"
    raise AssertionError(message)


@pytest.mark.parametrize(
    "tool_id",
    ["create_folder", "copy_path", "move_path", "rename_path", "path_info"],
)
def test_paths_outside_every_root_fail(
    registry: ToolRegistry, workspace: Path, tool_id: str
) -> None:
    inside = str(workspace / "inside.txt")

    result = registry.execute(tool_id, _outside_args(tool_id, _outside(workspace), inside))

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "path_outside_workspace"
    assert result.message is not None
    assert "outside the folders I am allowed to work in" in result.message


@WINDOWS_ONLY
@pytest.mark.parametrize("tool_id", ["delete_path", "open_folder"])
def test_windows_only_tools_refuse_outside_paths(
    registry: ToolRegistry, workspace: Path, tool_id: str
) -> None:
    inside = str(workspace / "inside.txt")

    result = registry.execute(tool_id, _outside_args(tool_id, _outside(workspace), inside))

    assert result.verdict == "failed"
    assert result.error_code == "path_outside_workspace"


def test_path_info_describes_a_file(registry: ToolRegistry, workspace: Path) -> None:
    target = workspace / "report.txt"
    payload = b"quarterly numbers"
    target.write_bytes(payload)

    result = registry.execute("path_info", {"path": str(target)})

    assert result.verdict == "done"
    info = result.result
    assert info["exists"] is True
    assert info["is_dir"] is False
    assert info["size_bytes"] == len(payload)
    assert info["item_count"] is None
    assert isinstance(info["modified"], str)
    assert info["extension"] == ".txt"


def test_path_info_describes_a_folder(registry: ToolRegistry, workspace: Path) -> None:
    folder = workspace / "bundle"
    folder.mkdir()
    (folder / "one.txt").write_text("1", encoding="utf-8")
    (folder / "two.txt").write_text("2", encoding="utf-8")

    result = registry.execute("path_info", {"path": str(folder)})

    assert result.verdict == "done"
    info = result.result
    assert info["exists"] is True
    assert info["is_dir"] is True
    assert info["size_bytes"] is None
    assert info["item_count"] == EXPECTED_ITEMS


def test_path_info_says_when_something_is_missing(
    registry: ToolRegistry, workspace: Path
) -> None:
    result = registry.execute("path_info", {"path": str(workspace / "nope.txt")})

    assert result.verdict == "done"
    assert result.result["exists"] is False


@WINDOWS_ONLY
def test_open_folder_launches_explorer_for_a_real_folder(
    registry: ToolRegistry, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[list[str]] = []

    def _fake_popen(command: list[str], **kwargs: object) -> object:
        launched.append(command)
        return object()

    monkeypatch.setattr(files_module, "windowless_popen", _fake_popen)

    result = registry.execute("open_folder", {"path": str(workspace)})

    assert result.verdict == "started"
    assert launched and launched[0][-1] == str(workspace.resolve())


@WINDOWS_ONLY
def test_open_folder_reports_a_missing_folder(registry: ToolRegistry, workspace: Path) -> None:
    result = registry.execute("open_folder", {"path": str(workspace / "gone")})

    assert result.verdict == "failed"
    assert result.error_code == "not_found"
