"""Tool registry and starter tool implementations (Agent.md §10).

Tools are registered code modules. Each tool has:
  - stable identifier
  - human-readable description
  - strict input schema
  - strict result schema
  - risk level
  - permission category
  - timeout
  - dry-run capability where meaningful
  - audit behavior

The model can propose a tool call; the policy engine decides allow/deny/
require_approval; only trusted application code executes tools.

No arbitrary shell, eval, PowerShell, Bash, arbitrary executable paths, hidden
persistence, credential extraction, raw browser-profile access, unrestricted
filesystem access, or security-control modification.
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal

import psutil  # type: ignore[import-untyped]

from jarvis.policy.engine import RiskLevel

# Workspace roots for file tools. Constrained to user-selected workspaces:
# a path is only usable when it lives inside one of these roots, so a spoken
# "open my project" can never reach the rest of the disk.
ALLOWED_WORKSPACE = os.path.abspath(os.environ.get("JARVIS_WORKSPACE", os.getcwd()))


def _initial_workspace_roots() -> list[str]:
    """Roots the file tools may touch, from JARVIS_WORKSPACE_ROOTS or the repo."""
    raw = os.environ.get("JARVIS_WORKSPACE_ROOTS", "")
    roots = [item.strip() for item in raw.split(os.pathsep) if item.strip()]
    if not roots:
        roots = [ALLOWED_WORKSPACE]
    return [_canonicalize(root) for root in roots]


# Mutable at runtime: grant_workspace_access adds a folder after approval.
_WORKSPACE_ROOTS: list[str] = []

# Max search results to return from search_allowed_files.
MAX_SEARCH_RESULTS = 100

# Wi-Fi: fixed netsh argv only. Model text enters as a validated single argv
# element (never as a shell command), and success is always re-read.
MAX_WIFI_NETWORKS = 25
MAX_SSID_LENGTH = 64
_SSID_ALLOWED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")

# Opt-in news search: the query is always URL-encoded into the Google News
# RSS search endpoint, so the model can never choose an arbitrary URL. The
# fetch happens only when get_top_news is explicitly executed (no startup IO).
GOOGLE_NEWS_RSS_SEARCH = "https://news.google.com/rss/search"
DEFAULT_NEWS_QUERY = "top stories"
MAX_NEWS_QUERY_LENGTH = 200
MAX_NEWS_ITEMS = 8
# Callers may ask for a specific count ("top 10 news"); the feed decides how
# many actually exist, so this is an upper bound, not a guarantee.
MAX_NEWS_ITEMS_REQUEST = 10
NEWS_FETCH_TIMEOUT_S = 5.0
# Spoken summaries must stay short enough to hear in one breath.
MAX_NEWS_MESSAGE_CHARS = 1200


ToolVerdict = Literal["done", "unverified", "failed", "ask", "started"]
"""Outcome verdict for a tool execution.

- done: it happened, and it was checked — never assumed from a return code.
- unverified: the request went out and the result could not be confirmed.
  Never spoken as a success.
- failed: it did not happen, and here is why.
- ask: nothing was done; doing it would have been a guess.
- started: it is under way; the outcome follows separately.
"""


@dataclass(frozen=True)
class ToolResult:
    tool_id: str
    ok: bool
    result: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    message: str | None = None
    duration_ms: float = 0.0
    verdict: ToolVerdict | None = None

    def __post_init__(self) -> None:
        if self.verdict is None:
            object.__setattr__(self, "verdict", "done" if self.ok else "failed")


@dataclass(frozen=True)
class ToolDefinition:
    id: str
    description: str
    input_schema: dict[str, Any]
    result_schema: dict[str, Any]
    risk_level: RiskLevel
    permission_category: str
    timeout_s: float
    dry_run: bool = False
    audit: bool = True
    # Family the tool belongs to ("apps", "files", "office", ...). The
    # orchestrator advertises only the families a sentence points at: with
    # sixty tools in one prompt a 3B model picks the wrong one every time.
    group: str = "core"


class Tool(ABC):
    """Base class for registered tools."""

    def __init__(self, definition: ToolDefinition) -> None:
        self.definition = definition

    @abstractmethod
    def execute(self, args: dict[str, Any]) -> ToolResult: ...


# ── path safety (filesystem tools) --------------------------------------


def _canonicalize(path: str) -> str:
    """Return the absolute, realpath-resolved, normalized path."""
    return os.path.realpath(os.path.abspath(path))


def _is_within_workspace(path: str, workspace: str) -> bool:
    """True if `path` is inside `workspace` (no traversal or symlink escape)."""
    canon = _canonicalize(path)
    ws = _canonicalize(workspace)
    # Must be equal to or strictly within the workspace.
    return canon == ws or canon.startswith(ws + os.sep)


def _validate_path(path: str, workspace: str | None = None) -> str:
    """Validate and canonicalize a path; reject traversal/symlink escapes."""
    canon = _canonicalize(path)
    roots = [_canonicalize(workspace)] if workspace else _workspace_roots()
    if not any(_is_within_workspace(canon, root) for root in roots):
        _msg = f"path outside allowed workspace: {path}"
        raise ValueError(_msg)
    return canon


def _workspace_roots() -> list[str]:
    """Every folder the file tools may touch (env roots plus granted ones)."""
    if not _WORKSPACE_ROOTS:
        _WORKSPACE_ROOTS.extend(_initial_workspace_roots())
    return _WORKSPACE_ROOTS


def _grant_workspace(path: str) -> str:
    """Add a real folder to the allowed roots; returns its canonical form."""
    canon = _canonicalize(path)
    if not os.path.isdir(canon):
        _msg = f"not a folder: {path}"
        raise ValueError(_msg)
    if canon not in _workspace_roots():
        _WORKSPACE_ROOTS.append(canon)
    return canon


# ── desktop control helpers (Windows-native, stdlib only) ──────────────

_IS_WINDOWS = os.name == "nt"
_NO_WINDOW = 0x08000000 if _IS_WINDOWS else 0  # CREATE_NO_WINDOW
# Launching a .cmd shim (code, opencode) needs the shell host, but the command
# itself is always fixed by us: no model-supplied text ever reaches it.
_COMSPEC = os.environ.get("COMSPEC", "cmd.exe")


def _run_powershell(
    script: str, stdin_text: str | None = None, timeout: float = 10.0
) -> subprocess.CompletedProcess[str]:
    """Run one fixed PowerShell script (never model-provided code)."""
    return subprocess.run(  # noqa: S603 - fixed script, never model-provided code
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],  # noqa: S607
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
        check=False,
    )


def _set_clipboard(text: str) -> bool:
    if not _IS_WINDOWS:
        return False
    try:
        return _run_powershell("$input | Set-Clipboard", stdin_text=text).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _get_clipboard() -> str:
    if not _IS_WINDOWS:
        return ""
    try:
        proc = _run_powershell("Get-Clipboard -Raw")
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.rstrip("\r\n") if proc.returncode == 0 else ""


# ── Wi-Fi helpers (Windows netsh, stdlib only) ───────────────────────────


def _run_netsh(*args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    """Run one fixed `netsh wlan` argv (never model-provided shell text)."""
    return subprocess.run(  # noqa: S603 - fixed argv, shell=False
        ["netsh", "wlan", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
        check=False,
    )


def _parse_wifi_status(output: str) -> dict[str, Any]:
    """Parse `netsh wlan show interfaces` output; never guess a connection."""
    fields: dict[str, str] = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key in {"state", "ssid", "signal", "name"} and key not in fields:
            fields[key] = value.strip()
    state = fields.get("state", "").lower()
    signal = re.match(r"(\d+)", fields.get("signal", ""))
    return {
        "connected": state.startswith("connected"),
        "state": state,
        "ssid": fields.get("ssid", ""),
        "signal_percent": int(signal.group(1)) if signal else None,
        "interface": fields.get("name", ""),
    }


def _parse_visible_ssids(output: str) -> list[str]:
    """Parse the `SSID n : name` lines from `netsh wlan show networks`."""
    return [
        match.group(1).strip()
        for line in output.splitlines()
        if (match := re.match(r"^\s*SSID\s+\d+\s*:\s*(.*)$", line, re.IGNORECASE))
        and match.group(1).strip()
    ]


def _parse_saved_profiles(output: str) -> list[str]:
    """Parse saved user profiles from `netsh wlan show profiles`."""
    return [
        match.group(1).strip()
        for line in output.splitlines()
        if (match := re.match(r"^\s*All User Profile\s*:\s*(.*)$", line, re.IGNORECASE))
        and match.group(1).strip()
    ]


def _wifi_status() -> dict[str, Any] | None:
    """Re-read WLAN state; None means netsh could not report it."""
    try:
        proc = _run_netsh("show", "interfaces")
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not re.search(r"(?im)^\s*State\s*:", proc.stdout):
        return None
    return _parse_wifi_status(proc.stdout)


def _wifi_candidates() -> tuple[list[str], set[str]] | None:
    """Return (visible SSIDs, saved profile names), or None when unavailable."""
    try:
        visible = _run_netsh("show", "networks")
        profiles = _run_netsh("show", "profiles")
    except (OSError, subprocess.SubprocessError):
        return None
    if visible.returncode != 0 or profiles.returncode != 0:
        return None
    return _parse_visible_ssids(visible.stdout), set(_parse_saved_profiles(profiles.stdout))


def _user32() -> Any:
    import ctypes  # noqa: PLC0415

    return ctypes.windll.user32  # type: ignore[attr-defined]


def _enum_windows() -> list[dict[str, Any]]:
    """List visible top-level windows with a title."""
    if not _IS_WINDOWS:
        return []
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    user32 = _user32()
    windows: list[dict[str, Any]] = []
    winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
    if winfunctype is None:
        return windows
    enum_proc = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title:
                    windows.append({"handle": int(hwnd or 0), "title": title})
        return True

    user32.EnumWindows(enum_proc(_callback), 0)
    return windows


def _find_window(query: str) -> dict[str, Any] | None:
    q = query.strip().lower()
    if not q:
        return None
    for window in _enum_windows():
        if q in str(window["title"]).lower():
            return window
    return None


def _focus_window(handle: int) -> bool:
    if not _IS_WINDOWS:
        return False
    user32 = _user32()
    user32.ShowWindow(handle, 9)  # SW_RESTORE
    return bool(user32.SetForegroundWindow(handle))


def _send_keys(vk: int, ctrl: bool = False) -> None:
    user32 = _user32()
    vk_control, keyup = 0x11, 0x0002
    if ctrl:
        user32.keybd_event(vk_control, 0, 0, 0)
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, keyup, 0)
    if ctrl:
        user32.keybd_event(vk_control, 0, keyup, 0)


def _parse_ddg_results(page: str, limit: int) -> list[dict[str, str]]:
    """Extract title/url/snippet triples from a DuckDuckGo HTML page."""
    anchors = re.findall(
        r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        page,
        flags=re.DOTALL,
    )
    snippets = re.findall(
        r'class="result__snippet"[^>]*>(.*?)</(?:a|div)>',
        page,
        flags=re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for index, (href, raw_title) in enumerate(anchors[:limit]):
        url = html_lib.unescape(href)
        if "uddg=" in url:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url = params.get("uddg", [url])[0]
        if url.startswith("//"):
            url = "https:" + url
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        snippet = ""
        if index < len(snippets):
            snippet = html_lib.unescape(re.sub(r"<[^>]+>", " ", snippets[index]))
            snippet = re.sub(r"\s+", " ", snippet).strip()
        results.append({"title": title, "url": url, "snippet": snippet})
    return results


# ── registry ------------------------------------------------------------


# ── local computer-use bridge (Microsoft UFO) ──────────────────────────

UFO_BRIDGE_URL = os.environ.get("JARVIS_UFO_BRIDGE_URL", "http://127.0.0.1:8790")
COMPUTER_USE_DIR = os.path.abspath(
    os.environ.get(
        "JARVIS_COMPUTER_USE_DIR",
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "computer-use"),
    )
)


def _ufo_bridge_health() -> dict[str, Any] | None:
    """Return the bridge health payload, or None when it is not running."""
    try:
        with urllib.request.urlopen(f"{UFO_BRIDGE_URL}/health", timeout=1.5) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ensure_ufo_bridge() -> bool:
    """Start the local UFO bridge if needed; True when it is reachable."""
    if _ufo_bridge_health() is not None:
        return True
    python = os.path.join(COMPUTER_USE_DIR, ".venv", "Scripts", "python.exe")
    server = os.path.join(COMPUTER_USE_DIR, "server.py")
    if not (os.path.isfile(python) and os.path.isfile(server)):
        return False
    flags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) | int(
        getattr(subprocess, "DETACHED_PROCESS", 0)
    )
    subprocess.Popen(  # noqa: S603 - fixed interpreter and script paths
        [python, server],
        cwd=COMPUTER_USE_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    for _ in range(20):
        time.sleep(0.5)
        if _ufo_bridge_health() is not None:
            return True
    return False


class ToolRegistry:
    """Registers and executes tools. Only trusted app code calls execute()."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.definition.id] = tool

    def get(self, tool_id: str) -> Tool | None:
        return self._tools.get(tool_id)

    def list_tools(self) -> list[ToolDefinition]:
        # The family is resolved here rather than at registration so that the
        # modules under jarvis.tools.win, which register themselves, are grouped
        # by the same table as the built-in tools.
        return [
            replace(t.definition, group=_TOOL_GROUPS.get(t.definition.id, t.definition.group))
            for t in self._tools.values()
        ]

    def execute(self, tool_id: str, args: dict[str, Any]) -> ToolResult:
        tool = self._tools.get(tool_id)
        if tool is None:
            return ToolResult(
                tool_id=tool_id,
                ok=False,
                error_code="unknown_tool",
                message=f"unknown tool: {tool_id}",
            )
        start = datetime.now(UTC)
        try:
            result = tool.execute(args)
        except Exception as exc:  # noqa: BLE001 — tool errors are captured
            duration = (datetime.now(UTC) - start).total_seconds() * 1000
            return ToolResult(
                tool_id=tool_id,
                ok=False,
                error_code="tool_error",
                message=str(exc),
                duration_ms=duration,
            )
        duration = (datetime.now(UTC) - start).total_seconds() * 1000
        return ToolResult(
            tool_id=tool_id,
            ok=result.ok,
            result=result.result,
            error_code=result.error_code,
            message=result.message,
            duration_ms=duration,
            verdict=result.verdict,
        )


