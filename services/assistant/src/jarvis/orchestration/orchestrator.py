"""Deterministic orchestration loop (Agent.md §9).

Maximum flow:
  1. Accept normalized user input.
  2. Classify request (knowledge/conversation, memory, document retrieval,
     local action, scheduled action, unsupported or unsafe).
  3. Retrieve relevant local context.
  4. Request conversational response OR structured tool proposal.
  5. Validate proposal.
  6. Run policy evaluation.
  7. If required, show approval card (await user decision).
  8. Execute one approved action.
  9. Return structured result to the model.
 10. Produce final user-facing response.
 11. Persist the turn and audit metadata.
 12. Stop.

- Configurable max tool iterations (default 3).
- Loop prevention by hashing recent tool calls.
- No self-modification, permission escalation, or creation of new tools at
  runtime.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jarvis.config import settings
from jarvis.conversations import append_turn, get_conversation
from jarvis.orchestration.control import parse_control_intent
from jarvis.orchestration.events import (
    ActStateEvent,
    AssistantErrorEvent,
    AssistantEvent,
    LatencyMetricEvent,
    SessionEvent,
    StateTransitionEvent,
    StreamChunkEvent,
    ToolProposalEvent,
    ToolResultEvent,
    TranscriptEvent,
)
from jarvis.orchestration.humanize import (
    format_spoken_datetime,
    is_confirmation_question,
    is_confirmation_utterance,
    strip_model_artifacts,
)
from jarvis.orchestration.proposal_recovery import recover_proposal
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.providers.base import LLMProvider
from jarvis.providers.safety import LLMProviderError, sanitize_untrusted_output
from jarvis.state import AWAITING_APPROVAL, EXECUTING, IDLE, THINKING
from jarvis.telemetry.logger import get_logger, log_event
from jarvis.tools.registry import (
    ToolDefinition,
    ToolRegistry,
    ToolResult,
)

logger = get_logger("jarvis.orchestration")

# JSON schema the model must use for structured tool proposals.
TOOL_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tool_id": {
                        "type": "string",
                        "description": (
                            "Exact id of a tool from the available tools list "
                            "for this turn."
                        ),
                    },
                    "arguments": {"type": "object"},
                },
                "required": ["tool_id", "arguments"],
                "additionalProperties": False,
            },
        },
        "text": {"type": "string"},
    },
    "required": ["tool_calls", "text"],
    "additionalProperties": False,
}

# Request categories (Agent.md §9 step 2).
CATEGORY_CONVERSATION = "conversation"
CATEGORY_KNOWLEDGE = "knowledge"
CATEGORY_MEMORY = "memory"
CATEGORY_DOCUMENT = "document_retrieval"
CATEGORY_LOCAL_ACTION = "local_action"
CATEGORY_SCHEDULED = "scheduled_action"
CATEGORY_UNSUPPORTED = "unsupported_or_unsafe"

DEFAULT_MAX_TOOL_ITERATIONS = 3
# Bounds keep a stalled local model from tying up the next voice turn.
TOOL_PROPOSAL_TIMEOUT_S = 8.0
# Bound the wait for the *first* token separately: the startup warm-up makes a
# cold 60-120 s load a startup concern, so a live turn that has emitted nothing
# after 5 s is treated as stalled and cancelled with a spoken notice.
FIRST_TOKEN_TIMEOUT_S = 5.0
# Once tokens are flowing, allow a generous per-token window for slower models.
TOKEN_TIMEOUT_S = 120.0
# The scratchpad retry is a last resort, so it gets a short bound: a second
# stall is worse than an honest apology.
RETRY_ANSWER_TIMEOUT_S = 5.0

# Model families that cannot hold a plain text conversation. Embeddings are
# obvious; audio/omni/vision models (lfm3-audio, lfm3-omni, *-vl) answer with
# scratchpad text or garbage, so they must never be auto-picked for chat.
# They remain usable for STT (settings.ollama_audio_model).
_NON_CHAT_MODEL_HINTS = ("embed", "bge", "audio", "omni", "vl-", "-vl")


def is_chat_capable_model(name: str) -> bool:
    """True when a model name looks like a text chat model, not audio/vision."""
    lowered = name.lower()
    return not any(hint in lowered for hint in _NON_CHAT_MODEL_HINTS)


# Small local models leak their own planning into the `text` field of a
# structured proposal ("No tool call is needed. The user's request is to ..."),
# echo the verdict back as a one-word answer ("unverified"), or repeat the same
# sentence three times. None of that may ever reach the user.
_PLANNING_SENTENCE = re.compile(
    r"^(?:no tool call is needed|the user'?s request is|therefore,? ?no tool call"
    r"|i (?:will|should|need to|am going to|'m going to)\b"
    r"|let me (?:check|see|think)|asks? for clarification"
    r"|based on the (?:user'?s )?request|i am checking|i'?ll check"
    r"|nothing (?:needs|is) to be done|no action is (?:needed|required)"
    r"|which is a general instruction"
    # Reasoning traces: the model narrating its own plan instead of answering
    # ("I need to retry the request to hear the user. The conversation shows
    # that the user is asking if I can hear them."). These were spoken aloud
    # verbatim, so they are treated as scratchpad like any other planning.
    r"|the conversation (?:shows|indicates|suggests)"
    r"|the user is (?:asking|requesting|saying)"
    r"|i should (?:now|first|instead)"
    r"|i can see the user)\b",
    re.IGNORECASE,
)
# A tool verdict is not an answer; these words alone mean the model echoed it.
_BARE_VERDICTS = frozenset({"done", "unverified", "failed", "ask", "started"})
# Three identical sentences means the model is looping, not answering.
_MAX_SENTENCE_REPEATS = 3
# A model that cannot reach a tool sometimes writes the call out as text
# instead ("```json { "verdict": "started" } ```" or
# '{"action": "get_top_news", "args": {...}}'), and the speaker read that
# JSON aloud. Any object shaped like a tool call means the whole message is a
# failed attempt rather than an answer.
_PSEUDO_TOOL_JSON = re.compile(
    r"\{\s*[\"'](?:verdict|tool_calls?|tool_call|tool_id|tool|args|arguments"
    r"|action|script|parameters)[\"']\s*:"
    r"|\{\s*[\"']name[\"']\s*:\s*[\"']"
    r"(?:act|demo|open|launch|close|read|write|list|get|set|create|delete|move"
    r"|copy|find|search|click|type|press|run|play|focus|arrange|toggle"
    r"|editor|office|user_data|web|browse|grant|lock|sleep|battery)"
    r"[a-z0-9_]*[\"']\s*\}",
    re.IGNORECASE,
)
_FENCED_BLOCK = re.compile(
    r"(?:```.*?(?:```|$)|~~~.*?(?:~~~|$))",
    re.DOTALL,
)
_FALLBACK_APOLOGY = "Sorry, I didn't catch that. Could you say it again?"
_JSON_STREAM_HOLD_MAX_CHARS = 4000
_FENCE_LEN = 3


_TOOL_WRAPPER_HINT = re.compile(
    r"\(\s*['\"]?tool_calls\b|\{\s*['\"]?tool_calls['\"]?\s*[:=]|\btool_calls\s*=",
    re.IGNORECASE,
)


def _contains_tool_json(text: str) -> bool:
    """True when text contains a raw JSON object shaped like a tool call."""
    return bool(_PSEUDO_TOOL_JSON.search(text or "") or _TOOL_WRAPPER_HINT.search(text or ""))


def _has_model_artifacts(text: str) -> bool:
    """True when text carries leaked tool-call wrapper syntax."""
    if not text:
        return False
    if _contains_tool_json(text):
        return True
    try:
        stripped = strip_model_artifacts(text)
    except Exception:  # noqa: BLE001 - artifact cleanup must never break speech
        return False
    normalized_text = re.sub(r"\s+", " ", text).strip()
    normalized_stripped = re.sub(r"\s+", " ", stripped).strip()
    return normalized_stripped != normalized_text


def _contains_code_fence(text: str) -> bool:
    """True when text contains a markdown code fence."""
    value = text or ""
    return "```" in value or "~~~" in value


def _json_prefix_end(text: str) -> int:
    """Return the index after a balanced leading JSON object/array, else -1."""
    if not text or text[0] not in "{[":
        return -1
    stack: list[str] = []
    in_string = False
    escaped = False
    quote = ""
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                in_string = False
            continue
        if char in "\"'":
            in_string = True
            quote = char
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in "}]":
            if not stack or stack[-1] != char:
                return -1
            stack.pop()
            if not stack:
                return index + 1
    return -1


def _json_prefix_complete(text: str) -> bool:
    """True once a leading JSON object/array has balanced delimiters."""
    return _json_prefix_end(text) > 0


def _should_hold_stream_prefix(text: str) -> bool:  # noqa: PLR0911
    """Hold a streamed opening that may be a JSON tool call or code fence."""
    stripped = text.lstrip()
    if not stripped:
        return True
    if _should_hold_artifact_opening(stripped):
        return True
    if stripped.startswith(("```", "~~~")):
        fence = stripped[:3]
        if stripped.find(fence, 3) >= 0:
            return False
        return len(stripped) < _JSON_STREAM_HOLD_MAX_CHARS
    if stripped.startswith(("{", "[")):
        if _json_prefix_complete(stripped):
            return False
        return len(stripped) < _JSON_STREAM_HOLD_MAX_CHARS
    return False


_PAREN_ARTIFACT_START = re.compile(r"\(\s*['\"]?tool_calls\b", re.IGNORECASE)


def _paren_prefix_end(text: str) -> int:
    """Return the index after a balanced parenthesized artifact, else -1."""
    if not text:
        return -1
    depth = 0
    in_string = False
    escaped = False
    quote = ""
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                in_string = False
            continue
        if char in "\"'":
            in_string = True
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and index > 0:
                return index + 1
    return -1


def _should_hold_artifact_opening(text: str) -> bool:
    """Hold an opening that may be a leaked ``(tool_calls=...)`` wrapper."""
    stripped = (text or "").lstrip()
    if not stripped:
        return True
    lowered = stripped.lower()
    marker = "(tool_calls"
    if marker.startswith(lowered):
        return True
    if _PAREN_ARTIFACT_START.match(stripped) and _paren_prefix_end(stripped) < 0:
        return len(stripped) < _JSON_STREAM_HOLD_MAX_CHARS
    return False


def _next_stream_block(  # noqa: PLR0911, PLR0912 - small stream scanner
    text: str, *, final: bool
) -> tuple[int, str] | None:
    """Find the next fence or potential JSON/artifact block in streamed text."""
    length = len(text)
    for index, char in enumerate(text):
        if text.startswith("```", index) or text.startswith("~~~", index):
            return index, "fence"
        if char == "(":
            if _PAREN_ARTIFACT_START.match(text, index):
                return index, "artifact"
            if not final and "(tool_calls".startswith(text[index:].lower()):
                return index, "hold"
        if char not in "{[":
            continue
        if index == length - 1:
            if not final:
                return index, "hold"
            continue
        probe = index + 1
        while probe < length and text[probe].isspace():
            probe += 1
        if probe >= length:
            if not final:
                return index, "hold"
            continue
        if text[probe] in "\"'":
            return index, "json"
        if text[probe] in "{[":
            return index, "json"
    if not final:
        run_start = length
        while run_start > 0 and text[run_start - 1] in "`~":
            run_start -= 1
        if 0 < length - run_start < _FENCE_LEN:
            return run_start, "hold"
    return None


class _StreamingSpeechSanitizer:  # noqa: PLR0912 - incremental block state machine
    """Incrementally drop tool JSON and tool-shaped fences from a live stream.

    Normal prose is released as soon as it is safe. Fence markers and JSON
    object/array prefixes are held until the block resolves; ordinary code
    fences are preserved, while tool-shaped JSON blocks are suppressed.
    """

    def __init__(self) -> None:
        self._pending = ""
        self._mode = "text"
        self._fence_char = ""
        self._max_hold = _JSON_STREAM_HOLD_MAX_CHARS

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        self._pending += delta
        return self._drain(final=False)

    def flush(self) -> str:
        return self._drain(final=True)

    @staticmethod
    def _emit_resolved_block(out: list[str], block: str) -> None:
        """Emit an ordinary block, or only the inner text of a tool artifact."""
        if not block:
            return
        if not _contains_tool_json(block):
            out.append(block)
            return
        try:
            extracted = strip_model_artifacts(block).strip()
        except Exception:  # noqa: BLE001 - cleanup must never break streaming
            extracted = ""
        if extracted:
            out.append(extracted)

    def _drain(self, *, final: bool) -> str:  # noqa: PLR0912, PLR0915
        out: list[str] = []
        while True:
            if self._mode == "fence":
                marker = self._fence_char * 3
                close = self._pending.find(marker, 3)
                if close >= 0:
                    end = close + 3
                    block = self._pending[:end]
                    self._pending = self._pending[end:]
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                if final or len(self._pending) >= self._max_hold:
                    block = self._pending
                    self._pending = ""
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                break
            if self._mode == "json":
                end = _json_prefix_end(self._pending)
                if end > 0:
                    block = self._pending[:end]
                    self._pending = self._pending[end:]
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                if final or len(self._pending) >= self._max_hold:
                    block = self._pending
                    self._pending = ""
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                break
            if self._mode == "artifact":
                end = _paren_prefix_end(self._pending)
                if end > 0:
                    block = self._pending[:end]
                    self._pending = self._pending[end:]
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                if final or len(self._pending) >= self._max_hold:
                    block = self._pending
                    self._pending = ""
                    self._mode = "text"
                    self._emit_resolved_block(out, block)
                    continue
                break
            if not self._pending:
                break
            found = _next_stream_block(self._pending, final=final)
            if found is None:
                out.append(self._pending)
                self._pending = ""
                break
            index, kind = found
            if index > 0:
                out.append(self._pending[:index])
                self._pending = self._pending[index:]
            if kind == "hold":
                if final:
                    out.append(self._pending)
                    self._pending = ""
                break
            if kind == "fence":
                self._fence_char = self._pending[0]
                self._mode = "fence"
                continue
            if kind == "artifact":
                self._mode = "artifact"
                continue
            self._mode = "json"
        return "".join(out)


def _sentence_fingerprints(sentences: list[str]) -> list[str]:
    """Lowercase, punctuation-free forms used to spot verbatim repetition."""
    return [re.sub(r"[^a-z0-9 ]", "", sentence.lower()).strip() for sentence in sentences]


def _repeats_verbatim(sentences: list[str]) -> bool:
    """True when one sentence appears `_MAX_SENTENCE_REPEATS` times or more."""
    if not sentences:
        return False
    return Counter(_sentence_fingerprints(sentences)).most_common(1)[0][1] >= _MAX_SENTENCE_REPEATS


def _is_repetition_loop(text: str) -> bool:
    """True when text has collapsed into one sentence repeated over and over.

    Used on already-released output as well, because a small model can answer
    the first sentence normally and then fall into a loop mid-reply.
    """
    sentences = [s.strip() for s in re.findall(r"[^.!?]+[.!?]*", text or "") if s.strip()]
    return _repeats_verbatim(sentences)


def _plain_retry_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a minimal prompt for one last attempt at a real answer.

    The full system prompt carries a long tool-rule list. A 3B model sometimes
    answers it with pure scratchpad, so a bare prompt gives it a second, cheap
    chance to say something rather than the caller apologising.
    """
    last_user = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            last_user = content if isinstance(content, str) else ""
            break
    if not last_user.strip():
        return []
    return [
        {"role": "system", "content": "Answer the user in one short spoken sentence."},
        {"role": "user", "content": last_user},
    ]


