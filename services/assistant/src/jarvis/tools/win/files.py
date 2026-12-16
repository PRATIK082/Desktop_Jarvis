"""Write-side file tools for the Windows action layer.

The registry can already read; this module is the other half of what a person
does with files: create a folder, copy, move, rename, tidy away, and ask what a
path actually is.

Two rules shape every tool here:

* Nothing happens outside a granted workspace root. Every path argument goes
  through the registry's own ``_validate_path`` before touching the disk.
* Nothing is overwritten silently. A name collision comes back as ``ask`` so the
  person makes the call, never as a guessed replacement.

Deletes never erase: they go to the Recycle Bin through the fixed script below,
with the path handed over as JSON on stdin so model text is only ever a value.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from abc import abstractmethod
from datetime import UTC, datetime
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    _validate_path,
    _workspace_roots,
)
from jarvis.tools.win.common import COMSPEC, run_powershell, windowless_popen

# Fixed script. The target arrives as JSON on stdin, so a file named
# "'; Remove-Item C:\ -Force; '" is just a path, never a script fragment.
# OnlyErrorDialogs keeps Windows from asking a question the sidecar cannot
# answer; SendToRecycleBin is the whole point - nothing is deleted permanently.
_RECYCLE_SCRIPT = (
    "$ErrorActionPreference = 'Stop';"
    "Add-Type -AssemblyName Microsoft.VisualBasic;"
    "$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json;"
    "$target = [string]$payload.path;"
    "if ([System.IO.Directory]::Exists($target)) {"
    "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
    "$target, 'OnlyErrorDialogs', 'SendToRecycleBin')"
    "} elseif ([System.IO.File]::Exists($target)) {"
    "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
    "$target, 'OnlyErrorDialogs', 'SendToRecycleBin')"
    "} else { throw ('not found: ' + $target) }"
)

_BAD_NAME_CHARS = ("\\", "/", ":")


class _MissingPath(ValueError):
    """The argument held no usable path at all."""


class _OutsideWorkspace(ValueError):
    """The path lives outside every granted workspace root."""


def _granted_path(raw: str) -> str:
    """Validate one path argument, retelling refusal in words a person hears."""
    text = raw.strip().strip('"')
    if not text:
        message = "Which file or folder should I use?"
        raise _MissingPath(message)
    try:
        return _validate_path(text)
    except ValueError:
        message = f"{text} is outside the folders I am allowed to work in."
        raise _OutsideWorkspace(message) from None


def _is_drive_root(canon: str) -> bool:
    """True for ``C:\\`` and UNC share roots, which are never a file operation."""
    drive, tail = os.path.splitdrive(canon)
    return bool(drive) and tail in {"", os.sep, "/"}


def _is_protected(canon: str) -> bool:
    """Drives and granted roots themselves are not deletable."""
    return _is_drive_root(canon) or any(canon == root for root in _workspace_roots())


def _tree_stats(path: str) -> tuple[int, int]:
    """Return (total bytes, file count) for a file or a whole folder."""
    if os.path.isfile(path):
        return os.path.getsize(path), 1
    total = 0
    count = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            total += os.path.getsize(os.path.join(root, name))
            count += 1
    return total, count


def _is_bad_name(name: str) -> bool:
    """A rename target is a bare name: no folders, no drive, no traversal."""
    if not name or name in {".", ".."} or ".." in name:
        return True
    return any(bad in name for bad in _BAD_NAME_CHARS)


class _FileTool(Tool):
    """Base class whose ``execute`` always answers and never raises."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._run(args)
        except _MissingPath as exc:
            return self._ask("invalid_arguments", str(exc))
        except _OutsideWorkspace as exc:
            return self._failed("path_outside_workspace", str(exc))
        except subprocess.SubprocessError as exc:
            return self._failed("operation_failed", str(exc))
        except (OSError, shutil.Error) as exc:
            return self._failed("os_error", str(exc))
        except ValueError as exc:
            return self._failed("invalid_arguments", str(exc))

    @abstractmethod
    def _run(self, args: dict[str, Any]) -> ToolResult: ...

    def _done(self, result: dict[str, Any], message: str) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=result,
            message=message,
            verdict="done",
        )

    def _unverified(self, result: dict[str, Any], message: str) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**result, "verified": False},
            message=message,
            verdict="unverified",
        )

    def _ask(self, error_code: str, message: str) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            error_code=error_code,
            message=message,
            verdict="ask",
        )

    def _failed(self, error_code: str, message: str) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            error_code=error_code,
            message=message,
            verdict="failed",
        )