# ── starter tools -------------------------------------------------------


def _fallback_spoken_datetime(moment: datetime) -> str:
    """Human-friendly date/time when the shared humanize helper is absent."""
    clock = moment.strftime("%I:%M %p").lstrip("0")
    return f"It's {moment.strftime('%A')}, {moment.day} {moment.strftime('%B %Y')}, {clock}."


def _spoken_datetime(moment: datetime) -> str:
    """Format a local datetime for speech via humanize when available."""
    try:
        from jarvis.orchestration.humanize import (  # noqa: PLC0415
            format_spoken_datetime,
        )
    except Exception:  # noqa: BLE001 - optional module may be absent mid-change
        return _fallback_spoken_datetime(moment)
    try:
        spoken = format_spoken_datetime(moment)
    except Exception:  # noqa: BLE001 - never break a clock read
        return _fallback_spoken_datetime(moment)
    if isinstance(spoken, str) and spoken.strip():
        return spoken.strip()
    return _fallback_spoken_datetime(moment)


class GetCurrentDateTime(Tool):
    """Level 0: current date/time (read-only calculation)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args  # no arguments used
        now = datetime.now(UTC)
        local_now = datetime.now().astimezone()
        spoken = _spoken_datetime(local_now)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "utc_iso": now.isoformat(),
                "local_iso": local_now.isoformat(),
                "timestamp": now.timestamp(),
                "spoken": spoken,
            },
            message=spoken,
            verdict="done",
        )


class GetSystemInformation(Tool):
    """Level 1: read-only system information."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "system": platform.system(),
                "release": platform.release(),
                "version": platform.version(),
                "machine": platform.machine(),
                "processor": platform.processor(),
                "python_version": platform.python_version(),
                "hostname": platform.node(),
            },
        )


class GetCpuMemoryDiskStatus(Tool):
    """Level 1: read-only CPU/memory/disk status."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            cpu_percent = psutil.cpu_percent(interval=0.1)
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage(ALLOWED_WORKSPACE)
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={
                    "cpu_percent": cpu_percent,
                    "memory_total": mem.total,
                    "memory_available": mem.available,
                    "memory_percent": mem.percent,
                    "disk_total": disk.total,
                    "disk_free": disk.free,
                    "disk_percent": disk.percent,
                    "disk_path": ALLOWED_WORKSPACE,
                },
            )
        except ImportError:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="dependency_missing",
                message="psutil not installed; install for system status",
            )


class ListAllowedDirectory(Tool):
    """Level 1: list entries in an allowed workspace directory."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        path = args.get("path", ALLOWED_WORKSPACE)
        try:
            canon = _validate_path(path)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="path_traversal",
                message=str(exc),
            )
        if not os.path.isdir(canon):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_a_directory",
                message=f"not a directory: {path}",
            )
        entries: list[dict[str, Any]] = []
        try:
            for name in sorted(os.listdir(canon)):
                full = os.path.join(canon, name)
                entries.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": os.path.isdir(full),
                        "is_file": os.path.isfile(full),
                        "size": os.path.getsize(full) if os.path.isfile(full) else None,
                    }
                )
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="os_error",
                message=str(exc),
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"path": canon, "entries": entries, "count": len(entries)},
        )


class ReadAllowedTextFile(Tool):
    """Level 1: read a text file within the allowed workspace."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        path = args.get("path", "")
        max_bytes = int(args.get("max_bytes", 65536))
        try:
            canon = _validate_path(path)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="path_traversal",
                message=str(exc),
            )
        if not os.path.isfile(canon):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_a_file",
                message=f"not a file: {path}",
            )
        try:
            with open(canon, encoding="utf-8", errors="replace") as fh:
                content = fh.read(max_bytes)
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="os_error",
                message=str(exc),
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "path": canon,
                "content": content,
                "truncated": os.path.getsize(canon) > max_bytes,
                "size": os.path.getsize(canon),
            },
        )


class SearchAllowedFiles(Tool):
    """Level 1: search file names (and optionally content) within the workspace."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", ""))
        search_content = bool(args.get("search_content", False))
        path = args.get("path", ALLOWED_WORKSPACE)
        try:
            canon = _validate_path(path)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="path_traversal",
                message=str(exc),
            )
        matches: list[dict[str, Any]] = []
        try:
            for root, _dirs, files in os.walk(canon):
                for name in files:
                    if query.lower() not in name.lower() and not search_content:
                        continue
                    full = os.path.join(root, name)
                    entry: dict[str, Any] = {"name": name, "path": full}
                    if search_content:
                        try:
                            with open(full, encoding="utf-8", errors="replace") as fh:
                                content = fh.read(4096)
                            if query.lower() in content.lower():
                                entry["content_snippet"] = content[:200]
                                matches.append(entry)
                        except OSError:
                            continue
                    else:
                        matches.append(entry)
                    if len(matches) >= MAX_SEARCH_RESULTS:
                        break
                if len(matches) >= MAX_SEARCH_RESULTS:
                    break
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="os_error",
                message=str(exc),
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"query": query, "path": canon, "matches": matches, "count": len(matches)},
        )


class SearchLocalMemories(Tool):
    """Level 1: search explicit long-term memories (stub; memory layer Phase 7)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"query": args.get("query", ""), "memories": [], "count": 0},
            message="memory index not built yet — empty result is unverified",
            verdict="unverified",
        )


class SearchIndexedDocuments(Tool):
    """Level 1: search indexed documents (stub; RAG layer Phase 7)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"query": args.get("query", ""), "results": [], "count": 0},
            message="document index not built yet — empty result is unverified",
            verdict="unverified",
        )


class ListRunningApplications(Tool):
    """Level 1: list running applications (real, via psutil process names)."""

    _MAX_NAMES = 500  # cap on distinct process names returned

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args  # no arguments used
        try:
            names: list[str] = []
            for proc in psutil.process_iter(["name"]):
                try:
                    name = proc.info.get("name")
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if name and name not in names:
                    names.append(name)
                    if len(names) >= self._MAX_NAMES:
                        break
        except Exception as exc:  # noqa: BLE001 — process table reads are best-effort
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="process_list_failed",
                message=str(exc),
            )
        names.sort(key=str.lower)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"applications": names, "count": len(names)},
        )


class GetClipboardText(Tool):
    """Level 2: read the clipboard text."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="clipboard read is currently Windows-only",
            )
        text = _get_clipboard()
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"text": text[:10000], "length": len(text)},
        )


# ── dynamic application launch / close helpers ───────────────────────────
#
# No hardcoded app table lives here. Aliases come from the user's data store,
# installed programs from the live Start Menu/Store catalog, executables from
# PATH, and close targets from the running process/window tables.

_APP_NAME_MAX = 256
_APP_TARGET_MAX = 1024
_APP_WAIT_S = 4.0
_APP_POLL_S = 0.25
_CLOSE_VERIFY_WAIT_S = 2.0
_APP_NAME_UNSAFE = re.compile(r"[\x00-\x1f\x7f&|<>^%`;\"'$(){}\[\]\\/]")
_APP_TARGET_UNSAFE = re.compile(r"[\x00-\x1f\x7f&|<>^%`;\"$\r\n]")
# Models sometimes shape an open request as {"application": "Excel", "mode":
# "new_window"}; accept those aliases instead of failing validation. The mode
# hint is tolerated and ignored because launch behavior is app-specific.
_APP_LAUNCH_KEYS = ("name", "application", "app", "target")
_APP_LAUNCH_ALIAS_KEYS = ("application", "app", "target")
# A URI scheme needs at least two characters: a single letter before a colon
# is a Windows drive (C:\, C:, C:/), never a scheme.
_SHELL_URI = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+):(?![\\/])")
_URI_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+):(.*)$", re.DOTALL)
_URI_SCHEME_CHECK = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):(?://|(?![\\/]))")
_WINDOWS_DRIVE_ROOT = re.compile(r"^([A-Za-z]):[\\/]*$")
_WINDOWS_DRIVE_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$", re.DOTALL)
_UNC_PATH = re.compile(r"^\\\\[^\\/]+[\\/][^\\/]+")
_RELATIVE_PATH = re.compile(r"^(?:\.{1,2}[\\/]|~[\\/])")
_DRIVE_PHRASE = re.compile(
    r"^(?:(?:the|my|a)\s+)?(?:"
    r"([A-Za-z])\s*:?\s+drive"
    r"|drive\s+([A-Za-z])"
    r"|local\s+disk\s*\(?\s*([A-Za-z])\s*:?\s*\)?"
    r")$",
    re.IGNORECASE,
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_URL_UNSAFE = re.compile(r"[\x00-\x1f\x7f\s<>\"`]")
_URI_UNSAFE = re.compile(r"[\x00-\x1f\x7f\s<>\"`]")
_UNSAFE_APP_URI_SCHEMES = frozenset(
    {"javascript", "data", "vbscript", "jscript", "file", "shell", "ms-msdt"}
)

# Safety blacklist (not an app allowlist): JARVIS refuses to terminate core
# OS session, memory, service-host and security processes. Every other user
# process can still be closed on request.
_PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "secure system",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "svchost.exe",
        "fontdrvhost.exe",
        "dwm.exe",
        "msmpeng.exe",
        "securityhealthservice.exe",
    }
)


def _clean_app_name(raw: str) -> str:
    """Trim and validate a user-supplied application name or alias."""
    name = raw.strip()
    if not name:
        message = "an application name is required"
        raise ValueError(message)
    if len(name) > _APP_NAME_MAX:
        message = f"application name must be at most {_APP_NAME_MAX} characters"
        raise ValueError(message)
    if _APP_NAME_UNSAFE.search(name):
        message = "application name contains unsupported characters"
        raise ValueError(message)
    return name


def _clean_app_target(raw: str) -> str:
    """Validate a stored user-data launch target (path, URI or app name)."""
    target = raw.strip()
    if not target:
        message = "application target is empty"
        raise ValueError(message)
    if len(target) > _APP_TARGET_MAX:
        message = f"application target must be at most {_APP_TARGET_MAX} characters"
        raise ValueError(message)
    if _APP_TARGET_UNSAFE.search(target):
        message = "application target contains unsupported characters"
        raise ValueError(message)
    match = _URI_SCHEME_CHECK.match(target)
    if match is not None and match.group(1).lower() in _UNSAFE_APP_URI_SCHEMES:
        message = f"application target scheme {match.group(1)!r} is not allowed"
        raise ValueError(message)
    return target


@dataclass(frozen=True)
class _LaunchTarget:
    """A validated classification of what an open/launch request points at."""

    kind: Literal["url", "path", "uri", "app"]
    value: str


def _normalize_drive_target(raw: str) -> str | None:
    """Turn 'C drive', 'drive C', 'C:', 'C:/', 'C:\\' into 'C:\\'."""
    text = raw.strip()
    phrase = _DRIVE_PHRASE.match(text)
    if phrase is not None:
        letter = next((group for group in phrase.groups() if group), "")
        if letter:
            return letter.upper() + ":\\"
    root = _WINDOWS_DRIVE_ROOT.match(text)
    if root is not None:
        return root.group(1).upper() + ":\\"
    return None


def _normalize_launch_path(raw: str) -> str:
    """Normalize Windows separators and expand a leading tilde for paths."""
    text = raw.strip()
    drive_path = _WINDOWS_DRIVE_PATH.match(text)
    if drive_path is not None:
        letter = drive_path.group(1).upper()
        tail = drive_path.group(2).replace("/", "\\")
        return f"{letter}:\\{tail}"
    if text.startswith("~"):
        return os.path.expanduser(text)
    return text


def _clean_launch_path(raw: str) -> str:
    """Validate a file/folder/drive path; it is passed as one argv value."""
    path = raw.strip()
    if not path:
        message = "a path is required"
        raise ValueError(message)
    if len(path) > _APP_TARGET_MAX:
        message = f"path must be at most {_APP_TARGET_MAX} characters"
        raise ValueError(message)
    if _APP_TARGET_UNSAFE.search(path):
        message = "path contains unsupported characters"
        raise ValueError(message)
    return path


def _clean_launch_url(raw: str) -> str:
    """Validate an http(s) URL for the default browser."""
    url = raw.strip()
    if not url:
        message = "a web address is required"
        raise ValueError(message)
    if len(url) > _APP_TARGET_MAX:
        message = f"web address must be at most {_APP_TARGET_MAX} characters"
        raise ValueError(message)
    if _URL_UNSAFE.search(url):
        message = "web address contains unsupported characters"
        raise ValueError(message)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        message = "a full web address starting with http:// or https:// is required"
        raise ValueError(message)
    return url


def _clean_launch_uri(raw: str) -> str:
    """Validate a Windows shell/registered URI such as ms-settings:."""
    uri = raw.strip()
    if not uri:
        message = "a link is required"
        raise ValueError(message)
    if len(uri) > _APP_TARGET_MAX:
        message = f"link must be at most {_APP_TARGET_MAX} characters"
        raise ValueError(message)
    if _URI_UNSAFE.search(uri):
        message = "link contains unsupported characters"
        raise ValueError(message)
    match = _URI_SCHEME_CHECK.match(uri) or _URI_SCHEME.match(uri)
    if match is not None and match.group(1).lower() in _UNSAFE_APP_URI_SCHEMES:
        scheme = match.group(1)
        message = f"application target scheme {scheme!r} is not allowed"
        raise ValueError(message)
    return uri


def _classify_launch_target(raw: str) -> _LaunchTarget:
    """Classify a spoken/typed target before any launch attempt.

    The classification itself is pure and deterministic; target-specific
    safety rules are applied by :func:`_validate_launch_target` so callers can
    return the right error code (invalid arguments vs refused target).
    """
    text = raw.strip()
    if not text:
        message = "an application name is required"
        raise ValueError(message)
    if len(text) > _APP_TARGET_MAX:
        message = f"target must be at most {_APP_TARGET_MAX} characters"
        raise ValueError(message)
    if _CONTROL_CHARS.search(text):
        message = "target contains unsupported control characters"
        raise ValueError(message)
    drive_target = _normalize_drive_target(text)
    if drive_target is not None:
        return _LaunchTarget("path", drive_target)
    scheme = _URI_SCHEME.match(text)
    if scheme is not None:
        name = scheme.group(1).lower()
        if name in {"http", "https"}:
            return _LaunchTarget("url", text)
        return _LaunchTarget("uri", text)
    if (
        _WINDOWS_DRIVE_PATH.match(text)
        or _UNC_PATH.match(text)
        or text.startswith("/")
        or _RELATIVE_PATH.match(text)
    ):
        return _LaunchTarget("path", _normalize_launch_path(text))
    return _LaunchTarget("app", text)


def _validate_launch_target(target: _LaunchTarget) -> str:
    """Apply target-kind safety rules and return the launch-ready value."""
    if target.kind == "url":
        return _clean_launch_url(target.value)
    if target.kind == "path":
        return _clean_launch_path(target.value)
    if target.kind == "uri":
        return _clean_launch_uri(target.value)
    return _clean_app_name(target.value)


def _launch_url_hostname(url: str) -> str:
    """Lower-case host of a URL, or '' when it cannot be parsed."""
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _get_user_data_store() -> Any | None:
    """Return the shared user-data store, or None when unavailable."""
    try:
        from jarvis.userdata.store import get_user_data_store  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return get_user_data_store()
    except Exception:  # noqa: BLE001 - user data is best-effort here
        return None


def _resolve_user_app(name: str) -> dict[str, str] | None:
    """Resolve an alias against the user's saved apps; never hardcoded."""
    store = _get_user_data_store()
    if store is None:
        return None
    try:
        entry = store.resolve_app(name)
    except Exception:  # noqa: BLE001 - a malformed store must not crash a tool
        return None
    if not isinstance(entry, dict):
        return None
    target = entry.get("target")
    if not isinstance(target, str) or not target.strip():
        return None
    label = entry.get("name")
    return {
        "name": label.strip() if isinstance(label, str) and label.strip() else name,
        "target": target.strip(),
        "source": "user_data",
    }


