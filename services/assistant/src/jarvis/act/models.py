"""Shared data models for the desktop command-script system."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

ActMode = Literal["dry_run", "background", "drive", "guide"]
ACT_MODES: tuple[ActMode, ...] = ("dry_run", "background", "drive", "guide")

GateVerdict = Literal["allow", "confirm", "deny"]
GateRisk = Literal["low", "medium", "high"]


@dataclass(slots=True)
class ActCommand:
    """A single parsed command line."""

    line: int
    verb: str
    raw: str
    args: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "verb": self.verb,
            "raw": self.raw,
            "args": dict(self.args),
        }


@dataclass(slots=True)
class ParseIssue:
    """A problem found while parsing a script line."""

    line: int
    raw: str
    error: str

    def to_dict(self) -> dict[str, Any]:
        return {"line": self.line, "raw": self.raw, "error": self.error}


@dataclass(slots=True)
class ParsedScript:
    """Result of parsing script text into commands and issues."""

    commands: list[ActCommand]
    issues: list[ParseIssue]

    def to_dict(self) -> dict[str, Any]:
        return {
            "commands": [command.to_dict() for command in self.commands],
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass(slots=True)
class GateDecision:
    """Safety gate verdict for a command."""

    verdict: GateVerdict
    risk: GateRisk
    reason: str
    category: str = "action"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "risk": self.risk,
            "reason": self.reason,
            "category": self.category,
        }


@dataclass(slots=True)
class Annotation:
    """A visual overlay item drawn on screen."""

    kind: str
    x: float | None = None
    y: float | None = None
    w: float | None = None
    h: float | None = None
    x2: float | None = None
    y2: float | None = None
    r: float | None = None
    text: str = ""
    color: str = "accent"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "x2": self.x2,
            "y2": self.y2,
            "r": self.r,
            "text": self.text,
            "color": self.color,
        }


@dataclass(slots=True)
class CommandOutcome:
    """The execution outcome for one command."""

    line: int
    raw: str
    verb: str
    status: str
    message: str = ""
    annotation: Annotation | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "raw": self.raw,
            "verb": self.verb,
            "status": self.status,
            "message": self.message,
            "annotation": self.annotation.to_dict() if self.annotation is not None else None,
            "data": dict(self.data),
        }


@dataclass(slots=True)
class PendingConfirmation:
    """A confirmation request awaiting user approval."""

    id: str
    command_line: int
    command_raw: str
    reason: str
    expires_at: float
    ttl_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "command_line": self.command_line,
            "command_raw": self.command_raw,
            "reason": self.reason,
            "expires_at": self.expires_at,
            "ttl_s": self.ttl_s,
        }

    def remaining_ms(self, now: float | None = None) -> int:
        now_ts = time.time() if now is None else now
        remaining = (self.expires_at - now_ts) * 1000.0
        if remaining <= 0.0:
            return 0
        return int(remaining)


@dataclass(slots=True)
class ActRunResult:
    """Aggregate result of running an action script."""

    ok: bool
    mode: ActMode
    outcomes: list[CommandOutcome]
    annotations: list[Annotation]
    pending: PendingConfirmation | None = None
    spoken: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    done: str | None = None
    telemetry: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "annotations": [annotation.to_dict() for annotation in self.annotations],
            "pending": self.pending.to_dict() if self.pending is not None else None,
            "spoken": list(self.spoken),
            "notes": list(self.notes),
            "done": self.done,
            "telemetry": dict(self.telemetry),
        }