class CreateFolder(_FileTool):
    """Create a folder (and any missing parents) inside the workspace."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("path", ""))
        canon = _granted_path(raw)
        if os.path.exists(canon):
            return self._ask("already_exists", f"{raw} already exists.")
        try:
            os.makedirs(canon, exist_ok=False)
        except FileExistsError:
            return self._ask("already_exists", f"{raw} already exists.")
        if not os.path.isdir(canon):
            return self._unverified(
                {"path": canon}, f"Asked Windows to create {raw}; the folder is not there yet."
            )
        return self._done({"path": canon}, f"Created {raw}.")


class CopyPath(_FileTool):
    """Copy a file or a folder, never on top of something that already exists."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        source_raw = str(args.get("source", ""))
        destination_raw = str(args.get("destination", ""))
        source = _granted_path(source_raw)
        destination = _granted_path(destination_raw)
        if not os.path.exists(source):
            return self._failed("not_found", f"{source_raw} does not exist.")
        if os.path.exists(destination):
            return self._ask(
                "already_exists", f"{destination_raw} already exists. Should I replace it?"
            )
        kind = "folder" if os.path.isdir(source) else "file"
        source_bytes, source_items = _tree_stats(source)
        if kind == "folder":
            shutil.copytree(source, destination)
        else:
            shutil.copy2(source, destination)
        destination_bytes, destination_items = _tree_stats(destination)
        result = {
            "source": source,
            "destination": destination,
            "kind": kind,
            "size_bytes": destination_bytes,
            "items": destination_items,
        }
        if (source_bytes, source_items) != (destination_bytes, destination_items):
            message = (
                f"Copied {source_raw} to {destination_raw}, but the copy does "
                "not match the source."
            )
            return self._unverified(result, message)
        return self._done(result, f"Copied {source_raw} to {destination_raw}.")


class MovePath(_FileTool):
    """Move a file or folder; the source must be gone afterwards to say done."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        source_raw = str(args.get("source", ""))
        destination_raw = str(args.get("destination", ""))
        source = _granted_path(source_raw)
        destination = _granted_path(destination_raw)
        if not os.path.exists(source):
            return self._failed("not_found", f"{source_raw} does not exist.")
        if os.path.exists(destination):
            return self._ask(
                "already_exists", f"{destination_raw} already exists. Should I replace it?"
            )
        shutil.move(source, destination)
        result = {"source": source, "destination": destination}
        if os.path.exists(source) or not os.path.exists(destination):
            return self._unverified(
                result, f"Asked Windows to move {source_raw}; I could not confirm it arrived."
            )
        return self._done(result, f"Moved {source_raw} to {destination_raw}.")


class RenamePath(_FileTool):
    """Rename an item inside its own folder; the new name must be a bare name."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("path", ""))
        new_name = str(args.get("new_name", "")).strip()
        if _is_bad_name(new_name):
            return self._ask(
                "invalid_name",
                f"'{new_name}' is not a file name; give just the new name, without folders.",
            )
        canon = _granted_path(raw)
        if not os.path.exists(canon):
            return self._failed("not_found", f"{raw} does not exist.")
        target = _granted_path(os.path.join(os.path.dirname(canon), new_name))
        if os.path.exists(target):
            return self._ask(
                "already_exists", f"{new_name} already exists. Should I replace it?"
            )
        os.rename(canon, target)
        result = {"path": canon, "new_path": target, "new_name": new_name}
        if os.path.exists(canon) or not os.path.exists(target):
            return self._unverified(
                result, f"Asked Windows to rename {raw}; I could not confirm the new name."
            )
        return self._done(result, f"Renamed {raw} to {new_name}.")


class DeletePath(_FileTool):
    """Send a file or folder to the Recycle Bin - never delete it permanently."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        if os.name != "nt":
            return self._failed(
                "unsupported_platform",
                "The Recycle Bin is Windows-only; nothing was deleted on this host.",
            )
        raw = str(args.get("path", ""))
        canon = _granted_path(raw)
        if _is_protected(canon):
            return self._ask(
                "protected_path", f"{raw} is a folder I will not delete; pick something inside it."
            )
        if not os.path.exists(canon):
            message = f"{raw} does not exist, so there is nothing to delete."
            return self._failed("not_found", message)
        payload = json.dumps({"path": canon})
        completed = run_powershell(
            _RECYCLE_SCRIPT,
            timeout=self.definition.timeout_s,
            stdin_text=payload,
        )
        result = {"path": canon, "recycle_bin": True}
        if os.path.exists(canon):
            detail = (completed.stderr or "").strip().splitlines()
            reason = detail[-1] if detail else "the Recycle Bin operation reported no detail"
            return self._unverified(
                result, f"{raw} is still there; it did not reach the Recycle Bin: {reason}"
            )
        return self._done({**result, "deleted": True}, f"Moved {raw} to the Recycle Bin.")


class OpenFolder(_FileTool):
    """Show a folder in File Explorer."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        if os.name != "nt":
            return self._failed(
                "unsupported_platform",
                "File Explorer is Windows-only; nothing was opened on this host.",
            )
        raw = str(args.get("path", ""))
        canon = _granted_path(raw)
        if not os.path.exists(canon):
            return self._failed("not_found", f"{raw} does not exist.")
        windowless_popen([COMSPEC, "/c", "start", "", canon])
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"path": canon, "launched": True},
            message=f"Opened {raw} in File Explorer.",
            verdict="started",
        )