def _match_installed_app(name: str) -> dict[str, Any] | None:
    """Resolve a name against the live installed-app catalog (Windows only).

    A failed catalog scan is reported as ``scan_failed`` instead of being
    disguised as "not found": the caller still tries PATH first, then gives the
    user an honest reason rather than claiming the app is not installed.
    """
    if not _IS_WINDOWS:
        return None
    try:
        from jarvis.tools.win import apps as win_apps  # noqa: PLC0415

        catalog, _cached = win_apps._load_catalog()  # noqa: SLF001
        match = win_apps._resolve_app(name, catalog)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001 - catalog scan is best-effort
        return {"status": "scan_failed", "detail": str(exc), "candidates": []}
    if match.app is not None:
        app = match.app
        return {
            "status": "found",
            "name": app.get("name", name),
            "target": app.get("target", ""),
            "source": app.get("source", ""),
        }
    return {
        "status": "ambiguous" if match.reason == "ambiguous" else "not_found",
        "candidates": list(match.candidates),
    }


def _running_process_names() -> set[str] | None:
    """Lower-cased running process image names, or None when unreadable."""
    names: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                proc_name = proc.info.get("name")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if proc_name:
                names.add(str(proc_name).lower())
    except psutil.Error:
        return None
    return names


def _await_new_process(before: set[str] | None, wait_s: float) -> str | None:
    """Poll for a process image that was not running before the launch."""
    if before is None:
        return None
    deadline = time.monotonic() + wait_s
    while True:
        current = _running_process_names()
        if current is not None:
            new = sorted(current - before)
            if new:
                return new[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(_APP_POLL_S)


def _resolve_executable(name: str) -> str | None:
    """Find an executable on PATH (Windows also tries an implicit .exe)."""
    found = shutil.which(name)
    if found is not None:
        return found
    if _IS_WINDOWS and "." not in os.path.basename(name):
        return shutil.which(name + ".exe")
    return None


def _executable_command(executable: str) -> list[str]:
    """Build a safe argv list for a resolved executable.

    ``.cmd``/``.bat`` shims need the fixed command host; every other program
    is started directly as a single-element argv, never through a shell.
    """
    if executable.lower().endswith((".cmd", ".bat")):
        return [_COMSPEC, "/c", executable]
    return [executable]


def _powershell_failure_detail(completed: subprocess.CompletedProcess[str]) -> str | None:
    """Return failure detail for a PowerShell launch, or None on success."""
    stderr = (completed.stderr or "").strip()
    stdout = (completed.stdout or "").strip()
    if completed.returncode != 0:
        detail = stderr or stdout or "no detail"
        return detail[:300]
    if stderr:
        return stderr[:300]
    return None


def _launch_with_shell(target: str) -> None:
    """Ask Windows to open a file, folder, shortcut or URI via its shell."""
    if not _IS_WINDOWS:
        message = "application launch is currently Windows-only"
        raise OSError(message)
    starter = getattr(os, "startfile", None)
    if not callable(starter):
        message = "os.startfile is unavailable on this host"
        raise OSError(message)
    starter(target)


def _start_process_powershell(target: str) -> subprocess.CompletedProcess[str]:
    """Run one fixed Start-Process script with the target quoted as a value."""
    from jarvis.tools.win.common import ps_quote, run_powershell  # noqa: PLC0415

    script = f"Start-Process -FilePath {ps_quote(target)}"
    return run_powershell(script, timeout=15.0)


def _process_stem(process_name: str) -> str:
    stem = process_name.strip().lower()
    return stem.removesuffix(".exe")


def _normalize_label(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _visible_windows_with_pids() -> list[dict[str, Any]]:
    """Visible top-level windows with owning process ids (Windows only)."""
    if not _IS_WINDOWS:
        return []
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        user32 = _user32()
        winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
        if winfunctype is None:
            return []
        enum_proc = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        windows: list[dict[str, Any]] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value.strip()
                    if title:
                        pid = wintypes.DWORD(0)
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        windows.append(
                            {
                                "handle": int(hwnd or 0),
                                "title": title,
                                "pid": int(pid.value),
                            }
                        )
            return True

        user32.EnumWindows(enum_proc(_callback), 0)
    except Exception:  # noqa: BLE001 - window enumeration is best-effort
        return []
    else:
        return windows


def _close_queries(name: str) -> tuple[set[str], set[str]]:
    """Build normalized process stems and window fragments from a name/alias."""
    stems: set[str] = set()
    titles: set[str] = set()
    candidates = [name]
    alias = _resolve_user_app(name)
    if alias is not None:
        candidates.append(alias["name"])
        target = alias["target"]
        if not _SHELL_URI.match(target):
            base = target.replace("/", "\\").rsplit("\\", 1)[-1].strip()
            for suffix in (".lnk", ".exe"):
                if base.lower().endswith(suffix):
                    base = base[: -len(suffix)].strip()
            if base:
                candidates.append(base)
    for value in candidates:
        stems.add(_process_stem(value))
        normalized = _normalize_label(value)
        if normalized:
            stems.add(normalized)
        if value.strip():
            titles.add(value.strip().lower())
    stems.discard("")
    return stems, titles


def _match_running_processes(name: str) -> list[dict[str, Any]] | None:
    """Find running processes matching a name/alias or visible window title."""
    stems, titles = _close_queries(name)
    try:
        processes: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                info = proc.info
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            pid = info.get("pid")
            proc_name = info.get("name")
            if not isinstance(pid, int) or not isinstance(proc_name, str) or not proc_name:
                continue
            processes.append(
                {
                    "pid": pid,
                    "name": proc_name,
                    "stem": _process_stem(proc_name),
                }
            )
    except psutil.Error:
        return None
    matched_pids: set[int] = set()
    for proc in processes:
        stem = proc["stem"]
        if stem in stems or _normalize_label(stem) in stems:
            matched_pids.add(int(proc["pid"]))
    for window in _visible_windows_with_pids():
        title = str(window.get("title", "")).lower()
        if any(fragment and fragment in title for fragment in titles):
            pid = window.get("pid")
            if isinstance(pid, int):
                matched_pids.add(pid)
    matched = [proc for proc in processes if int(proc["pid"]) in matched_pids]
    known = {int(proc["pid"]) for proc in matched}
    for pid in sorted(matched_pids - known):
        try:
            proc_name = psutil.Process(pid).name()
        except (psutil.Error, OSError):
            continue
        matched.append({"pid": pid, "name": proc_name, "stem": _process_stem(proc_name)})
    return matched


def _pid_running(pid: int) -> bool:
    try:
        return bool(psutil.pid_exists(pid))
    except psutil.Error:
        return False


def _first_app_launch_value(args: dict[str, Any], keys: tuple[str, ...]) -> str:
    """Return the first non-empty string among the accepted launch arg keys."""
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _normalize_app_launch_args(args: dict[str, Any]) -> dict[str, Any]:
    """Map model-shaped launch args (application/app/target) onto `name`."""
    if _first_app_launch_value(args, ("name",)):
        return args
    alias = _first_app_launch_value(args, _APP_LAUNCH_ALIAS_KEYS)
    if not alias:
        return args
    return {**args, "name": alias}


class OpenApplication(Tool):
    """Level 1: launch a resolved application, executable or shell target."""

    def execute(  # noqa: PLR0911, PLR0912 - explicit branches
        self, args: dict[str, Any]
    ) -> ToolResult:
        raw = _first_app_launch_value(args, _APP_LAUNCH_KEYS)
        try:
            classified = _classify_launch_target(raw)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=str(exc),
                verdict="failed",
            )
        entry = _resolve_user_app(raw.strip()) if classified.kind == "app" else None
        if entry is None:
            try:
                validated = _validate_launch_target(classified)
            except ValueError as exc:
                error_code = "invalid_arguments" if classified.kind == "app" else "invalid_target"
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code=error_code,
                    message=str(exc),
                    verdict="failed",
                )
        else:
            # A saved alias may contain punctuation an app name cannot; the
            # alias itself is authoritative and its target is validated below.
            validated = raw.strip()
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="application launch is currently Windows-only",
                verdict="failed",
            )
        name = validated if classified.kind == "app" else raw.strip()
        if entry is None and classified.kind != "app":
            entry = _resolve_user_app(raw.strip())
        # 1. User-data alias or explicit target saved by the user.
        if entry is not None:
            try:
                target = _clean_app_target(entry["target"])
            except ValueError as exc:
                return self._fail("invalid_target", str(exc), {"name": entry["name"]})
            return self._launch_user_target(name, entry["name"], target)
        # 2. Direct targets: web URLs, folder/file/drive paths and shell URIs.
        if classified.kind == "url":
            return self._launch_direct_url(name, validated)
        if classified.kind in {"path", "uri"}:
            return self._launch_direct_shell(
                name, validated, validated, kind=classified.kind
            )
        # 3. Installed-app catalog (Start Menu shortcuts + Store apps).
        catalog_match = _match_installed_app(name)
        candidates: list[str] = []
        catalog_error = ""
        if catalog_match is not None:
            status = catalog_match.get("status")
            if status == "found":
                return self._launch_catalog_app(
                    query=name,
                    label=str(catalog_match.get("name") or name),
                    target=str(catalog_match.get("target") or ""),
                    source=str(catalog_match.get("source") or ""),
                )
            candidates = [str(c) for c in catalog_match.get("candidates", [])]
            if status == "ambiguous":
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    result={"query": name, "candidates": candidates},
                    error_code="app_ambiguous",
                    message=(
                        f"I found more than one app matching {name}: "
                        f"{', '.join(candidates)}. Which one did you mean?"
                    ),
                    verdict="ask",
                )
            if status == "scan_failed":
                catalog_error = str(
                    catalog_match.get("detail") or catalog_match.get("message") or ""
                )
        # 4. Executable on PATH (fixed argv, never a shell).
        executable = _resolve_executable(name)
        if executable is not None:
            return self._launch_executable(name, name, executable)
        if catalog_error:
            return self._fail(
                "app_scan_failed",
                (
                    f"I could not read the installed-app list to find {name}: {catalog_error}. "
                    "You can also give me the full path to the app."
                ),
                {"query": name, "candidates": candidates},
            )
        message = f"application not found: {name}"
        if candidates:
            message = (
                f"I could not find an app called {name}. "
                f"Closest matches: {', '.join(candidates)}."
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            result={"query": name, "candidates": candidates},
            error_code="app_not_found",
            message=message,
            verdict="ask",
        )

    def _fail(
        self,
        error_code: str,
        message: str,
        result: dict[str, Any] | None = None,
    ) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            result=result or {},
            error_code=error_code,
            message=message,
            verdict="failed",
        )

    def _launch_direct_url(self, query: str, url: str) -> ToolResult:
        """Open an http(s) URL in the user's default browser."""
        opened = False
        detail = ""
        try:
            opened = bool(webbrowser.open(url, new=2))
        except (OSError, webbrowser.Error) as exc:
            detail = str(exc)
        if not opened:
            # Second chance through the Windows shell: webbrowser can report
            # False when it cannot pick a registered browser itself.
            try:
                _launch_with_shell(url)
                opened = True
            except OSError as exc:
                detail = str(exc)
        if not opened:
            reason = f": {detail}" if detail else ""
            return self._fail(
                "open_failed",
                f"The default browser did not accept {url}{reason}.",
                {"query": query, "url": url, "opened": False},
            )
        hostname = _launch_url_hostname(url)
        display = hostname.removeprefix("www.") or url
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "name": url,
                "query": query,
                "url": url,
                "hostname": hostname,
                "opened": True,
                "launched": True,
            },
            message=f"Opened {display} in the default browser.",
            verdict="done",
        )

    def _launch_direct_shell(
        self, query: str, label: str, target: str, *, kind: str
    ) -> ToolResult:
        """Open a folder/file/drive path or registered shell URI via the shell."""
        try:
            _launch_with_shell(target)
        except OSError as exc:
            missing = isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", None) in {
                2,
                3,
            }
            if missing:
                return self._fail(
                    "path_not_found",
                    f"I could not find {label}.",
                    {"name": label, "query": query, "target": target, "launched": False},
                )
            return self._fail(
                "launch_failed",
                f"Windows could not open {label}: {exc}",
                {"name": label, "query": query, "target": target, "launched": False},
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "name": label,
                "query": query,
                "target": target,
                "kind": kind,
                "launched": True,
                "accepted": True,
                "verified": False,
            },
            message=f"Opened {label}.",
            verdict="done",
        )

    def _launch_catalog_app(
        self, *, query: str, label: str, target: str, source: str
    ) -> ToolResult:
        if not target:
            return self._fail("invalid_target", "the installed app entry has no launch target")
        try:
            from jarvis.tools.win import apps as win_apps  # noqa: PLC0415

            before = win_apps._running_images()  # noqa: SLF001
            script = win_apps._launch_script(target=target, source=source)  # noqa: SLF001
            completed = win_apps.run_powershell(  # type: ignore[attr-defined]
                script, timeout=win_apps.LAUNCH_TIMEOUT_S
            )
        except Exception as exc:  # noqa: BLE001 - a tool must return a result, never raise
            return self._fail(
                "launch_failed",
                f"could not start {label}: {exc}",
                {"name": label, "query": query, "target": target, "source": source},
            )
        base: dict[str, Any] = {
            "name": label,
            "query": query,
            "target": target,
            "source": source,
            "launched": True,
        }
        failure = _powershell_failure_detail(completed)
        if failure is not None:
            return self._fail(
                "launch_failed",
                f"Windows refused to start {label}: {failure}",
                {**base, "launched": False},
            )
        process = (
            win_apps._await_new_process(before, _APP_WAIT_S)  # noqa: SLF001
            if before is not None
            else None
        )
        if process is None:
            window = self._verified_window(win_apps, before, label, target)
            if window is not None:
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=True,
                    result={**base, "window": window, "verified": True},
                    message=f"{label} launched and verified open",
                    verdict="done",
                )
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "verified": False},
                message=f"Started {label} but could not confirm it opened yet.",
                verdict="unverified",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "process": process, "verified": True},
            message=f"{label} launched and verified running",
            verdict="done",
        )

    @staticmethod
    def _verified_window(win_apps: Any, before: Any, label: str, target: str) -> str | None:
        """Window-title fallback, only when real PIDs were observed (hermetic)."""
        pids = getattr(before, "pids", None)
        if not isinstance(pids, dict) or not pids:
            return None
        finder = getattr(win_apps, "_find_app_window", None)
        if not callable(finder):
            return None
        try:
            found = finder(label, target)
        except Exception:  # noqa: BLE001 - window probing is best-effort
            return None
        return str(found) if found else None

    def _launch_executable(
        self, query: str, label: str, executable: str, *, target: str | None = None
    ) -> ToolResult:
        try:
            proc = subprocess.Popen(  # noqa: S603 - resolved executable, fixed argv
                _executable_command(executable),
                creationflags=_NO_WINDOW,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return self._fail(
                "launch_failed",
                f"could not start {label}: {exc}",
                {"name": label, "query": query, "executable": executable},
            )
        pid = getattr(proc, "pid", None)
        poll = getattr(proc, "poll", None)
        exit_code = poll() if callable(poll) else None
        base: dict[str, Any] = {
            "name": label,
            "query": query,
            "executable": executable,
            "launched": True,
        }
        if target is not None:
            base["target"] = target
        if isinstance(exit_code, int) and exit_code != 0:
            return self._fail(
                "launch_failed",
                f"{label} exited immediately with code {exit_code}",
                {**base, "launched": False},
            )
        if isinstance(pid, int):
            base["pid"] = pid
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "verified": True},
            message=f"{label} launched and verified running",
            verdict="done",
        )

    def _launch_user_target(  # noqa: PLR0911 - explicit target kinds
        self, query: str, label: str, target: str
    ) -> ToolResult:
        scheme_match = _URI_SCHEME.match(target)
        if scheme_match is not None and scheme_match.group(1).lower() in {"http", "https"}:
            return self._launch_direct_url(query, target)
        if _SHELL_URI.match(target):
            return self._launch_shell_target(query, label, target, accept_only=True)
        drive_target = _normalize_drive_target(target)
        if drive_target is not None:
            return self._launch_direct_shell(query, label, drive_target, kind="path")
        if os.path.exists(target):
            if os.path.isdir(target):
                return self._launch_direct_shell(query, label, target, kind="path")
            return self._launch_shell_target(query, label, target, accept_only=False)
        executable = _resolve_executable(target)
        if executable is not None:
            return self._launch_executable(query, label, executable, target=target)
        if os.path.isabs(target) or target.lower().endswith(
            (".exe", ".lnk", ".cmd", ".bat", ".com")
        ):
            return self._fail(
                "app_not_found",
                f"the saved target for {label} does not exist: {target}",
                {"name": label, "query": query, "target": target},
            )
        before = _running_process_names()
        try:
            completed = _start_process_powershell(target)
        except (OSError, subprocess.SubprocessError) as exc:
            return self._fail(
                "launch_failed",
                f"could not start {label}: {exc}",
                {"name": label, "query": query, "target": target},
            )
        base: dict[str, Any] = {
            "name": label,
            "query": query,
            "target": target,
            "launched": True,
        }
        failure = _powershell_failure_detail(completed)
        if failure is not None:
            return self._fail(
                "launch_failed",
                f"Windows refused to start {label}: {failure}",
                {**base, "launched": False},
            )
        process = _await_new_process(before, _APP_WAIT_S)
        if process is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "verified": False},
                message=f"Started {label} but could not confirm it opened yet.",
                verdict="unverified",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "process": process, "verified": True},
            message=f"{label} launched and verified running",
            verdict="done",
        )

    def _launch_shell_target(
        self, query: str, label: str, target: str, *, accept_only: bool
    ) -> ToolResult:
        before = None if accept_only else _running_process_names()
        try:
            _launch_with_shell(target)
        except OSError as exc:
            return self._fail(
                "launch_failed",
                f"Windows could not start {label}: {exc}",
                {"name": label, "query": query, "target": target, "launched": False},
            )
        base: dict[str, Any] = {
            "name": label,
            "query": query,
            "target": target,
            "launched": True,
        }
        if accept_only:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "verified": False},
                message=f"{label} launch accepted",
                verdict="done",
            )
        process = _await_new_process(before, _APP_WAIT_S)
        if process is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "verified": False},
                message=f"Launch requested for {label}; could not confirm a new process started",
                verdict="unverified",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "process": process, "verified": True},
            message=f"{label} launched and verified running",
            verdict="done",
        )


