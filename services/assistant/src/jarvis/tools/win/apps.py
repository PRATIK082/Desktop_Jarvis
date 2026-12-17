"""Installed-application catalog and launch tools for Windows.

The old ``open_application`` tool only knew a hardcoded 17-name allowlist, so
"open Photoshop" could never work. This module replaces that guess with what is
actually installed on this machine:

* every ``*.lnk`` under both Start Menu trees (per-user and all-users), and
* every UWP/Store app that ``Get-StartApps`` reports (an AppID that
  ``shell:AppsFolder\\<AppID>`` can open).

The scan is cached for six hours in ``%USERPROFILE%\\.jarvis\\apps.json`` so a
spoken launch does not pay for a full Start Menu walk. Model text never becomes
script: it is resolved to a catalog entry we read ourselves, and that entry's
target is passed through :func:`ps_quote` as a value.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import psutil  # type: ignore[import-untyped]

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    _classify_launch_target,
    _clean_app_target,
    _executable_command,
    _launch_url_hostname,
    _powershell_failure_detail,
    _resolve_user_app,
    _validate_launch_target,
)
from jarvis.tools.win.common import (
    PowerShellError,
    ps_quote,
    run_powershell,
    run_powershell_json,
)

# One merged catalog, capped so a speech-driven lookup always stays cheap.
MAX_CATALOG_ENTRIES = 500
MAX_CANDIDATES = 5
# A six-hour cache keeps "open Chrome" instant without hiding newly installed
# apps for long; ``refresh`` forces a rescan when the user just installed one.
CACHE_TTL_S = 6 * 60 * 60
# The tool budget is 45 s; a Start Menu walk plus Get-StartApps must fit inside.
SCAN_TIMEOUT_S = 40.0
LAUNCH_TIMEOUT_S = 15.0
DEFAULT_WAIT_S = 4.0
MIN_WAIT_S = 1.0
MAX_WAIT_S = 15.0
POLL_INTERVAL_S = 0.4
# Filler words a spoken launch request wraps around the real app name.
_FILLER_WORDS = frozenset({"the", "app", "application"})
_START_MENU_SUFFIX = os.path.join("Microsoft", "Windows", "Start Menu", "Programs")
_SOURCE_START_MENU = "start_menu"
_SOURCE_STORE = "store"
_SOURCE_USER_DATA = "user_data"
_SOURCE_PATH = "path"
_SOURCE_URI = "uri"
_SOURCE_URL = "url"
_SHELL_ACCEPTED_SOURCES = frozenset({_SOURCE_PATH, _SOURCE_URI, _SOURCE_URL})
_SHELL_URI = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+):(?![\\/])")
_MIN_WINDOW_FRAGMENT = 3
_START_MENU_SCRIPT = (
    "$roots = @({roots}); "
    "$items = foreach ($root in $roots) {{ "
    "if (Test-Path -LiteralPath $root) {{ "
    "Get-ChildItem -LiteralPath $root -Filter '*.lnk' -Recurse -ErrorAction SilentlyContinue | "
    "ForEach-Object {{ [pscustomobject]@{{ Name = $_.Name; FullName = $_.FullName }} }} }} }}; "
    "[pscustomobject]@{{ items = @($items) }} | ConvertTo-Json -Compress -Depth 4"
)
_STORE_SCRIPT = (
    "$items = Get-StartApps | Select-Object Name, AppID; "
    "[pscustomobject]@{ items = @($items) } | ConvertTo-Json -Compress -Depth 3"
)

_CatalogEntry = dict[str, str]
_Hit = tuple[_CatalogEntry, str]
_Matcher = Callable[[list[_Hit], str], list[_Hit]]


def _is_windows() -> bool:
    """True on this host; a separate function so tests can flip the platform."""
    return os.name == "nt"


# ── catalog scanning ────────────────────────────────────────────────────


def _start_menu_roots() -> list[str]:
    """Both Start Menu ``Programs`` trees, in per-user-then-all-users order."""
    appdata = os.environ.get("APPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Roaming"
    )
    programdata = os.environ.get("ProgramData") or "C:\\ProgramData"
    return [
        os.path.join(appdata, _START_MENU_SUFFIX),
        os.path.join(programdata, _START_MENU_SUFFIX),
    ]


def _rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a ``{"items": ...}`` payload to a list of object rows."""
    raw = payload.get("items")
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _text(row: dict[str, Any], key: str) -> str:
    """A trimmed string field, or ``""`` when PowerShell sent something else."""
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def _clean_name(name: str) -> str:
    """Drop the ``.lnk`` suffix so a spoken name can match the entry."""
    cleaned = name.strip()
    if cleaned.lower().endswith(".lnk"):
        cleaned = cleaned[:-4].strip()
    return cleaned