def clean_spoken_text(text: str) -> str:  # noqa: PLR0911, PLR0912 - early exits are the policy
    """Strip leaked model planning/repetition from a user-facing answer.

    Returns an empty string when nothing legitimate survives, so the caller
    can fall back to a real streamed answer instead of showing scratchpad.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    # Models leak Python-repr style tool wrappers such as
    # ``(tool_calls=[],"text":"...")`` and ``{'tool_calls': [], 'text': '...'}``.
    # Extract any inner natural sentence first; never speak wrapper syntax.
    try:
        cleaned = strip_model_artifacts(raw).strip()
    except Exception:  # noqa: BLE001 - artifact cleanup must never break speech
        cleaned = raw
    if not cleaned:
        return ""
    if _contains_tool_json(cleaned):
        # The model described a tool call instead of making one; the sentence
        # around it is narration, so nothing here may be spoken.
        return ""
    # Preserve ordinary code fences verbatim while cleaning the prose around
    # them. Only tool-shaped JSON blocks are rejected above.
    fences: list[str] = []

    def _mask_fence(match: re.Match[str]) -> str:
        fences.append(match.group(0))
        return f"\x00JARVIS_CODE_{len(fences) - 1}\x00"

    cleaned = _FENCED_BLOCK.sub(_mask_fence, cleaned).strip()
    if not cleaned:
        return ""
    if _contains_tool_json(cleaned):
        return ""
    if cleaned.strip(" .!\"'").lower() in _BARE_VERDICTS:
        return ""
    # Split on sentence boundaries but keep the terminators.
    sentences = re.findall(r"[^.!?]+[.!?]*", cleaned)
    stripped_sentences = [s.strip() for s in sentences if s.strip()]
    if not stripped_sentences:
        return ""
    # A model that repeats one sentence three or more times is looping, not
    # answering: the reply is degenerate however readable the words look.
    if _repeats_verbatim(stripped_sentences):
        return ""
    # A reply that OPENS with planning is scratchpad end to end: the rest is
    # elaboration of the same reasoning, never a real answer.
    if _PLANNING_SENTENCE.match(stripped_sentences[0].lstrip("\"'“”")):
        return ""
    kept: list[str] = []
    seen: set[str] = set()
    for stripped in stripped_sentences:
        if _PLANNING_SENTENCE.match(stripped.lstrip("\"'“”")):
            continue
        fingerprint = re.sub(r"[^a-z0-9 ]", "", stripped.lower()).strip()
        if not fingerprint or fingerprint in seen:
            continue  # drop the verbatim repeats small models emit
        seen.add(fingerprint)
        kept.append(stripped)
    result = " ".join(kept).strip()
    if fences:
        result = re.sub(
            r"\x00JARVIS_CODE_(\d+)\x00",
            lambda match: fences[int(match.group(1))],
            result,
        )
    try:
        result = strip_model_artifacts(result).strip()
    except Exception:  # noqa: BLE001 - artifact cleanup must never break speech
        result = result.strip()
    if _TOOL_WRAPPER_HINT.search(result) or _contains_tool_json(result):
        return ""
    if result.strip(" .!\"'").lower() in _BARE_VERDICTS:
        return ""
    return result


def honest_tool_reply(tool_id: str, verdict: str, message: str | None) -> str:
    """Deterministic answer for a tool that did not demonstrably succeed.

    A small model asked to rephrase an unconfirmed verdict tends to answer
    with just the word "unverified", so state it plainly ourselves.
    """
    detail = _humanize_tool_message(message)
    if verdict == "unverified":
        base = "I sent that request but could not confirm it worked"
    elif verdict == "ask":
        base = "I have not done that yet — it needs your approval"
    elif verdict == "started":
        base = "That has started; I will know the outcome shortly"
    else:
        base = "That did not work"
    return f"{base}: {detail}" if detail else f"{base}."


_GENERIC_SUCCESS_MESSAGES = frozenset(
    {
        "",
        "done",
        "all done",
        "ok",
        "okay",
        "success",
        "successful",
        "completed",
        "complete",
        "finished",
        "operation completed",
        "task completed",
        "action completed",
        "completed successfully",
        "successfully completed",
    }
)


def _is_generic_success_message(message: str | None) -> bool:
    """True when a tool message carries no useful detail of its own."""
    if message is None:
        return True
    stripped = re.sub(r"[\s.!]+$", "", str(message).strip().lower())
    return stripped in _GENERIC_SUCCESS_MESSAGES


def _first_result_text(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            cleaned = " ".join(value.split())
            if cleaned:
                return cleaned
    return ""


def _result_titles(items: list[Any]) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    for item in items:
        title = ""
        if isinstance(item, str):
            title = " ".join(item.split())
        elif isinstance(item, dict):
            for key in ("title", "headline", "name", "text"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    title = " ".join(value.split())
                    break
        if title and title not in seen:
            seen.add(title)
            titles.append(title)
    return titles


_OPENING_TOOL_IDS = frozenset(
    {
        "open_application",
        "launch_app",
        "open_url",
        "browse_to",
        "browser_control",
        "open_web_browser",
        "open_in_editor",
        "open_folder",
        "editor_control",
    }
)


def _summarize_tool_result(result: ToolResult) -> str:  # noqa: PLR0911, PLR0912, PLR0915
    """Build a useful spoken sentence from a structured tool result."""
    data = result.result if isinstance(result.result, dict) else {}
    if not data:
        return ""
    if result.tool_id == "get_current_datetime":
        raw = str(data.get("local_iso") or data.get("utc_iso") or "").strip()
        if raw:
            try:
                datetime.fromisoformat(raw)
            except ValueError:
                return ""
            return format_spoken_datetime(raw)
        return ""
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raw_items = data.get("results") if isinstance(data.get("results"), list) else None
    if raw_items is not None:
        titles = _result_titles(raw_items)
        if titles:
            raw_count = data.get("count")
            count = raw_count if isinstance(raw_count, int) and raw_count > 0 else len(titles)
            query = _first_result_text(data, ("query", "topic"))
            if result.tool_id == "get_top_news":
                lead = f"Here are the top {count} headlines"
                lead += f" about {query}" if query else ""
            else:
                lead = f"I found {count} results"
                lead += f" for {query}" if query else ""
            shown = titles[:5]
            body = "; ".join(shown)
            hidden = count - len(shown)
            if hidden > 0:
                body += f"; and {hidden} more"
            return f"{lead}: {body}."
        if result.tool_id == "get_top_news":
            query = _first_result_text(data, ("query", "topic"))
            if query:
                return f"I could not find any headlines about {query}."
            return "I could not find any headlines."
        return "I found no results."
    annotations = data.get("annotations")
    if isinstance(annotations, list) and annotations:
        labels: list[str] = []
        for annotation in annotations:
            if isinstance(annotation, str):
                label = " ".join(annotation.split())
            elif isinstance(annotation, dict):
                label = _first_result_text(annotation, ("text", "label", "kind"))
            else:
                label = ""
            if label and label not in labels:
                labels.append(label)
        count = len(annotations)
        noun = "annotation" if count == 1 else "annotations"
        if labels:
            return f"Added {count} {noun}: " + "; ".join(labels[:5]) + "."
        return f"Added {count} {noun} on screen."
    outcomes = data.get("outcomes")
    if isinstance(outcomes, list):
        for outcome in reversed(outcomes):
            if not isinstance(outcome, dict) or outcome.get("status") != "done":
                continue
            message = _first_result_text(outcome, ("message",))
            if message:
                return message
    done_text = _first_result_text(data, ("done", "spoken", "summary", "note", "message", "text"))
    if done_text:
        return done_text
    label = _first_result_text(
        data,
        (
            "name",
            "application",
            "app",
            "label",
            "title",
            "target",
            "path",
            "url",
            "hostname",
        ),
    )
    if label:
        path = _first_result_text(data, ("path", "target", "executable"))
        opens = bool(data.get("launched") or data.get("opened") or data.get("accepted"))
        opens = opens or result.tool_id in _OPENING_TOOL_IDS
        if opens:
            if path and path.lower() not in label.lower():
                return f"Opened {label} at {path}."
            return f"Opened {label}."
        if label.endswith((".", "!", "?")):
            return label
        return label[0].upper() + label[1:] + "."
    count_value = data.get("count")
    if isinstance(count_value, int):
        if count_value <= 0:
            return "I found no results."
        return f"Found {count_value} items."
    return ""


def spoken_tool_success(message: str | None, result: ToolResult | None = None) -> str:
    """Deterministic confirmation for a tool that verified success.

    Asking a 3B model to phrase an action it just completed made it propose
    the same call again, hit loop prevention, and then answer with nothing —
    so a launch that demonstrably worked was followed by "I did not get a
    reply from the language model". A verified result needs no model round.
    """
    if result is not None and _is_generic_success_message(message):
        summary = _summarize_tool_result(result)
        detail = _humanize_tool_message(summary or message)
    else:
        detail = _humanize_tool_message(message)
    if not detail:
        return "Done."
    if detail[0].islower():
        detail = detail[0].upper() + detail[1:]
    if detail.endswith((".", "!", "?", "…")):
        return detail
    return f"{detail}."


# A model with no tool behind it still narrates success: "I have already
# searched for AI learning videos on YouTube" while no browser was ever
# touched, and the user went looking for a window that did not exist. A
# completion claim with no tool result is a lie, so it is replaced with the
# truth instead of being spoken.
_COMPLETION_CLAIM = re.compile(
    r"\bi (?:have|'ve)\s+(?:already\s+)?(?:opened|searched|refreshed|created|updated|"
    r"checked|done|played|started|written|saved|moved|closed|deleted|typed|clicked)\b"
    r"|\bi (?:opened|searched|refreshed|played|created|updated|saved|moved|closed)\b"
    r"|\b(?:it|that) (?:is|'s) done\b",
    re.IGNORECASE,
)
_UNVERIFIED_ACTION_REPLY = (
    "Nothing was actually run, so nothing changed. Say it again and I will do it."
)


def _guard_completion_claim(
    turn: TurnRecord, final_response: str, request_id: str
) -> str:
    """Replace a claimed action that never ran with the truth.

    `turn.tool_results` only grows after a tool actually executed, so an empty
    list plus a completion claim means the sentence was invented.
    """
    if not final_response or turn.tool_results:
        return final_response
    if not _COMPLETION_CLAIM.search(final_response):
        return final_response
    log_event(
        "jarvis.orchestration.orchestrator",
        "unverified_completion_claim",
        level="warning",
        details={"chars": len(final_response), "turn_id": request_id},
    )
    turn.final_response = _UNVERIFIED_ACTION_REPLY
    return _UNVERIFIED_ACTION_REPLY


# A tool message is a human sentence, not a traceback: cut exception tails and
# keep it short so the spoken reply stays listenable.
_TOOL_MESSAGE_CUT_MIN_CHARS = 30
# Long enough to speak a few news headlines, short enough for one reply.
_TOOL_MESSAGE_MAX_CHARS = 700


def _humanize_tool_message(message: str | None) -> str:
    """Reduce a tool message to one readable sentence without tracebacks."""
    text = (message or "").strip()
    if not text:
        return ""
    # Cut at the first exception-ish fragment: "<urlopen error ...>", "Errno".
    for marker in (" <", "<urlopen", "Errno", "Traceback", "Exception("):
        index = text.find(marker)
        if index > _TOOL_MESSAGE_CUT_MIN_CHARS:
            text = text[:index]
    text = text.splitlines()[0].strip().rstrip(".")
    if len(text) > _TOOL_MESSAGE_MAX_CHARS:
        text = text[: _TOOL_MESSAGE_MAX_CHARS - 3].rstrip() + "…"
    return text


# Recognize only genuine requests, not bare keywords in chatter: "next time",
# "open source" and "this file" used to start a silent multi-round tool chain.
_DATETIME_REQUEST = re.compile(
    r"^(?:what(?:'s| is)? (?:the )?(?:current )?|current |tell me the (?:current )?)"
    r"(?:time|date)\b"
    r"|^(?:what(?:'s| is) )?today'?s date\b"
)
_WEB_SEARCH_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please )?"
    r"(?:search (?:the web|online)|web search|google)\b"
)
# Opt-in news tool: only explicit "top/latest news" requests enter the tool loop.
_NEWS_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please |give me |show me |get me )?"
    r"(?:the )?top(?: [a-z]+)? news\b"
    r"|^(?:what(?:'s| is) )?(?:the )?(?:latest|top) news\b"
)
# Broader catch for spoken phrasings like "share market news of today" or
# "try with Indian news", which the strict pattern above missed — those fell
# through to plain chat, where the model answered "I don't have access to news".
_NEWS_KEYWORD = re.compile(r"\b(?:news|headlines)\b")
# Wi-Fi/network tools: explicit status/list/connect/disconnect requests.
_NETWORK_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please |what(?:'s| is) (?:my |the )?|my )?"
    r"(?:wifi|wi-fi|network)\b"
    r"|^(?:connect|disconnect|list|show)\b.*\b(?:wifi|wi-fi|network)\b"
    r"|^connect(?: to)? \S"
)
_MEMORY_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please )?(?:remember|memorize|memorise)\b"
)
_SCHEDULED_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please )?"
    r"(?:schedule|recurring|set (?:a )?(?:reminder|timer)|start (?:a )?timer|remind me)\b"
)
_DOCUMENT_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |please )?"
    r"(?:search|find|look up|read|show|summarize|summarise)\b"
    r".*\b(?:documents?|files?|notes?)\b"
)
_ACTION_VERB_REQUEST = re.compile(
    r"^(?:(?:now|first|just|then) )?"
    r"(?:(?:can|could|would) you |please |will you )?"
    r"(?:open|launch|start|close|switch|focus|type|notify)\b"
)
# Day-to-day desktop control. The narrow verb list above only covered
# open/launch/close/switch/focus/type, so spoken requests to actually operate
# the machine ("take control of my PC", "click OK", "press enter", "scroll
# down") classified as plain chat: the tool catalog was never built, so
# windows_agent was never even offered and JARVIS answered that it could not
# help. Imperative lead-in required, so chatter about computers stays chat.
_PC_CONTROL_REQUEST = re.compile(
    r"^(?:(?:now|first|just|then|okay|ok) )?"
    r"(?:(?:can|could|would|will) you |please |go ahead and )?"
    r"(?:"
    # Whole-machine delegation to the computer-use agent.
    r"(?:take|gain|get) control (?:of|over) (?:my |the )?"
    r"(?:pc|computer|desktop|laptop|machine|screen)\b"
    r"|control (?:my |the )?(?:pc|computer|desktop|laptop|machine|screen)\b"
    r"|(?:use|operate|drive|automate) (?:my |the )?(?:pc|computer|desktop|laptop)\b"
    r"|(?:do|perform|handle) (?:it|this|that|the task) (?:on|with) (?:my |the )?"
    r"(?:pc|computer|desktop)\b"
    # Direct UI manipulation.
    r"|(?:click|double[- ]?click|right[- ]?click|press|hit|tap)\b"
    r"|scroll (?:up|down|left|right)\b"
    r"|(?:drag|move) (?:it|this|that|the )?(?:mouse|cursor|window)\b"
    r"|(?:maximize|minimize|restore|resize) (?:it|this|that|the )?"
    r"(?:window|app|application)\b"
    r")"
)

# Office and browser requests need the tool catalog too, even when the verb is
# not one of the generic open/launch/close verbs. These patterns require both
# an imperative action verb and an explicit office/browser object so ordinary
# conversation stays chat; clarification questions are rejected separately.
_ACTION_REQUEST_LEAD = (
    r"^(?:(?:now|first|just|then|okay|ok|please|hey jarvis[, ]+)\s+)*"
    r"(?:(?:can|could|would|will)\s+you\s+|go\s+ahead\s+and\s+"
    r"|i\s+(?:want|need|would\s+like)\s+(?:you\s+)?to\s+)?"
)
_OFFICE_ACTION_WORDS = (
    r"add|create|insert|make|format|clear|delete|remove|list|show|read|write|"
    r"type|put|append|update|rename|fill|sort|select|choose|activate|switch|"
    r"open|close|save|move|copy|merge|freeze|resize|apply|set|edit|find|search"
)
_OFFICE_CONTEXT_WORDS = (
    r"excel|workbooks?|worksheets?|sheets?|spreadsheets?|ranges?|cells?|rows?|"
    r"columns?|charts?|word\s+documents?|in\s+word"
)
_CELL_RANGE_PATTERN = r"[A-Za-z]{1,2}\d{1,3}:[A-Za-z]{1,2}\d{1,3}"
_OFFICE_ACTION_REQUEST = re.compile(
    rf"{_ACTION_REQUEST_LEAD}(?:{_OFFICE_ACTION_WORDS})\b[^.]{{0,80}}"
    rf"\b(?:{_OFFICE_CONTEXT_WORDS})\b"
    rf"|{_ACTION_REQUEST_LEAD}(?:format|clear|delete|remove|select|choose|activate|"
    rf"write|put|set|read)\b[^.]{{0,40}}\b{_CELL_RANGE_PATTERN}\b",
    re.IGNORECASE,
)
_BROWSER_ACTION_WORDS = (
    r"read|open|close|switch|click|scroll|reload|refresh|go|navigate|browse|"
    r"visit|search|find|list|select|choose|focus|reopen|follow|next|previous|"
    r"prev|show"
)
_BROWSER_CONTEXT_WORDS = (
    r"webpages?|web\s+pages?|pages?|browser|tabs?|links?|websites?|sites?|urls?|web"
)
_BROWSER_ACTION_REQUEST = re.compile(
    rf"{_ACTION_REQUEST_LEAD}(?:{_BROWSER_ACTION_WORDS})\b[^.]{{0,80}}"
    rf"\b(?:{_BROWSER_CONTEXT_WORDS})\b"
    rf"|{_ACTION_REQUEST_LEAD}(?:next|previous|prev)\s+tab\b"
    rf"|{_ACTION_REQUEST_LEAD}(?:reload|refresh)(?:\s+(?:the\s+)?(?:page|tab|browser))?\b"
    rf"|{_ACTION_REQUEST_LEAD}(?:go\s+)?(?:back|forward)(?:\s+(?:one\s+)?(?:page|tab))?$",
    re.IGNORECASE,
)
_CLARIFICATION_QUESTION_LEAD = re.compile(
    r"^(?:what|how|why|when|where|who|which|is|are|do|does|did|"
    r"(?:can|could|should|may|would)\s+(?:i|we)|explain|tell\s+me\s+about)\b",
    re.IGNORECASE,
)


def _is_office_or_browser_action_request(text: str) -> bool:
    """True for imperative office/browser actions, not clarifying questions."""
    if _QUESTION_LEAD.match(text) or _CLARIFICATION_QUESTION_LEAD.match(text):
        return False
    return bool(
        _OFFICE_ACTION_REQUEST.search(text) or _BROWSER_ACTION_REQUEST.search(text)
    )


# ── deterministic intent dispatch --------------------------------------------
# High-frequency, unambiguous spoken requests are answered directly instead of
# asking the model to pick one tool. Only generic linguistic forms live here
# (datetime, system controls, window arrangement, generic web search): every
# app, site, shortcut, and data table is model-driven or user-data-driven.
_OPEN_BROWSER_REQUEST = re.compile(
    r"\b(?:open|launch|start)\b[^.]{0,24}\b(?:browser|internet|web)\b"
    r"|\b(?:go|take me) to (?:the )?(?:browser|internet|web)\b",
    re.IGNORECASE,
)
# "open Excel", "launch notepad", "bring up task manager". Matching the app name
# anywhere after the verb keeps it working when speech adds filler ("open excel
# sheet" arrives from the recogniser as "open excel seat").
_OPEN_APP_VERB = re.compile(r"\b(?:open|launch|start|run|bring up)\b", re.IGNORECASE)
_NETWORK_STATUS_INTENT = re.compile(
    r"\b(?:network|wifi|wi-fi|internet)\b[^.]{0,24}"
    r"\b(?:status|state|connected|connection|signal)\b"
    r"|\b(?:am i|are we) (?:connected|online)\b"
    r"|\b(?:what(?:'s| is)|check) (?:my |the )?(?:network|wifi|wi-fi)\b",
    re.IGNORECASE,
)
_SYSTEM_STATUS_INTENT = re.compile(
    r"\b(?:cpu|memory|ram|disk|storage)\b[^.]{0,24}"
    r"\b(?:usage|status|free|used|percent|left)\b"
    r"|\b(?:how much|how full)\b[^.]{0,24}\b(?:ram|memory|disk|storage)\b"
    r"|\bsystem (?:information|info|status)\b",
    re.IGNORECASE,
)
# Editor/IDE requests: find/quick-open/switch-tab/save/run-command inside VS
# Code or an IntelliJ-like editor. Generic linguistic routing hints only.
_EDITOR_NAME_PATTERN = (
    r"(?:vs ?code|visual studio code|editor|ide|intellij|pycharm|webstorm"
    r"|phpstorm|rider|clion|goland|android studio|sublime(?: text)?|atom"
    r"|neovim|vim)"
)
_EDITOR_ACTION_PATTERN = (
    r"(?:find|search|quick[- ]?open|jump(?:\s+to)?|go\s+to|"
    r"switch(?:\s+(?:the\s+)?)?(?:tabs?|files?)"
    r"|change(?:\s+(?:the\s+)?)?(?:tabs?|files?)|"
    r"next\s+tab|prev(?:ious)?\s+tab|close\s+tab|save|new\s+file|"
    r"run\s+(?:a\s+)?command|command\s+palette|"
    r"open\s+(?:the\s+)?(?:file|in\s+editor|[\w./\\-]+\.[A-Za-z0-9]{1,8})"
    r"|focus\s+(?:the\s+)?editor)"
)
_EDITOR_NAME_RE = re.compile(rf"\b{_EDITOR_NAME_PATTERN}\b", re.IGNORECASE)
_EDITOR_REQUEST = re.compile(
    rf"(?=.*\b{_EDITOR_NAME_PATTERN}\b)(?=.*\b{_EDITOR_ACTION_PATTERN}\b)",
    re.IGNORECASE,
)
_EDITOR_COMMAND_LEAD = re.compile(
    r"^(?:(?:can|could|would) you |please |now |just |hey jarvis[, ]+)*"
    r"(?:quick[- ]?open|jump\s+to\s+(?:the\s+)?file|go\s+to\s+file"
    r"|switch\s+(?:the\s+)?tabs?|run\s+(?:a\s+)?command|"
    r"find\s+\S+\s+in\s+(?:the\s+)?(?:editor|ide|file))\b",
    re.IGNORECASE,
)

# Which tool families are worth advertising for a sentence. The catalog used
# to list every registered tool with its full argument schema; a 3B model
# handed sixty tools picks the wrong one, so only the families the sentence
# points at are shown. Anything unmatched still sees the core tools.
_TOOL_GROUP_HINTS: dict[str, tuple[str, ...]] = {
    "apps": (
        "open",
        "launch",
        "start",
        "close",
        "app",
        "application",
        "program",
        "software",
        "editor",
        "vs code",
        "visual studio code",
        "intellij",
        "pycharm",
        "ide",
        "tab",
        "tabs",
        "find",
        "quick open",
        "quick-open",
        "save",
    ),
    "windows": (
        "window",
        "monitor",
        "maximise",
        "maximize",
        "minimise",
        "minimize",
        "side by side",
        "snap",
        "arrange",
        "screen",
        "control",
        "desktop",
        "pc",
        "computer",
        "mouse",
        "cursor",
        "guide",
        "mode",
        "act",
    ),
    "input": (
        "press",
        "hotkey",
        "shortcut",
        "key",
        "click",
        "typing",
        "control",
        "mouse",
        "cursor",
        "drive",
        "guide",
        "mode",
        "pc",
        "computer",
        "act",
        "keyboard",
    ),
    "files": ("file", "folder", "copy", "move", "rename", "delete", "directory"),
    "documents": ("document", "pdf", "docx", "spreadsheet", "compare", "resume"),
    "vision": ("screenshot", "what do you see", "read the screen", "on my screen"),
    "system": ("volume", "sound", "brightness", "battery", "lock", "sleep", "shut down"),
    "office": (
        "excel",
        "word",
        "sheet",
        "sheets",
        "worksheet",
        "worksheets",
        "chart",
        "charts",
        "powerpoint",
        "workbook",
        "workbooks",
        "spreadsheet",
        "spreadsheets",
        "range",
        "ranges",
        "cell",
        "cells",
        "row",
        "rows",
        "column",
        "columns",
    ),
    "web": (
        "search",
        "browser",
        "website",
        "webpage",
        "webpages",
        "web page",
        "web pages",
        "url",
        "news",
        "internet",
        "tab",
        "tabs",
        "scroll",
        "reload",
        "refresh",
        "back",
        "forward",
        "link",
        "page",
        "youtube",
        "video",
        "social",
        "play",
        "web",
    ),
}
# Desktop-control requests also advertise the key generic desktop tools even
# when their group is not named in the sentence; act is always offered.
_DESKTOP_CONTROL_HINTS: tuple[str, ...] = (
    "control",
    "mouse",
    "cursor",
    "drive",
    "guide",
    "mode",
    "pc",
    "computer",
    "act",
    "desktop",
)
_DESKTOP_CONTROL_HINT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(hint) for hint in _DESKTOP_CONTROL_HINTS) + r")\b",
    re.IGNORECASE,
)
_KEY_DESKTOP_TOOL_IDS = frozenset(
    {
        "act",
        "open_application",
        "launch_app",
        "open_url",
        "browse_to",
        "browser_control",
        "open_web_browser",
        "web_search",
        "focus_window",
        "find_window",
        "list_windows",
        "arrange_window",
        "windows_agent",
        "get_cursor_position",
        "click_at",
        "press_keys",
        "type_text",
        "click_element",
        "list_elements",
        "capture_screen",
        "read_screen_text",
        "get_screen_layout",
        "editor_control",
        "open_in_editor",
    }
)
# A prompt longer than this stops being a routing aid and starts being noise.
_MAX_CATALOG_TOOLS = 22

# Short instruction appended for the plain streaming fallback when the
# structured proposal call is empty or fails. The reply is recovered by
# `recover_proposal`, so plain JSON or pseudo tool text both work.
_PROPOSAL_FALLBACK_INSTRUCTION = (
    "Reply with ONLY one compact JSON object, no markdown fences and no prose "
    'around it: {"tool_calls":[{"tool_id":"...","arguments":{...}}],"text":""}. '
    "Replace ... with the exact tool id and its arguments from the available "
    "tools. Use at most one tool call. If no tool is needed, reply "
    '{"tool_calls":[],"text":"<one short spoken sentence>"}.'
)

# Shared shape + desktop-command guidance for small local models. Examples
# use generic tool ids and well-known URL patterns; there is no site/app table.
_TOOL_CALL_JSON_GUIDANCE = (
    "Tool call JSON shape: output only "
    '{"tool_calls":[{"tool_id":"<exact tool id>","arguments":{...}}],"text":""}. '
    'Never write {"action":"...","args":{...}} and never put tool JSON in the '
    "spoken text field. Examples: "
    '{"tool_calls":[{"tool_id":"open_application","arguments":{"name":"Excel"}}],'
    '"text":""}; '
    '{"tool_calls":[{"tool_id":"launch_app","arguments":{"name":"Visual Studio Code"}}],'
    '"text":""}; '
    '{"tool_calls":[{"tool_id":"browse_to","arguments":{"url":'
    '"https://www.youtube.com/results?search_query=python+tutorial","new_tab":true}}],'
    '"text":""}; '
    '{"tool_calls":[{"tool_id":"open_url","arguments":{"url":'
    '"https://www.google.com/search?q=weather"}}],"text":""}; '
    '{"tool_calls":[{"tool_id":"browser_control","arguments":'
    '{"action":"read_page"}}],"text":""}; '
    '{"tool_calls":[{"tool_id":"browser_control","arguments":'
    '{"action":"scroll","direction":"down","amount":3}}],"text":""}; '
    '{"tool_calls":[{"tool_id":"browser_control","arguments":'
    '{"action":"select_tab","query":"2"}}],"text":""}; '
    '{"tool_calls":[{"tool_id":"get_top_news","arguments":{"query":"India","limit":10}}],'
    '"text":""}. '
    "Desktop commands: open Excel, Word, VS Code, any installed app, a folder, "
    "a file, or a web URL with open_application or launch_app using "
    '{"name":"..."} (for example Excel, Visual Studio Code, '
    r'"C:\Users\me\notes.md"'
    "); open a browser page or search with browse_to or open_url using "
    '{"url":"https://..."} (search examples: Google '
    "https://www.google.com/search?q=<query>, Bing "
    "https://www.bing.com/search?q=<query>, YouTube "
    "https://www.youtube.com/results?search_query=<query>). "
    "For browser interaction use browser_control with actions new_tab, "
    "close_tab, next_tab, prev_tab, reopen_tab, back, forward, reload, "
    "scroll, click_link, read_page, select_tab, search, open_url; keep "
    "browse_to or open_url for opening a URL or website directly. "
    "For VS Code or another editor use editor_control with actions open_file, "
    "quick_open, find_text, switch_tab, save, new_file, close_tab, run_command "
    '(for example {"tool_calls":[{"tool_id":"editor_control","arguments":'
    '{"action":"quick_open","path":"src/app.py"}}]}). If '
    "editor_control is not available, use an act script: focus the editor, "
    "press ctrl+p, type the file path, press enter; press ctrl+f for find_text; "
    "press ctrl+tab to switch tabs."
)

# Natural, human-like conversational guidance shared by the system prompt and
# the per-turn tool catalog message. Benign desktop actions execute directly;
# only safety-gate/policy approval flows ask the user to confirm.
_NATURAL_CONVERSATION_RULES = (
    "Natural conversation rules: reply like a helpful human - concise, "
    "warm, conversational, and in plain spoken language (one to three "
    "sentences unless more detail is requested). Never sound robotic, never "
    "repeat the user's request back verbatim, and never loop the same "
    "sentence. For benign desktop, office (Excel/Word), browser, file, app, "
    "volume or brightness actions, execute the tool directly instead of "
    "asking 'Please confirm', 'Please confirm if this is correct', 'Would you "
    "like me to', 'Shall I' or 'Do you want me to'. Only safety-gate or "
    "policy approval flows may ask for confirmation. When the user says yes, "
    "yeah, go ahead, do it, correct, confirmed, sure, proceed or similar to "
    "your confirmation question, immediately perform the action instead of "
    "asking again. Never write tool_calls, (tool_calls=...), "
    "({'tool_calls': ...}) or any raw JSON/tool wrapper in the spoken reply."
)

_CONFIRMATION_EXECUTE_INSTRUCTION = (
    "The user just confirmed your previous question. Do NOT ask for "
    "confirmation again and never repeat 'Please confirm if this is "
    "correct' or 'Would you like me to'. Execute the action the user asked "
    "for now by emitting the tool call in this turn, then report the result "
    "in one short natural sentence."
)

_CONFIRMATION_RETRY_INSTRUCTION = (
    "The user already confirmed. Do not ask for confirmation again. Call the "
    "tool that performs the action right now."
)

# Spoken only when a model keeps re-asking for confirmation after the user has
# already said yes and still refuses to call the tool: honest, and not a loop.
_CONFIRMATION_LOOP_FALLBACK = (
    "I wasn't able to run that action yet. Please try again."
)

# Openings that could turn into a confirmation question while streaming during
# a confirmation follow-up. Held only until the sentence ends so a repeated
# question is never spoken token by token; ordinary answers stream immediately.
_CONFIRMATION_HOLD_OPENERS: tuple[str, ...] = (
    "please confirm",
    "please verify",
    "please approve",
    "confirm if",
    "confirm that",
    "confirm?",
    "would you like me to",
    "do you want me to",
    "want me to",
    "shall i",
    "should i",
    "shall we",
    "should we",
    "is this correct",
    "is that correct",
    "is it correct",
    "can i proceed",
    "may i proceed",
    "let me know if you want",
    "kya main",
    "thik hai",
    "theek hai",
    "sahi hai",
)
_CONFIRMATION_HOLD_MAX_CHARS = 160


def _is_confirmation_candidate_text(text: str) -> bool:
    """True while streamed text is (or may still become) a confirmation ask."""
    low = re.sub(r"\s+", " ", text).strip().lower()
    if not low:
        return True
    if is_confirmation_question(low):
        return True
    for opener in _CONFIRMATION_HOLD_OPENERS:
        if opener.startswith(low):
            return True
        if (
            low.startswith(opener)
            and len(low) < _CONFIRMATION_HOLD_MAX_CHARS
            and not _SENTENCE_END.search(text)
        ):
            return True
    return False

# Prior turns replayed into the model's context so follow-ups keep working.
_HISTORY_MESSAGES = 8

_HISTORY_MESSAGE_CHARS = 400
# The first sentence of a reply is held back until it is complete so leaked
# planning text ("I will use the get_top_news tool...") is never spoken.
_LEAK_HOLD_CHARS = 160
_LEAK_MIN_OPENER_CHARS = 3
_SENTENCE_END = re.compile(r"[.!?]")
# Openers that mark a leaked planning paragraph rather than an answer.
_PLANNING_OPENERS = (
    "i will",
    "i'll",
    "i am checking",
    "i need to",
    "let me",
    "the user's request",
    "the users request",
    "no tool call",
    "nothing needs",
    "based on the",
    "asks for clarification",
)


def _should_hold_opening(text: str) -> bool:
    """True while the opening of a reply cannot yet be judged safe to speak.

    Holds short prefixes, keeps holding through a confirmed planning sentence,
    and releases immediately for a normal answer so streaming stays fast.
    """
    low = text.lower().lstrip()
    if len(low) < _LEAK_MIN_OPENER_CHARS:
        return True
    if any(opener.startswith(low) for opener in _PLANNING_OPENERS):
        return True  # still ambiguous: could yet become a planning sentence
    if low.startswith(_PLANNING_OPENERS):
        # Confirmed planning text: hold until its sentence (or the cap) ends.
        return len(text) < _LEAK_HOLD_CHARS and not _SENTENCE_END.search(text)
    return False


@dataclass(frozen=True)
class DirectIntent:
    """A spoken request whose correct tool is unambiguous."""

    tool_id: str
    args: dict[str, Any] = field(default_factory=dict)


# Any spoken app name after an open/launch verb is handed to launch_app, which
# resolves installed applications dynamically; there is no hardcoded app list.
_APP_NAME_STOP = re.compile(
    r"\b(?:and|then|to|for|please|now|in|on|with|so|because|again"
    r"|sheet|workbook|spreadsheet|document|file|folder|window|app|application|tab)\b",
    re.IGNORECASE,
)
_NON_APP_STARTS = frozenset(
    {
        "it",
        "this",
        "that",
        "these",
        "those",
        "me",
        "you",
        "the",
        "a",
        "an",
        "my",
        "your",
        "everything",
        "all",
        "some",
        "something",
        "work",
        "coding",
        "files",
        "folder",
        "document",
        "documents",
        "music",
        "video",
        "news",
    }
)
_MAX_APP_NAME = 60
# Only an instruction counts: "open blender" or "can you open blender", never
# "tell me about open source" where the verb is part of a topic.
_APP_VERB_LEAD = re.compile(
    r"^(?:(?:please|can you|could you|would you|will you"
    r"|i want you to|i need you to|just|now|hey jarvis|jarvis)\s*)*$",
    re.IGNORECASE,
)


def _spoken_app_name(text: str) -> str | None:
    """Return the app phrase spoken after an open/launch verb, if it is one."""
    match = _OPEN_APP_VERB.search(text)
    if match is None:
        return None
    if not _APP_VERB_LEAD.match(text[: match.start()].strip()):
        return None
    rest = _APP_NAME_STOP.split(text[match.end() :])[0]
    name = rest.strip(" .,;:'\"-")
    if not name or len(name) > _MAX_APP_NAME:
        return None
    first = name.split()[0].lower()
    # "start typing", "open everything": a gerund or a determiner is a task,
    # not the name of a program.
    if first in _NON_APP_STARTS or first.endswith("ing"):
        return None
    return name


# Office work that needs no model judgement. A 3B model asked to "create a
# sheet named Pratik" answered with a planning trace and never called a tool,
# so the unambiguous forms are dispatched straight to office_document.
_NEW_SHEET_REQUEST = re.compile(
    r"\b(?:create|add|insert|make)\b[^.]{0,40}\b(?:sheet|worksheet|tab|page)\b",
    re.IGNORECASE,
)
_SHEET_NAME_PATTERNS = (
    re.compile(r"\bsheet name (?:as|is|to)\s+(.{1,40})", re.IGNORECASE),
    re.compile(r"\b(?:named|called)\s+(.{1,40})", re.IGNORECASE),
    re.compile(r"\bname (?:it|the sheet|the page)\s+(.{1,40})", re.IGNORECASE),
)
_SHEET_NAME_STOP = re.compile(r"\b(?:in|on|for|with|and|to|inside)\b", re.IGNORECASE)
_CHART_REQUEST = re.compile(
    r"\b(?:create|add|insert|make|draw|build)\b[^.]{0,40}\b(?:chart|graph|plot)\b",
    re.IGNORECASE,
)
_CHART_RANGE = re.compile(r"\b([A-Za-z]{1,2}\d{1,3}:[A-Za-z]{1,2}\d{1,3})\b")
_CHART_TYPES = (
    ("pie", "pie"),
    ("bar", "bar"),
    ("column", "column"),
    ("area", "area"),
    ("line", "line"),
)
# "write this in Word: <text>" appends exactly what was dictated. The text has
# to be explicit: guessing that a long sentence is document content would type
# ordinary conversation into the user's file.
_WRITE_TO_WORD_REQUEST = re.compile(
    r"\b(?:write|type|put|add|insert)\b[^.]{0,40}\b(?:word|document|doc)\b\s*[:,;-]?\s*(?P<text>.{3,})",
    re.IGNORECASE,
)
# A spoken absolute path is the only way a folder can be named unambiguously,
# so it is safe to act on without the model.
# A dictated body shorter than this is a misheard fragment, not content.
_MIN_DICTATED_CHARS = 3
_WINDOWS_PATH = re.compile(r"\b([A-Za-z]:\\[^\s,;\"']+)")
_EDITOR_HINT = _EDITOR_NAME_RE
_ACCESS_HINT = re.compile(
    r"\b(?:access|allowed|permission|grant|work|read|modify|code)\b", re.IGNORECASE
)
# Excel rejects sheet names over 31 characters.
_MAX_SHEET_NAME = 31


def _new_sheet_name(text: str) -> str | None:
    """The sheet name in "create a new sheet named Pratik", if there is one."""
    if not _NEW_SHEET_REQUEST.search(text):
        return None
    for pattern in _SHEET_NAME_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        raw = _SHEET_NAME_STOP.split(match.group(1))[0]
        name = re.sub(r"^(?:a|an|the)\s+", "", raw.strip(), flags=re.IGNORECASE)
        name = name.strip(" .,'\"-")
        if name:
            return name[:_MAX_SHEET_NAME]
    return None


def _chart_type(text: str) -> str:
    for hint, value in _CHART_TYPES:
        if hint in text:
            return value
    return "line"


_QUESTION_LEAD = re.compile(
    r"^(?:what|how|why|when|where|who|which|is|are|do|does|did|explain|tell me about)\b",
    re.IGNORECASE,
)


def _is_editor_request(text: str) -> bool:
    """True for an editor/IDE command (find, tab switch, quick-open, save)."""
    value = (text or "").strip()
    if not value or _QUESTION_LEAD.match(value):
        return False
    return bool(_EDITOR_REQUEST.search(value) or _EDITOR_COMMAND_LEAD.search(value))
_VOLUME_SET = re.compile(
    r"\bvolume\s+(?:to|at)\s+(\d{1,3})\b|\bvolume\s+(\d{1,3})\b", re.IGNORECASE
)
_VOLUME_UP = re.compile(
    r"\b(?:turn (?:the )?volume up|volume up|louder|increase (?:the )?volume)\b",
    re.IGNORECASE,
)
_VOLUME_DOWN = re.compile(
    r"\b(?:turn (?:the )?volume down|volume down|quieter|lower (?:the )?volume"
    r"|decrease (?:the )?volume)\b",
    re.IGNORECASE,
)
_MUTE_REQUEST = re.compile(
    r"\b(?:mute|unmute)\b|\bsilence (?:the )?(?:sound|audio)\b", re.IGNORECASE
)
_BRIGHTNESS_SET = re.compile(r"\bbrightness\s+(?:to|at)\s+(\d{1,3})\b", re.IGNORECASE)
_LOCK_REQUEST = re.compile(
    r"\block (?:the |my )?(?:screen|pc|computer|workstation|windows)\b|\block (?:it|this)\b",
    re.IGNORECASE,
)
_BATTERY_REQUEST = re.compile(
    r"\b(?:battery|charge) (?:status|level|percentage|percent)\b"
    r"|\bhow much (?:battery|charge)\b|\bam i (?:on|running on) battery\b",
    re.IGNORECASE,
)


_SCREENSHOT_REQUEST = re.compile(
    r"\b(?:take|capture|grab|save) (?:a |the |my )?(?:screenshot|screen shot|screen capture)\b"
    r"|\b(?:capture|grab|save) (?:the |my )?screen\b"
    r"|\bscreenshot\b",
    re.IGNORECASE,
)
_READ_SCREEN_REQUEST = re.compile(
    r"\b(?:read|look at) (?:the |my )?screen\b"
    r"|\bwhat(?:'s| is) (?:on|in) (?:the |my )?screen\b"
    r"|\bwhat do you see\b",
    re.IGNORECASE,
)


def _system_intent(user_input: str, text: str) -> DirectIntent | None:  # noqa: PLR0911
    """Volume, brightness, lock and battery asks that need no model at all.

    These are the commands a person repeats every day, so a 3B model must not
    be in the loop: it used to answer "the volume is a system setting" instead
    of changing it. Only an instruction counts - "how do I lock my screen" is
    a question and must stay with the model.
    """
    if _BATTERY_REQUEST.search(text):
        return DirectIntent("battery_status")
    if _SCREENSHOT_REQUEST.search(text):
        return DirectIntent("capture_screen")
    if _READ_SCREEN_REQUEST.search(text):
        return DirectIntent("read_screen_text")
    if _QUESTION_LEAD.match(text):
        return None
    if _LOCK_REQUEST.search(text):
        return DirectIntent("lock_workstation")
    match = _VOLUME_SET.search(text)
    if match:
        level = int(match.group(1) or match.group(2))
        return DirectIntent("set_volume", {"level": max(0, min(level, 100))})
    if _MUTE_REQUEST.search(text):
        action = "unmute" if "unmute" in text else "mute"
        return DirectIntent("change_volume", {"action": action})
    if _VOLUME_UP.search(text):
        return DirectIntent("change_volume", {"action": "up", "steps": 2})
    if _VOLUME_DOWN.search(text):
        return DirectIntent("change_volume", {"action": "down", "steps": 2})
    match = _BRIGHTNESS_SET.search(text)
    if match:
        level = max(0, min(int(match.group(1)), 100))
        return DirectIntent("set_brightness", {"level": level})
    return None


# Moving a window is the one desktop action people phrase without naming
# anything: "move this to the other screen", "put it on the left half". The
# window in front is the target, and "the other screen" is resolved at run time
# because it is not a number the user knows.
_WINDOW_VERB = re.compile(r"\b(?:move|put|send|shift|drag|snap|arrange|throw)\b", re.IGNORECASE)
_OTHER_SCREEN = re.compile(r"\b(?:other|another)\s+(?:screen|monitor|display)\b", re.IGNORECASE)
_ORDINAL_SCREEN = re.compile(
    r"\b(second|2nd|third|3rd|fourth|4th)\s+(?:screen|monitor|display)\b",
    re.IGNORECASE,
)
_NUMBERED_SCREEN = re.compile(r"\b(?:screen|monitor|display)\s+(\d)\b", re.IGNORECASE)
_SCREEN_ORDINALS = {"second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3}
_MAXIMIZE_REQUEST = re.compile(
    r"\b(?:maximi[sz]e|full ?screen|make it (?:bigger|full))\b", re.IGNORECASE
)
_MINIMIZE_REQUEST = re.compile(r"\b(?:minimi[sz]e|hide (?:it|this window))\b", re.IGNORECASE)
_RESTORE_REQUEST = re.compile(r"\b(?:restore|unmaximi[sz]e)\b", re.IGNORECASE)
_CENTER_REQUEST = re.compile(r"\bcent(?:er|re) (?:it|this|the window)\b", re.IGNORECASE)
_SNAP_LEFT_REQUEST = re.compile(
    r"\b(?:left (?:half|side)|to the left|on the left|snap (?:it )?left)\b", re.IGNORECASE
)
_SNAP_RIGHT_REQUEST = re.compile(
    r"\b(?:right (?:half|side)|to the right|on the right|snap (?:it )?right)\b", re.IGNORECASE
)


# Generic target extraction for window arrangement: the phrase between the
# action verb and a preposition/qualifier is treated as a title fragment.
# Empty means "the window in front". No app-name or process lookup tables.
_WINDOW_ACTION_VERB = re.compile(
    r"\b(?:maximi[sz]e|minimi[sz]e|restore|unmaximi[sz]e|cent(?:er|re)"
    r"|move|put|send|shift|drag|snap|arrange|throw)\b",
    re.IGNORECASE,
)
_WINDOW_TARGET_STOP = re.compile(
    r"\b(?:to|on|onto|into|in|at|for|from|that|which|who|is|are|opened|open"
    r"|left|right|top|bottom|half|side|quarter|corner|screen|monitor|display"
    r"|and|then|please|now|so|because)\b",
    re.IGNORECASE,
)
_WINDOW_TARGET_LEAD = re.compile(
    r"^(?:the|my|a|an|this|that|current|active|first|1st|second|2nd|third|3rd"
    r"|fourth|4th|fifth|5th|opened|open)\b[\s,]*",
    re.IGNORECASE,
)
_WINDOW_PRONOUN_TARGETS = frozenset(
    {
        "",
        "it",
        "this",
        "that",
        "these",
        "those",
        "window",
        "current",
        "app",
        "application",
        "screen",
        "program",
    }
)


def _window_target(text: str) -> dict[str, Any]:
    """Extract a generic window title fragment; empty targets the front window."""
    match = _WINDOW_ACTION_VERB.search(text)
    if match is None:
        return {"title": ""}
    rest = _WINDOW_TARGET_STOP.split(text[match.end() :], maxsplit=1)[0]
    phrase = rest.strip(" .,;:'\"-")
    for _ in range(3):
        stripped = _WINDOW_TARGET_LEAD.sub("", phrase).strip(" .,;:'\"-")
        if stripped == phrase:
            break
        phrase = stripped
    if phrase.lower() in _WINDOW_PRONOUN_TARGETS or len(phrase) > _MAX_APP_NAME:
        phrase = ""
    return {"title": phrase}


def _window_intent(text: str) -> DirectIntent | None:  # noqa: PLR0911, PLR0912
    """Arrange the window the user means, even when they never name it."""
    if _QUESTION_LEAD.match(text):
        return None
    target = _window_target(text)
    # A screen move needs a movement verb ("move this to the other screen"),
    # while maximize/minimize/snap are verbs on their own ("maximize this").
    if _WINDOW_VERB.search(text):
        if _OTHER_SCREEN.search(text):
            return DirectIntent("arrange_window", {"action": "monitor", "monitor": -2, **target})
        ordinal = _ORDINAL_SCREEN.search(text)
        if ordinal:
            index = _SCREEN_ORDINALS.get(ordinal.group(1).lower(), 1)
            return DirectIntent("arrange_window", {"action": "monitor", "monitor": index, **target})
        numbered = _NUMBERED_SCREEN.search(text)
        if numbered:
            index = max(int(numbered.group(1)) - 1, 0)
            return DirectIntent("arrange_window", {"action": "monitor", "monitor": index, **target})
    else:
        # "minimize the browser on the second monitor" names WHERE it is, not
        # where it should go, so the monitor becomes a selector instead.
        ordinal = _ORDINAL_SCREEN.search(text)
        numbered = _NUMBERED_SCREEN.search(text)
        if ordinal:
            target["monitor_from"] = _SCREEN_ORDINALS.get(ordinal.group(1).lower(), 1)
        elif numbered:
            target["monitor_from"] = max(int(numbered.group(1)) - 1, 0)
    if _MAXIMIZE_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "maximize", **target})
    if _MINIMIZE_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "minimize", **target})
    if _RESTORE_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "restore", **target})
    if _CENTER_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "center", **target})
    if _SNAP_LEFT_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "left", **target})
    if _SNAP_RIGHT_REQUEST.search(text):
        return DirectIntent("arrange_window", {"action": "right", **target})
    return None


# Generic web-search wording. No site lookup table: a request that names a
# specific site or opens something first is left to the model and user data.
_SEARCH_VERB = re.compile(r"\b(?:search(?:\s+for)?|look\s+up|google)\b", re.IGNORECASE)
_SEARCH_FILLER = re.compile(
    r"^(?:me|for|about|the|a|an|please|and|to|on|in)\b[\s,]*",
    re.IGNORECASE,
)
_SEARCH_MEDIUM = re.compile(r"^(?:the\s+)?(?:web|internet|online)\b[\s,]*", re.IGNORECASE)
_SEARCH_TAIL_FILLER = re.compile(r"[\s,]*\b(?:in|on|at|for|about|and|the|of)\b$", re.IGNORECASE)

# "How many apps and windows are open" is a question about this machine, so it
# is answered by listing windows instead of by a model that invents a tool call.
_DESKTOP_INVENTORY = re.compile(
    r"\b(?:how many|what|which|list|show)\b[^.?]{0,20}"
    r"\b(?:apps?|applications?|programs?|windows?)\b"
    r"[^.?]{0,60}\b(?:open|opened|running)\b"
    r"|\bwhat(?:'s| is) (?:open|running)\b",
    re.IGNORECASE,
)

# Column/header wording has no hardcoded header row: let the model choose the
# fields from the user's request instead of applying a fixed expense schema.
_COLUMNS_REQUEST = re.compile(
    r"\b(?:add|create|insert|put|include|set up|setup)\b[^.]{0,40}"
    r"\b(?:columns?|headers?|fields?|table)\b"
    r"|\bstandard columns?\b|\bday\s*wise\b|\bweek\s*wise\b|\bmonth\s*wise\b"
    r"|\bexpense categories?\b",
    re.IGNORECASE,
)


def _browser_search_intent(user_input: str) -> DirectIntent | None:
    """Route only generic web-search wording to the generic web_search tool.

    Requests that name a site, open something first, or ask for news are left
    to the model so it can resolve the target from the user's data or ask.
    """
    text = user_input or ""
    verb = _SEARCH_VERB.search(text)
    if not verb:
        return None
    if _ORDINAL_TOKEN.search(text) and _RESULT_NOUN.search(text) and _PICK_VERB.search(text):
        # "in that search open Indian Cricket second one" points at a result on
        # the page already open; searching again is the opposite of what was
        # asked, so the click intent gets it.
        return None
    if _NEWS_KEYWORD.search(text):
        # "search the news" is a news request, not a web search.
        return None
    if _OPEN_APP_VERB.search(text[: verb.start()]):
        # "open a new tab and search ..." is a multi-step flow for the model.
        return None
    query = text[verb.end() :].strip(" .,;:!?\"'")
    query = _SEARCH_MEDIUM.sub("", query).strip()
    for _ in range(3):
        stripped = _SEARCH_FILLER.sub("", query).strip()
        if stripped == query:
            break
        query = stripped
    for _ in range(3):
        trimmed = _SEARCH_TAIL_FILLER.sub("", query).strip()
        if trimmed == query:
            break
        query = trimmed
    if not query:
        return None
    return DirectIntent("web_search", {"query": query})


def _desktop_inventory_intent(text: str) -> DirectIntent | None:
    """'What is open on my desktop' is answered by listing windows, not a model."""
    if _DESKTOP_INVENTORY.search(text):
        return DirectIntent("list_windows")
    return None


# Clicking is the other half of browsing: "open the second result", "click
# Indian Cricket", "go to the File tab". Keyboard emulation cannot do that, so
# these go to the UI Automation tool, which works in browsers, Office, editors
# and any other program that exposes its controls to Windows.
_CLICK_VERB = re.compile(r"\b(?:click|press|tap|select|choose|hit)\b", re.IGNORECASE)
_ORDINAL_TOKEN = re.compile(
    r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th"
    r"|seventh|7th|eighth|8th|ninth|9th|tenth|10th)\b",
    re.IGNORECASE,
)
_ORDINAL_VALUES: dict[str, int] = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "7th": 7,
    "eighth": 8,
    "8th": 8,
    "ninth": 9,
    "9th": 9,
    "tenth": 10,
    "10th": 10,
}
_RESULT_NOUN = re.compile(
    r"\b(?:result|link|item|entry|video|article|story|option|match|row|one)\b",
    re.IGNORECASE,
)
_PICK_VERB = re.compile(r"\b(?:open|click|select|play|choose|go\s+to)\b", re.IGNORECASE)
_GO_TO_TARGET = re.compile(
    r"\bgo\s+to\s+(?:the\s+)?([a-z0-9 &'\-]{2,40}?)\s+(?:tab|menu|button|option|section|panel)\b",
    re.IGNORECASE,
)
_CLICK_TARGET = re.compile(
    r"\b(?:click|press|tap|select|choose|hit)\s+(?:on\s+)?(?:the\s+)?([^.,;!?]{2,50})",
    re.IGNORECASE,
)
_CLICK_FILLER = re.compile(r"^(?:on|the|a|an|that|this|it|please|now)\b[\s,]*", re.IGNORECASE)
_CLICK_BARE_TARGETS = frozenset({"all", "everything", "none", "it", "that", "this"})
_MAX_CLICK_TARGET = 40

_SELECTION_VERB = r"(?:select|choose|activate)"
_SELECTION_PHRASE_RE = re.compile(
    rf"\b{_SELECTION_VERB}\b[^.]{{0,40}}"
    r"\b(?:sheets?|worksheets?|workbooks?|tabs?)\b",
    re.IGNORECASE,
)
_SELECT_SHEET_RE = re.compile(
    r"\b(?:select|choose|activate)\s+(?:the\s+)?(?:sheet|worksheet)\s+"
    r"(?P<target>[^.;!?]+?)\s*$",
    re.IGNORECASE,
)
_SELECT_WORKBOOK_RE = re.compile(
    r"\b(?:select|choose|activate)\s+(?:the\s+)?workbook\s+"
    r"(?P<target>[^.;!?]+?)\s*$",
    re.IGNORECASE,
)
_SELECT_TAB_RE = re.compile(
    r"\b(?:select|choose|activate)\s+(?:the\s+)?tab\s+"
    r"(?P<target>[^.;!?]+?)\s*$",
    re.IGNORECASE,
)
_SELECT_ORDINAL_TAB_RE = re.compile(
    r"\b(?:select|choose|activate)\s+(?:the\s+)?"
    r"(?P<ordinal>first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th"
    r"|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th)\s+tab\b",
    re.IGNORECASE,
)
_SELECTION_TARGET_TRAILER = re.compile(
    r"\s+(?:in|from|on|inside)\s+(?:the\s+)?"
    r"(?:excel|workbook|workbooks?|browser|chrome|edge|firefox|window)\b.*$",
    re.IGNORECASE,
)


def _clean_selection_target(raw: str) -> str:
    target = raw.strip(" .,;:'\"-")
    target = re.sub(r"^(?:named|called|the)\s+", "", target, flags=re.IGNORECASE)
    target = _SELECTION_TARGET_TRAILER.sub("", target)
    target = re.sub(r"\s+please$", "", target, flags=re.IGNORECASE)
    target = re.sub(r"^(?:number|no\.?)\s*", "", target, flags=re.IGNORECASE)
    return target.strip(" .,;:'\"-")


def _selection_intent(user_input: str, text: str) -> DirectIntent | None:  # noqa: PLR0911
    """Route select sheet/workbook/tab to office/browser tools, not clicks."""
    if _EDITOR_NAME_RE.search(user_input or text):
        return None
    if not _SELECTION_PHRASE_RE.search(text):
        return None
    source = user_input or text
    ordinal_tab = _SELECT_ORDINAL_TAB_RE.search(source)
    if ordinal_tab:
        index = _ORDINAL_VALUES.get(ordinal_tab.group("ordinal").lower())
        if index is not None:
            return DirectIntent(
                "browser_control", {"action": "select_tab", "query": str(index)}
            )
    tab = _SELECT_TAB_RE.search(source)
    if tab:
        target = _clean_selection_target(tab.group("target"))
        if target:
            return DirectIntent(
                "browser_control", {"action": "select_tab", "query": target}
            )
    workbook = _SELECT_WORKBOOK_RE.search(source)
    if workbook:
        target = _clean_selection_target(workbook.group("target"))
        if target:
            return DirectIntent(
                "office_document",
                {"app": "excel", "action": "select_workbook", "name": target},
            )
    sheet = _SELECT_SHEET_RE.search(source)
    if sheet:
        target = _clean_selection_target(sheet.group("target"))
        if target:
            return DirectIntent(
                "office_document",
                {"app": "excel", "action": "select_sheet", "sheet": target},
            )
    return None


def _click_intent(text: str) -> DirectIntent | None:  # noqa: PLR0911, PLR0912
    """Click the item the user points at instead of running a fresh search."""
    if _QUESTION_LEAD.match(text):
        return None
    if _SELECTION_PHRASE_RE.search(text):
        # Sheet/workbook/tab selection belongs to office/browser control,
        # never to a generic UI click target.
        return None
    if _OTHER_SCREEN.search(text) or _ORDINAL_SCREEN.search(text):
        # A monitor phrase belongs to arrange_window, not to a page item.
        return None
    ordinal = _ORDINAL_TOKEN.search(text)
    if ordinal and _RESULT_NOUN.search(text) and _PICK_VERB.search(text):
        index = _ORDINAL_VALUES.get(ordinal.group(1).lower(), 1)
        args: dict[str, Any] = {"index": index}
        named = re.search(
            rf"\b(?:open|click|select|play|choose)\s+(?:the\s+)?(.+?)\s+{_ORDINAL_TOKEN.pattern}",
            text,
            re.IGNORECASE,
        )
        if named:
            candidate = _CLICK_FILLER.sub("", named.group(1).strip(" .,;:'\"-")).strip()
            if candidate and candidate.lower() not in {"result", "link", "one", "item"}:
                args["name"] = candidate
        return DirectIntent("click_element", args)
    go = _GO_TO_TARGET.search(text)
    if go:
        target = _CLICK_FILLER.sub("", go.group(1).strip(" .,;:'\"-")).strip()
        if target:
            return DirectIntent("click_element", {"name": target})
    click = _CLICK_TARGET.search(text)
    if not click:
        return None
    target = click.group(1)
    for _ in range(3):
        stripped = _CLICK_FILLER.sub("", target).strip(" .,;:'\"-")
        if stripped == target:
            break
        target = stripped
    target = target.strip(" .,;:'\"-")
    if not target or target.lower() in _CLICK_BARE_TARGETS or len(target) > _MAX_CLICK_TARGET:
        return None
    # A search sentence points at a query, not at a control to click.
    if _SEARCH_VERB.search(text):
        return None
    return DirectIntent("click_element", {"name": target})


_NEW_SESSION_REQUEST = re.compile(
    r"\b(?:start|begin|open|create)\s+(?:a\s+|the\s+)?new\s+"
    r"(?:session|conversation|chat)\b"
    r"|\bnew\s+(?:session|conversation|chat)\b"
    r"|\bstart\s+over\b|\bfresh\s+(?:session|conversation|start)\b",
    re.IGNORECASE,
)
_RESUME_SESSION_REQUEST = re.compile(
    r"\b(?:go\s+back\s+to|return\s+to|switch\s+to|open|resume|continue)\b[^.]{0,30}"
    r"\b(?:previous|last|earlier|old|another)\b[^.]{0,20}"
    r"\b(?:session|conversation|chat)\b"
    r"|\b(?:resume|continue|pick\s+up)\b[^.]{0,20}"
    r"\b(?:where\s+we\s+left\s+off|previous\s+session|last\s+session)\b",
    re.IGNORECASE,
)


def _session_intent(text: str) -> str | None:
    """Detect a request to start a fresh session or return to an older one."""
    if _QUESTION_LEAD.match(text):
        return None
    if _NEW_SESSION_REQUEST.search(text):
        return "new"
    if _RESUME_SESSION_REQUEST.search(text):
        return "resume"
    return None


def _path_intent(user_input: str) -> DirectIntent | None:
    """A spoken absolute folder path means open it or allow work in it."""
    match = _WINDOWS_PATH.search(user_input or "")
    if not match:
        return None
    path = match.group(1).rstrip(".,;:")
    if _EDITOR_HINT.search(user_input):
        return DirectIntent("open_in_editor", {"path": path})
    if _ACCESS_HINT.search(user_input):
        return DirectIntent("grant_workspace_access", {"path": path})
    return None


def _office_intent(user_input: str, text: str) -> DirectIntent | None:
    """Sheet, chart and dictated-text requests mapped to one office call.

    Column/header wording is deliberately left to the model: there is no
    built-in header schema, so the model asks or derives fields from the
    user's request instead of writing fixed expense headers.
    """
    if _COLUMNS_REQUEST.search(text):
        return None
    # The name comes from the original text: "named Pratik" must not become
    # the sheet "pratik" just because the intent text was lowercased.
    sheet_name = _new_sheet_name(user_input or text)
    if sheet_name:
        return DirectIntent(
            "office_document",
            {"app": "excel", "action": "add_sheet", "name": sheet_name},
        )
    if _CHART_REQUEST.search(text):
        args: dict[str, Any] = {
            "app": "excel",
            "action": "add_chart",
            "chart_type": _chart_type(text),
        }
        range_match = _CHART_RANGE.search(user_input or "")
        if range_match:
            args["range"] = range_match.group(1).upper()
        else:
            # No range named: build the labelled sample table so the chart has
            # data instead of plotting an empty sheet.
            args["action"] = "sample_chart"
        return DirectIntent("office_document", args)
    dictated = _WRITE_TO_WORD_REQUEST.search(user_input or text)
    if dictated:
        body = dictated.group("text").strip(" .,;:-")
        if len(body) >= _MIN_DICTATED_CHARS:
            return DirectIntent(
                "office_document",
                {"app": "word", "action": "write_text", "text": body},
            )
    return None


def plan_direct_intent(user_input: str) -> DirectIntent | None:  # noqa: PLR0911, PLR0912
    """Map an unambiguous spoken request to its single correct tool.

    Returns None for anything that needs the model (chatter, ambiguous asks,
    multi-step desktop work, app/site/shortcut resolution). Only generic
    linguistic patterns are routed here; no site, app, shortcut, news-category
    or template tables are consulted.
    """
    text = (user_input or "").lower().strip()
    if not text:
        return None
    search_intent = _browser_search_intent(user_input)
    if search_intent:
        return search_intent
    if _DATETIME_REQUEST.search(text):
        return DirectIntent("get_current_datetime")
    if _NETWORK_STATUS_INTENT.search(text):
        return DirectIntent("get_network_status")
    if _SYSTEM_STATUS_INTENT.search(text):
        return DirectIntent("get_cpu_memory_disk_status")
    system_intent = _system_intent(user_input, text)
    if system_intent:
        return system_intent
    window_intent = _window_intent(text)
    if window_intent:
        return window_intent
    selection_intent = _selection_intent(user_input, text)
    if selection_intent:
        return selection_intent
    click_intent = _click_intent(text)
    if click_intent:
        return click_intent
    inventory = _desktop_inventory_intent(text)
    if inventory:
        return inventory
    if _OPEN_BROWSER_REQUEST.search(text):
        return DirectIntent("open_web_browser")
    path_intent = _path_intent(user_input)
    if path_intent:
        return path_intent
    office = _office_intent(user_input, text)
    if office:
        return office
    if _is_editor_request(user_input):
        # Editor commands need the model's action/path choice; do not steal
        # "run command in VS Code" as a bare app launch.
        return None
    # A sentence that also asks to search is a multi-step flow for the model;
    # reducing it to a bare launch would silently drop the search.
    if not _SEARCH_VERB.search(text):
        spoken_app = _spoken_app_name(user_input or text)
        if spoken_app:
            return DirectIntent("launch_app", {"name": spoken_app})
    return None


# One spoken sentence often asks for several actions: "open Excel and add a
# chart", "make a folder and copy the report into it". Splitting on the
# conjunctions people actually say is what turns a command-by-command
# assistant into one that finishes the job it was given.
_SEQUENCE_SPLIT = re.compile(
    r"\s*(?:;\s*|,?\s+and\s+then\s+|,?\s+then\s+|,?\s+after that\s+"
    r"|,?\s+and\s+also\s+|,?\s+plus\s+|,?\s+and\s+)\s*",
    re.IGNORECASE,
)

# A search or news request carries its payload in the whole sentence, so
# splitting it would cut the query in half.
_ATOMIC_TOOL_IDS = frozenset({"browse_to", "open_url", "get_top_news", "web_search"})

# Two actions is the smallest thing worth calling a sequence.
_MIN_SEQUENCE_STEPS = 2


def plan_intent_sequence(user_input: str) -> list[DirectIntent]:
    """Every action one sentence asks for, in the order it was spoken.

    The single-intent planner keeps only one action per turn, so a compound
    request silently lost the rest of itself. This returns all of them, and
    falls back to the whole-sentence intent whenever splitting would do harm.
    """
    text = (user_input or "").strip()
    if not text:
        return []
    whole = plan_direct_intent(text)
    clauses = [clause.strip() for clause in _SEQUENCE_SPLIT.split(text) if clause.strip()]
    if len(clauses) < _MIN_SEQUENCE_STEPS:
        return [whole] if whole else []
    steps = [intent for intent in (plan_direct_intent(clause) for clause in clauses) if intent]
    if len(steps) < _MIN_SEQUENCE_STEPS:
        return [whole] if whole else []
    if whole is not None and whole.tool_id in _ATOMIC_TOOL_IDS:
        # The whole sentence is one action with a payload of its own.
        return [whole]
    return steps


# Speaking every open window would take a minute; the rest are summarised.
_MAX_LISTED_WINDOWS = 8


def format_direct_result(  # noqa: PLR0911, PLR0912
    intent: DirectIntent, result: ToolResult
) -> str:
    """Turn a direct-intent tool result into one spoken answer."""
    if not result.ok:
        if result.error_code == "network_unavailable":
            return (
                "I could not reach the network. This one needs an internet "
                "connection."
            )
        detail = _humanize_tool_message(result.message)
        return f"That did not work: {detail}." if detail else "That did not work."

    data = result.result or {}
    if intent.tool_id == "get_current_datetime":
        raw = str(data.get("local_iso") or data.get("utc_iso") or "").strip()
        if not raw:
            return "I could not read the clock just now."
        try:
            datetime.fromisoformat(raw)
        except ValueError:
            return "I could not read the clock just now."
        return format_spoken_datetime(raw)
    if intent.tool_id == "get_network_status":
        if data.get("connected"):
            ssid = str(data.get("ssid") or "your network")
            signal = data.get("signal_percent")
            suffix = f" with {signal}% signal" if isinstance(signal, int) else ""
            return f"You are connected to {ssid}{suffix}."
        return "You are not connected to Wi-Fi."
    if intent.tool_id == "get_cpu_memory_disk_status":
        parts: list[str] = []
        for key, label in (
            ("cpu_percent", "CPU"),
            ("memory_percent", "memory"),
            ("disk_percent", "disk"),
        ):
            value = data.get(key)
            if isinstance(value, int | float):
                parts.append(f"{label} {value:.0f}%")
        if not parts:
            return "I could not read the system load."
        return f"Current load: {', '.join(parts)}."
    if intent.tool_id == "web_search":
        results = data.get("results") or []
        titles = [
            str(item.get("title", "")).strip()
            for item in results
            if isinstance(item, dict) and str(item.get("title", "")).strip()
        ]
        if not titles:
            detail = _humanize_tool_message(result.message)
            return f"{detail}." if detail else "I could not find any results."
        return "Here is what I found: " + "; ".join(titles[:5]) + "."
    if intent.tool_id == "list_windows":
        windows = data.get("windows") or []
        count = int(data.get("count") or len(windows))
        if not windows:
            return "I cannot see any open windows."
        titles = [
            str(item.get("title", "")).strip()
            for item in windows
            if str(item.get("title", "")).strip()
        ]
        unique = list(dict.fromkeys(titles))
        listing = "; ".join(unique[:_MAX_LISTED_WINDOWS])
        hidden = len(unique) - _MAX_LISTED_WINDOWS
        more = f" and {hidden} more" if hidden > 0 else ""
        return f"You have {count} windows open: {listing}{more}."
    # Everything else answers with the tool's own verified sentence: the tool
    # only speaks after it re-read the machine and confirmed the change, and
    # "Moved Chrome to the right half of the screen." beats a template.
    if intent.tool_id in (
        "launch_app",
        "arrange_window",
        "press_keys",
        "set_volume",
        "change_volume",
        "set_brightness",
        "lock_workstation",
        "capture_screen",
        "read_screen_text",
        "create_folder",
        "copy_path",
        "open_folder",
        "read_document",
        "compare_documents",
        "find_in_document",
        "office_document",
        "grant_workspace_access",
        "open_in_editor",
        "run_coding_agent",
        "open_url",
        "browse_to",
        "browser_control",
        "click_element",
        "list_elements",
    ):
        detail = _humanize_tool_message(result.message)
        if detail:
            return f"{detail}."
        return spoken_tool_success(None, result=result)
    if intent.tool_id == "open_web_browser":
        return "Opening your browser."
    return ""


def _recent_history(conversation_id: str) -> list[dict[str, Any]]:
    """Prior turns of this conversation, oldest first, for model continuity.

    Without this the assistant answered every follow-up from scratch, so
    "continue the old conversation" could never work.
    """
    try:
        detail = get_conversation(conversation_id)
    except Exception:  # noqa: BLE001 - history is an optimisation, never fatal
        return []
    if detail is None:
        return []
    history: list[dict[str, Any]] = []
    for message in detail.messages[-_HISTORY_MESSAGES:]:
        role = "assistant" if message.role == "assistant" else "user"
        text = (message.text or "").strip()
        if text:
            history.append({"role": role, "content": text[:_HISTORY_MESSAGE_CHARS]})
    return history


def _last_assistant_message(history: list[dict[str, Any]]) -> str:
    for message in reversed(history):
        if message.get("role") == "assistant":
            content = message.get("content")
            return content if isinstance(content, str) else ""
    return ""


def _previous_request_for_confirmation(history: list[dict[str, Any]]) -> str:
    """The user request that preceded the assistant's confirmation question."""
    last_assistant_index = -1
    for index in range(len(history) - 1, -1, -1):
        if history[index].get("role") == "assistant":
            last_assistant_index = index
            break
    for index in range(last_assistant_index - 1, -1, -1):
        if history[index].get("role") == "user":
            content = history[index].get("content")
            return content if isinstance(content, str) else ""
    return ""