class _AliasedLaunchTool(Tool):
    """Wrap a launch tool so model-shaped argument aliases still work."""

    def __init__(self, inner: Tool, definition: ToolDefinition) -> None:
        super().__init__(definition)
        self._inner = inner

    def execute(self, args: dict[str, Any]) -> ToolResult:
        result = self._inner.execute(_normalize_app_launch_args(args))
        return replace(result, tool_id=self.definition.id)


def _tolerate_app_launch_schema(definition: ToolDefinition) -> ToolDefinition:
    """Accept name/application/app plus an ignored mode hint in the schema."""
    schema = copy.deepcopy(definition.input_schema)
    properties = schema.setdefault("properties", {})
    if isinstance(properties, dict):
        properties.setdefault(
            "application",
            {
                "type": "string",
                "description": "Alias for name; the app, file, path or URL to open.",
            },
        )
        properties.setdefault(
            "app",
            {
                "type": "string",
                "description": "Alias for name; the app, file, path or URL to open.",
            },
        )
        properties.setdefault(
            "target",
            {
                "type": "string",
                "description": "Alias for name; the app, file, path or URL to open.",
            },
        )
        properties.setdefault(
            "mode",
            {
                "type": "string",
                "description": (
                    "Optional launch-mode hint such as 'new_window'; accepted for "
                    "compatibility and currently ignored."
                ),
            },
        )
    required = schema.get("required")
    if isinstance(required, list) and "name" in required:
        # `name` may arrive under the `application`/`app` alias instead.
        schema["required"] = [key for key in required if key != "name"]
    return replace(definition, input_schema=schema)


class CloseApplication(Tool):
    """Level 2: close a running app matched by name/alias, process or window."""

    def execute(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - explicit branches
        raw = str(args.get("name", ""))
        try:
            name = _clean_app_name(raw)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=str(exc),
                verdict="failed",
            )
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="application close is currently Windows-only",
                verdict="failed",
            )
        matches = _match_running_processes(name)
        if matches is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="process_list_failed",
                message="could not read the running process list",
                verdict="failed",
            )
        if not matches:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"name": name, "processes": []},
                error_code="not_running",
                message=f"{name} is not running",
                verdict="failed",
            )
        own_pids = {os.getpid(), os.getppid()}
        protected = [
            proc
            for proc in matches
            if proc["name"].strip().lower() in _PROTECTED_PROCESSES
            or int(proc["pid"]) in own_pids
        ]
        if protected:
            blocked = ", ".join(sorted({str(proc["name"]) for proc in protected}))
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"name": name, "protected": [proc["name"] for proc in protected]},
                error_code="protected_process",
                message=f"Refusing to close critical system process: {blocked}",
                verdict="failed",
            )
        pids = [int(proc["pid"]) for proc in matches]
        failures: list[str] = []
        for pid in pids:
            try:
                completed = subprocess.run(  # noqa: S603 - fixed taskkill argv, shell=False
                    ["taskkill", "/PID", str(pid), "/T"],  # noqa: S607
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=_NO_WINDOW,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    result={"name": name, "processes": matches},
                    error_code="close_failed",
                    message=str(exc),
                    verdict="failed",
                )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip()[:300]
                failures.append(detail or f"taskkill rejected process {pid}")
        # taskkill without /F only signals the close: an app with unsaved work
        # may stay alive behind a save prompt. Verify exit before claiming done.
        deadline = time.monotonic() + _CLOSE_VERIFY_WAIT_S
        remaining = [proc for proc in matches if _pid_running(int(proc["pid"]))]
        while remaining and time.monotonic() < deadline:
            time.sleep(0.25)
            remaining = [proc for proc in matches if _pid_running(int(proc["pid"]))]
        remaining_pids = {int(proc["pid"]) for proc in remaining}
        closed = [proc for proc in matches if int(proc["pid"]) not in remaining_pids]
        result: dict[str, Any] = {
            "name": name,
            "processes": [{"pid": proc["pid"], "name": proc["name"]} for proc in matches],
            "closed": [{"pid": proc["pid"], "name": proc["name"]} for proc in closed],
            "remaining": [{"pid": proc["pid"], "name": proc["name"]} for proc in remaining],
        }
        if not remaining:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result=result,
                message=f"Closed {name}.",
                verdict="done",
            )
        if failures and len(failures) == len(pids):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result=result,
                error_code="close_failed",
                message=failures[0],
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=result,
            message=(
                "close requested; process is still running "
                "(it may be waiting on a save prompt)"
            ),
            verdict="unverified",
        )


