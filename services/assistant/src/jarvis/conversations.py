"""Local conversation history (one JSONL file per conversation).

Every completed orchestrator turn appends one JSON object to
``<conversations_dir>/<conversation_id>.jsonl``. This module is the single
read/write entry point for that format: the orchestrator writes through
``append_turn`` and the REST API reads through ``list_conversations`` /
``get_conversation``. Keeping both sides here prevents the on-disk format and
the API view from drifting apart.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvis.config import settings
from jarvis.telemetry.logger import get_logger

logger = get_logger("jarvis.conversations")

# Conversation ids come from the UI (UUIDs) and from existing WS clients
# ("web-turn"). Restrict them to a path-safe alphabet so a crafted id can never
# escape the conversations directory.
_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TITLE_MAX_CHARS = 80
_UNTITLED = "Untitled conversation"


@dataclass(frozen=True)
class ConversationSummary:
    """One row in the Conversations screen list."""

    id: str
    title: str
    updated_at: str
    message_count: int


@dataclass(frozen=True)
class ConversationMessage:
    """A single ordered message rendered from a persisted turn."""

    id: str
    role: str
    text: str
    timestamp: str


@dataclass(frozen=True)
class ConversationDetail:
    """Full history for one conversation."""

    id: str
    title: str
    updated_at: str
    messages: list[ConversationMessage]


def conversations_dir() -> Path:
    """Return the configured conversation-history directory."""
    return Path(settings.conversations_dir).expanduser()


def is_valid_conversation_id(conversation_id: str) -> bool:
    """True when an id is safe to use as a JSONL file name."""
    return bool(_CONVERSATION_ID_RE.fullmatch(conversation_id))


def append_turn(record: dict[str, Any]) -> None:
    """Append one completed turn to its conversation's JSONL file."""
    conversation_id = str(record.get("conversation_id", ""))
    if not is_valid_conversation_id(conversation_id):
        logger.warning(
            "conversation_turn_rejected",
            extra={"conversation_id": conversation_id},
        )
        return
    store_dir = conversations_dir()
    store_dir.mkdir(parents=True, exist_ok=True)
    path = store_dir / f"{conversation_id}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def list_conversations(limit: int = 100) -> list[ConversationSummary]:
    """List persisted conversations, newest activity first."""
    store_dir = conversations_dir()
    try:
        paths = sorted(store_dir.glob("*.jsonl"))
    except OSError:
        return []

    summaries: list[ConversationSummary] = []
    for path in paths:
        conversation_id = path.stem
        if not is_valid_conversation_id(conversation_id):
            continue
        records = _load_records(path)
        if not records:
            continue
        summaries.append(
            ConversationSummary(
                id=conversation_id,
                title=_conversation_title(records),
                updated_at=_updated_at(records),
                message_count=len(_messages(records)),
            )
        )
    summaries.sort(key=lambda summary: summary.updated_at, reverse=True)
    return summaries[: max(1, limit)]


def get_conversation(conversation_id: str) -> ConversationDetail | None:
    """Return one conversation's ordered messages, or None when absent."""
    if not is_valid_conversation_id(conversation_id):
        return None
    path = conversations_dir() / f"{conversation_id}.jsonl"
    if not path.is_file():
        return None
    records = _load_records(path)
    if not records:
        return None
    return ConversationDetail(
        id=conversation_id,
        title=_conversation_title(records),
        updated_at=_updated_at(records),
        messages=_messages(records),
    )


def _load_records(path: Path) -> list[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item: Any = json.loads(stripped)
        except ValueError:
            # A torn final write must not hide the rest of the history.
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def _conversation_title(records: list[dict[str, Any]]) -> str:
    for record in records:
        user_input = record.get("user_input")
        if isinstance(user_input, str):
            compact = " ".join(user_input.split())
            if compact:
                if len(compact) > _TITLE_MAX_CHARS:
                    return compact[: _TITLE_MAX_CHARS - 1] + "…"
                return compact
    return _UNTITLED


def _updated_at(records: list[dict[str, Any]]) -> str:
    stamps: list[str] = []
    for record in records:
        stamp = record.get("completed_at") or record.get("started_at")
        if isinstance(stamp, str) and stamp:
            stamps.append(stamp)
    return max(stamps) if stamps else ""


def _messages(records: list[dict[str, Any]]) -> list[ConversationMessage]:
    messages: list[ConversationMessage] = []
    for index, record in enumerate(records):
        request_id = str(record.get("request_id") or f"turn-{index}")
        started_at = str(record.get("started_at") or "")
        completed_at = str(record.get("completed_at") or "")
        user_input = record.get("user_input")
        if isinstance(user_input, str) and user_input.strip():
            messages.append(
                ConversationMessage(
                    id=f"{request_id}:user",
                    role="user",
                    text=user_input,
                    timestamp=started_at or completed_at,
                )
            )
        final_response = record.get("final_response")
        if isinstance(final_response, str) and final_response.strip():
            messages.append(
                ConversationMessage(
                    id=f"{request_id}:assistant",
                    role="assistant",
                    text=final_response,
                    timestamp=completed_at or started_at,
                )
            )
    return messages