def _keep_entry(name: str) -> bool:
    """Uninstall shortcuts are maintenance, not apps the user wants opened."""
    return bool(name) and not name.lower().startswith("uninstall")


def _finalize(entries: Sequence[_CatalogEntry]) -> list[_CatalogEntry]:
    """Filter, dedupe by name and cap a merged catalog, preserving scan order.

    The same app usually appears both as a Start Menu shortcut and as a
    Get-StartApps entry. Keeping both would make every "open X" ambiguous, so
    the first occurrence wins and the Start Menu scan runs first.
    """
    catalog: list[_CatalogEntry] = []
    seen: set[str] = set()
    for entry in entries:
        name = _clean_name(entry.get("name", ""))
        target = entry.get("target", "").strip()
        source = entry.get("source", "").strip()
        if not _keep_entry(name) or not target:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        catalog.append({"name": name, "target": target, "source": source})
        if len(catalog) >= MAX_CATALOG_ENTRIES:
            break
    return catalog


def _scan_start_menu(*, timeout: float) -> list[_CatalogEntry]:
    """Every Start Menu shortcut, with its ``.lnk`` path as the target."""
    roots = ", ".join(ps_quote(root) for root in _start_menu_roots())
    payload = run_powershell_json(_START_MENU_SCRIPT.format(roots=roots), timeout=timeout)
    entries: list[_CatalogEntry] = []
    for row in _rows(payload):
        name = _clean_name(_text(row, "Name"))
        target = _text(row, "FullName")
        if name and target:
            entries.append({"name": name, "target": target, "source": _SOURCE_START_MENU})
    return entries


def _scan_store_apps(*, timeout: float) -> list[_CatalogEntry]:
    """UWP/Store apps; the AppID is what ``shell:AppsFolder\\`` requires."""
    payload = run_powershell_json(_STORE_SCRIPT, timeout=timeout)
    entries: list[_CatalogEntry] = []
    for row in _rows(payload):
        name = _text(row, "Name")
        app_id = _text(row, "AppID")
        if name and app_id:
            entries.append({"name": name, "target": app_id, "source": _SOURCE_STORE})
    return entries


def _scan_catalog(*, timeout: float = SCAN_TIMEOUT_S) -> list[_CatalogEntry]:
    """Scan both sources; one failing source must not hide the other."""
    entries: list[_CatalogEntry] = []
    failures: list[str] = []
    scanners: tuple[Callable[..., list[_CatalogEntry]], ...] = (
        _scan_start_menu,
        _scan_store_apps,
    )
    for scan in scanners:
        try:
            entries.extend(scan(timeout=timeout))
        except (
            PowerShellError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:  # noqa: PERF203 — sources fail independently
            failures.append(str(exc))
    catalog = _finalize(entries)
    if not catalog and failures:
        message = f"could not read the installed-app catalog: {failures[0]}"
        raise PowerShellError(message)
    return catalog


# ── catalog cache ───────────────────────────────────────────────────────


def _cache_path() -> str:
    """The cache file, overridable for tests and portable installs."""
    override = os.environ.get("JARVIS_APP_CACHE", "").strip()
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".jarvis", "apps.json")