class ListWindows(Tool):
    """Level 1: list visible top-level windows."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        windows = _enum_windows()
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"windows": windows[:100], "count": len(windows)},
        )


class FocusWindow(Tool):
    """Level 2: bring a window matching a title fragment to the foreground."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("title", "")).strip()
        window = _find_window(query)
        if window is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="window_not_found",
                message=f"no visible window matching: {query}",
            )
        focused = _focus_window(int(window["handle"]))
        return ToolResult(
            tool_id=self.definition.id,
            ok=focused,
            result={"title": window["title"], "handle": window["handle"], "focused": focused},
            error_code=None if focused else "focus_failed",
            message=None if focused else "window found but Windows refused focus",
            verdict="done" if focused else "unverified",
        )


class TypeText(Tool):
    """Level 2: paste text into the focused window (clipboard + Ctrl+V)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        text = str(args.get("text", ""))
        submit = bool(args.get("submit", False))
        if not text:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="empty_text",
                message="text is required",
            )
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="typing is currently Windows-only",
            )
        if not _set_clipboard(text):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="clipboard_failed",
                message="could not place text on the clipboard",
            )
        _send_keys(0x56, ctrl=True)  # Ctrl+V
        if submit:
            _send_keys(0x0D)  # Enter
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"typed_chars": len(text), "submitted": submit},
            message="text pasted into the focused window; confirm the content",
            verdict="unverified",
        )


class WebSearch(Tool):
    """Level 1: search the web and return titles, URLs and snippets."""

    _MAX_RESULTS = 5

    def execute(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="empty_query",
                message="query is required",
            )
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
        request = urllib.request.Request(  # noqa: S310 - https URL only
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - https only
                page = response.read().decode("utf-8", "replace")
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="web_search_failed",
                message=str(exc),
                result={"query": query, "search_url": url},
            )
        results = _parse_ddg_results(page, self._MAX_RESULTS)
        if not results:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"query": query, "results": [], "search_url": url},
                message="no results parsed; open the search URL instead",
                verdict="unverified",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"query": query, "results": results, "search_url": url},
        )


class WindowsAgent(Tool):
    """Level 2: delegate a desktop task to the local Microsoft UFO agent."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        task_id = str(args.get("task_id", "")).strip()
        if not _ensure_ufo_bridge():
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="computer_use_unavailable",
                message=(
                    "Local UFO bridge is not available. Run "
                    "services/computer-use/setup.ps1, then retry."
                ),
            )
        wait_s = max(1, min(int(args.get("wait_s", 5)), 300))
        if not task_id:
            request = str(args.get("request", "")).strip()
            if not request:
                return ToolResult(
                    tool_id=self.definition.id,
                    ok=False,
                    error_code="invalid_arguments",
                    message="provide either request (new task) or task_id (check task)",
                )
            payload = json.dumps({"request": request}).encode("utf-8")
            post = urllib.request.Request(  # noqa: S310 - fixed local bridge URL
                f"{UFO_BRIDGE_URL}/task",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post, timeout=10) as resp:  # noqa: S310
                task_id = str(json.loads(resp.read().decode("utf-8"))["task_id"])
        deadline = time.monotonic() + wait_s
        status: dict[str, Any] = {}
        while True:
            task_url = f"{UFO_BRIDGE_URL}/task/{task_id}"
            with urllib.request.urlopen(task_url, timeout=10) as resp:  # noqa: S310
                status = json.loads(resp.read().decode("utf-8"))
            if status.get("status") in ("succeeded", "failed", "timed_out"):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(1.5)
        state = str(status.get("status", "unknown"))
        output = status.get("output") or []
        tail = output[-15:] if isinstance(output, list) else []
        succeeded = state == "succeeded"
        still_running = state in ("queued", "running")
        return ToolResult(
            tool_id=self.definition.id,
            ok=succeeded or still_running,
            result={"task_id": task_id, "status": state, "output_tail": tail},
            error_code=None if succeeded or still_running else state,
            message=(
                None
                if succeeded
                else f"UFO is still working; call again with task_id={task_id}"
                if still_running
                else str(status.get("error") or f"UFO task status: {state}")
            ),
            verdict="done" if succeeded else "unverified",
        )


class OpenUrl(Tool):
    """Level 2: open a URL (http/https only) in the default browser."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        url = str(args.get("url", "")).strip()
        if not url:
            # "open web browser" with no URL: open the default browser.
            url = "https://www.google.com"
        if not url.startswith(("http://", "https://")):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_scheme",
                message="only http and https URLs are permitted",
            )
        # Extract hostname for the approval UI.
        hostname = ""
        try:
            hostname = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
        except IndexError:
            pass
        try:
            opened = webbrowser.open(url, new=2)
        except (OSError, webbrowser.Error) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="open_failed",
                message=str(exc),
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=bool(opened),
            result={"url": url, "hostname": hostname, "opened": bool(opened)},
            error_code=None if opened else "open_failed",
            message=(
                f"opened {hostname or url} in the default browser"
                if opened
                else "the system did not accept the URL"
            ),
            # webbrowser.open returning True means the OS accepted the request;
            # that is the whole job of this tool. Reporting "unverified" here
            # told the user their browser had not opened when it visibly had.
            verdict="done" if opened else "failed",
        )


class CreateTextFile(Tool):
    """Level 2: create a text file in the approved workspace (atomic write)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        path = args.get("path", "")
        content = str(args.get("content", ""))
        try:
            canon = _validate_path(path)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="path_traversal",
                message=str(exc),
            )
        if os.path.exists(canon):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="already_exists",
                message=f"file already exists: {path} (use update_text_file)",
            )
        # Reject symlink escapes: parent must not be a symlink pointing outside.
        parent = os.path.dirname(canon)
        if os.path.islink(parent):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="symlink_escape",
                message="parent directory is a symlink; refusing to write",
            )
        os.makedirs(parent, exist_ok=True)
        # Atomic write via temp file + replace.
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".jarvis_tmp_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, canon)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"path": canon, "bytes": len(content.encode("utf-8"))},
        )


class UpdateTextFile(Tool):
    """Level 2: update a text file with preview/diff, atomic write, backup."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        path = args.get("path", "")
        content = str(args.get("content", ""))
        try:
            canon = _validate_path(path)
        except ValueError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="path_traversal",
                message=str(exc),
            )
        if not os.path.isfile(canon):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_a_file",
                message=f"not a file: {path}",
            )
        # Read existing for backup + diff preview.
        with open(canon, encoding="utf-8", errors="replace") as fh:
            existing = fh.read()
        # Create backup before writing.
        backup = canon + ".jarvis.bak"
        shutil.copy2(canon, backup)
        # Atomic write.
        parent = os.path.dirname(canon)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".jarvis_tmp_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, canon)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "path": canon,
                "backup": backup,
                "bytes_written": len(content.encode("utf-8")),
                "previous_bytes": len(existing.encode("utf-8")),
            },
        )


class CopyTextToClipboard(Tool):
    """Level 2: copy text to the clipboard."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        text = str(args.get("text", ""))
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="clipboard write is currently Windows-only",
            )
        copied = _set_clipboard(text)
        return ToolResult(
            tool_id=self.definition.id,
            ok=copied,
            result={"copied": copied, "length": len(text)},
            error_code=None if copied else "clipboard_failed",
            message=None if copied else "could not write to the clipboard",
        )


class ShowDesktopNotification(Tool):
    """Level 2: show a desktop notification (stub; Phase 9 tray/notifications)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"shown": False, "note": "notification shown by Tauri host"},
            message="Notification handed to the Tauri host; display not yet confirmed.",
            verdict="started",
        )


# ── Wi-Fi / network tools (Windows netsh, stdlib only) ───────────────────


class GetNetworkStatus(Tool):
    """Level 1: read the current WLAN connection state from Windows."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="unsupported_platform",
                message="Wi-Fi status needs Windows netsh; this host cannot report it.",
                verdict="failed",
            )
        status = _wifi_status()
        if status is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="wlan_unavailable",
                message="Windows could not report WLAN status (netsh/WLAN service unavailable).",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=status,
            verdict="done",
        )


class ListWifiNetworks(Tool):
    """Level 1: list visible SSIDs and which ones have a saved profile."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"networks": []},
                error_code="unsupported_platform",
                message="Wi-Fi scanning needs Windows netsh; this host cannot scan.",
                verdict="failed",
            )
        candidates = _wifi_candidates()
        if candidates is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"networks": []},
                error_code="wlan_unavailable",
                message="Windows could not list Wi-Fi networks (netsh/WLAN service unavailable).",
                verdict="failed",
            )
        visible, saved = candidates
        unique = list(dict.fromkeys([*visible, *saved]))
        truncated = len(unique) > MAX_WIFI_NETWORKS
        networks = [
            {"ssid": ssid[:MAX_SSID_LENGTH], "saved": ssid in saved}
            for ssid in unique[:MAX_WIFI_NETWORKS]
        ]
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "networks": networks,
                "count": len(networks),
                "truncated": truncated,
            },
            verdict="done",
        )


class ConnectWifi(Tool):
    """Level 2: connect to a visible/saved SSID, then verify by re-reading."""

    def _gate(self, ssid: str) -> ToolResult | None:
        """Return a reason result when the request must not be attempted."""
        invalid = (
            not ssid
            or len(ssid) > MAX_SSID_LENGTH
            or _SSID_ALLOWED.fullmatch(ssid) is None
        )
        if invalid:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid[:MAX_SSID_LENGTH]},
                error_code="invalid_ssid",
                message=(
                    "SSID must be non-empty, at most 64 characters, and contain only "
                    "letters, digits, spaces, dots, dashes or underscores."
                ),
                verdict="failed",
            )
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid},
                error_code="unsupported_platform",
                message="Wi-Fi connection needs Windows netsh; this host cannot connect.",
                verdict="failed",
            )
        candidates = _wifi_candidates()
        if candidates is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid},
                error_code="wlan_unavailable",
                message="Windows could not check Wi-Fi networks (netsh/WLAN service unavailable).",
                verdict="failed",
            )
        visible, saved = candidates
        if ssid not in visible and ssid not in saved:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid, "visible": ssid in visible, "saved": ssid in saved},
                error_code="ssid_not_available",
                message=(
                    f"{ssid} is neither visible nor saved. Save its network profile "
                    "first, then try again."
                ),
                verdict="ask",
            )
        return None

    def execute(self, args: dict[str, Any]) -> ToolResult:
        ssid = str(args.get("ssid", "")).strip()
        blocked = self._gate(ssid)
        if blocked is not None:
            return blocked
        # The SSID passed validation and is a single argv element — never a shell
        # command. No model-provided text is interpolated into a script.
        try:
            proc = _run_netsh("connect", f"name={ssid}")
        except (OSError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid},
                error_code="connect_failed",
                message=str(exc),
                verdict="failed",
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:300]
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid},
                error_code="connect_failed",
                message=detail or "Windows rejected the Wi-Fi connection request.",
                verdict="failed",
            )
        status = _wifi_status()
        if status is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"ssid": ssid, "connected": None},
                error_code="status_unavailable",
                message="Connection was requested but Windows status could not be re-read.",
                verdict="unverified",
            )
        connected = bool(status["connected"] and status["ssid"] == ssid)
        return ToolResult(
            tool_id=self.definition.id,
            ok=connected,
            result={
                "ssid": ssid,
                "connected": connected,
                "observed_ssid": status["ssid"],
                "signal_percent": status["signal_percent"],
            },
            error_code=None if connected else "connection_not_verified",
            message=None
            if connected
            else "netsh accepted the request, but the network is not connected.",
            verdict="done" if connected else "failed",
        )


class DisconnectWifi(Tool):
    """Level 2: disconnect, then verify by re-reading that WLAN is down."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="unsupported_platform",
                message="Wi-Fi disconnect needs Windows netsh; this host cannot disconnect.",
                verdict="failed",
            )
        try:
            proc = _run_netsh("disconnect")
        except (OSError, subprocess.SubprocessError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="disconnect_failed",
                message=str(exc),
                verdict="failed",
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:300]
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="disconnect_failed",
                message=detail or "Windows rejected the Wi-Fi disconnect request.",
                verdict="failed",
            )
        status = _wifi_status()
        if status is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"connected": None},
                error_code="status_unavailable",
                message="Disconnect was requested but Windows status could not be re-read.",
                verdict="unverified",
            )
        connected = bool(status["connected"])
        return ToolResult(
            tool_id=self.definition.id,
            ok=not connected,
            result={"connected": connected, "ssid": status["ssid"]},
            error_code=None if not connected else "disconnect_not_verified",
            message=None if not connected else "Windows still reports an active Wi-Fi connection.",
            verdict="done" if not connected else "failed",
        )


# ── opt-in news search (Google News RSS, stdlib only) ────────────────────


def _xml_name(tag: str) -> str:
    """Strip an XML namespace so RSS/Atom feeds parse the same way."""
    return tag.rsplit("}", 1)[-1]


def _xml_child_text(item: ET.Element, name: str) -> str:
    for child in item:
        if _xml_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def google_news_rss_url(query: str) -> str:
    """Build the Google News RSS search URL for a query (always encoded)."""
    params = urllib.parse.urlencode(
        {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}
    )
    return f"{GOOGLE_NEWS_RSS_SEARCH}?{params}"


