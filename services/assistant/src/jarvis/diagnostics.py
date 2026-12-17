"""Fast, deterministic self-diagnostics for the JARVIS sidecar.

The doctor checks are intentionally local-only and best-effort: each check
returns a structured status instead of raising, so a broken optional component
never prevents the rest of the report from being produced. Network access is
opt-in via ``include_ollama=True`` and uses a short timeout.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import platform
import shutil
import sys
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

__all__ = ["run_doctor"]

DoctorStatus = Literal["ok", "warn", "fail"]
CheckResult = tuple[DoctorStatus, str, str]

OLLAMA_TIMEOUT_S = 1.5
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
OPTIONAL_DEPENDENCIES: tuple[tuple[str, str], ...] = (
    ("pypdf", "PDF text extraction"),
    ("numpy", "numeric and semantic helpers"),
    ("faster_whisper", "local speech recognition"),
)
# (pip package, import module, purpose) for optional Windows desktop automation.
WINDOWS_OPTIONAL_MODULES: tuple[tuple[str, str, str], ...] = (
    ("pywin32", "win32api", "native Windows API and input helpers"),
    ("uiautomation", "uiautomation", "UI Automation element inspection"),
    ("pyautogui", "pyautogui", "mouse and keyboard automation fallback"),
    ("pyperclip", "pyperclip", "clipboard copy and paste"),
    ("Pillow", "PIL", "screenshot and image helpers"),
    ("pygetwindow", "pygetwindow", "window enumeration helpers"),
    ("comtypes", "comtypes", "COM interop for Windows applications"),
)


def _ok(detail: str) -> CheckResult:
    return ("ok", detail, "")


def _warn(detail: str, fix: str) -> CheckResult:
    return ("warn", detail, fix)


def _fail(detail: str, fix: str) -> CheckResult:
    return ("fail", detail, fix)


def _check_platform() -> CheckResult:
    system = platform.system() or "unknown"
    release = platform.release() or "unknown"
    detail = f"{system} {release} ({sys.platform}, {platform.machine() or 'unknown'})"
    if sys.platform.startswith("win"):
        return _ok(detail)
    return _warn(
        detail,
        "JARVIS desktop automation targets Windows 10/11; other platforms are supported "
        "for diagnostics only.",
    )


def _check_python() -> CheckResult:
    version = sys.version_info
    current = f"{version[0]}.{version[1]}.{version[2]}"
    detail = f"Python {current}"
    if sys.executable:
        detail = f"{detail} ({sys.executable})"
    if (version[0], version[1]) >= (3, 11):
        return _ok(detail)
    return _fail(
        f"{detail} is unsupported; Python 3.11 or newer is required",
        "Install Python 3.11 or newer and recreate the assistant virtual environment.",
    )


def _check_powershell() -> CheckResult:
    found: list[str] = []
    for name in ("powershell", "pwsh"):
        path = shutil.which(name)
        if path:
            found.append(f"{name}={path}")
    if found:
        return _ok("Available: " + ", ".join(found))
    return _warn(
        "Neither powershell nor pwsh was found on PATH",
        "Install Windows PowerShell 5.1 or PowerShell 7 (pwsh) and make sure it is on PATH.",
    )


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:  # noqa: BLE001 - optional dependency probes must not raise
        return False


def _check_optional_dependencies() -> CheckResult:
    installed: list[str] = []
    missing: list[str] = []
    for module_name, _purpose in OPTIONAL_DEPENDENCIES:
        if _module_available(module_name):
            installed.append(module_name)
        else:
            missing.append(module_name)
    if missing:
        installed_text = ", ".join(installed) if installed else "none"
        return _warn(
            f"Installed: {installed_text}; missing: {', '.join(missing)}",
            "Optional extras can be installed with: pip install pypdf numpy faster-whisper",
        )
    return _ok("All optional dependencies present: " + ", ".join(installed))


def _check_windows_optional_dependencies() -> CheckResult:
    installed: list[str] = []
    missing: list[str] = []
    for package_name, module_name, _purpose in WINDOWS_OPTIONAL_MODULES:
        if _module_available(module_name):
            installed.append(package_name)
        else:
            missing.append(package_name)
    if missing:
        installed_text = ", ".join(installed) if installed else "none"
        return _warn(
            f"Installed: {installed_text}; missing: {', '.join(missing)}",
            "Install the optional Windows desktop modules with: "
            f"pip install {' '.join(missing)}",
        )
    return _ok(
        "All optional Windows desktop modules present: " + ", ".join(installed)
    )


def _data_dir() -> Path:
    return Path.home() / ".jarvis"


def _check_data_dir() -> CheckResult:
    data_dir = _data_dir()
    probe = data_dir / f".doctor-{os.getpid()}-{uuid.uuid4().hex}.tmp"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
    except OSError as exc:
        return _fail(
            f"Data directory {data_dir} is not writable: {exc}",
            "Grant your user write access to the JARVIS data directory or fix permissions "
            "on ~/.jarvis.",
        )
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()
    return _ok(f"Data directory {data_dir} is writable")


def _read_userdata_snapshot() -> dict[str, Any]:
    module = importlib.import_module("jarvis.userdata.store")
    factory = module.__dict__.get("get_user_data_store")
    if not callable(factory):
        msg = "get_user_data_store is not defined by jarvis.userdata.store"
        raise TypeError(msg)
    snapshot = factory().snapshot()
    if not isinstance(snapshot, dict):
        msg = "user data snapshot is not a mapping"
        raise TypeError(msg)
    return cast("dict[str, Any]", snapshot)


def _section_count(snapshot: dict[str, Any], key: str) -> int:
    value = snapshot.get(key)
    if isinstance(value, (list, dict)):
        return len(value)
    return 0


def _check_userdata() -> CheckResult:
    try:
        snapshot = _read_userdata_snapshot()
    except Exception as exc:  # noqa: BLE001 - check reports failures instead of raising
        return _fail(
            f"User data store could not be read: {type(exc).__name__}: {exc}",
            "Ensure the assistant backend is complete and ~/.jarvis/userdata.json is "
            "readable and valid JSON.",
        )
    detail = (
        "User data store readable "
        f"({_section_count(snapshot, 'bookmarks')} bookmarks, "
        f"{_section_count(snapshot, 'shortcuts')} shortcuts, "
        f"{_section_count(snapshot, 'apps')} apps)"
    )
    return _ok(detail)


def _read_act_state() -> dict[str, Any]:
    module = importlib.import_module("jarvis.act.service")
    factory = module.__dict__.get("get_act_service")
    if not callable(factory):
        msg = "get_act_service is not defined by jarvis.act.service"
        raise TypeError(msg)
    state = factory().state()
    if not isinstance(state, dict):
        msg = "act service state is not a mapping"
        raise TypeError(msg)
    return cast("dict[str, Any]", state)


def _check_act_service() -> CheckResult:
    try:
        state = _read_act_state()
    except Exception as exc:  # noqa: BLE001 - check reports failures instead of raising
        return _warn(
            f"Act service state is unavailable: {type(exc).__name__}: {exc}",
            "Restart the assistant sidecar or inspect the logs; desktop actions may be "
            "unavailable.",
        )
    mode_value = state.get("mode", "unknown")
    pending = state.get("pending")
    tasks = state.get("tasks")
    notes = state.get("notes")
    task_count = len(tasks) if isinstance(tasks, list) else 0
    note_count = len(notes) if isinstance(notes, list) else 0
    detail = (
        f"mode={mode_value}; pending={'yes' if pending else 'no'}; "
        f"tasks={task_count}; notes={note_count}"
    )
    return _ok(detail)


def _check_environment() -> CheckResult:
    env_url = os.environ.get("JARVIS_OLLAMA_URL", "").strip()
    try:
        from jarvis.config import settings  # noqa: PLC0415 - keep config loading lazy
    except Exception as exc:  # noqa: BLE001 - bad env config must not break doctor
        return _warn(
            f"Configuration could not be loaded: {type(exc).__name__}: {exc}",
            "Check JARVIS_ environment variables and the .env file for invalid values.",
        )
    parts = [
        f"engine={settings.engine}",
        f"stt={settings.stt_provider}",
        f"tts={settings.tts_provider}",
    ]
    if env_url:
        parts.append(f"JARVIS_OLLAMA_URL={env_url}")
        parsed = urllib.parse.urlparse(env_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return _warn(
                "; ".join(parts),
                "Set JARVIS_OLLAMA_URL to a full http:// or https:// URL such as "
                f"{DEFAULT_OLLAMA_URL}.",
            )
    else:
        parts.append(f"ollama={settings.ollama_base_url}")
    return _ok("; ".join(parts))


def _ollama_base_url() -> str:
    configured = os.environ.get("JARVIS_OLLAMA_URL", "").strip()
    return (configured or DEFAULT_OLLAMA_URL).rstrip("/")


def _check_ollama() -> CheckResult:
    base = _ollama_base_url()
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return _warn(
            f"Invalid Ollama URL: {base!r}",
            "Set JARVIS_OLLAMA_URL to a full http:// or https:// URL.",
        )
    url = f"{base}/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=OLLAMA_TIMEOUT_S) as response:  # noqa: S310
            payload: Any = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - optional Ollama probe must not raise
        return _warn(
            f"Ollama is not reachable at {url}: {type(exc).__name__}: {exc}",
            "Start Ollama or point JARVIS_OLLAMA_URL at a running instance; Ollama is "
            "optional.",
        )
    models = payload.get("models") if isinstance(payload, dict) else None
    count = len(models) if isinstance(models, list) else 0
    if count:
        return _ok(f"Ollama reachable at {url} ({count} model(s) available)")
    return _warn(
        f"Ollama reachable at {url} but no models were reported",
        "Pull a model with 'ollama pull <model>' or check the Ollama server.",
    )


def _safe_check(
    check_id: str,
    label: str,
    runner: Callable[[], CheckResult],
    *,
    error_status: DoctorStatus = "fail",
) -> dict[str, Any]:
    try:
        status, detail, fix = runner()
    except Exception as exc:  # noqa: BLE001 - doctor must never raise
        status = error_status
        detail = f"Check raised {type(exc).__name__}: {exc}"
        fix = "Inspect the assistant logs and report this diagnostic failure."
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "detail": detail,
        "fix": fix,
    }


def run_doctor(*, include_ollama: bool = False) -> dict[str, Any]:
    """Run local diagnostics and return a JSON-serializable report.

    ``healthy`` is true when no check has status ``fail``; ``warn`` statuses
    indicate optional or degraded capabilities. The Ollama probe is skipped
    entirely unless ``include_ollama`` is true.
    """

    checks: list[dict[str, Any]] = [
        _safe_check("platform", "Platform", _check_platform),
        _safe_check("python", "Python version", _check_python),
        _safe_check("powershell", "PowerShell", _check_powershell),
        _safe_check(
            "optional_dependencies",
            "Optional dependencies",
            _check_optional_dependencies,
            error_status="warn",
        ),
        _safe_check(
            "windows_optional_dependencies",
            "Windows optional dependencies",
            _check_windows_optional_dependencies,
            error_status="warn",
        ),
        _safe_check("data_dir", "Data directory", _check_data_dir),
        _safe_check("userdata", "User data store", _check_userdata),
        _safe_check(
            "act_service",
            "Act service",
            _check_act_service,
            error_status="warn",
        ),
        _safe_check(
            "environment",
            "Environment configuration",
            _check_environment,
            error_status="warn",
        ),
    ]
    if include_ollama:
        checks.append(
            _safe_check("ollama", "Ollama", _check_ollama, error_status="warn")
        )
    healthy = all(check["status"] != "fail" for check in checks)
    return {
        "healthy": healthy,
        "checks": checks,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "platform": f"{sys.platform}/{platform.system()}",
    }