def _coerce_entries(raw: Any) -> list[_CatalogEntry]:
    """Re-validate cached JSON: a hand-edited cache is data, never truth."""
    if not isinstance(raw, list):
        return []
    entries: list[_CatalogEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        target = item.get("target")
        source = item.get("source")
        if not (isinstance(name, str) and isinstance(target, str) and isinstance(source, str)):
            continue
        entries.append({"name": name.strip(), "target": target.strip(), "source": source.strip()})
    return _finalize(entries)


def _read_cache(*, now: float) -> list[_CatalogEntry] | None:
    """The cached catalog, or ``None`` when missing, stale or unparsable."""
    try:
        with open(_cache_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    built_at = data.get("built_at")
    if not isinstance(built_at, (int, float)) or isinstance(built_at, bool):
        return None
    timestamp = float(built_at)
    # A timestamp from the future means the clock moved; rescan rather than
    # trusting a cache that would otherwise look fresh forever.
    if now - timestamp > CACHE_TTL_S or timestamp > now + 300:
        return None
    entries = _coerce_entries(data.get("apps"))
    return entries or None


def _write_cache(*, apps: Sequence[_CatalogEntry]) -> None:
    """Persist the catalog atomically; a failed write is only lost speed."""
    path = _cache_path()
    payload = {"built_at": int(time.time()), "apps": list(apps)}
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
    except OSError:
        return


def _load_catalog(
    *, refresh: bool = False, timeout: float = SCAN_TIMEOUT_S
) -> tuple[list[_CatalogEntry], bool]:
    """Return ``(catalog, cached)``; scan and persist when the cache misses."""
    if not refresh:
        cached = _read_cache(now=time.time())
        if cached is not None:
            return cached, True
    catalog = _scan_catalog(timeout=timeout)
    if catalog:
        _write_cache(apps=catalog)
    return catalog, False


# ── spoken-name resolution ──────────────────────────────────────────────


@dataclass(frozen=True)
class _Match:
    """A resolved entry, or the candidates a clarification should name."""

    app: _CatalogEntry | None
    candidates: list[str]
    reason: str | None


def _tokens(text: str, *, drop_filler: bool = False) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if not drop_filler:
        return tokens
    return [token for token in tokens if token not in _FILLER_WORDS]


def _normalize_text(text: str) -> str:
    return " ".join(_tokens(text))


def _normalize_query(text: str) -> str:
    return " ".join(_tokens(text, drop_filler=True))


def _exact_hits(entries: list[_Hit], query: str) -> list[_Hit]:
    return [item for item in entries if item[1] == query]


def _entry_hits(entries: list[_Hit], query: str) -> list[_Hit]:
    """Raw case-insensitive name equality, before punctuation is normalized.

    "Notepad" and "Notepad++" normalize to the same text, so an exact spoken
    name must win on the original spelling or every launch would ask.
    """
    wanted = query.strip().lower()
    return [item for item in entries if item[0].get("name", "").strip().lower() == wanted]


def _prefix_hits(entries: list[_Hit], query: str) -> list[_Hit]:
    return [item for item in entries if item[1].startswith(query)]


def _contains_hits(entries: list[_Hit], query: str) -> list[_Hit]:
    return [item for item in entries if query in item[1]]


def _overlap_hits(entries: list[_Hit], query: str) -> list[_Hit]:
    """Best token-overlap score, with the shortest tied name as tie-break."""
    query_tokens = set(query.split())
    if not query_tokens:
        return []
    scored: list[tuple[float, _Hit]] = []
    best = 0.0
    for item in entries:
        name_tokens = set(item[1].split())
        if not name_tokens:
            continue
        score = len(query_tokens & name_tokens) / len(query_tokens)
        best = max(best, score)
        scored.append((score, item))
    if best <= 0.0:
        return []
    top = [item for score, item in scored if score == best]
    return _shortest(top)


def _shortest(hits: list[_Hit]) -> list[_Hit]:
    """Prefer the tightest name among equally good matches."""
    if len(hits) <= 1:
        return hits
    length = min(len(item[1]) for item in hits)
    return [item for item in hits if len(item[1]) == length]


def _decide(hits: list[_Hit]) -> _Match | None:
    """Turn a stage's hits into a single match, a clarification, or nothing."""
    if not hits:
        return None
    narrowed = _shortest(hits)
    if len(narrowed) == 1:
        return _Match(narrowed[0][0], [], None)
    names = [entry.get("name", "") for entry, _text_name in narrowed][:MAX_CANDIDATES]
    return _Match(None, names, "ambiguous")


def _closest_names(query: str, entries: Sequence[_Hit]) -> list[str]:
    """Up to three catalog names near the query, for an honest "I did not find"."""
    by_text = {text: entry.get("name", "") for entry, text in entries}
    if not by_text:
        return []
    return [
        by_text[text]
        for text in difflib.get_close_matches(query, list(by_text), n=3, cutoff=0.0)
    ]


def _resolve_app(query: str, catalog: Sequence[_CatalogEntry]) -> _Match:
    """Resolve spoken text in the documented order, or say why it cannot."""
    normalized = _normalize_query(query)
    entries: list[_Hit] = [
        (entry, _normalize_text(entry.get("name", ""))) for entry in catalog
    ]
    entries = [(entry, text) for entry, text in entries if text]
    if not normalized or not entries:
        return _Match(None, _closest_names(normalized, entries), "not_found")
    for wanted in (query, normalized):
        exact = _decide(_entry_hits(entries, wanted))
        if exact is not None:
            return exact
    matchers: tuple[_Matcher, ...] = (
        _exact_hits,
        _prefix_hits,
        _contains_hits,
        _overlap_hits,
    )
    for matcher in matchers:
        match = _decide(matcher(entries, normalized))
        if match is not None:
            return match
    return _Match(None, _closest_names(normalized, entries), "not_found")


def _not_found_message(name: str, candidates: Sequence[str]) -> str:
    if not candidates:
        return f"I could not find an app called {name}."
    return f"I could not find an app called {name}. Closest matches: {', '.join(candidates)}."


def _ambiguous_message(name: str, candidates: Sequence[str]) -> str:
    listed = ", ".join(candidates)
    return f"I found more than one app matching {name}: {listed}. Which one did you mean?"


# ── launching and verification ──────────────────────────────────────────


_WINDOWS_PATH = re.compile(r"^(?:[a-zA-Z]:[\\/]|\\\\)")


def _is_path_like(target: str) -> bool:
    """True for ``C:\\...`` and ``\\\\server\\share`` targets, false for AppIDs.

    Get-StartApps reports a handful of classic apps with a file path instead of
    an AppUserModelID; those must be started as a file, not through AppsFolder.
    """
    return bool(_WINDOWS_PATH.match(target))


def _launch_script(*, target: str, source: str) -> str:
    """The fixed launcher for one catalog target; the target is always a value."""
    if source in {_SOURCE_USER_DATA, _SOURCE_URI, _SOURCE_URL}:
        if source != _SOURCE_USER_DATA or _SHELL_URI.match(target):
            return f"Start-Process {ps_quote(target)}"
    if source == _SOURCE_STORE and not _is_path_like(target):
        shell_target = "shell:AppsFolder\\" + target
        return f"Start-Process {ps_quote(shell_target)}"
    # Start Menu shortcuts, bare .exe paths and path-shaped Store AppIDs are
    # all file paths.
    return f"Start-Process -FilePath {ps_quote(target)}"


class _ProcessSnapshot(set[str]):
    """Image-name set plus optional PID map for same-image relaunch checks."""

    def __init__(self, names: Iterable[str], pids: dict[int, str] | None = None) -> None:
        super().__init__(names)
        self.pids: dict[int, str] = pids or {}


def _running_images() -> _ProcessSnapshot | None:
    """Lower-cased process image names, or ``None`` when unreadable."""
    names: set[str] = set()
    pids: dict[int, str] = {}
    try:
        for proc in psutil.process_iter(["name", "pid"]):
            try:
                info = proc.info
                name = info.get("name")
                pid = info.get("pid")
            except (psutil.NoSuchProcess, psutil.AccessDenied):  # noqa: PERF203
                continue
            if name:
                lowered = str(name).lower()
                names.add(lowered)
                if isinstance(pid, int):
                    pids[pid] = lowered
    except psutil.Error:
        return None
    return _ProcessSnapshot(names, pids)


def _await_new_process(before: set[str], wait_s: float) -> str | None:
    """Poll for a new image name or a new PID of an already-running image."""
    before_pids = getattr(before, "pids", None)
    deadline = time.monotonic() + wait_s
    while True:
        current = _running_images()
        if current is not None:
            new = sorted(current - before)
            if new:
                return new[0]
            if isinstance(before_pids, dict) and before_pids:
                current_pids = getattr(current, "pids", None)
                if isinstance(current_pids, dict):
                    new_pid_names = sorted(
                        {
                            str(name)
                            for pid, name in current_pids.items()
                            if pid not in before_pids
                        }
                    )
                    if new_pid_names:
                        return new_pid_names[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_INTERVAL_S)


def _visible_window_titles() -> list[str]:
    """Titles of visible top-level windows; empty on non-Windows hosts."""
    if not _is_windows():
        return []
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return []
        user32 = windll.user32
        winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
        if winfunctype is None:
            return []
        enum_proc = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        titles: list[str] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value.strip()
                    if title:
                        titles.append(title)
            return True

        user32.EnumWindows(enum_proc(_callback), 0)
    except Exception:  # noqa: BLE001 - window probing is best-effort
        return []
    return titles


def _find_app_window(label: str, target: str) -> str | None:
    """Find a visible window whose title matches the launched app."""
    fragments: set[str] = set()
    cleaned_label = label.strip().lower()
    if len(cleaned_label) >= _MIN_WINDOW_FRAGMENT:
        fragments.add(cleaned_label)
    if "!" not in target:
        base = target.replace("/", "\\").rsplit("\\", 1)[-1].strip().lower()
        for suffix in (".lnk", ".exe", ".url", ".appref-ms", ".com", ".bat", ".cmd"):
            if base.endswith(suffix):
                base = base[: -len(suffix)].strip()
        if len(base) >= _MIN_WINDOW_FRAGMENT:
            fragments.add(base)
    if not fragments:
        return None
    for title in _visible_window_titles():
        lowered = title.lower()
        if any(fragment in lowered for fragment in fragments):
            return title
    return None


def _resolve_executable(name: str) -> str | None:
    """Find an executable on PATH (Windows also tries an implicit .exe)."""
    found = shutil.which(name)
    if found is not None:
        return found
    if _is_windows() and "." not in os.path.basename(name):
        return shutil.which(name + ".exe")
    return None


def _clamp_wait(raw: Any) -> float:
    """Clamp a spoken/model-supplied wait into the schema's 1..15 s window."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_WAIT_S
    return min(MAX_WAIT_S, max(MIN_WAIT_S, value))


def _refusal(name: str, detail: str) -> str:
    tail = detail.strip()[:300] or "no detail"
    return f"Windows refused to start {name}: {tail}"


# ── tools ───────────────────────────────────────────────────────────────


class ListInstalledApps(Tool):
    """Level 1: list what is installed, from the Start Menu and Store app lists."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._list(args)
        except (PowerShellError, OSError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="app_scan_failed",
                message=str(exc),
                verdict="failed",
            )
        except Exception as exc:  # noqa: BLE001 — a tool must return a result, never raise
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="tool_error",
                message=str(exc),
                verdict="failed",
            )

    def _list(self, args: dict[str, Any]) -> ToolResult:
        refresh = bool(args.get("refresh", False))
        catalog, cached = _load_catalog(refresh=refresh)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"apps": catalog, "count": len(catalog), "cached": cached},
            verdict="done",
        )


