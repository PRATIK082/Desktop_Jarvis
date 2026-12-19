"""Six-clock latency telemetry stored as an append-only JSONL file.

Each turn/action records six component clocks (observation, transport,
inference, dispatch, app response, feedback) whose sum is ``total_ms``.
Writes and reads are best-effort: missing files, corrupt lines and IO errors
never raise to callers.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = ["ClockEntry", "SixClockRecorder", "read_clocks", "record_clock"]

# Serializes appends and reads across every recorder instance in this process
# so concurrent writers cannot interleave partial JSONL lines.
_IO_LOCK = threading.RLock()


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _as_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _as_detail(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    return {}


@dataclass
class ClockEntry:
    timestamp: str
    observation_ms: float
    transport_ms: float
    inference_ms: float
    dispatch_ms: float
    app_response_ms: float
    feedback_ms: float
    total_ms: float
    turn_id: str | None = None
    mode: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.total_ms = (
            self.observation_ms
            + self.transport_ms
            + self.inference_ms
            + self.dispatch_ms
            + self.app_response_ms
            + self.feedback_ms
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "observation_ms": self.observation_ms,
            "transport_ms": self.transport_ms,
            "inference_ms": self.inference_ms,
            "dispatch_ms": self.dispatch_ms,
            "app_response_ms": self.app_response_ms,
            "feedback_ms": self.feedback_ms,
            "total_ms": self.total_ms,
            "turn_id": self.turn_id,
            "mode": self.mode,
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClockEntry:
        raw_timestamp = data.get("timestamp")
        timestamp = (
            raw_timestamp
            if isinstance(raw_timestamp, str) and raw_timestamp.strip()
            else _iso_now()
        )
        return cls(
            timestamp=timestamp,
            observation_ms=_as_float(data.get("observation_ms")),
            transport_ms=_as_float(data.get("transport_ms")),
            inference_ms=_as_float(data.get("inference_ms")),
            dispatch_ms=_as_float(data.get("dispatch_ms")),
            app_response_ms=_as_float(data.get("app_response_ms")),
            feedback_ms=_as_float(data.get("feedback_ms")),
            total_ms=0.0,
            turn_id=_optional_str(data.get("turn_id")),
            mode=_optional_str(data.get("mode")),
            detail=_as_detail(data.get("detail")),
        )


def _default_path() -> Path:
    env_path = os.environ.get("JARVIS_CLOCK_LOG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".jarvis" / "telemetry" / "clocks.jsonl"


def _parse_entry_line(raw_line: str) -> dict[str, Any] | None:
    stripped = raw_line.strip()
    if not stripped:
        return None
    try:
        data = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return ClockEntry.from_dict(data).to_dict()


class SixClockRecorder:
    """Append and read six-clock entries from a local JSONL log."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is not None and str(path).strip():
            self.path = Path(path).expanduser()
        else:
            self.path = _default_path()

    def record(  # noqa: PLR0913
        self,
        *,
        observation_ms: float = 0.0,
        transport_ms: float = 0.0,
        inference_ms: float = 0.0,
        dispatch_ms: float = 0.0,
        app_response_ms: float = 0.0,
        feedback_ms: float = 0.0,
        turn_id: str | None = None,
        mode: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> ClockEntry:
        entry = ClockEntry(
            timestamp=_iso_now(),
            observation_ms=float(observation_ms),
            transport_ms=float(transport_ms),
            inference_ms=float(inference_ms),
            dispatch_ms=float(dispatch_ms),
            app_response_ms=float(app_response_ms),
            feedback_ms=float(feedback_ms),
            total_ms=0.0,
            turn_id=turn_id,
            mode=mode,
            detail=dict(detail) if detail is not None else {},
        )
        return self.record_entry(entry)

    def record_entry(self, entry: ClockEntry | Mapping[str, Any]) -> ClockEntry:
        if isinstance(entry, ClockEntry):
            normalized = entry
        else:
            normalized = ClockEntry.from_dict(entry)
        self._append(normalized)
        return normalized

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to ``limit`` entries, oldest first among the newest ones."""
        if limit <= 0:
            return []
        entries: deque[dict[str, Any]] = deque(maxlen=limit)
        try:
            with _IO_LOCK, self.path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    parsed = _parse_entry_line(raw_line)
                    if parsed is not None:
                        entries.append(parsed)
        except OSError:
            return []
        return list(entries)

    def _append(self, entry: ClockEntry) -> None:
        try:
            line = (
                json.dumps(
                    entry.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                )
                + "\n"
            )
        except (TypeError, ValueError):
            return
        with _IO_LOCK:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line)
            except OSError:
                return


def record_clock(  # noqa: PLR0913
    *,
    observation_ms: float = 0.0,
    transport_ms: float = 0.0,
    inference_ms: float = 0.0,
    dispatch_ms: float = 0.0,
    app_response_ms: float = 0.0,
    feedback_ms: float = 0.0,
    turn_id: str | None = None,
    mode: str | None = None,
    detail: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> ClockEntry:
    """Record one entry using a short-lived recorder."""
    return SixClockRecorder(path).record(
        observation_ms=observation_ms,
        transport_ms=transport_ms,
        inference_ms=inference_ms,
        dispatch_ms=dispatch_ms,
        app_response_ms=app_response_ms,
        feedback_ms=feedback_ms,
        turn_id=turn_id,
        mode=mode,
        detail=detail,
    )


def read_clocks(
    limit: int = 50,
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read the most recent clock entries, oldest first."""
    return SixClockRecorder(path).recent(limit)