def _format_news_message(query: str, items: list[dict[str, str]]) -> str:
    """Build a bounded, speakable summary with numbered headlines and sources."""
    if not items:
        return f"No headlines found for {query}."
    prefix = f"Top headlines for {query}: "
    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        title = " ".join(str(item.get("title", "")).split()) or "(untitled)"
        source = " ".join(str(item.get("source", "")).split())
        line = f"{index}. {title}"
        if source:
            line += f" ({source})"
        candidate = prefix + "; ".join([*lines, line]) + "."
        if len(candidate) > MAX_NEWS_MESSAGE_CHARS:
            if lines:
                break
            # Always keep the first headline, bounded to the message cap.
            return candidate[: MAX_NEWS_MESSAGE_CHARS - 3].rstrip() + "..."
        lines.append(line)
    return prefix + "; ".join(lines) + "."


class GetTopNews(Tool):
    """Level 1: search Google News RSS for a query; no hardcoded feed table."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        parts: list[str] = []
        for key in ("query", "topic"):
            value = args.get(key)
            if isinstance(value, str):
                cleaned = " ".join(value.split())
                if cleaned and cleaned not in parts:
                    parts.append(cleaned)
        query = " ".join(parts) if parts else DEFAULT_NEWS_QUERY
        if len(query) > MAX_NEWS_QUERY_LENGTH:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"items": [], "query": query[:MAX_NEWS_QUERY_LENGTH]},
                error_code="invalid_query",
                message=f"query must be at most {MAX_NEWS_QUERY_LENGTH} characters",
                verdict="failed",
            )
        feed_url = google_news_rss_url(query)
        limit = args.get("limit", MAX_NEWS_ITEMS)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = MAX_NEWS_ITEMS
        limit = max(1, min(limit, MAX_NEWS_ITEMS_REQUEST))
        request = urllib.request.Request(  # noqa: S310 - fixed https endpoint
            feed_url,
            headers={"User-Agent": "JARVIS-Desktop/0.1 (RSS reader)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=NEWS_FETCH_TIMEOUT_S) as response:  # noqa: S310
                payload = response.read(262144)
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"items": [], "query": query, "feed": feed_url},
                error_code="network_unavailable",
                message=f"News is offline — the RSS feed could not be reached: {exc}",
                verdict="failed",
            )
        try:
            root = ET.fromstring(payload)  # noqa: S314 - parsed XML, no scripts
        except ET.ParseError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"items": [], "query": query, "feed": feed_url},
                error_code="feed_parse_error",
                message=f"The RSS feed returned unreadable XML: {exc}",
                verdict="failed",
            )
        items: list[dict[str, str]] = []
        default_source = urllib.parse.urlparse(feed_url).netloc
        for element in root.iter():
            if _xml_name(element.tag) != "item":
                continue
            link = _xml_child_text(element, "link")
            if not link.startswith(("http://", "https://")):
                link = ""
            title = _xml_child_text(element, "title")[:200]
            source = _xml_child_text(element, "source") or default_source
            # Google News appends " - Publisher" to every title; the publisher
            # is already in its own element, so speaking it twice is noise.
            suffix = f" - {source}"
            if title.endswith(suffix):
                title = title[: -len(suffix)].strip()
            items.append(
                {
                    "title": title,
                    "link": link,
                    "source": source,
                    "published": _xml_child_text(element, "pubDate")[:64],
                }
            )
            if len(items) >= limit:
                break
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "items": items,
                "count": len(items),
                "query": query,
                "feed": feed_url,
            },
            message=_format_news_message(query, items),
            verdict="done",
        )


# ── Office control (Excel / Word via COM) -------------------------------

# The model supplies data, never code: office_control.ps1 is a fixed program
# shipped with this package and every call passes a JSON payload on stdin.
_OFFICE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "office_control.ps1")
_OFFICE_TIMEOUT_S = 45.0
_OFFICE_ACTIONS = (
    "new_workbook",
    "add_sheet",
    "write_cells",
    "add_chart",
    "sample_chart",
    "new_document",
    "write_text",
    "list_workbooks",
    "select_workbook",
    "list_sheets",
    "select_sheet",
    "close_workbook",
    "close_other_workbooks",
    "delete_sheet",
    "clear_range",
    "delete_rows",
    "format_range",
)
_OFFICE_TEXT_KEYS = (
    "name",
    "sheet",
    "cell",
    "range",
    "chart_type",
    "title",
    "text",
    "number_format",
    "fill_color",
    "font_color",
    "keep",
)
_OFFICE_WORD_ACTIONS = frozenset({"new_document", "write_text"})
_OFFICE_BOOL_KEYS = ("save", "bold")
_OFFICE_INT_KEYS = ("row", "count")
_OFFICE_UNSAFE_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_OFFICE_UNSAFE_TEXT_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Resolved from PATH on purpose: the venv-free sidecar must use the system
# PowerShell that owns the Office COM registrations.
_OFFICE_COMMAND = (  # noqa: S607 - resolved from PATH on purpose
    "powershell",
    "-NoProfile",
    "-NonInteractive",
    "-ExecutionPolicy",
    "Bypass",
    "-File",
    _OFFICE_SCRIPT,
)


def _run_office_script(payload: dict[str, Any]) -> dict[str, Any]:
    """Run the fixed office script with one JSON payload on stdin."""
    proc = subprocess.run(  # noqa: S603 - fixed script, data-only stdin
        _OFFICE_COMMAND,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=_OFFICE_TIMEOUT_S,
        creationflags=_NO_WINDOW,
        check=False,
    )
    text = (proc.stdout or "").strip()
    if not text:
        detail = (proc.stderr or "").strip()[:300]
        raise ValueError(detail or "the Office automation script produced no output")
    # COM writes warnings to the same stream, so parse the last JSON line.
    data: dict[str, Any] = json.loads(text.splitlines()[-1])
    return data


def _office_text(args: dict[str, Any], key: str) -> str:
    """Return a stripped string argument, or '' when missing/not a string."""
    value = args.get(key)
    return value.strip() if isinstance(value, str) else ""


def _office_clean_text(raw: str, *, allow_newlines: bool = False) -> str:
    """Strip surrounding whitespace and reject control characters."""
    value = raw.strip()
    pattern = _OFFICE_UNSAFE_TEXT_CHARS if allow_newlines else _OFFICE_UNSAFE_CHARS
    if pattern.search(value):
        message = "text contains unsupported control characters"
        raise ValueError(message)
    return value


def _office_grid(raw: Any) -> list[list[Any]] | None:
    """Validate a 2D table of scalar cell values, or return None."""
    if not isinstance(raw, list) or not raw:
        return None
    rows: list[list[Any]] = []
    for row in raw:
        if not isinstance(row, list):
            return None
        clean_row: list[Any] = []
        for cell in row:
            if cell is None or isinstance(cell, (str, int, float, bool)):
                clean_row.append(cell)
            else:
                return None
        rows.append(clean_row)
    return rows


def _office_bool_value(raw: Any, key: str) -> bool:
    """Validate a boolean payload field."""
    if isinstance(raw, bool):
        return raw
    message = f"{key} must be true or false"
    raise ValueError(message)


def _office_positive_int(raw: Any, key: str) -> int:
    """Validate a positive whole-number payload field (1-based rows/counts)."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        number = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        number = int(raw.strip())
    else:
        message = f"{key} must be a positive whole number"
        raise ValueError(message)
    if number < 1:
        message = f"{key} must be a positive whole number"
        raise ValueError(message)
    return number


def _build_office_payload(  # noqa: PLR0911, PLR0912 - explicit field checks
    app: str, action: str, args: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Validate arguments and build the data-only script payload."""
    if app == "word" and action not in _OFFICE_WORD_ACTIONS:
        return {}, "Word supports new_document and write_text"
    if app == "excel" and action in _OFFICE_WORD_ACTIONS:
        return {}, f"Excel does not support {action}"
    name = _office_text(args, "name")
    sheet = _office_text(args, "sheet")
    cell = _office_text(args, "cell")
    source_range = _office_text(args, "range")
    if action == "add_sheet" and not name:
        # Guessing a sheet name would be worse than asking for it.
        return {}, "a new sheet needs a name"
    if action == "write_text" and not _office_text(args, "text"):
        return {}, "write_text needs the text to write"
    if action == "write_cells" and args.get("rows") is None and args.get("values") is None:
        return {}, "write_cells needs rows or values"
    if action == "select_workbook" and not name:
        return {}, "select_workbook needs a workbook name or title"
    if action == "select_sheet" and not (sheet or name):
        return {}, "select_sheet needs a sheet name"
    if action == "delete_sheet" and not (sheet or name):
        return {}, "delete_sheet needs a sheet name"
    if action == "clear_range" and not (source_range or cell):
        return {}, "clear_range needs a range or cell"
    if action == "delete_rows" and args.get("row") is None:
        return {}, "delete_rows needs a row number"
    if action == "format_range" and not source_range:
        return {}, "format_range needs a range"
    payload: dict[str, Any] = {"app": app, "action": action}
    try:
        for key in _OFFICE_TEXT_KEYS:
            raw = args.get(key)
            if isinstance(raw, str):
                cleaned = _office_clean_text(raw, allow_newlines=key == "text")
                if cleaned:
                    payload[key] = cleaned
        for key in ("rows", "values"):
            raw = args.get(key)
            if raw is None:
                continue
            grid = _office_grid(raw)
            if grid is None:
                message = f"{key} must be a non-empty table of values"
                return {}, message
            payload[key] = grid
        for key in _OFFICE_BOOL_KEYS:
            raw = args.get(key)
            if raw is not None:
                payload[key] = _office_bool_value(raw, key)
        for key in _OFFICE_INT_KEYS:
            raw = args.get(key)
            if raw is not None:
                payload[key] = _office_positive_int(raw, key)
    except ValueError as exc:
        return {}, str(exc)
    return payload, None


def _office_where(workbook: str, sheet: str) -> str:
    if workbook and sheet:
        return f"{workbook} (sheet {sheet})"
    if workbook:
        return workbook
    if sheet:
        return f"sheet {sheet}"
    return "the active workbook"


def _office_success_message(  # noqa: PLR0911, PLR0912, PLR0915 - explicit actions
    label: str,
    action: str,
    detail: str,
    args: dict[str, Any],
    result: dict[str, Any],
    data: dict[str, Any],
) -> str:
    """Build a human-friendly success message naming workbook/sheet."""
    workbook = str(result.get("workbook") or "")
    sheet = str(result.get("sheet") or "")
    where = _office_where(workbook, sheet)
    if action == "add_sheet":
        # Existing spoken contract for sheet creation stays unchanged.
        return f"{detail} in {label}"
    if action == "list_workbooks":
        workbooks = data.get("workbooks")
        active = str(data.get("active_workbook") or workbook or "")
        if isinstance(workbooks, list) and workbooks:
            names: list[str] = []
            for item in workbooks:
                if isinstance(item, dict):
                    item_name = str(item.get("name") or item.get("full_name") or "")
                    if not item_name:
                        continue
                    item_sheets = item.get("sheets")
                    if isinstance(item_sheets, list) and item_sheets:
                        joined = ", ".join(str(s) for s in item_sheets)
                        names.append(f"{item_name} ({joined})")
                    else:
                        names.append(item_name)
                elif isinstance(item, str) and item.strip():
                    names.append(item.strip())
            if names:
                text = "Open workbooks: " + "; ".join(names)
                if active:
                    text += f". Active workbook: {active}"
                return text + "."
        return f"No {label} workbooks are open."
    if action == "select_workbook":
        target = workbook or str(data.get("active_workbook") or "") or detail
        if not target:
            return f"Switched workbooks in {label}."
        if sheet:
            return f"Switched to workbook {target} (sheet {sheet}) in {label}."
        return f"Switched to workbook {target} in {label}."
    if action == "list_sheets":
        sheets = data.get("sheets")
        active_sheet = str(data.get("active_sheet") or sheet or "")
        if isinstance(sheets, list) and sheets:
            joined = ", ".join(str(s) for s in sheets)
            text = f"Sheets in {workbook or 'the active workbook'}: {joined}"
            if active_sheet:
                text += f"; active sheet: {active_sheet}"
            return text + "."
        return detail or f"No sheets found in the active {label} workbook."
    if action == "select_sheet":
        target = sheet or detail or "the requested sheet"
        return f"Activated sheet {target} in {where} ({label})."
    if action == "close_workbook":
        closed = data.get("closed")
        if isinstance(closed, list):
            closed_text = ", ".join(str(item) for item in closed)
        else:
            closed_text = str(closed or workbook or detail or "the workbook")
        saved = " and saved it" if data.get("saved") is True else ""
        return f"Closed workbook {closed_text} in {label}{saved}."
    if action == "close_other_workbooks":
        kept = str(data.get("kept") or workbook or "the active workbook")
        closed_raw = data.get("closed")
        closed_list = (
            [str(item) for item in closed_raw]
            if isinstance(closed_raw, list)
            else [str(closed_raw)]
            if closed_raw
            else []
        )
        if closed_list:
            joined = ", ".join(closed_list)
            return (
                f"Kept workbook {kept} and closed {len(closed_list)} other "
                f"workbook(s) in {label}: {joined}."
            )
        return f"Kept workbook {kept} in {label}; there were no other workbooks open."
    if action == "delete_sheet":
        target = sheet or detail or "the requested sheet"
        return f"Deleted sheet {target} from {where} ({label})."
    if action == "clear_range":
        target = (
            str(data.get("range") or "")
            or _office_text(args, "range")
            or _office_text(args, "cell")
            or "the range"
        )
        return f"Cleared {target} in {where} ({label})."
    if action == "delete_rows":
        row = data.get("row", args.get("row", ""))
        count = data.get("count", args.get("count", 1))
        if row:
            return f"Deleted {count} row(s) starting at row {row} in {where} ({label})."
        return f"Deleted {count} row(s) in {where} ({label})."
    if action == "format_range":
        target = (
            str(data.get("range") or "")
            or _office_text(args, "range")
            or "the range"
        )
        return f"Formatted {target} in {where} ({label})."
    if workbook or sheet:
        return f"{detail} in {label} — {where}."
    return f"{detail} in {label}"


def _office_failure_code(data: dict[str, Any], detail: str) -> str:
    for key in ("error_code", "error"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    if detail.strip().lower() in {"no_workbook_open", "no workbook open"}:
        return "no_workbook_open"
    return "office_action_failed"


def _office_failure_message(label: str, detail: str, error_code: str) -> str:
    if error_code == "no_workbook_open":
        return f"No {label} workbook is open. Open or create one first, then try again."
    if error_code == "not_found":
        return f"{label} could not find it: {detail or 'not found'}"
    return f"{label} did not apply the change: {detail or 'no detail'}"


class OfficeControl(Tool):
    """Level 2: edit the active Excel workbook or Word document via COM."""

    def execute(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - explicit failures
        app = str(args.get("app", "")).strip().lower()
        action = str(args.get("action", "")).strip().lower()
        if app not in ("excel", "word"):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="app must be excel or word",
                verdict="ask",
            )
        if action not in _OFFICE_ACTIONS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=f"action must be one of: {', '.join(_OFFICE_ACTIONS)}",
                verdict="ask",
            )
        payload, validation_error = _build_office_payload(app, action, args)
        if validation_error is not None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message=validation_error,
                verdict="ask",
            )
        label = "Excel" if app == "excel" else "Word"
        try:
            data = _run_office_script(payload)
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="office_timeout",
                message=(
                    f"{label} did not respond in time. It may be showing a dialog "
                    "or still starting up."
                ),
                verdict="failed",
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="office_unavailable",
                message=f"{label} could not be automated: {exc}",
                verdict="failed",
            )
        detail = str(data.get("detail") or "").strip()
        ok = bool(data.get("ok"))
        result: dict[str, Any] = {
            "app": app,
            "action": action,
            "detail": detail,
            "workbook": str(data.get("workbook") or ""),
            "sheet": str(data.get("sheet") or ""),
            "document": str(data.get("document") or ""),
        }
        for key, value in data.items():
            if key not in {"ok", "detail"} and key not in result:
                result[key] = value
        if not ok:
            error_code = _office_failure_code(data, detail)
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result=result,
                error_code=error_code,
                message=_office_failure_message(label, detail, error_code),
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=result,
            message=_office_success_message(label, action, detail, args, result, data),
            verdict="done",
        )


class GrantWorkspaceAccess(Tool):
    """Level 3: add a real folder to the roots the file tools may touch."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("path") or "").strip().strip('"')
        if not raw:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="Which folder should I be allowed to work in?",
                verdict="ask",
            )
        try:
            canon = _grant_workspace(raw)
        except (OSError, ValueError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"path": raw},
                error_code="workspace_rejected",
                message=f"I could not use that folder: {exc}",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"path": canon, "roots": list(_workspace_roots())},
            message=f"Added {canon} to the folders I can work in.",
            verdict="done",
        )


