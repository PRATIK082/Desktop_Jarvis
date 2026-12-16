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

# Application allowlist for open_application (never arbitrary executables).
ALLOWED_APPLICATIONS: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "explorer": "explorer.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
    "paint": "mspaint.exe",
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "vscode": "code",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "msedge": "msedge",
    "microsoft edge": "msedge",
    "browser": "msedge",
    "excel": "EXCEL.EXE",
    "word": "WINWORD.EXE",
    "outlook": "OUTLOOK.EXE",
}

# Process image names for close_application (only what we can target safely).
CLOSABLE_APPLICATIONS: dict[str, str] = {
    "notepad": "notepad.exe",
    "explorer": "explorer.exe",
    "paint": "mspaint.exe",
    "vscode": "Code.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "browser": "msedge.exe",
}

# Max search results to return from search_allowed_files.
MAX_SEARCH_RESULTS = 100

# Wi-Fi: fixed netsh argv only. Model text enters as a validated single argv
# element (never as a shell command), and success is always re-read.
MAX_WIFI_NETWORKS = 25
MAX_SSID_LENGTH = 64
_SSID_ALLOWED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")

# Opt-in news: a fixed allowlist, so the model can never choose a URL. The
# fetch happens only when get_top_news is explicitly executed (no startup IO).
NEWS_FEEDS: dict[str, str] = {
    "general": "https://feeds.bbci.co.uk/news/rss.xml",
    "world": "https://feeds.bbci.co.uk/news/world/rss.xml",
    # BBC's India feed is world coverage *about* India, written in London.
    # Indian requests get Google News India, which is Indian outlets.
    "india": "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
    "india_business": "https://news.google.com/rss/search?q=business+India&hl=en-IN&gl=IN&ceid=IN:en",
    # US market coverage from the US edition: "USA share market" must not be
    # answered with BBC business stories written in London.
    "us_business": "https://news.google.com/rss/search?q=US+stock+market&hl=en-US&gl=US&ceid=US:en",
    "business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "technology": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "science": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    "sports": "https://feeds.bbci.co.uk/sport/rss.xml",
}
MAX_NEWS_ITEMS = 8
# Callers may ask for a specific count ("top 10 news"); the feed decides how
# many actually exist, so this is an upper bound, not a guarantee.
MAX_NEWS_ITEMS_REQUEST = 10
NEWS_FETCH_TIMEOUT_S = 5.0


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


class GetCurrentDateTime(Tool):
    """Level 0: current date/time (read-only calculation)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        now = datetime.now(UTC)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "utc_iso": now.isoformat(),
                "local_iso": datetime.now().astimezone().isoformat(),
                "timestamp": now.timestamp(),
            },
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


def _expected_process_name(command: str) -> str | None:
    """Best-effort process image name to verify a launch via psutil."""
    low = command.strip().lower()
    # Shell URI handlers (ms-settings:, ms-clock:, ...) are launched through a
    # broker whose process name is not dependable, so there is nothing honest
    # to poll for. The command was still accepted by the shell.
    if low.endswith(":"):
        return None
    mapping = {
        "chrome": "chrome.exe",
        "msedge": "msedge.exe",
        "code": "Code.exe",
        "ms-settings:": "SystemSettings.exe",
        "calc.exe": "CalculatorApp.exe",
    }
    if low in mapping:
        return mapping[low]
    if low.endswith(".exe"):
        return command
    if ":" in low:
        return None
    return command + ".exe"


class OpenApplication(Tool):
    """Level 1: open an application from the allowlist (real launch)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name", ""))
        command = ALLOWED_APPLICATIONS.get(name)
        if command is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_allowlisted",
                message=f"application not in allowlist: {name}",
            )
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="application launch is currently Windows-only",
            )
        # Fixed allowlisted command only: the model never supplies the command.
        try:
            subprocess.Popen(  # noqa: S603 - fixed allowlisted command
                ["cmd", "/c", "start", "", command],  # noqa: S607
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="launch_failed",
                message=str(exc),
            )
        # Verify the process actually started (best-effort, within 5s: a cold
        # Chrome/Excel start regularly takes longer than the old 2s window).
        expected = _expected_process_name(command)
        verified = False
        if expected is not None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    if any(
                        (proc.info.get("name") or "").lower() == expected.lower()
                        for proc in psutil.process_iter(["name"])
                    ):
                        verified = True
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
                time.sleep(0.25)
        if verified:
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"name": name, "command": command, "launched": True, "verified": True},
                message=f"{name} launched and verified running",
                verdict="done",
            )
        if expected is None:
            # Shell URI handlers such as ms-settings: have no process image to
            # poll. The shell accepted an allowlisted command, which is the
            # limit of what we can observe - do not call that "unverified".
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"name": name, "command": command, "launched": True, "verified": False},
                message=f"{name} launch accepted",
                verdict="done",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"name": name, "command": command, "launched": True, "verified": False},
            message="launch requested; could not confirm the process started",
            verdict="unverified",
        )


