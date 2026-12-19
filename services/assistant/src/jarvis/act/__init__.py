"""Desktop command-script system: models, grammar, safety gate, and execution."""

from __future__ import annotations

from jarvis.act.grammar import (
    ANNOTATION_VERBS,
    MAX_ANNOTATIONS_PER_SCRIPT,
    MAX_SCRIPT_LINES,
    parse_command,
    parse_script,
)
from jarvis.act.models import (
    ACT_MODES,
    ActCommand,
    ActMode,
    ActRunResult,
    Annotation,
    CommandOutcome,
    GateDecision,
    ParsedScript,
    ParseIssue,
    PendingConfirmation,
)

__all__ = [
    "ACT_MODES",
    "ANNOTATION_VERBS",
    "MAX_ANNOTATIONS_PER_SCRIPT",
    "MAX_SCRIPT_LINES",
    "ActCommand",
    "ActMode",
    "ActRunResult",
    "Annotation",
    "CommandOutcome",
    "GateDecision",
    "ParseIssue",
    "ParsedScript",
    "PendingConfirmation",
    "parse_command",
    "parse_script",
]