class OpenInEditor(Tool):
    """Level 2: open a file or folder in VS Code (fixed editor command)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("path") or "").strip().strip('"')
        if not raw:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="Which file or folder should I open?",
                verdict="ask",
            )
        try:
            target = _validate_path(raw)
        except ValueError:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"path": raw},
                error_code="path_outside_workspace",
                message=f"{raw} is outside the folders I am allowed to work in.",
                verdict="failed",
            )
        if not os.path.exists(target):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"path": target},
                error_code="not_found",
                message=f"I could not find {raw}.",
                verdict="failed",
            )
        line = args.get("line")
        command = [_COMSPEC, "/c", "code", target]
        if isinstance(line, int) and line > 0:
            command = [_COMSPEC, "/c", "code", "-g", f"{target}:{line}"]
        try:
            subprocess.Popen(  # noqa: S603 - fixed editor command, validated path
                command,
                cwd=target if os.path.isdir(target) else None,
                creationflags=_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"path": target},
                error_code="editor_unavailable",
                message=f"VS Code did not start: {exc}",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"path": target, "line": line if isinstance(line, int) else None},
            message=f"Opened {os.path.basename(target) or target} in VS Code.",
            verdict="done",
        )


_CODING_LOG_DIR = os.path.join(os.path.expanduser("~"), ".jarvis", "coding")


class RunCodingAgent(Tool):
    """Level 3: start a coding agent session inside an allowed project folder.

    The agent runs detached, so a spoken instruction does not block the
    conversation: the tool reports that work started and where its log is.
    """

    def execute(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("directory") or "").strip().strip('"')
        instruction = str(args.get("instruction") or "").strip()
        if not raw or not instruction:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="I need both a project folder and the change you want.",
                verdict="ask",
            )
        try:
            project = _validate_path(raw)
        except ValueError:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"directory": raw},
                error_code="path_outside_workspace",
                message=f"{raw} is outside the folders I am allowed to work in.",
                verdict="failed",
            )
        if not os.path.isdir(project):
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"directory": project},
                error_code="not_found",
                message=f"I could not find the folder {raw}.",
                verdict="failed",
            )
        try:
            os.makedirs(_CODING_LOG_DIR, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            log_path = os.path.join(_CODING_LOG_DIR, f"{stamp}.log")
            handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - kept open for the child
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"directory": project},
                error_code="log_unavailable",
                message=f"I could not start the coding agent: {exc}",
                verdict="failed",
            )
        command = ["opencode", "run", "--auto", instruction]
        try:
            subprocess.Popen(  # noqa: S603 - fixed agent command, validated folder
                command,
                cwd=project,
                creationflags=_NO_WINDOW,
                stdout=handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            handle.close()
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"directory": project},
                error_code="agent_unavailable",
                message=f"The coding agent did not start: {exc}",
                verdict="failed",
            )
        finally:
            handle.close()
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"directory": project, "instruction": instruction, "log": log_path},
            message=f"The coding agent is working in {os.path.basename(project)}.",
            verdict="started",
        )


# Scheduler tools (Phase 8) — registered here as stubs with real schemas.


class CreateReminder(Tool):
    """Level 2: create a reminder (stub; scheduler Phase 8)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"reminder_id": "", "created": False, "note": "scheduler in Phase 8"},
            message="No reminder stored: the scheduler arrives in Phase 8.",
            verdict="ask",
        )


class CancelReminder(Tool):
    """Level 2: cancel a reminder (stub; scheduler Phase 8)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"reminder_id": args.get("reminder_id", ""), "cancelled": False},
            message="No reminder cancelled: the scheduler arrives in Phase 8.",
            verdict="ask",
        )


class StartTimer(Tool):
    """Level 2: start a timer (stub; scheduler Phase 8)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"timer_id": "", "started": False, "note": "scheduler in Phase 8"},
            message="No timer started: the scheduler arrives in Phase 8.",
            verdict="ask",
        )