def _is_confirmation_followup(user_input: str, history: list[dict[str, Any]]) -> bool:
    """True when the user is confirming a question the assistant just asked.

    A bare "yes" is only treated as confirmation when the previous assistant
    message actually asked for confirmation, so ordinary yes/no answers to
    factual questions keep their normal flow.
    """
    if not is_confirmation_utterance(user_input):
        return False
    return is_confirmation_question(_last_assistant_message(history))


@dataclass
class ApprovalDecision:
    request_id: str
    decision: str  # "approved_once" | "remembered" | "denied" | "cancelled"


@dataclass
class TurnRecord:
    request_id: str
    conversation_id: str
    user_input: str
    category: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    final_response: str = ""
    error: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    completed_at: str | None = None


def _relevant_tools(  # noqa: PLR0912, PLR0915 - explicit catalog selection
    tools: list[ToolDefinition], user_input: str
) -> list[ToolDefinition]:
    """Tools worth advertising for this sentence, core families first.

    `act` is always advertised, and desktop-control wording additionally pulls
    in the key generic desktop tools (apps, windows, input, vision) so a small
    model has them available even when the sentence only says "take control".
    """
    text = (user_input or "").lower()

    def _hint_matches(hint: str) -> bool:
        return re.search(rf"(?<![a-z0-9]){re.escape(hint)}(?![a-z0-9])", text) is not None

    control_request = _DESKTOP_CONTROL_HINT_RE.search(text) is not None
    editor_request = _is_editor_request(text)
    groups = {"core"}
    for group, hints in _TOOL_GROUP_HINTS.items():
        if any(_hint_matches(hint) for hint in hints):
            groups.add(group)
    essential_ids: set[str] = set()
    if "office" in groups:
        essential_ids.add("office_document")
    if "web" in groups:
        essential_ids.update({"browser_control", "browse_to", "open_application"})
    if "apps" in groups:
        essential_ids.update({"open_application", "launch_app"})
    if editor_request:
        essential_ids.update({"editor_control", "open_application"})
    if control_request:
        essential_ids.update(_KEY_DESKTOP_TOOL_IDS)
    chosen = [tool for tool in tools if tool.group in groups]
    chosen_ids = {tool.id for tool in chosen}
    if control_request or editor_request:
        for tool in tools:
            if tool.id in _KEY_DESKTOP_TOOL_IDS and tool.id not in chosen_ids:
                chosen.append(tool)
                chosen_ids.add(tool.id)
    for tool in tools:
        if tool.id in essential_ids and tool.id not in chosen_ids:
            chosen.append(tool)
            chosen_ids.add(tool.id)
    if "act" not in chosen_ids:
        for tool in tools:
            if tool.id == "act":
                chosen.append(tool)
                chosen_ids.add(tool.id)
                break

    def _sort_key(tool: ToolDefinition) -> tuple[int, str]:
        if control_request or editor_request:
            # For control/editor requests the concrete desktop tools (and act)
            # come first so they survive the cap ahead of unrelated core tools.
            if tool.id == "act":
                rank = 0
            elif tool.id in _KEY_DESKTOP_TOOL_IDS or tool.id in essential_ids:
                rank = 1
            elif tool.group == "core":
                rank = 2
            else:
                rank = 3
        elif tool.id in essential_ids:
            rank = 0
        elif tool.group == "core":
            rank = 0
        elif tool.id == "act":
            rank = 1
        else:
            rank = 2
        return (rank, tool.id)

    chosen.sort(key=_sort_key)
    capped = chosen[:_MAX_CATALOG_TOOLS]
    for essential_id in sorted(essential_ids):
        if essential_id not in chosen_ids or any(tool.id == essential_id for tool in capped):
            continue
        essential_tool = next(tool for tool in chosen if tool.id == essential_id)
        replace_at = next(
            (
                index
                for index in range(len(capped) - 1, -1, -1)
                if capped[index].id not in essential_ids and capped[index].id != "act"
            ),
            None,
        )
        if replace_at is not None:
            capped[replace_at] = essential_tool
        elif not capped:
            capped = [essential_tool]
    if "act" in chosen_ids and not any(tool.id == "act" for tool in capped):
        act_tool = next(tool for tool in chosen if tool.id == "act")
        if capped:
            capped[-1] = act_tool
        else:
            capped = [act_tool]
    return capped


