"""Workspace, editor and coding-agent tools.

The assistant could only reach the folder it was launched from, so "work in
D:\\Project" was answered with "I cannot access your D drive". These tests pin
the folder allowlist that fixes it, and the two tools that act on a granted
folder without touching anything else.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jarvis.tools import registry as registry_module
from jarvis.tools.registry import build_default_registry


@pytest.fixture
def granted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Start from a clean allowlist so a real grant cannot leak between tests."""
    monkeypatch.setattr(registry_module, "_WORKSPACE_ROOTS", [])
    project = tmp_path / "project"
    project.mkdir()
    return project


def _tool(tool_id: str) -> Any:
    tool = build_default_registry().get(tool_id)
    assert tool is not None
    return tool


def test_a_granted_folder_becomes_readable(granted: Path) -> None:
    # Nothing outside the launch folder was reachable before the grant.
    with pytest.raises(ValueError, match="outside allowed workspace"):
        registry_module._validate_path(str(granted / "main.py"))

    result = _tool("grant_workspace_access").execute({"path": str(granted)})

    assert result.ok is True
    assert result.verdict == "done"
    assert registry_module._validate_path(str(granted / "main.py")) == str(
        (granted / "main.py").resolve()
    )


def test_granting_a_folder_that_does_not_exist_is_refused(granted: Path) -> None:
    result = _tool("grant_workspace_access").execute({"path": str(granted / "missing")})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "workspace_rejected"


def test_granting_nothing_asks_which_folder(granted: Path) -> None:
    result = _tool("grant_workspace_access").execute({"path": "  "})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


def test_the_editor_only_opens_folders_that_were_granted(granted: Path) -> None:
    result = _tool("open_in_editor").execute({"path": str(granted)})

    assert result.ok is False
    assert result.error_code == "path_outside_workspace"


def test_the_editor_opens_a_granted_folder(
    granted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool("grant_workspace_access").execute({"path": str(granted)})
    launched: list[list[str]] = []

    def _fake_popen(command: list[str], **kwargs: object) -> object:
        launched.append(command)
        return object()

    monkeypatch.setattr(registry_module.subprocess, "Popen", _fake_popen)

    result = _tool("open_in_editor").execute({"path": str(granted)})

    assert result.ok is True
    assert result.verdict == "done"
    assert launched and launched[0][-1] == str(granted.resolve())


def test_a_coding_agent_runs_detached_inside_the_project(
    granted: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _tool("grant_workspace_access").execute({"path": str(granted)})
    monkeypatch.setattr(registry_module, "_CODING_LOG_DIR", str(tmp_path / "logs"))
    launched: list[tuple[list[str], dict[str, object]]] = []

    def _fake_popen(command: list[str], **kwargs: object) -> object:
        launched.append((command, kwargs))
        return object()

    monkeypatch.setattr(registry_module.subprocess, "Popen", _fake_popen)

    result = _tool("run_coding_agent").execute(
        {"directory": str(granted), "instruction": "add a health endpoint"}
    )

    assert result.ok is True
    assert result.verdict == "started"
    command, kwargs = launched[0]
    assert command[:3] == ["opencode", "run", "--auto"]
    assert command[-1] == "add a health endpoint"
    assert kwargs["cwd"] == str(granted.resolve())


def test_a_coding_agent_without_an_instruction_asks(granted: Path) -> None:
    result = _tool("run_coding_agent").execute({"directory": str(granted), "instruction": ""})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


def test_the_editor_reports_a_missing_folder(granted: Path) -> None:
    _tool("grant_workspace_access").execute({"path": str(granted)})

    result = _tool("open_in_editor").execute({"path": str(granted / "gone")})

    assert result.ok is False
    assert result.error_code == "not_found"


def test_a_broken_editor_install_is_reported(
    granted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tool("grant_workspace_access").execute({"path": str(granted)})

    def _fake_popen(command: list[str], **kwargs: object) -> object:
        message = "code not found"
        raise OSError(message)

    monkeypatch.setattr(registry_module.subprocess, "Popen", _fake_popen)

    result = _tool("open_in_editor").execute({"path": str(granted)})

    assert result.ok is False
    assert result.error_code == "editor_unavailable"