class CancelTimer(Tool):
    """Level 2: cancel a timer (stub; scheduler Phase 8)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"timer_id": args.get("timer_id", ""), "cancelled": False},
            message="No timer cancelled: the scheduler arrives in Phase 8.",
            verdict="ask",
        )


# Which family of human activity each tool serves. The orchestrator only
# advertises the families the user's sentence points at (see _relevant_tools),
# because sixty tools in one prompt make a 3B model pick the wrong one.
_TOOL_GROUPS: dict[str, str] = {
    # apps
    "open_application": "apps",
    "close_application": "apps",
    "list_running_applications": "apps",
    "launch_app": "apps",
    "list_installed_apps": "apps",
    "open_in_editor": "apps",
    "editor_control": "apps",
    "run_coding_agent": "apps",
    # windows
    "list_windows": "windows",
    "focus_window": "windows",
    "find_window": "windows",
    "arrange_window": "windows",
    "list_monitors": "windows",
    "windows_agent": "windows",
    # input
    "type_text": "input",
    "press_keys": "input",
    "click_at": "input",
    "get_cursor_position": "input",
    "click_element": "input",
    "list_elements": "input",
    # files
    "list_allowed_directory": "files",
    "read_allowed_text_file": "files",
    "search_allowed_files": "files",
    "create_text_file": "files",
    "update_text_file": "files",
    "create_folder": "files",
    "copy_path": "files",
    "move_path": "files",
    "rename_path": "files",
    "delete_path": "files",
    "open_folder": "files",
    "path_info": "files",
    "grant_workspace_access": "files",
    # documents
    "read_document": "documents",
    "compare_documents": "documents",
    "find_in_document": "documents",
    # office
    "office_document": "office",
    # vision
    "capture_screen": "vision",
    "read_screen_text": "vision",
    "get_screen_layout": "vision",
    # system
    "set_volume": "system",
    "change_volume": "system",
    "set_brightness": "system",
    "lock_workstation": "system",
    "sleep_pc": "system",
    "battery_status": "system",
    "empty_recycle_bin": "system",
    "get_system_information": "system",
    "get_cpu_memory_disk_status": "system",
    "get_network_status": "system",
    "list_wifi_networks": "system",
    "connect_wifi": "system",
    "disconnect_wifi": "system",
    # web
    "web_search": "web",
    "open_url": "web",
    "open_web_browser": "web",
    "browse_to": "web",
    "browser_control": "web",
    "get_top_news": "web",
}


def _register_editor_control(registry: ToolRegistry) -> None:
    """Register the optional editor/IDE control tool when its module exists."""
    try:
        from jarvis.tools.win import editor as win_editor  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - optional module may be absent mid-change
        return
    if registry.get("editor_control") is not None:
        return
    module_register = getattr(win_editor, "register", None)
    if callable(module_register):
        try:
            module_register(registry)
        except Exception:  # noqa: BLE001 - never break registry construction
            return
        if registry.get("editor_control") is not None:
            return
    editor_cls = getattr(win_editor, "EditorControl", None)
    if editor_cls is None:
        return
    try:
        registry.register(editor_cls())
    except Exception:  # noqa: BLE001 - never break registry construction
        return


def _register_browser_control(registry: ToolRegistry) -> None:
    """Register the optional generic browser control tool when its module exists."""
    try:
        from jarvis.tools.win import browser_actions as win_browser_actions  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - optional module may be absent mid-change
        return
    if registry.get("browser_control") is not None:
        return
    module_register = getattr(win_browser_actions, "register", None)
    if callable(module_register):
        try:
            module_register(registry)
        except Exception:  # noqa: BLE001 - never break registry construction
            return
        if registry.get("browser_control") is not None:
            return
    browser_cls = getattr(win_browser_actions, "BrowserControl", None)
    if browser_cls is None:
        return
    try:
        registry.register(browser_cls())
    except Exception:  # noqa: BLE001 - never break registry construction
        return


def build_default_registry() -> ToolRegistry:  # noqa: PLR0915 - explicit registrations
    """Build the default registry with all starter tools (§10)."""
    registry = ToolRegistry()

    def _add(tool_class: type[Tool], **kwargs: Any) -> None:
        registry.register(tool_class(ToolDefinition(**kwargs)))

    # Safe / read-only
    _add(
        GetCurrentDateTime,
        id="get_current_datetime",
        description="Return the current date and time.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": True},
        result_schema={
            "type": "object",
            "properties": {
                "utc_iso": {"type": "string"},
                "local_iso": {"type": "string"},
                "timestamp": {"type": "number"},
            },
        },
        risk_level=RiskLevel.LEVEL_0,
        permission_category="system:read",
        timeout_s=5.0,
        dry_run=False,
    )
    _add(
        GetSystemInformation,
        id="get_system_information",
        description="Return read-only system information.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="system:read",
        timeout_s=5.0,
    )
    _add(
        GetCpuMemoryDiskStatus,
        id="get_cpu_memory_disk_status",
        description="Return CPU, memory, and disk status.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="system:read",
        timeout_s=5.0,
    )
    _add(
        ListAllowedDirectory,
        id="list_allowed_directory",
        description="List entries in an allowed workspace directory.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path within the workspace"}
            },
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="filesystem:read",
        timeout_s=10.0,
    )
    _add(
        ReadAllowedTextFile,
        id="read_allowed_text_file",
        description="Read a text file within the allowed workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": 1048576},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="filesystem:read",
        timeout_s=10.0,
    )
    _add(
        SearchAllowedFiles,
        id="search_allowed_files",
        description="Search file names (and optionally content) within the workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "path": {"type": "string"},
                "search_content": {"type": "boolean"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="filesystem:read",
        timeout_s=15.0,
    )
    _add(
        SearchLocalMemories,
        id="search_local_memories",
        description="Search explicit long-term memories.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="memory:read",
        timeout_s=10.0,
    )
    _add(
        SearchIndexedDocuments,
        id="search_indexed_documents",
        description="Search indexed documents (RAG).",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="knowledge:read",
        timeout_s=15.0,
    )
    _add(
        ListRunningApplications,
        id="list_running_applications",
        description="List running applications (platform-dependent).",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="system:read",
        timeout_s=5.0,
    )
    _add(
        GetClipboardText,
        id="get_clipboard_text",
        description="Get clipboard text (requires approval/explicit permission).",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="clipboard:read",
        timeout_s=5.0,
    )

    # User-impacting
    _add(
        OpenApplication,
        id="open_application",
        description=(
            "Open an application, executable, folder/drive path ('C:\\', 'C:/', 'C:', "
            "'C drive'), shell URI ('ms-settings:'), or http(s) URL. Resolves aliases "
            "from the user's saved apps, then installed apps on this PC (Start Menu and "
            "Store), then executables on PATH; shell metacharacters are rejected. "
            "Accepts the target as name, application, app or target; an optional "
            "mode hint such as 'new_window' is tolerated and ignored."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "maxLength": _APP_NAME_MAX,
                    "description": (
                        "Application name or alias, folder/drive path, shell URI or "
                        "web URL as the user said it"
                    ),
                },
                "application": {
                    "type": "string",
                    "maxLength": _APP_NAME_MAX,
                    "description": "Alias for name; the application to open",
                },
                "app": {
                    "type": "string",
                    "maxLength": _APP_NAME_MAX,
                    "description": "Alias for name; the application to open",
                },
                "target": {
                    "type": "string",
                    "maxLength": _APP_NAME_MAX,
                    "description": "Alias for name; the application, file or target to open",
                },
                "mode": {
                    "type": "string",
                    "description": (
                        "Optional launch-mode hint such as 'new_window'; accepted "
                        "for compatibility and currently ignored"
                    ),
                },
            },
            # `name` may arrive under application/app; the tool validates it.
            "required": [],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="apps:launch",
        timeout_s=15.0,
    )
    _add(
        OpenUrl,
        id="open_url",
        description="Open a URL (http/https only) in the default browser.",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string", "format": "uri"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="url:open",
        timeout_s=10.0,
    )
    # Alias: models frequently hallucinate this name when asked to open a
    # browser or a web page. Delegating to OpenUrl keeps the call working.
    _add(
        OpenUrl,
        id="open_web_browser",
        description="Open a web browser (optionally at a URL). Alias for open_url.",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string", "format": "uri"}},
            "required": [],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="url:open",
        timeout_s=10.0,
    )
    _add(
        CloseApplication,
        id="close_application",
        description=(
            "Close a running desktop application gracefully, matched by app "
            "name, saved alias, process name or visible window title. Refuses "
            "critical system processes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "maxLength": _APP_NAME_MAX,
                    "description": (
                        "Running application name, window title fragment, or "
                        "user-data app alias"
                    ),
                }
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:control",
        timeout_s=15.0,
    )
    _add(
        ListWindows,
        id="list_windows",
        description="List visible desktop windows (titles and handles).",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="system:read",
        timeout_s=10.0,
    )
    _add(
        FocusWindow,
        id="focus_window",
        description="Bring a window matching a title fragment to the foreground.",
        input_schema={
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:control",
        timeout_s=10.0,
    )
    _add(
        TypeText,
        id="type_text",
        description="Paste text into the focused window (optionally press Enter).",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="input:control",
        timeout_s=10.0,
    )
    _add(
        WebSearch,
        id="web_search",
        description="Search the web and return result titles, URLs and snippets.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="web:read",
        timeout_s=15.0,
    )
    _add(
        WindowsAgent,
        id="windows_agent",
        description=(
            "Delegate a multi-step Windows desktop task to the local Microsoft UFO "
            "computer-use agent (operate apps, click, type, navigate UI). Do NOT use "
            "this just to launch an app - use open_application for that. Pass request "
            "to start a task or task_id to check one. Runs fully offline on this PC."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "request": {
                    "type": "string",
                    "description": "Desktop task, e.g. 'open notepad and write a note'",
                },
                "task_id": {"type": "string", "description": "Existing UFO task id to check"},
                "wait_s": {"type": "integer", "minimum": 1, "maximum": 300},
            },
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:control",
        timeout_s=330.0,
    )
    _add(
        CreateTextFile,
        id="create_text_file",
        description="Create a text file in the approved workspace (atomic write).",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="filesystem:write",
        timeout_s=10.0,
        dry_run=True,
    )
    _add(
        UpdateTextFile,
        id="update_text_file",
        description="Update a text file with preview/diff, atomic write, backup.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="filesystem:write",
        timeout_s=10.0,
        dry_run=True,
    )
    _add(
        CopyTextToClipboard,
        id="copy_text_to_clipboard",
        description="Copy text to clipboard.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="clipboard:write",
        timeout_s=5.0,
    )
    _add(
        ShowDesktopNotification,
        id="show_desktop_notification",
        description="Show a desktop notification.",
        input_schema={
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="notification:show",
        timeout_s=5.0,
    )
    _add(
        CreateReminder,
        id="create_reminder",
        description="Create a reminder.",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "due_at": {"type": "string"},
                "recurring": {"type": "boolean"},
            },
            "required": ["title", "due_at"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="scheduler:write",
        timeout_s=5.0,
    )
    _add(
        CancelReminder,
        id="cancel_reminder",
        description="Cancel a reminder.",
        input_schema={
            "type": "object",
            "properties": {"reminder_id": {"type": "string"}},
            "required": ["reminder_id"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="scheduler:write",
        timeout_s=5.0,
    )
    _add(
        StartTimer,
        id="start_timer",
        description="Start a timer.",
        input_schema={
            "type": "object",
            "properties": {"duration_s": {"type": "number", "minimum": 1}},
            "required": ["duration_s"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="scheduler:write",
        timeout_s=5.0,
    )
    _add(
        CancelTimer,
        id="cancel_timer",
        description="Cancel a timer.",
        input_schema={
            "type": "object",
            "properties": {"timer_id": {"type": "string"}},
            "required": ["timer_id"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="scheduler:write",
        timeout_s=5.0,
    )

    # Wi-Fi / network (Windows netsh; read is opt-in, write needs approval)
    _add(
        GetNetworkStatus,
        id="get_network_status",
        description=(
            "Report the current Wi-Fi connection: connected state, SSID, signal "
            "strength and interface. Windows only; never guesses."
        ),
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="network:read",
        timeout_s=10.0,
    )
    _add(
        ListWifiNetworks,
        id="list_wifi_networks",
        description="List nearby Wi-Fi SSIDs and mark which ones have a saved profile.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="network:read",
        timeout_s=10.0,
    )
    _add(
        ConnectWifi,
        id="connect_wifi",
        description=(
            "Connect to a visible or saved Wi-Fi SSID; verifies the result by "
            "re-reading Windows status. Only letters, digits, spaces, dots, "
            "dashes and underscores are accepted."
        ),
        input_schema={
            "type": "object",
            "properties": {"ssid": {"type": "string", "maxLength": MAX_SSID_LENGTH}},
            "required": ["ssid"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="network:write",
        timeout_s=15.0,
    )
    _add(
        DisconnectWifi,
        id="disconnect_wifi",
        description="Disconnect from Wi-Fi; verifies the result by re-reading status.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="network:write",
        timeout_s=15.0,
    )
    # Opt-in news: no fetch happens until a caller explicitly executes this tool.
    _add(
        GetTopNews,
        id="get_top_news",
        description=(
            "Search Google News RSS for the latest headlines matching an optional "
            "query or topic (for example a subject, company, person or region). "
            "Only runs when explicitly invoked; no background or startup network calls."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "maxLength": MAX_NEWS_QUERY_LENGTH,
                    "description": "Search query for headlines; optional",
                },
                "topic": {
                    "type": "string",
                    "maxLength": MAX_NEWS_QUERY_LENGTH,
                    "description": "Optional topic name; combined with query when both are given",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_NEWS_ITEMS_REQUEST,
                    "description": "How many headlines to return (default 8, max 10)",
                },
            },
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="network:read",
        timeout_s=NEWS_FETCH_TIMEOUT_S,
    )
    # Office automation: opens the document app and edits it directly, because
    # a worksheet name or a chart cannot be produced by sending keystrokes.
    _add(
        OfficeControl,
        id="office_document",
        description=(
            "Create and edit real documents in Excel and Word. Excel actions "
            "always work on the active workbook/sheet unless a name is given: "
            "list/select workbooks and sheets, close or delete, write cells, "
            "clear ranges, delete rows, format ranges, add charts. Word actions "
            "start a document or write text. Use this instead of typing into the window."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "app": {"type": "string", "enum": ["excel", "word"]},
                "action": {"type": "string", "enum": list(_OFFICE_ACTIONS)},
                "name": {
                    "type": "string",
                    "description": (
                        "Sheet name for add_sheet, or workbook name/path/title "
                        "fragment for select_workbook/close_workbook"
                    ),
                },
                "sheet": {
                    "type": "string",
                    "description": "Target sheet name; blank means the active sheet",
                },
                "cell": {
                    "type": "string",
                    "description": "Top-left cell for write_cells or clear_range, default A1",
                },
                "rows": {
                    "type": "array",
                    "items": {"type": "array", "items": {}},
                    "description": "Rows of values for write_cells, first row is the header",
                },
                "values": {
                    "type": "array",
                    "items": {"type": "array", "items": {}},
                    "description": "Alternative 2D table of values for write_cells",
                },
                "range": {
                    "type": "string",
                    "description": (
                        "Range for add_chart, clear_range or format_range, "
                        "for example A1:C5"
                    ),
                },
                "chart_type": {
                    "type": "string",
                    "enum": ["line", "column", "bar", "pie", "area"],
                },
                "title": {"type": "string", "description": "Chart title"},
                "text": {
                    "type": "string",
                    "description": "Text for write_text; separate lines with a newline",
                },
                "save": {
                    "type": "boolean",
                    "description": "Save before closing for close_workbook/close_other_workbooks",
                },
                "keep": {
                    "type": "string",
                    "description": (
                        "Workbook name/path/title fragment to keep for close_other_workbooks"
                    ),
                },
                "bold": {"type": "boolean", "description": "Bold the range for format_range"},
                "number_format": {
                    "type": "string",
                    "description": "Excel number format for format_range, e.g. '0.00%'",
                },
                "fill_color": {
                    "type": "string",
                    "description": "Background color for format_range",
                },
                "font_color": {
                    "type": "string",
                    "description": "Font color for format_range",
                },
                "row": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based starting row for delete_rows",
                },
                "count": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of rows to delete for delete_rows (default 1)",
                },
            },
            "required": ["app", "action"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:write",
        timeout_s=60.0,
    )
    # Working on the user's own projects: the file tools only reach folders that
    # were granted explicitly, so this is the one place access is widened.
    _add(
        GrantWorkspaceAccess,
        id="grant_workspace_access",
        description=(
            "Allow JARVIS to work inside one more folder on this PC, such as a "
            "project directory. Required before reading, opening or editing files there."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute folder path, for example D:\\Project\\MyApp",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="workspace:grant",
        timeout_s=10.0,
    )
    _add(
        OpenInEditor,
        id="open_in_editor",
        description=(
            "Open a file or folder in VS Code, optionally at a line number. Use "
            "this to show the user code instead of typing into a window."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File or folder to open"},
                "line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional line to jump to",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:launch",
        timeout_s=15.0,
    )
    _add(
        RunCodingAgent,
        id="run_coding_agent",
        description=(
            "Start a coding agent on a project folder to make a change. It runs in "
            "the background and reports where its log is; use for 'fix the bug in "
            "this project' style requests."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "directory": {
                    "type": "string",
                    "description": "Project folder that was already granted access",
                },
                "instruction": {
                    "type": "string",
                    "description": "The change to make, in plain language",
                },
            },
            "required": ["directory", "instruction"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_3,
        permission_category="code:execute",
        timeout_s=15.0,
    )
    # Enhanced desktop command scripts and user-managed data. Imported here
    # for the same reason as the win modules below: they import Tool from this
    # module, so module-level imports would be circular.
    from jarvis.act.tool import ActTool  # noqa: PLC0415
    from jarvis.userdata.tools import UserDataTool  # noqa: PLC0415

    registry.register(ActTool())
    registry.register(UserDataTool())

    # Everyday desktop work lives in jarvis.tools.win, one module per family.
    # Imported inside the function because those modules import Tool and
    # ToolRegistry from this one, so a module-level import would be circular.
    from jarvis.tools.win import apps as win_apps  # noqa: PLC0415
    from jarvis.tools.win import browser as win_browser  # noqa: PLC0415
    from jarvis.tools.win import documents as win_documents  # noqa: PLC0415
    from jarvis.tools.win import files as win_files  # noqa: PLC0415
    from jarvis.tools.win import input as win_input  # noqa: PLC0415
    from jarvis.tools.win import system as win_system  # noqa: PLC0415
    from jarvis.tools.win import uia as win_uia  # noqa: PLC0415
    from jarvis.tools.win import vision as win_vision  # noqa: PLC0415
    from jarvis.tools.win import windows as win_windows  # noqa: PLC0415

    for module in (
        win_apps,
        win_browser,
        win_documents,
        win_files,
        win_input,
        win_system,
        win_uia,
        win_vision,
        win_windows,
    ):
        module.register(registry)

    # launch_app is owned by the apps module; wrap it here so model-shaped
    # aliases (application/app, optional mode) pass schema validation too.
    launch_app = registry.get("launch_app")
    if launch_app is not None:
        registry.register(
            _AliasedLaunchTool(
                launch_app, _tolerate_app_launch_schema(launch_app.definition)
            )
        )
    _register_editor_control(registry)
    _register_browser_control(registry)

    return registry