class Orchestrator:
    """Deterministic orchestration loop for a single assistant turn."""

    def __init__(
        self,
        ollama: LLMProvider,
        registry: ToolRegistry,
        policy: PolicyEngine,
        max_tool_iterations: int = DEFAULT_MAX_TOOL_ITERATIONS,
    ) -> None:
        self.llm = ollama
        self.ollama = ollama  # Backward-compatible attribute alias.
        self.registry = registry
        self.policy = policy
        self.max_tool_iterations = max_tool_iterations
        self._approval_decision: ApprovalDecision | None = None
        self._approval_event = asyncio.Event()
        self._recent_calls: deque[str] = deque(maxlen=50)
        self._turn_store: dict[str, TurnRecord] = {}

    # ── public API -------------------------------------------------------

    def set_approval(self, request_id: str, decision: str) -> None:
        """Called by the API when the user responds to an approval card."""
        self._approval_decision = ApprovalDecision(request_id=request_id, decision=decision)
        self._approval_event.set()

    async def run_turn(  # noqa: PLR0912, PLR0915 - explicit turn lifecycle
        self,
        user_input: str,
        conversation_id: str,
        request_id: str,
        model: str | None = None,
    ) -> AsyncIterator[AssistantEvent]:
        """Run one assistant turn, yielding typed events to the UI."""
        turn = TurnRecord(
            request_id=request_id,
            conversation_id=conversation_id,
            user_input=user_input,
            category=CATEGORY_CONVERSATION,
        )
        self._turn_store[request_id] = turn
        turn_started = time.monotonic()

        # Reset approval state and loop-prevention history for this turn.
        self._approval_decision = None
        self._approval_event.clear()
        self._recent_calls.clear()

        try:
            # ── Step 1: accept input, transition to thinking ---------------
            yield StateTransitionEvent(
                from_state=IDLE,
                to_state=THINKING,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            yield TranscriptEvent(
                role="user",
                text=user_input,
                is_final=True,
                turn_id=request_id,
            )

            # ── Step 1b: session control -----------------------------------
            # The desktop owns the active conversation id, so switching
            # sessions is a request to the UI, not a sidecar write.
            session_action = _session_intent(user_input)
            if session_action:
                turn.category = CATEGORY_CONVERSATION
                turn.final_response = (
                    "Starting a new session."
                    if session_action == "new"
                    else "Picking up the previous session."
                )
                yield SessionEvent(action=session_action, conversation_id=conversation_id)
                yield TranscriptEvent(
                    role="assistant",
                    text=turn.final_response,
                    is_final=True,
                    turn_id=request_id,
                )
                turn.completed_at = datetime.now(UTC).isoformat()
                self._persist_turn(turn)
                yield self._turn_latency(turn_started, request_id)
                async for event in self._emit_idle_transition(request_id, conversation_id):
                    yield event
                return

            # ── Step 1c: desktop-control voice/text intents ---------------
            # Mode switches, pending confirm/cancel replies, and status asks
            # are deterministic so they work by voice without a model round.
            try:
                control = self._handle_control_intent(
                    user_input, request_id, conversation_id, turn
                )
            except Exception as exc:  # noqa: BLE001 - control is never fatal
                logger.warning("control_intent_failed", extra={"error": str(exc)})
                control = None
            if control is not None:
                control_events, control_response = control
                turn.category = CATEGORY_CONVERSATION
                turn.final_response = control_response
                for control_event in control_events:
                    yield control_event
                yield TranscriptEvent(
                    role="assistant",
                    text=control_response,
                    is_final=True,
                    turn_id=request_id,
                )
                turn.completed_at = datetime.now(UTC).isoformat()
                self._persist_turn(turn)
                yield self._turn_latency(turn_started, request_id)
                async for event in self._emit_idle_transition(request_id, conversation_id):
                    yield event
                return

            # ── Step 2: classify request ----------------------------------
            conversation_history = _recent_history(conversation_id)
            confirmation_followup = _is_confirmation_followup(
                user_input, conversation_history
            )
            category = self._classify(user_input)
            if confirmation_followup and category == CATEGORY_CONVERSATION:
                # "yes / go ahead / do it" after a confirmation question must
                # enter the tool loop so the action actually runs.
                category = CATEGORY_LOCAL_ACTION
            turn.category = category

            if category == CATEGORY_UNSUPPORTED:
                yield self._turn_latency(turn_started, request_id)
                async for event in self._emit_unsupported(request_id, conversation_id, turn):
                    yield event
                return

            # ── Step 3: retrieve relevant local context -------------------
            context = self._retrieve_context(category, user_input)
            turn.context = context

            # ── Steps 4-10: deterministic loop (streams as it goes) --------
            # Unambiguous requests skip the model entirely: no tool-selection
            # guesswork, no leaked planning text, no simulator latency.
            direct_event, direct_response = self._try_direct_intent(
                user_input, turn, request_id, conversation_id
            )
            if direct_event is not None:
                yield direct_event
            if direct_response is None:
                async for event in self._run_loop(
                    user_input=user_input,
                    category=category,
                    context=context,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    turn=turn,
                    model=model,
                    confirmation_followup=confirmation_followup,
                ):
                    yield event
                final_response = turn.final_response
            else:
                turn.final_response = direct_response
                final_response = direct_response

            # Never let raw tool-call JSON or model wrapper artifacts reach
            # the transcript. Ordinary code fences are preserved.
            if _contains_tool_json(final_response) or _has_model_artifacts(final_response):
                sanitized_final = clean_spoken_text(final_response)
                final_response = sanitized_final or _FALLBACK_APOLOGY
                turn.final_response = final_response

            # Nothing may claim an action that never ran.
            final_response = _guard_completion_claim(turn, final_response, request_id)

            # ── Step 10 (cont.): produce final response -------------------
            if final_response:
                yield TranscriptEvent(
                    role="assistant",
                    text=final_response,
                    is_final=True,
                    turn_id=request_id,
                )

            # ── Step 11: persist turn + audit metadata --------------------
            turn.completed_at = datetime.now(UTC).isoformat()
            self._persist_turn(turn)
            yield self._turn_latency(turn_started, request_id)

            # ── Step 12: stop, return to idle -----------------------------
            async for event in self._emit_idle_transition(request_id, conversation_id):
                yield event

        except Exception as exc:  # noqa: BLE001 — turn-level safety net
            yield AssistantErrorEvent(
                code="internal_error",
                message="An internal error occurred while processing your request.",
                recoverable=True,
                retry_available=True,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            self._complete_turn(turn, "", error=str(exc))
            yield self._turn_latency(turn_started, request_id)
            async for event in self._emit_idle_transition(request_id, conversation_id):
                yield event

    # ── desktop-control intents & act state --------------------------------

    def _get_act_service(self) -> Any | None:
        """Return the act service singleton, or None when unavailable."""
        try:
            # Imported lazily so a broken optional service never breaks chat.
            from jarvis.act.service import get_act_service  # noqa: PLC0415

            return get_act_service()
        except Exception as exc:  # noqa: BLE001 - degrade gracefully
            logger.warning("act_service_unavailable", extra={"error": str(exc)})
            return None

    def _read_act_state(self, service: Any | None = None) -> dict[str, Any]:
        """Best-effort snapshot of the act service state (never raises)."""
        resolved = service if service is not None else self._get_act_service()
        if resolved is None:
            return {}
        try:
            state = resolved.state()
        except Exception as exc:  # noqa: BLE001 - optional state snapshot
            logger.warning("act_state_unavailable", extra={"error": str(exc)})
            return {}
        return state if isinstance(state, dict) else {}

    def _act_state_event(
        self,
        request_id: str,
        conversation_id: str,
        state: dict[str, Any] | None = None,
    ) -> ActStateEvent:
        """Build an ActStateEvent from the current act service state."""
        resolved = state if isinstance(state, dict) else self._read_act_state()
        raw_pending = resolved.get("pending")
        pending = raw_pending if isinstance(raw_pending, dict) else None
        raw_tasks = resolved.get("tasks")
        tasks: list[dict[str, Any]] = (
            [dict(task) for task in raw_tasks if isinstance(task, dict)]
            if isinstance(raw_tasks, list)
            else []
        )
        raw_notes = resolved.get("notes")
        notes: list[str] = (
            [note for note in raw_notes if isinstance(note, str)]
            if isinstance(raw_notes, list)
            else []
        )
        mode = str(resolved.get("mode") or "drive")
        return ActStateEvent(
            mode=mode,
            pending=pending,
            tasks=tasks,
            notes=notes,
            request_id=request_id,
            conversation_id=conversation_id,
        )

    @staticmethod
    def _act_result_dict(result: Any) -> dict[str, Any]:
        """Normalize an ActRunResult (or test double) to a plain dict."""
        to_dict = getattr(result, "to_dict", None)
        if callable(to_dict):
            try:
                data = to_dict()
            except Exception:  # noqa: BLE001 - fall through to attribute view
                data = None
            if isinstance(data, dict):
                return data
        if isinstance(result, dict):
            return dict(result)
        data = {}
        for key in ("ok", "mode", "outcomes", "annotations", "pending", "spoken", "notes", "done"):
            value = getattr(result, key, None)
            if key == "outcomes" and isinstance(value, list):
                data[key] = [
                    outcome.to_dict() if callable(getattr(outcome, "to_dict", None)) else outcome
                    for outcome in value
                ]
            elif (
                key == "pending"
                and value is not None
                and callable(getattr(value, "to_dict", None))
            ):
                data[key] = value.to_dict()
            elif key == "annotations" and isinstance(value, list):
                data[key] = [
                    item.to_dict() if callable(getattr(item, "to_dict", None)) else item
                    for item in value
                ]
            else:
                data[key] = value
        return data

    @staticmethod
    def _act_result_verdict(result_dict: dict[str, Any]) -> str:
        if isinstance(result_dict.get("pending"), dict):
            return "ask"
        return "done" if bool(result_dict.get("ok", True)) else "failed"

    @staticmethod
    def _act_result_detail(result_dict: dict[str, Any]) -> str:
        """Best human sentence from an act result: failure first, then success."""
        outcomes = result_dict.get("outcomes")
        if isinstance(outcomes, list):
            for status in ("failed", "blocked"):
                for outcome in reversed(outcomes):
                    if not isinstance(outcome, dict) or outcome.get("status") != status:
                        continue
                    message = str(outcome.get("message") or "").strip()
                    if message:
                        return message
            for outcome in reversed(outcomes):
                if not isinstance(outcome, dict) or outcome.get("status") != "done":
                    continue
                message = str(outcome.get("message") or "").strip()
                if message:
                    return message
        done_text = result_dict.get("done")
        if isinstance(done_text, str) and done_text.strip():
            return done_text.strip()
        return ""

    @staticmethod
    def _pending_act_reply(pending: Any) -> str:
        if not isinstance(pending, dict):
            return ""
        command = str(
            pending.get("command_raw")
            or pending.get("command")
            or pending.get("summary")
            or pending.get("description")
            or pending.get("action")
            or ""
        ).strip()
        reason = str(pending.get("reason") or "").strip()
        if command and reason:
            detail = f"{command} ({reason})"
        elif command or reason:
            detail = command or reason
        else:
            detail = ""
        if detail:
            return f"I need your confirmation before running {detail}. Say confirm or cancel."
        return "I need your confirmation before continuing. Say confirm or cancel."

    @staticmethod
    def _control_status_response(state: dict[str, Any], base: str) -> str:
        mode = str(state.get("mode") or "drive")
        label = "dry run" if mode == "dry_run" else mode
        text = (base or "").strip() or f"Current mode: {label}."
        lowered = text.lower()
        if mode not in lowered and label not in lowered:
            text = f"{text} Current mode: {label}."
        pending = state.get("pending")
        if isinstance(pending, dict):
            lowered = text.lower()
            if "pending" not in lowered and "confirmation" not in lowered:
                command = str(
                    pending.get("command_raw")
                    or pending.get("command")
                    or pending.get("summary")
                    or ""
                ).strip()
                reason = str(pending.get("reason") or "").strip()
                detail = command or reason or "an action"
                extra = f"Pending confirmation: {detail}"
                if reason and reason not in extra:
                    extra += f" ({reason})"
                extra += ". Say yes to approve or no to cancel."
                text = f"{text} {extra}"
        elif (
            "no pending" not in lowered
            and "no action is pending" not in lowered
            and "no confirmation" not in lowered
        ):
            text = f"{text} No pending confirmation."
        return text

    def _handle_control_intent(  # noqa: PLR0911, PLR0912, PLR0915 - explicit pipeline
        self,
        user_input: str,
        request_id: str,
        conversation_id: str,
        turn: TurnRecord,
    ) -> tuple[list[AssistantEvent], str] | None:
        """Handle mode/confirm/cancel/status intents without the model.

        Returns ``(events, spoken_response)`` when the utterance is a control
        command, or ``None`` when it should follow the normal turn flow.
        Service import/state/execution errors are caught and answered
        gracefully so desktop control can never break the conversation.
        """
        service: Any | None = None
        try:
            # Imported lazily: desktop control is optional and must never
            # prevent ordinary conversation from working.
            from jarvis.act.service import get_act_service  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - optional subsystem
            logger.warning("act_service_import_failed", extra={"error": str(exc)})
        else:
            try:
                service = get_act_service()
            except Exception as exc:  # noqa: BLE001 - optional subsystem
                logger.warning("act_service_unavailable", extra={"error": str(exc)})
                service = None
        state = self._read_act_state(service)
        raw_pending = state.get("pending")
        pending = raw_pending if isinstance(raw_pending, dict) else None
        try:
            intent = parse_control_intent(
                user_input,
                pending=pending,
                current_mode=str(state.get("mode") or "drive"),
            )
        except Exception as exc:  # noqa: BLE001 - fall back to normal flow
            logger.warning("control_intent_parse_failed", extra={"error": str(exc)})
            return None
        if intent is None:
            return None

        events: list[AssistantEvent] = []
        response = (intent.response or "").strip()

        if intent.kind == "mode":
            target = (intent.mode or "").strip()
            if service is None:
                return events, "Desktop control is unavailable right now."
            if not target:
                return events, response or "I could not read the requested control mode."
            try:
                service.set_mode(target)
                fresh = self._read_act_state(service)
                events.append(self._act_state_event(request_id, conversation_id, fresh))
                if not response:
                    response = f"Switched to {target.replace('_', ' ')} mode."
            except Exception as exc:  # noqa: BLE001 - never break conversation
                logger.warning(
                    "control_mode_switch_failed",
                    extra={"error": str(exc), "mode": target},
                )
                fresh = self._read_act_state(service)
                if fresh:
                    events.append(self._act_state_event(request_id, conversation_id, fresh))
                response = f"I could not switch to {target.replace('_', ' ')} mode right now."
            return events, response

        if intent.kind in ("confirm", "cancel"):
            approve = intent.kind == "confirm"
            pending_id = str(pending.get("id") or "") if isinstance(pending, dict) else ""
            if service is None:
                return events, "Desktop control is unavailable right now."
            if not pending_id:
                fresh = self._read_act_state(service)
                if fresh:
                    events.append(self._act_state_event(request_id, conversation_id, fresh))
                default = (
                    "There is nothing waiting for confirmation."
                    if approve
                    else "There is nothing to cancel."
                )
                return events, default
            started = time.monotonic()
            try:
                result = service.confirm(pending_id, approve)
                result_dict = self._act_result_dict(result)
            except Exception as exc:  # noqa: BLE001 - never break conversation
                logger.warning("act_confirm_failed", extra={"error": str(exc)})
                fresh = self._read_act_state(service)
                if fresh:
                    events.append(self._act_state_event(request_id, conversation_id, fresh))
                return events, (
                    "I could not complete that confirmation."
                    if approve
                    else "I could not cancel that action."
                )
            duration_ms = (time.monotonic() - started) * 1000.0
            verdict = self._act_result_verdict(result_dict)
            results_ok = bool(result_dict.get("ok", True))
            detail = self._act_result_detail(result_dict)
            turn.tool_calls.append(
                {
                    "tool_id": "act",
                    "arguments": {"confirmation_id": pending_id, "approve": approve},
                    "source": "control_intent",
                }
            )
            turn.tool_results.append(
                {
                    "tool_id": "act",
                    "ok": results_ok,
                    "verdict": verdict,
                    "message": detail,
                    "duration_ms": round(duration_ms, 3),
                }
            )
            events.append(
                ToolResultEvent(
                    tool_id="act",
                    success=results_ok,
                    result=result_dict,
                    error=None if results_ok else (detail or "act failed"),
                    duration_ms=duration_ms,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    verdict=verdict,
                )
            )
            fresh = self._read_act_state(service)
            events.append(self._act_state_event(request_id, conversation_id, fresh))
            if verdict == "ask":
                response = (
                    self._pending_act_reply(result_dict.get("pending"))
                    or response
                    or "I need your confirmation before continuing. Say confirm or cancel."
                )
            elif not results_ok:
                response = f"That did not work: {detail}" if detail else "That did not work."
            elif not approve:
                response = response or "Cancelled; nothing was run."
            else:
                response = (
                    spoken_tool_success(detail)
                    if detail
                    else (response or "Approved and completed.")
                )
            return events, response

        if intent.kind == "status":
            fresh = self._read_act_state(service) or state
            events.append(self._act_state_event(request_id, conversation_id, fresh))
            return events, self._control_status_response(fresh, response)

        return events, response or "Done."

    # ── direct intent dispatch ---------------------------------------------

    def _try_direct_intent(
        self,
        user_input: str,
        turn: TurnRecord,
        request_id: str,
        conversation_id: str,
    ) -> tuple[ToolResultEvent | None, str | None]:
        """Answer an unambiguous request without the model.

        Returns (tool_result_event, response). A (None, None) pair means the
        request needs the model, or that policy wants an approval card — the
        regular tool loop handles confirmation in that case.
        """
        intents = plan_intent_sequence(user_input)
        if not intents:
            return None, None
        # Authorize every step before running any of them: a half-finished
        # sequence would leave the desktop in a state nobody asked for.
        for intent in intents:
            tool = self.registry.get(intent.tool_id)
            if tool is None:
                return None, None
            definition = tool.definition
            policy_result = self.policy.evaluate(
                tool_id=intent.tool_id,
                args=intent.args,
                risk_level=RiskLevel(int(definition.risk_level)),
                permission_category=definition.permission_category,
            )
            if policy_result.decision.value != "allow":
                return None, None

        responses: list[str] = []
        last_event: ToolResultEvent | None = None
        for intent in intents:
            started = time.monotonic()
            result = self.registry.execute(intent.tool_id, intent.args)
            duration_ms = (time.monotonic() - started) * 1000
            turn.tool_calls.append(
                {
                    "tool_id": intent.tool_id,
                    "arguments": intent.args,
                    "source": "direct_intent",
                }
            )
            turn.tool_results.append(
                {
                    "tool_id": intent.tool_id,
                    "ok": result.ok,
                    "verdict": result.verdict or ("done" if result.ok else "failed"),
                }
            )
            response = format_direct_result(intent, result)
            if response:
                responses.append(response)
            last_event = ToolResultEvent(
                tool_id=intent.tool_id,
                success=result.ok,
                error=result.message if not result.ok else None,
                duration_ms=duration_ms,
                request_id=request_id,
                conversation_id=conversation_id,
                verdict=result.verdict or ("done" if result.ok else "failed"),
            )
        return last_event, (" ".join(responses) or None)

    # ── classification -----------------------------------------------------

    def _classify(self, user_input: str) -> str:  # noqa: PLR0911
        """Heuristic request classification (Phase 3; may be LLM-based later).

        Not a security boundary — the policy engine enforces authorization.
        Only imperative/request forms classify as actions; bare keywords in
        ordinary chatter must not start a tool-proposal chain.
        """
        text = user_input.lower().strip()
        if (
            _DATETIME_REQUEST.search(text)
            or _WEB_SEARCH_REQUEST.search(text)
            or _NEWS_REQUEST.search(text)
            or _NETWORK_REQUEST.search(text)
        ):
            return CATEGORY_LOCAL_ACTION
        if _MEMORY_REQUEST.search(text):
            return CATEGORY_MEMORY
        if _SCHEDULED_REQUEST.search(text):
            return CATEGORY_SCHEDULED
        if _is_editor_request(user_input):
            return CATEGORY_LOCAL_ACTION
        if _DOCUMENT_REQUEST.search(text):
            return CATEGORY_DOCUMENT
        if _is_office_or_browser_action_request(text):
            return CATEGORY_LOCAL_ACTION
        if _ACTION_VERB_REQUEST.search(text):
            return CATEGORY_LOCAL_ACTION
        if _PC_CONTROL_REQUEST.search(text):
            return CATEGORY_LOCAL_ACTION
        # Checked last: an explicit news/headlines request still needs the news
        # tool even when it is phrased loosely ("share market news of today").
        if _NEWS_KEYWORD.search(text):
            return CATEGORY_LOCAL_ACTION
        return CATEGORY_CONVERSATION

    def _retrieve_context(self, category: str, user_input: str) -> dict[str, Any]:
        """Step 3: retrieve local context using read-only tools."""
        context: dict[str, Any] = {}
        if category in (CATEGORY_MEMORY, CATEGORY_CONVERSATION):
            result = self.registry.execute("search_local_memories", {"query": user_input})
            context["memories"] = result.result if result.ok else {}
        if category in (CATEGORY_DOCUMENT, CATEGORY_KNOWLEDGE):
            result = self.registry.execute("search_indexed_documents", {"query": user_input})
            context["documents"] = result.result if result.ok else {}
        return context

    async def _resolve_model(self, requested: str | None) -> str | None:
        """Resolve which model to use: explicit request, config, then first installed.

        Auto-picking skips models that cannot hold a text conversation:
        embeddings, and audio/omni/vision models that emit scratchpad text or
        garbage when asked a plain question. Returns None when no model is
        available (caller emits a model_missing error, never a spoken error).
        """
        if requested:
            return requested
        if settings.ollama_chat_model:
            return settings.ollama_chat_model
        try:
            installed = await self.llm.list_models()
        except Exception:  # noqa: BLE001 — best-effort fallback
            return None
        for name in installed:
            if is_chat_capable_model(name):
                return name
        return installed[0] if installed else None

    # ── core loop ----------------------------------------------------------

    async def _run_loop(  # noqa: PLR0912 - explicit turn loop
        self,
        user_input: str,
        category: str,
        context: dict[str, Any],
        request_id: str,
        conversation_id: str,
        turn: TurnRecord,
        model: str | None = None,
        *,
        confirmation_followup: bool | None = None,
    ) -> AsyncIterator[AssistantEvent]:
        """Steps 4-10: at most `max_tool_iterations` tool rounds, then final answer.

        Yields events as they are produced (streaming) and always finishes with
        a non-empty ``turn.final_response`` when the model is reachable.
        """
        history = _recent_history(conversation_id)
        if confirmation_followup is None:
            confirmation_followup = _is_confirmation_followup(user_input, history)
        previous_request = (
            _previous_request_for_confirmation(history) if confirmation_followup else ""
        )
        system_prompt = self._system_prompt(category, context)
        if confirmation_followup:
            instruction = _CONFIRMATION_EXECUTE_INSTRUCTION
            if previous_request:
                instruction += (
                    f' The action the user already asked for is: "{previous_request[:300]}".'
                )
            system_prompt = f"{system_prompt}\n{instruction}"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *history,
            {"role": "user", "content": user_input},
        ]
        turn.final_response = ""

        resolved_model = await self._resolve_model(model)
        if resolved_model is None:
            yield AssistantErrorEvent(
                code="model_missing",
                message=(
                    "No language model is available. Pull a model with "
                    "'ollama pull qwen2.5:3b' (or set one in the backend .env "
                    "as JARVIS_OLLAMA_CHAT_MODEL) and select it on the "
                    "Models screen."
                ),
                recoverable=True,
                retry_available=False,
                request_id=request_id,
                conversation_id=conversation_id,
            )
            return

        tool_categories = (
            CATEGORY_LOCAL_ACTION,
            CATEGORY_SCHEDULED,
            CATEGORY_MEMORY,
            CATEGORY_DOCUMENT,
        )

        if category in tool_categories:
            catalog_query = (
                f"{previous_request} {user_input}" if previous_request else user_input
            )
            catalog = "\n".join(
                f"- {tool.id}: {tool.description} "
                f"args={json.dumps(tool.input_schema.get('properties', {}))}"
                for tool in _relevant_tools(self.registry.list_tools(), catalog_query)
            )
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Available tools (use only these exact ids):\n"
                        f"{catalog}\n"
                        "You are an authorized desktop controller: execute desktop "
                        "actions without asking for blanket permission. Benign "
                        "desktop tools run directly; some Level 2 tools such as "
                        "close_application show an approval card and need the user's "
                        "approval; Level 3 destructive tools (delete_path, move_path, "
                        "rename_path, sleep_pc, empty_recycle_bin, run_coding_agent) "
                        "are denied by policy, so never promise or pretend to run "
                        "them. Risky act commands like pressing Enter or clicking a "
                        "confirmation use the act confirmation pill: wait for the "
                        "user and never self-confirm. "
                        "Prefer the concrete tool that does the job: launch_app or "
                        "open_application to start anything installed, open_url or "
                        "browse_to for websites, browser_control for browser "
                        "interaction (read_page, new_tab, close_tab, next_tab, "
                        "prev_tab, reopen_tab, select_tab, scroll, click_link, "
                        "search, back, forward, reload, open_url), "
                        "arrange_window or focus_window to "
                        "move or snap a window, type_text, press_keys, click_at or "
                        "click_element to drive an app, office_document to change an "
                        "Excel or Word file, read_document/compare_documents for "
                        "files, capture_screen or read_screen_text to see the screen, "
                        "and set_volume, set_brightness, lock_workstation or "
                        "battery_status for the machine. "
                        "Use 'act' for multi-step mouse, keyboard, or app UI work: "
                        "one command per line, for example open gmail, click #1, "
                        'type #1 "hello", scroll down, press ctrl+s, wait 1, say done. '
                        "Act runs in drive mode by default and executes for real; "
                        "the user can switch modes by voice with take control, drive "
                        "mode, guide mode, background mode, or dry run, and can "
                        "confirm or cancel pending actions by voice. "
                        "Use windows_agent only when no concrete tool fits. "
                        "Speak verdicts honestly: done = checked and true, say it "
                        "succeeded; unverified = request sent but not confirmed, say "
                        "so plainly; failed = did not happen; ask = nothing done yet; "
                        "started = under way, do not claim completion. "
                        "Propose at most one tool call. If no tool is needed, answer "
                        "the user directly in plain text. "
                        + _TOOL_CALL_JSON_GUIDANCE
                        + " "
                        + _NATURAL_CONVERSATION_RULES
                    ),
                }
            )

        tool_rounds = 0
        while category in tool_categories and tool_rounds < self.max_tool_iterations:
            tool_rounds += 1
            events: list[AssistantEvent] = []
            should_stop, proposal_text = await self._handle_tool_category(
                messages=messages,
                category=category,
                context=context,
                request_id=request_id,
                conversation_id=conversation_id,
                turn=turn,
                events=events,
                model=resolved_model,
                confirmation_followup=confirmation_followup,
            )
            for event in events:
                yield event
            if should_stop:
                # A text-only "proposal" is still raw model output and is often
                # a reasoning trace ("The conversation shows that the user is
                # asking for information about a meeting"), so it goes through
                # the same guard as a streamed answer.
                cleaned_proposal = clean_spoken_text(proposal_text)
                if cleaned_proposal:
                    turn.final_response = cleaned_proposal
                    return
                # Empty or pure scratchpad → fall through to a streamed answer.
                break

        # Final conversational answer: streamed token by token. Also the safety
        # net when the tool loop was exhausted without a spoken answer.
        chunks: list[str] = []
        async for event in self._stream_conversational(
            messages,
            request_id,
            turn_id=request_id,
            model=resolved_model,
            reject_confirmation_question=confirmation_followup,
        ):
            if isinstance(event, StreamChunkEvent):
                chunks.append(event.delta)
            yield event
        raw_answer = "".join(chunks)
        if _contains_tool_json(raw_answer) or _has_model_artifacts(raw_answer):
            sanitized_answer = clean_spoken_text(raw_answer)
            turn.final_response = sanitized_answer or (_FALLBACK_APOLOGY if raw_answer else "")
        else:
            turn.final_response = raw_answer

    async def _handle_tool_category(  # noqa: PLR0911, PLR0912, PLR0913, PLR0915 - explicit pipeline
        self,
        messages: list[dict[str, Any]],
        category: str,
        context: dict[str, Any],
        request_id: str,
        conversation_id: str,
        turn: TurnRecord,
        events: list[AssistantEvent],
        model: str | None = None,
        *,
        confirmation_followup: bool = False,
    ) -> tuple[bool, str]:
        """Handle one tool-proposal iteration (Steps 4-9).

        Returns (should_stop, final_response). If should_stop is True, the
        caller should break out of the iteration loop. Otherwise the caller
        continues to the next iteration (tool result was fed back to model).
        """
        # ── Step 4: request a structured tool proposal ----------------------
        proposal = await self._request_tool_proposal(messages, request_id, model)
        if not proposal.get("tool_calls"):
            # A model that put a tool call in `text` instead of `tool_calls`
            # still gets its action executed before anything is spoken.
            recovered = self._recover_proposal_from_text(
                str(proposal.get("text", "") or ""), source="proposal_text"
            )
            if recovered is not None:
                proposal = recovered
        turn.tool_calls.append(proposal)

        tool_calls = proposal.get("tool_calls", [])
        if not tool_calls:
            # The model declined to call a tool. Its `text` field is often
            # scratchpad ("No tool call is needed. The user's request is ...")
            # or a bare verdict echo, so clean it and, when nothing usable
            # survives, return empty so the caller streams a real answer.
            final_response = clean_spoken_text(str(proposal.get("text", "")))
            if confirmation_followup and (
                not final_response or is_confirmation_question(final_response)
            ):
                # The user already said yes; a repeated confirmation question
                # must not be spoken. Push the model to emit the tool call.
                messages.append(
                    {"role": "user", "content": _CONFIRMATION_RETRY_INSTRUCTION}
                )
                return False, ""
            if not final_response:
                return True, ""
            events.append(
                TranscriptEvent(
                    role="assistant",
                    text=final_response,
                    is_final=False,
                    turn_id=request_id,
                )
            )
            return True, final_response

        # Execute at most one tool per iteration (deterministic).
        tool_call = tool_calls[0]
        tool_id = str(tool_call.get("tool_id", ""))
        args = tool_call.get("arguments", {})
        if not isinstance(args, dict):
            args = {}
        # Unwrap common {"args": {...}} wrapper produced by some models.
        if len(args) == 1 and "args" in args and isinstance(args["args"], dict):
            args = args["args"]
        args = self._normalize_tool_arguments(tool_id, args)

        # ── Step 5: validate proposal --------------------------------------
        validation = self._validate_proposal(tool_id, args)
        if not validation.ok:
            events.append(
                ToolResultEvent(
                    tool_id=tool_id,
                    success=False,
                    error=validation.error,
                    duration_ms=0.0,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    verdict="failed",
                )
            )
            # Feed error back to model and continue (one more chance).
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Tool proposal validation failed: {validation.error}. "
                        "Reply conversationally or propose a valid tool."
                    ),
                }
            )
            return False, ""

        # ── Step 6: policy evaluation --------------------------------------
        tool = self.registry.get(tool_id)
        definition = tool.definition if tool else None
        risk_level = RiskLevel(int(definition.risk_level)) if definition else RiskLevel.LEVEL_3
        category_name = definition.permission_category if definition else "unknown"
        policy_result = self.policy.evaluate(
            tool_id=tool_id,
            args=args,
            risk_level=risk_level,
            permission_category=category_name,
        )

        # Emit a proposal event only when the user actually has to decide;
        # allowed tools execute immediately without a dangling approval card.
        if policy_result.decision.value == "require_approval":
            events.append(
                ToolProposalEvent(
                    tool_id=tool_id,
                    arguments=args,
                    risk_level=int(risk_level),
                    reason=policy_result.reason,
                    expected_effect=self._expected_effect(tool_id, args),
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
            )

        # ── Step 7: approval --------------------------------------
        if policy_result.decision.value == "deny":
            events.append(
                ToolResultEvent(
                    tool_id=tool_id,
                    success=False,
                    error="denied by policy",
                    duration_ms=0.0,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    verdict="failed",
                )
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"The requested action '{tool_id}' was denied: "
                        f"{policy_result.reason}. Reply conversationally."
                    ),
                }
            )
            return False, ""

        if policy_result.decision.value == "require_approval":
            # Wait for the user's approval decision.
            events.append(
                StateTransitionEvent(
                    from_state=THINKING,
                    to_state=AWAITING_APPROVAL,
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
            )
            decision = await self._await_approval(request_id)
            events.append(
                StateTransitionEvent(
                    from_state=AWAITING_APPROVAL,
                    to_state=THINKING,
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
            )

            if decision.decision in ("denied", "cancelled"):
                events.append(
                    ToolResultEvent(
                        tool_id=tool_id,
                        success=False,
                        error=f"user {decision.decision}",
                        duration_ms=0.0,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        verdict="failed",
                    )
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"The user {decision.decision} the action '{tool_id}'. "
                            "Reply conversationally."
                        ),
                    }
                )
                return False, ""

            # approved_once or remembered → proceed.
            if decision.decision == "remembered" and policy_result.remembered_permission_id:
                pass  # permission already recorded by policy engine

        # ── Step 8: execute one approved action -------------------
        events.append(
            StateTransitionEvent(
                from_state=THINKING,
                to_state=EXECUTING,
                request_id=request_id,
                conversation_id=conversation_id,
            )
        )

        # Loop prevention: hash the tool call and reject repeats.
        call_hash = self._call_hash(tool_id, args)
        if call_hash in self._recent_calls:
            events.append(
                ToolResultEvent(
                    tool_id=tool_id,
                    success=False,
                    error="repeated tool call rejected (loop prevention)",
                    duration_ms=0.0,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    verdict="failed",
                )
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Repeated call to '{tool_id}' was rejected to prevent a loop. "
                        "Reply conversationally."
                    ),
                }
            )
            events.append(
                StateTransitionEvent(
                    from_state=EXECUTING,
                    to_state=THINKING,
                    request_id=request_id,
                    conversation_id=conversation_id,
                )
            )
            return False, ""
        self._recent_calls.append(call_hash)

        result = self.registry.execute(tool_id, args)
        turn.tool_results.append(
            {
                "tool_id": tool_id,
                "args": args,
                "ok": result.ok,
                "verdict": result.verdict,
                "error_code": result.error_code,
                "message": result.message,
                "duration_ms": result.duration_ms,
            }
        )

        events.append(
            ToolResultEvent(
                tool_id=tool_id,
                success=result.ok,
                # A failed act run still carries structured outcomes (blocked or
                # failed steps, pending confirmations) that the UI renders. Other
                # tools keep the historical success-only result payload.
                result=result.result if (result.ok or tool_id == "act") else None,
                error=result.error_code or result.message,
                duration_ms=result.duration_ms,
                request_id=request_id,
                conversation_id=conversation_id,
                verdict=result.verdict or ("done" if result.ok else "failed"),
            )
        )
        if tool_id == "act":
            # Keep the UI's mode/pending/tasks/notes in sync with the service.
            events.append(self._act_state_event(request_id, conversation_id))
        events.append(
            StateTransitionEvent(
                from_state=EXECUTING,
                to_state=THINKING,
                request_id=request_id,
                conversation_id=conversation_id,
            )
        )

        # ── Step 9: answer honestly, then return the result to the model ------
        verdict = result.verdict or ("done" if result.ok else "failed")
        if verdict == "done":
            # Speak the verified outcome ourselves and stop. Returning to the
            # model for a second round is what produced the silent failures:
            # it re-proposed the same call, loop prevention rejected it, and
            # the turn ended on the canned "I did not get a reply" line even
            # though the action had already succeeded.
            final_response = spoken_tool_success(result.message, result=result)
            events.append(
                TranscriptEvent(
                    role="assistant",
                    text=final_response,
                    is_final=False,
                    turn_id=request_id,
                )
            )
            return True, final_response
        if verdict in ("unverified", "failed", "ask", "started"):
            # Asking a small model to rephrase a non-success verdict produced
            # the bare word "unverified" as the whole reply. Say it ourselves.
            pending_reply = ""
            if verdict == "ask" and tool_id == "act" and isinstance(result.result, dict):
                pending_reply = self._pending_act_reply(result.result.get("pending"))
            final_response = pending_reply or honest_tool_reply(
                tool_id, verdict, result.message
            )
            events.append(
                TranscriptEvent(
                    role="assistant",
                    text=final_response,
                    is_final=False,
                    turn_id=request_id,
                )
            )
            return True, final_response

        sanitized = self._sanitize_for_model(result)
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Tool '{tool_id}' result: {json.dumps(sanitized)[:2000]}. "
                    "Verdict meanings: done = verified, speak as completed; "
                    "unverified = request sent but not confirmed — say you could "
                    "not confirm it, never claim success; failed = did not happen; "
                    "ask = nothing was done. "
                    "Produce the final user-facing answer."
                ),
            }
        )
        return False, ""

    # ── turn lifecycle helpers --------------------------------------------

    async def _emit_unsupported(
        self, request_id: str, conversation_id: str, turn: TurnRecord
    ) -> AsyncIterator[AssistantEvent]:
        """Yield events for an unsupported request, then complete the turn."""
        yield AssistantErrorEvent(
            code="unsupported_request",
            message="This request is not supported by JARVIS in this version.",
            recoverable=True,
            retry_available=False,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        yield StateTransitionEvent(
            from_state=THINKING,
            to_state=IDLE,
            request_id=request_id,
            conversation_id=conversation_id,
        )
        self._complete_turn(turn, "", error="unsupported_request")

    async def _emit_idle_transition(
        self, request_id: str, conversation_id: str
    ) -> AsyncIterator[AssistantEvent]:
        """Yield the transition back to idle, logging persistence failures."""
        try:
            yield StateTransitionEvent(
                from_state=THINKING,
                to_state=IDLE,
                request_id=request_id,
                conversation_id=conversation_id,
            )
        except Exception as exc:  # noqa: BLE001 — persistence failure must not break the turn
            logger.warning("turn_persistence_failed", extra={"error": str(exc)})

    # ── helpers ------------------------------------------------------------

    def _turn_latency(self, started: float, request_id: str) -> LatencyMetricEvent:
        """Measured wall-clock duration of the whole turn (monotonic clock)."""
        return LatencyMetricEvent(
            name="total_turn",
            duration_ms=(time.monotonic() - started) * 1000.0,
            turn_id=request_id,
        )

    def _user_data_context(self, context: dict[str, Any]) -> str:
        """Best-effort saved user-data block for the prompt (never fatal)."""
        front_app = context.get("front_app")
        front_app = front_app.strip() if isinstance(front_app, str) else None
        try:
            # Imported lazily: user data is optional prompt context and this
            # keeps orchestration importable even if the store is unavailable.
            from jarvis.userdata.store import get_user_data_store  # noqa: PLC0415

            store = get_user_data_store()
            try:
                text = (
                    store.context_for_prompt(front_app=front_app)
                    if front_app
                    else store.context_for_prompt()
                )
            except TypeError:
                text = store.context_for_prompt()
        except Exception:  # noqa: BLE001 - prompt data is optional
            return ""
        text = (text or "").strip()
        # Ensure per-app notes appear even when no front app is known, without
        # duplicating notes the store already rendered.
        try:
            snapshot = store.snapshot()
        except Exception:  # noqa: BLE001 - optional enhancement
            snapshot = {}
        app_notes = snapshot.get("app_notes") if isinstance(snapshot, dict) else None
        if isinstance(app_notes, dict):
            extra: list[str] = []
            for app, notes in app_notes.items():
                if not isinstance(notes, list):
                    continue
                cleaned = [str(note).strip() for note in notes if str(note).strip()]
                if cleaned and not all(note in text for note in cleaned):
                    extra.append(f"- {app}: " + "; ".join(cleaned))
            if extra:
                block = "App notes:\n" + "\n".join(extra)
                text = f"{text}\n{block}" if text else block
        return text[:4000]

    def _system_prompt(self, category: str, context: dict[str, Any]) -> str:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        user_data = self._user_data_context(context)
        user_data_block = user_data or "User data: none saved."
        act_state = self._read_act_state()
        act_mode = str(act_state.get("mode") or "drive")
        pending = act_state.get("pending")
        pending_note = ""
        if isinstance(pending, dict):
            command = str(pending.get("command_raw") or pending.get("command") or "").strip()
            if command:
                pending_note = (
                    f"A desktop action is waiting for confirmation: {command}. "
                )
        guidance = (
            "Desktop control authorization: you are an authorized desktop "
            "controller for the user's own machine. Desktop actions are "
            "authorized — execute them for real without asking for blanket "
            "permission. Benign desktop tools run directly; some Level 2 tools "
            "such as close_application show an approval card and need user "
            "approval; Level 3 destructive tools (delete_path, move_path, "
            "rename_path, sleep_pc, empty_recycle_bin, run_coding_agent) are "
            "denied by policy, so never promise or pretend to run them. "
            f"Current act mode: {act_mode}. {pending_note}"
            "Tool guidance: "
            "(a) 'act' runs a desktop command script with one command per line; "
            "commands include move/click/double/drag/scroll/type/press/hold/"
            "release/wait/inspect/copy/find/open/focus/say/done/note, drawing "
            "verbs point/box/highlight/circle/ellipse/arrow/step/label/clear, "
            "and task add/done/activate/list. Use 'click #N' or 'type #N' with "
            "element references when available. Modes: dry_run plans without "
            "executing anything; background blocks pointer movement; guide only "
            "draws annotations; drive is the default and executes for real. "
            "Sensitive commands pause for user confirmation — never claim a "
            "pending command ran. Risky Enter/click confirmations use the act "
            "confirmation pill: wait for the user's approval and never "
            "self-confirm. The user can change mode by voice: 'take control' "
            "or 'drive mode' switches to drive, 'guide mode' to guide, "
            "'background mode' to background, and 'dry run' to dry_run. When a "
            "confirmation is pending the user can say 'confirm', 'approve' or "
            "'go ahead', or 'cancel' or 'stop' — those voice commands are "
            "handled automatically. "
            "(b) 'user_data' lets you list, add, update, or remove the user's "
            "bookmarks, shortcuts, apps, app notes, and preferences. When the "
            "user asks you to remember, change, or delete one of these, use "
            "this tool and present only what it returns; never invent stored "
            "entries. "
            "(c) There are no built-in site, app, or shortcut tables. Resolve "
            "names from the user's request or the saved user data above and use "
            "generic tools (for example launch_app for programs, open_url or "
            "web_search for the web, and press_keys or act for shortcuts). "
            "For browser interaction use browser_control: read_page to read "
            "the visible page, new_tab, close_tab, next_tab, prev_tab, "
            "reopen_tab and select_tab for tabs, scroll, click_link, search, "
            "back, forward, reload and open_url; use browse_to or open_url to "
            "open a URL or website directly. "
            "Prefer concrete tools or 'act' over asking: supply a common URL or "
            "well-known URL from your own knowledge when the request clearly "
            "names one (for example Gmail is https://mail.google.com); "
            "otherwise ask the user instead of guessing. "
            + _TOOL_CALL_JSON_GUIDANCE
            + " "
            + _NATURAL_CONVERSATION_RULES
        )
        return (
            "You are JARVIS, a privacy-first local desktop assistant and "
            "authorized desktop controller. "
            "You use the configured language-model provider under the user's "
            "local-first privacy policy. "
            f"Current request category: {category}. "
            f"Current local date and time: {now}. "
            "Available context: " + json.dumps(context)[:1000] + ". "
            f"User data context:\n{user_data_block}\n"
            f"{guidance} "
            "Rules: (1) Never pretend you performed an action you did not. "
            "(2) Desktop actions are authorized and execute for real without "
            "asking for blanket permission; benign desktop tools run directly "
            "without a prompt. Some Level 2 tools (for example "
            "close_application) show an approval card and need user approval, "
            "while Level 3 destructive tools (delete_path, move_path, "
            "rename_path, sleep_pc, empty_recycle_bin, run_coding_agent) are "
            "denied by policy — do not promise or pretend them. Never claim an "
            "approval-card action happened before it is approved. "
            "(3) Never execute shell, eval, or arbitrary commands. "
            "(4) Keep responses concise and helpful. "
            "(5) Every tool result carries a verdict you must speak honestly: "
            "'done' means checked and true — say it succeeded; "
            "'unverified' means the request went out but stayed unconfirmed — "
            "say so plainly, never claim success; "
            "'failed' means it did not happen — say why using the message; "
            "'ask' means nothing was done — say what is needed before acting; "
            "'started' means it is under way, outcome to follow — "
            "say so and do not claim completion. "
            "(6) Never say you will call a tool unless you are emitting a tool "
            "call in this turn. If you already know the answer (for example the "
            "current date and time above), answer directly. "
            "(7) Never describe your own process. Do not write phrases such as "
            "'No tool call is needed', 'asks for clarification', 'I will inform "
            "them', 'Let me check', or any planning/annotation text. Do not "
            "repeat the user's question. Answer only the user's request, in one "
            "to three sentences unless more detail was asked for. "
            "When proposing a tool, output ONLY the structured JSON per the schema. "
            "When answering conversationally, output plain text only."
        )

    def _proposal_recovery_context(self) -> tuple[set[str], dict[str, list[str]]]:
        """Registry tool ids and required argument names for proposal recovery."""
        tool_ids: set[str] = set()
        required_args: dict[str, list[str]] = {}
        for definition in self.registry.list_tools():
            tool_ids.add(definition.id)
            required = definition.input_schema.get("required", [])
            if isinstance(required, list):
                names = [name for name in required if isinstance(name, str)]
                if names:
                    required_args[definition.id] = names
        return tool_ids, required_args

    @staticmethod
    def _log_proposal_recovered(proposal: dict[str, Any], source: str) -> None:
        raw_calls = proposal.get("tool_calls")
        tool_ids: list[str] = (
            [
                call["tool_id"]
                for call in raw_calls
                if isinstance(call, dict) and isinstance(call.get("tool_id"), str)
            ]
            if isinstance(raw_calls, list)
            else []
        )
        log_event(
            "jarvis.orchestration.orchestrator",
            "tool_proposal_recovered",
            details={"source": source, "tool_ids": tool_ids},
        )

    def _normalize_proposal(  # noqa: PLR0912 - tolerant proposal shapes
        self,
        proposal: Any,
        tool_ids: set[str],
        required_args: dict[str, list[str]],
    ) -> dict[str, Any]:
        """Normalize a structured proposal, recovering malformed shapes."""
        if not isinstance(proposal, dict):
            text = "" if proposal is None else str(proposal)
            recovered = self._try_recover_proposal(
                text, tool_ids, required_args, source="structured"
            )
            return recovered or {"tool_calls": [], "text": ""}

        raw_text = proposal.get("text", "")
        text = raw_text if isinstance(raw_text, str) else ""
        raw_calls = proposal.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            normalized_calls: list[dict[str, Any]] = []
            malformed = False
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    malformed = True
                    break
                call_tool = raw_call.get("tool_id")
                call_args = raw_call.get("arguments")
                if (
                    not isinstance(call_tool, str)
                    or not call_tool.strip()
                    or not isinstance(call_args, dict)
                ):
                    malformed = True
                    break
                normalized_calls.append(
                    {"tool_id": call_tool.strip(), "arguments": call_args}
                )
            if not malformed:
                return {"tool_calls": normalized_calls, "text": text}

        # Missing/empty/malformed tool_calls: let the recovery helper salvage
        # a tool call from a single-call object, pseudo text, or fenced JSON.
        # Try the model's `text` field first because small models often put
        # fenced {"action": ..., "args": {...}} JSON there.
        candidates: list[str] = []
        if text.strip():
            candidates.append(text)
        fallback_text = proposal.get("fallback_text")
        if isinstance(fallback_text, str) and fallback_text.strip():
            if fallback_text not in candidates:
                candidates.append(fallback_text)
        wrapper_keys = set(proposal) - {"tool_calls", "text", "fallback_text"}
        if wrapper_keys or "tool_calls" in proposal:
            try:
                dumped = json.dumps(proposal)
            except (TypeError, ValueError):
                dumped = ""
            if dumped and dumped not in candidates:
                candidates.append(dumped)
        for candidate in candidates:
            recovered = self._try_recover_proposal(
                candidate, tool_ids, required_args, source="structured"
            )
            if recovered is not None and recovered.get("tool_calls"):
                return recovered
        return {"tool_calls": [], "text": text}

    def _try_recover_proposal(
        self,
        text: str,
        tool_ids: set[str],
        required_args: dict[str, list[str]],
        *,
        source: str,
    ) -> dict[str, Any] | None:
        if not text or not text.strip():
            return None
        try:
            recovered = recover_proposal(
                text,
                tool_ids=tool_ids,
                required_args=required_args,
            )
        except Exception:  # noqa: BLE001 - recovery must never break a turn
            return None
        if not isinstance(recovered, dict):
            return None
        recovered_calls = recovered.get("tool_calls")
        if not isinstance(recovered_calls, list) or not recovered_calls:
            return None
        self._log_proposal_recovered(recovered, source)
        return recovered

    def _recover_proposal_from_text(self, text: str, *, source: str) -> dict[str, Any] | None:
        """Recover a tool call from model prose/fenced JSON using the registry."""
        tool_ids, required_args = self._proposal_recovery_context()
        return self._try_recover_proposal(text, tool_ids, required_args, source=source)

    async def _fallback_plain_proposal(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> str:
        """Plain streamed/chat fallback when structured proposals are empty."""
        fallback_messages = [
            *messages,
            {"role": "system", "content": _PROPOSAL_FALLBACK_INSTRUCTION},
        ]
        try:
            stream_fn = getattr(self.llm, "chat_stream", None)
            if callable(stream_fn):
                parts: list[str] = []

                async def _collect() -> None:
                    produced = stream_fn(
                        messages=fallback_messages,
                        temperature=0.1,
                        model=model,
                    )
                    if hasattr(produced, "__aiter__"):
                        stream = produced.__aiter__()
                        parts.extend(
                            [
                                delta
                                async for delta in stream
                                if isinstance(delta, str) and delta
                            ]
                        )
                        return
                    awaited = await produced
                    if isinstance(awaited, str):
                        parts.append(awaited)
                    elif hasattr(awaited, "__aiter__"):
                        stream = awaited.__aiter__()
                        parts.extend(
                            [
                                delta
                                async for delta in stream
                                if isinstance(delta, str) and delta
                            ]
                        )

                await asyncio.wait_for(_collect(), timeout=TOOL_PROPOSAL_TIMEOUT_S)
                return "".join(parts)
            chat_fn = getattr(self.llm, "chat", None)
            if callable(chat_fn):
                reply = await asyncio.wait_for(
                    chat_fn(
                        messages=fallback_messages,
                        temperature=0.1,
                        model=model,
                    ),
                    timeout=TOOL_PROPOSAL_TIMEOUT_S,
                )
                return reply if isinstance(reply, str) else ""
        except TimeoutError:
            logger.warning(
                "tool_proposal_fallback_timeout",
                extra={"timeout_s": TOOL_PROPOSAL_TIMEOUT_S},
            )
            await self._cancel_generation()
            return ""
        except Exception:  # noqa: BLE001 - fallback is best effort
            return ""
        return ""

    async def _request_tool_proposal(
        self, messages: list[dict[str, Any]], request_id: str, model: str | None = None
    ) -> dict[str, Any]:
        """Step 4: request a structured tool proposal from the model.

        A small local model sometimes fails the structured call or returns
        malformed tool calls. The plain streaming fallback with a short JSON
        instruction plus `recover_proposal` keeps tool use working instead of
        silently dropping to conversation.
        """
        del request_id  # retained in the signature for callers/log compatibility
        tool_ids, required_args = self._proposal_recovery_context()
        proposal: dict[str, Any] = {"tool_calls": [], "text": ""}
        try:
            raw = await asyncio.wait_for(
                self.llm.chat_structured(
                    messages=messages,
                    schema=TOOL_PLAN_SCHEMA,
                    temperature=0.1,  # low temperature for action planning
                    model=model,
                ),
                timeout=TOOL_PROPOSAL_TIMEOUT_S,
            )
            proposal = self._normalize_proposal(raw, tool_ids, required_args)
        except TimeoutError:
            logger.warning(
                "tool_proposal_timeout", extra={"timeout_s": TOOL_PROPOSAL_TIMEOUT_S}
            )
            # A client-side cancel leaves Ollama generating in the background;
            # tell it to stop so later turns are not queued behind a ghost.
            await self._cancel_generation()
        except Exception:  # noqa: BLE001 — degrade to plain fallback
            proposal = {"tool_calls": [], "text": ""}
        if proposal.get("tool_calls"):
            return proposal
        # Recover a tool call embedded in the structured proposal's text
        # before spending an extra model round on the plain fallback.
        structured_recovered = self._try_recover_proposal(
            str(proposal.get("text", "") or ""),
            tool_ids,
            required_args,
            source="structured_text",
        )
        if structured_recovered is not None and structured_recovered.get("tool_calls"):
            return structured_recovered

        fallback_text = await self._fallback_plain_proposal(messages, model=model)
        recovered = self._try_recover_proposal(
            fallback_text,
            tool_ids,
            required_args,
            source="fallback",
        )
        if recovered is not None:
            return recovered
        cleaned_text = clean_spoken_text(fallback_text) or clean_spoken_text(
            str(proposal.get("text", ""))
        )
        return {"tool_calls": [], "text": cleaned_text}

    async def _model_is_loaded(self, model: str | None) -> bool | None:
        """Return whether the model is already resident, or None if unknown.

        Only used as a log hint for the first-token metric; providers that do
        not expose ``is_model_loaded`` yield None rather than a guessed value.
        """
        checker = getattr(self.llm, "is_model_loaded", None)
        if not callable(checker):
            return None
        try:
            loaded = await checker(model)
        except Exception:  # noqa: BLE001 — metric hint only
            return None
        return bool(loaded)

    async def _retry_simple_answer(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> str:
        """One plain-prompt attempt at a real answer after a scratchpad-only reply."""
        retry_messages = _plain_retry_messages(messages)
        if not retry_messages:
            return ""
        parts: list[str] = []

        async def _collect() -> None:
            stream = self.llm.chat_stream(
                messages=retry_messages, temperature=0.3, model=model
            ).__aiter__()
            parts.extend([delta async for delta in stream if delta])

        try:
            await asyncio.wait_for(_collect(), timeout=RETRY_ANSWER_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — a failed retry is not a turn error
            return ""
        return clean_spoken_text("".join(parts))

    async def _stream_conversational(  # noqa: PLR0912, PLR0915
        self,
        messages: list[dict[str, Any]],
        request_id: str,
        turn_id: str | None = None,
        model: str | None = None,
        *,
        reject_confirmation_question: bool = False,
    ) -> AsyncIterator[StreamChunkEvent | AssistantErrorEvent]:
        """Step 10 (conversational branch): stream the assistant answer.

        Yields StreamChunkEvents as tokens arrive. Failures emit an
        AssistantErrorEvent only — never speakable text — so error details
        cannot be read aloud as if they were the reply.
        """
        warm = await self._model_is_loaded(model)
        started = time.monotonic()
        first_token = True
        confirmation_rejected = False
        # Hold the opening sentence so leaked planning text is never spoken.
        # The moment a real sentence completes, release it and stream the rest
        # through an incremental sanitizer so normal prose streams immediately
        # while a late tool-JSON fence is held and suppressed.
        held = ""
        released = False
        post_sanitizer = _StreamingSpeechSanitizer()
        # Everything actually spoken this turn, so a loop that starts after the
        # opening sentence is cut instead of repeating to the token limit.
        emitted = ""
        yielded = 0
        try:
            stream = self.llm.chat_stream(
                messages=messages, temperature=0.3, model=model
            ).__aiter__()
            while True:
                try:
                    # The wait for the first token is bounded separately from
                    # later tokens so a cold/stalled model fails fast.
                    timeout = FIRST_TOKEN_TIMEOUT_S if first_token else TOKEN_TIMEOUT_S
                    delta = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
                except StopAsyncIteration:
                    break
                # Strip any <think> blocks defensively (backend already does).
                delta = re.sub(r"<think>.*?</think>", "", delta, flags=re.DOTALL | re.IGNORECASE)
                delta = delta.replace("<think>", "").replace("</think>", "")
                if not delta:
                    continue
                if first_token:
                    first_token = False
                    details: dict[str, object] = {
                        "duration_ms": round((time.monotonic() - started) * 1000.0)
                    }
                    if warm is not None:
                        details["warm"] = warm
                    if model:
                        details["model"] = model
                    log_event(
                        "jarvis.orchestration.orchestrator",
                        "first_token_latency",
                        details=details,
                    )
                if released:
                    safe_delta = post_sanitizer.feed(delta)
                    if not safe_delta:
                        continue
                    emitted += safe_delta
                    if _is_repetition_loop(emitted):
                        log_event(
                            "jarvis.orchestration.orchestrator",
                            "repetition_loop_truncated",
                            level="warning",
                            details={"chars": len(emitted)},
                        )
                        break
                    if reject_confirmation_question and is_confirmation_question(emitted):
                        log_event(
                            "jarvis.orchestration.orchestrator",
                            "confirmation_loop_suppressed",
                            level="warning",
                            details={"chars": len(emitted)},
                        )
                        confirmation_rejected = True
                        emitted = ""
                        break
                    yielded += 1
                    yield StreamChunkEvent(delta=safe_delta, turn_id=turn_id)
                    continue
                held += delta
                if _should_hold_opening(held):
                    continue
                if _should_hold_stream_prefix(held):
                    continue
                if reject_confirmation_question and _is_confirmation_candidate_text(held):
                    continue
                cleaned = clean_spoken_text(held)
                held = ""
                if not cleaned:
                    # Everything held so far was scratchpad; keep holding.
                    continue
                if reject_confirmation_question and is_confirmation_question(cleaned):
                    log_event(
                        "jarvis.orchestration.orchestrator",
                        "confirmation_loop_suppressed",
                        level="warning",
                        details={"chars": len(cleaned)},
                    )
                    confirmation_rejected = True
                    continue
                released = True
                emitted += cleaned
                yielded += 1
                yield StreamChunkEvent(delta=cleaned, turn_id=turn_id)
            if released:
                trailing = post_sanitizer.flush()
                if trailing:
                    emitted += trailing
                    yielded += 1
                    yield StreamChunkEvent(delta=trailing, turn_id=turn_id)
            if held:
                cleaned = clean_spoken_text(held)
                if reject_confirmation_question and is_confirmation_question(cleaned or held):
                    log_event(
                        "jarvis.orchestration.orchestrator",
                        "confirmation_loop_suppressed",
                        level="warning",
                        details={"chars": len(held)},
                    )
                    confirmation_rejected = True
                    held = ""
                    cleaned = ""
                if cleaned:
                    released = True
                    emitted += cleaned
                    yielded += 1
                    yield StreamChunkEvent(delta=cleaned, turn_id=turn_id)
                elif (
                    not _is_repetition_loop(held)
                    and not _contains_tool_json(held)
                    and not _contains_code_fence(held)
                    and held
                ):
                    # The guard may only ever trim scratchpad, never swallow a
                    # whole answer: the user asked a question and the model
                    # replied with something, so speak it rather than apologise.
                    released = True
                    yielded += 1
                    yield StreamChunkEvent(delta=held.strip(), turn_id=turn_id)
            if yielded == 0:
                # Nothing survived the scratchpad filter. Give the model one
                # plain-prompt chance, then apologise in plain language instead
                # of the old technical "language model" wording.
                retry = await self._retry_simple_answer(messages, model=model)
                if reject_confirmation_question and is_confirmation_question(retry):
                    log_event(
                        "jarvis.orchestration.orchestrator",
                        "confirmation_loop_suppressed",
                        level="warning",
                        details={"chars": len(retry)},
                    )
                    confirmation_rejected = True
                    retry = ""
                if confirmation_rejected and not retry:
                    retry = _CONFIRMATION_LOOP_FALLBACK
                yield StreamChunkEvent(
                    delta=retry or _FALLBACK_APOLOGY,
                    turn_id=turn_id,
                )
        except TimeoutError:
            await self._cancel_generation()
            if first_token:
                # Silence was the worst possible outcome: the user heard
                # nothing for 20 s and asked "are you there?". Always speak.
                yield StreamChunkEvent(
                    delta="The model is not responding. Please try again.",
                    turn_id=turn_id,
                )
                yield AssistantErrorEvent(
                    code="first_token_timeout",
                    message="The language model took too long to start responding. "
                    "Please try again.",
                    recoverable=True,
                    retry_available=True,
                    request_id=request_id,
                )
                return
            yield AssistantErrorEvent(
                code="provider_timeout",
                message="The language model stopped responding. Please try again.",
                recoverable=True,
                retry_available=True,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 — degrade gracefully
            code = exc.error_code if isinstance(exc, LLMProviderError) else "internal_error"
            yield AssistantErrorEvent(
                code=code,
                message="I couldn't reach the language model. "
                "Check that the selected language-model provider is available "
                "and a model is selected.",
                recoverable=True,
                retry_available=True,
                request_id=request_id,
            )

    async def _cancel_generation(self) -> None:
        """Best-effort cancel of a stalled provider generation."""
        try:
            await self.llm.cancel_generation()
        except Exception:  # noqa: BLE001 — cancellation is fire-and-forget
            logger.warning("generation_cancel_failed")

    def _normalize_tool_arguments(self, tool_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """Accept common model-shaped argument aliases before schema checks."""
        normalized = dict(args)
        tool = self.registry.get(tool_id)
        properties = tool.definition.input_schema.get("properties", {}) if tool else {}
        allowed = set(properties) if isinstance(properties, dict) else set()
        if tool_id in {"open_application", "launch_app", "close_application"}:
            for alias in ("application", "app", "app_name", "program", "target"):
                if alias not in normalized:
                    continue
                value = normalized.get(alias)
                name = normalized.get("name")
                if (
                    isinstance(value, str)
                    and value.strip()
                    and (not isinstance(name, str) or not name.strip())
                ):
                    normalized["name"] = value.strip()
                if alias not in allowed:
                    normalized.pop(alias, None)
            # Models add "mode":"new_window"; app launch tools have no such arg.
            if "mode" in normalized and "mode" not in allowed:
                normalized.pop("mode", None)
        return normalized

    def _validate_proposal(self, tool_id: str, args: dict[str, Any]) -> _Validation:
        """Step 5: validate a tool proposal against the registry schema."""
        # Unwrap common {"args": {...}} wrapper produced by some models.
        if (
            isinstance(args, dict)
            and len(args) == 1
            and "args" in args
            and isinstance(args["args"], dict)
        ):
            args = args["args"]
        tool = self.registry.get(tool_id)
        if tool is None:
            return _Validation(ok=False, error=f"unknown tool: {tool_id}")
        definition = tool.definition
        input_schema = definition.input_schema
        # Required fields present.
        required = input_schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in args:
                    return _Validation(ok=False, error=f"missing required argument: {key}")
        # Type/enum checks for declared properties.
        properties = input_schema.get("properties", {})
        if isinstance(properties, dict):
            for key, value in args.items():
                if key in properties:
                    prop = properties[key]
                    if not _check_arg(value, prop):
                        return _Validation(
                            ok=False,
                            error=f"argument '{key}' does not match schema",
                        )
                elif input_schema.get("additionalProperties") is False:
                    return _Validation(
                        ok=False,
                        error=f"additional argument not allowed: {key}",
                    )
        return _Validation(ok=True, error=None)

    def _expected_effect(self, tool_id: str, args: dict[str, Any]) -> str:
        tool = self.registry.get(tool_id)
        if tool is None:
            return "unknown tool"
        return tool.definition.description

    async def _await_approval(self, request_id: str) -> ApprovalDecision:
        """Wait for the UI to supply an approval decision (bounded, never hangs)."""
        self._approval_event.clear()
        try:
            await asyncio.wait_for(self._approval_event.wait(), timeout=60.0)
        except TimeoutError:
            return ApprovalDecision(request_id=request_id, decision="denied")
        if self._approval_decision is None or self._approval_decision.request_id != request_id:
            return ApprovalDecision(request_id=request_id, decision="denied")
        return self._approval_decision

    def _call_hash(self, tool_id: str, args: dict[str, Any]) -> str:
        payload = json.dumps({"tool": tool_id, "args": args}, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _sanitize_for_model(self, result: ToolResult) -> dict[str, Any]:
        """Step 9: sanitize tool output before returning to the model."""
        out = dict(result.result or {})
        # Redact/truncate any string values.
        for key, value in list(out.items()):
            if isinstance(value, str):
                out[key] = sanitize_untrusted_output(value)
        out["ok"] = result.ok
        out["verdict"] = result.verdict or ("done" if result.ok else "failed")
        out["error_code"] = result.error_code
        out["message"] = result.message
        return out

    # ── persistence --------------------------------------------------------

    def _complete_turn(self, turn: TurnRecord, final_response: str, error: str | None) -> None:
        turn.final_response = final_response
        turn.error = error
        turn.completed_at = datetime.now(UTC).isoformat()
        self._persist_turn(turn)

    def _persist_turn(self, turn: TurnRecord) -> None:
        """Append the turn as a JSONL record (local conversation history)."""
        record = {
            "request_id": turn.request_id,
            "conversation_id": turn.conversation_id,
            "category": turn.category,
            "user_input": turn.user_input,
            "tool_calls": turn.tool_calls,
            "tool_results": turn.tool_results,
            "final_response": turn.final_response,
            "error": turn.error,
            "started_at": turn.started_at,
            "completed_at": turn.completed_at,
        }
        append_turn(record)

    def get_turn(self, request_id: str) -> TurnRecord | None:
        return self._turn_store.get(request_id)


@dataclass
class _Validation:
    ok: bool
    error: str | None = None


def _check_arg(value: Any, prop: dict[str, Any]) -> bool:
    expected_type = prop.get("type")
    if expected_type == "string":
        ok = isinstance(value, str)
    elif expected_type == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif expected_type == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif expected_type == "boolean":
        ok = isinstance(value, bool)
    elif expected_type == "object":
        ok = isinstance(value, dict)
    elif expected_type == "array":
        ok = isinstance(value, list)
    else:
        ok = True
    return ok