class PathInfo(_FileTool):
    """Describe a path: does it exist, is it a folder, how big is it."""

    def _run(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("path", ""))
        canon = _granted_path(raw)
        if not os.path.exists(canon):
            return self._done(
                {
                    "path": canon,
                    "exists": False,
                    "is_dir": False,
                    "size_bytes": None,
                    "item_count": None,
                    "modified": None,
                    "extension": os.path.splitext(canon)[1],
                },
                f"{raw} does not exist.",
            )
        is_dir = os.path.isdir(canon)
        modified = datetime.fromtimestamp(os.path.getmtime(canon), tz=UTC).isoformat()
        return self._done(
            {
                "path": canon,
                "exists": True,
                "is_dir": is_dir,
                "size_bytes": None if is_dir else os.path.getsize(canon),
                "item_count": len(os.listdir(canon)) if is_dir else None,
                "modified": modified,
                "extension": os.path.splitext(canon)[1],
            },
            f"Read the details of {raw}.",
        )


def register(registry: ToolRegistry) -> None:
    """Add the write-side file tools to a registry."""
    registry.register(
        CreateFolder(
            ToolDefinition(
                id="create_folder",
                description=(
                    "Create a new folder inside a granted workspace, including any missing "
                    "parent folders. Refuses to reuse a name that already exists."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "Folder path to create, such as D:\\Project\\NewFolder"
                            ),
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="files:write",
                timeout_s=30.0,
            )
        )
    )
    registry.register(
        CopyPath(
            ToolDefinition(
                id="copy_path",
                description=(
                    "Copy a file or a whole folder inside a granted workspace. Never "
                    "overwrites: an existing destination is reported so the user can decide."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "description": "Existing file or folder"},
                        "destination": {
                            "type": "string",
                            "description": "New path to copy to; must not already exist",
                        },
                    },
                    "required": ["source", "destination"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="files:write",
                timeout_s=300.0,
            )
        )
    )
    registry.register(
        MovePath(
            ToolDefinition(
                id="move_path",
                description=(
                    "Move a file or folder inside a granted workspace. Never overwrites: an "
                    "existing destination is reported so the user can decide."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "description": "Existing file or folder"},
                        "destination": {
                            "type": "string",
                            "description": "New path to move to; must not already exist",
                        },
                    },
                    "required": ["source", "destination"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="files:move",
                timeout_s=120.0,
            )
        )
    )
    registry.register(
        RenamePath(
            ToolDefinition(
                id="rename_path",
                description=(
                    "Rename a file or folder within its own folder. The new name is a bare "
                    "name, not a path; an existing name is reported, never replaced."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Existing file or folder"},
                        "new_name": {
                            "type": "string",
                            "description": "New bare name, for example report-final.pdf",
                        },
                    },
                    "required": ["path", "new_name"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="files:move",
                timeout_s=30.0,
            )
        )
    )
    registry.register(
        DeletePath(
            ToolDefinition(
                id="delete_path",
                description=(
                    "Send a file or folder to the Recycle Bin. Never deletes permanently, and "
                    "refuses drive roots and the granted workspace roots themselves."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File or folder to recycle"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_3,
                permission_category="files:delete",
                timeout_s=60.0,
            )
        )
    )
    registry.register(
        OpenFolder(
            ToolDefinition(
                id="open_folder",
                description="Show a folder in File Explorer so the user can look at it.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Existing folder to show"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="files:read",
                timeout_s=15.0,
            )
        )
    )
    registry.register(
        PathInfo(
            ToolDefinition(
                id="path_info",
                description=(
                    "Describe a path: whether it exists, whether it is a folder, its size, "
                    "how many items it holds, when it changed, and its extension."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to describe"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="files:read",
                timeout_s=10.0,
            )
        )
    )