class LaunchApp(Tool):
    """Level 2: open an installed app by the name the user actually said."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        try:
            return self._start(args)
        except (PowerShellError, OSError) as exc:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="app_scan_failed",
                message=str(exc),
                verdict="failed",
            )
        except Exception as exc:  # noqa: BLE001 — a tool must return a result, never raise
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="tool_error",
                message=str(exc),
                verdict="failed",
            )

    def _start(  # noqa: PLR0911, PLR0912 - explicit branches
        self, args: dict[str, Any]
    ) -> ToolResult:
        raw_name = str(args.get("name", "")).strip()
        if not raw_name:
            return self._fail("invalid_arguments", "an app name is required")
        try:
            classified = _classify_launch_target(raw_name)
        except ValueError as exc:
            return self._fail("invalid_arguments", str(exc))
        alias = _resolve_user_app(raw_name) if classified.kind == "app" else None
        if alias is None:
            try:
                validated = _validate_launch_target(classified)
            except ValueError as exc:
                error_code = (
                    "invalid_arguments" if classified.kind == "app" else "invalid_target"
                )
                return self._fail(error_code, str(exc), {"query": raw_name})
        else:
            # Saved aliases are authoritative names and may contain punctuation
            # that a raw app name cannot; their target is validated below.
            validated = raw_name
        if not _is_windows():
            message = "application launch is currently Windows-only"
            return self._fail("unsupported_platform", message)
        wait_s = _clamp_wait(args.get("wait_s", DEFAULT_WAIT_S))
        name = validated if classified.kind == "app" else raw_name
        if alias is None and classified.kind != "app":
            alias = _resolve_user_app(raw_name)
        if alias is not None:
            try:
                target = _clean_app_target(alias["target"])
            except ValueError as exc:
                return self._fail("invalid_target", str(exc), {"name": alias["name"]})
            entry: _CatalogEntry = {
                "name": alias["name"],
                "target": target,
                "source": _SOURCE_USER_DATA,
            }
            return self._launch(entry, wait_s)
        if classified.kind == "url":
            display = _launch_url_hostname(validated).removeprefix("www.") or validated
            entry = {"name": display, "target": validated, "source": _SOURCE_URL}
            return self._launch(entry, wait_s)
        if classified.kind == "path":
            path_entry: _CatalogEntry = {
                "name": validated,
                "target": validated,
                "source": _SOURCE_PATH,
            }
            return self._launch(path_entry, wait_s)
        if classified.kind == "uri":
            uri_entry: _CatalogEntry = {
                "name": validated,
                "target": validated,
                "source": _SOURCE_URI,
            }
            return self._launch(uri_entry, wait_s)
        catalog_error = ""
        catalog: list[_CatalogEntry] = []
        try:
            catalog, _cached = _load_catalog()
        except (PowerShellError, OSError, subprocess.SubprocessError) as exc:
            catalog_error = str(exc)
        match: _Match
        if catalog:
            match = _resolve_app(name, catalog)
            if match.app is not None:
                return self._launch(match.app, wait_s)
            if match.reason == "ambiguous":
                return self._clarify(name, match)
        else:
            match = _Match(None, [], "not_found")
        executable = _resolve_executable(name)
        if executable is not None:
            return self._launch_executable(name, executable)
        if catalog_error:
            return self._fail(
                "app_scan_failed",
                (
                    f"I could not read the installed-app list to find {name}: {catalog_error}. "
                    "You can also give me the full path to the app."
                ),
                {"query": name},
            )
        return self._clarify(name, match)

    def _launch_executable(self, name: str, executable: str) -> ToolResult:
        try:
            proc = subprocess.Popen(  # noqa: S603 - resolved executable, safe argv
                _executable_command(executable),
                creationflags=0x08000000 if _is_windows() else 0,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return self._fail(
                "launch_failed",
                f"could not start {name}: {exc}",
                {"name": name, "query": name, "executable": executable},
            )
        pid = getattr(proc, "pid", None)
        poll = getattr(proc, "poll", None)
        exit_code = poll() if callable(poll) else None
        base: dict[str, Any] = {
            "name": name,
            "query": name,
            "executable": executable,
            "launched": True,
        }
        if isinstance(exit_code, int) and exit_code != 0:
            return self._fail(
                "launch_failed",
                f"{name} exited immediately with code {exit_code}",
                {**base, "launched": False},
            )
        if isinstance(pid, int):
            base["pid"] = pid
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "verified": True},
            message=f"Launched {name}.",
            verdict="done",
        )

    def _launch(self, app: _CatalogEntry, wait_s: float) -> ToolResult:
        display = app.get("name", "")
        target = app.get("target", "")
        source = app.get("source", "")
        is_user_shell_target = source == _SOURCE_USER_DATA and (
            target.lower().startswith(("http://", "https://", "mailto:"))
            or _SHELL_URI.match(target) is not None
        )
        accepted = source in _SHELL_ACCEPTED_SOURCES or is_user_shell_target
        before = None if accepted else _running_images()
        script = _launch_script(target=target, source=source)
        try:
            completed = run_powershell(script, timeout=LAUNCH_TIMEOUT_S)
        except OSError as exc:
            return self._fail(
                "launch_failed",
                f"could not start {display}: {exc}",
                {"name": display, "target": target, "source": source},
            )
        failure = _powershell_failure_detail(completed)
        if failure is not None:
            return self._fail(
                "launch_failed",
                _refusal(display, failure),
                {"name": display, "target": target, "source": source},
            )
        base: dict[str, Any] = {"name": display, "target": target, "source": source}
        if accepted:
            message = (
                f"Opened {display} in the default browser."
                if source == _SOURCE_URL
                else f"Opened {display}."
            )
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "launched": True, "accepted": True, "verified": False},
                message=message,
                verdict="done",
            )
        process = _await_new_process(before, wait_s) if before is not None else None
        if process is None:
            pids = getattr(before, "pids", None)
            if isinstance(pids, dict) and pids:
                window = _find_app_window(display, target)
                if window is not None:
                    return ToolResult(
                        tool_id=self.definition.id,
                        ok=True,
                        result={**base, "window": window, "verified": True},
                        message=f"Launched {display}.",
                        verdict="done",
                    )
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={**base, "verified": False},
                message=f"Started {display} but could not confirm it opened yet.",
                verdict="unverified",
            )
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={**base, "process": process, "verified": True},
            message=f"Launched {display}.",
            verdict="done",
        )

    def _clarify(self, name: str, match: _Match) -> ToolResult:
        if match.reason == "ambiguous":
            message = _ambiguous_message(name, match.candidates)
            error_code = "app_ambiguous"
        else:
            message = _not_found_message(name, match.candidates)
            error_code = "app_not_found"
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            result={"query": name, "candidates": match.candidates},
            error_code=error_code,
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


# ── registration ────────────────────────────────────────────────────────


def register(registry: ToolRegistry) -> None:
    """Register both tools; another module owns the orchestration wiring."""
    registry.register(
        ListInstalledApps(
            ToolDefinition(
                id="list_installed_apps",
                description=(
                    "List the applications installed on this PC (Start Menu shortcuts and "
                    "Microsoft Store apps). Results are cached for six hours; pass refresh "
                    "to rescan after installing something."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "refresh": {
                            "type": "boolean",
                            "description": "Rescan instead of using the six-hour cache.",
                            "default": False,
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "apps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "target": {"type": "string"},
                                    "source": {"type": "string"},
                                },
                            },
                        },
                        "count": {"type": "integer"},
                        "cached": {"type": "boolean"},
                    },
                },
                risk_level=RiskLevel.LEVEL_1,
                permission_category="apps:read",
                timeout_s=45.0,
            )
        )
    )
    registry.register(
        LaunchApp(
            ToolDefinition(
                id="launch_app",
                description=(
                    "Open an installed application by name ('Photoshop', 'Figma', 'Chrome'), "
                    "a program on PATH, a folder/drive path ('C:\\', 'C:/', 'C:', 'C drive', "
                    "'C:\\Users\\Me'), a shell URI ('ms-settings:') or a web URL. Resolves "
                    "against the dynamic Start Menu/Store/PATH sources and asks instead of "
                    "guessing when unsure."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "Application name, folder/drive path, shell URI or http(s) "
                                "URL as the user said it."
                            ),
                        },
                        "wait_s": {
                            "type": "number",
                            "description": "How long to wait for the new process (1-15 s).",
                            "minimum": 1,
                            "maximum": 15,
                            "default": 4,
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="apps:launch",
                timeout_s=45.0,
            )
        )
    )