class CloseApplication(Tool):
    """Level 2: close an allowlisted application (graceful taskkill)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name", ""))
        image = CLOSABLE_APPLICATIONS.get(name)
        if image is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_allowlisted",
                message=f"application not closable by JARVIS: {name}",
            )
        if not _IS_WINDOWS:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="unsupported_platform",
                message="application close is currently Windows-only",
            )
        try:
            completed = subprocess.run(  # noqa: S603 - fixed taskkill invocation
                ["taskkill", "/IM", image, "/T"],  # noqa: S607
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
                error_code="close_failed",
                message=str(exc),
            )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()[:300]
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="not_running",
                message=detail or f"{name} is not running",
            )
        # taskkill without /F only signals the close: an app with unsaved work
        # may stay alive behind a save prompt. Verify exit before claiming done.
        deadline = time.monotonic() + 2.0
        still_running = True
        while time.monotonic() < deadline:
            try:
                still_running = any(
                    (proc.info.get("name") or "").lower() == image.lower()
                    for proc in psutil.process_iter(["name"])
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                still_running = False
            if not still_running:
                break
            time.sleep(0.25)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"name": name, "process": image, "closed": not still_running},
            message=None
            if not still_running
            else "close requested; process is still running (it may be waiting on a save prompt)",
            verdict="unverified" if still_running else "done",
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


# ── opt-in news (fixed RSS allowlist, stdlib only) ───────────────────────


def _xml_name(tag: str) -> str:
    """Strip an XML namespace so RSS/Atom feeds parse the same way."""
    return tag.rsplit("}", 1)[-1]


def _xml_child_text(item: ET.Element, name: str) -> str:
    for child in item:
        if _xml_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


class GetTopNews(Tool):
    """Level 1: fetch an allowlisted RSS feed, only when explicitly invoked."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        category = str(args.get("category", "general") or "general").strip().lower()
        feed_url = NEWS_FEEDS.get(category)
        if feed_url is None:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"items": []},
                error_code="invalid_category",
                message=f"category must be one of: {', '.join(NEWS_FEEDS)}",
                verdict="failed",
            )
        limit = args.get("limit", MAX_NEWS_ITEMS)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = MAX_NEWS_ITEMS
        limit = max(1, min(limit, MAX_NEWS_ITEMS_REQUEST))
        request = urllib.request.Request(  # noqa: S310 - fixed https allowlist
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
                result={"items": [], "category": category, "feed": feed_url},
                error_code="network_unavailable",
                message=f"News is offline — the RSS feed could not be reached: {exc}",
                verdict="failed",
            )
        try:
            root = ET.fromstring(payload)  # noqa: S314 - fixed allowlisted feeds only
        except ET.ParseError as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result={"items": [], "category": category, "feed": feed_url},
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
                "category": category,
                "feed": feed_url,
            },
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
)
_OFFICE_TEXT_KEYS = ("name", "sheet", "cell", "range", "chart_type", "title", "text")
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


class OfficeControl(Tool):
    """Level 2: create sheets, cells, charts and Word text via COM."""

    def execute(self, args: dict[str, Any]) -> ToolResult:  # noqa: PLR0911 - explicit validation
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
        if action == "add_sheet" and not str(args.get("name", "")).strip():
            # Guessing a sheet name would be worse than asking for it.
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="a new sheet needs a name",
                verdict="ask",
            )
        if action == "write_text" and not str(args.get("text", "")).strip():
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="write_text needs the text to write",
                verdict="ask",
            )
        payload: dict[str, Any] = {"app": app, "action": action}
        for key in _OFFICE_TEXT_KEYS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                payload[key] = value.strip()
        rows = args.get("rows")
        if isinstance(rows, list) and rows:
            payload["rows"] = rows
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
        result = {
            "app": app,
            "action": action,
            "detail": detail,
            "workbook": str(data.get("workbook") or ""),
            "sheet": str(data.get("sheet") or ""),
            "document": str(data.get("document") or ""),
        }
        if not ok:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                result=result,
                error_code="office_action_failed",
                message=f"{label} did not apply the change: {detail or 'no detail'}",
                verdict="failed",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=result,
            message=f"{detail} in {label}",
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
    "get_top_news": "web",
}


def build_default_registry() -> ToolRegistry:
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
        description="Open an application from the allowlist.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "enum": list(ALLOWED_APPLICATIONS)}},
            "required": ["name"],
            "additionalProperties": False,
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="apps:launch",
        timeout_s=10.0,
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
        description="Close an allowlisted desktop application.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "enum": list(CLOSABLE_APPLICATIONS)}},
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
            "Fetch the latest headlines from a fixed allowlisted RSS feed. "
            "Only runs when explicitly invoked; no background or startup network calls."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": list(NEWS_FEEDS),
                    "description": "Fixed feed category; arbitrary URLs are not accepted",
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
            "Create and edit real documents in Excel and Word: add a worksheet, "
            "write a table of cells, insert a chart, start a Word document, or "
            "write text into it. Use this instead of typing into the window."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "app": {"type": "string", "enum": ["excel", "word"]},
                "action": {"type": "string", "enum": list(_OFFICE_ACTIONS)},
                "name": {
                    "type": "string",
                    "description": "Sheet name for add_sheet, for example 'Pratik'",
                },
                "sheet": {
                    "type": "string",
                    "description": "Target sheet name; blank means the active sheet",
                },
                "cell": {
                    "type": "string",
                    "description": "Top-left cell for write_cells, default A1",
                },
                "rows": {
                    "type": "array",
                    "items": {"type": "array", "items": {}},
                    "description": "Rows of values for write_cells, first row is the header",
                },
                "range": {
                    "type": "string",
                    "description": "Source range for add_chart, for example A1:C5",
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

    return registry
