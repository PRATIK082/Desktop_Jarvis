"""Fuzzy matching for accessibility elements in the desktop action layer.

The action script refers to elements as ``#1``, ``#2`` ... or asks to find one
by a spoken phrase such as ``find "Save"``.  This module turns a list of raw
element dictionaries into a normalized, indexed list and picks the best match
for a query using case-insensitive token and sequence scoring across the
element's name, role, value and automation id.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

_TOKEN_RE = re.compile(r"[^\W_]+")
_MIN_SCORE = 0.36
_TIE_EPSILON = 1e-9

# Field weights: a name match is the strongest signal, then a stable
# automation id, the element's value, and finally its generic role name.
_FIELD_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("name", 1.0),
    ("automation_id", 0.88),
    ("value", 0.74),
    ("role", 0.62),
)
_COMBINED_WEIGHT = 0.90


def _clean_text(value: Any) -> str:
    """Coerce an element field to a trimmed string without trusting its type."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _normalize(text: str) -> str:
    """Lowercase and keep only words, separated by single spaces."""
    tokens = _TOKEN_RE.findall(text.casefold())
    return " ".join(tokens)


def normalize_elements(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return copies of ``elements`` with contiguous 1-based ``index`` values.

    Non-dictionary entries are skipped.  The four searchable fields (``name``,
    ``role``, ``value``, ``automation_id``) are always present as strings, and
    any other keys such as bounds are preserved.  The input list is not
    modified.
    """
    normalized: list[dict[str, Any]] = []
    for raw in elements:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item["index"] = len(normalized) + 1
        item["name"] = _clean_text(raw.get("name"))
        item["role"] = _clean_text(raw.get("role")) or "element"
        item["value"] = _clean_text(raw.get("value"))
        automation = raw.get("automation_id")
        if automation is None:
            automation = raw.get("automationId")
        item["automation_id"] = _clean_text(automation)
        normalized.append(item)
    return normalized


def _token_similarity(query_token: str, candidate_token: str) -> float:
    if query_token == candidate_token:
        return 1.0
    shorter = min(len(query_token), len(candidate_token))
    longer = max(len(query_token), len(candidate_token))
    if shorter == 0 or longer == 0:
        return 0.0
    ratio = shorter / longer
    if candidate_token.startswith(query_token) or query_token.startswith(candidate_token):
        return 0.78 + 0.14 * ratio
    if query_token in candidate_token or candidate_token in query_token:
        return 0.62 + 0.16 * ratio
    return SequenceMatcher(None, query_token, candidate_token).ratio() * 0.85


def _score_text(query_norm: str, query_tokens: list[str], candidate_norm: str) -> float:
    """Score one normalized candidate string against a normalized query."""
    if not query_norm or not candidate_norm:
        return 0.0
    if query_norm == candidate_norm:
        return 1.0
    length_ratio = len(query_norm) / len(candidate_norm)
    if candidate_norm.startswith(query_norm):
        return 0.90 + 0.05 * length_ratio
    if query_norm in candidate_norm:
        return 0.82 + 0.08 * length_ratio

    candidate_tokens = candidate_norm.split()
    if not candidate_tokens:
        return 0.0
    token_scores: list[float] = []
    for token in query_tokens:
        best = max(_token_similarity(token, candidate) for candidate in candidate_tokens)
        token_scores.append(best)
    coverage = sum(token_scores) / len(token_scores)
    sequence = SequenceMatcher(None, query_norm, candidate_norm).ratio()
    compact_query = query_norm.replace(" ", "")
    compact_candidate = candidate_norm.replace(" ", "")
    if compact_query != query_norm or compact_candidate != candidate_norm:
        sequence = max(
            sequence,
            SequenceMatcher(None, compact_query, compact_candidate).ratio(),
        )
    return 0.68 * coverage + 0.32 * sequence


def _combined_text(element: dict[str, Any]) -> str:
    parts = [
        _clean_text(element.get("name")),
        _clean_text(element.get("role")),
        _clean_text(element.get("value")),
        _clean_text(element.get("automation_id")),
    ]
    return " ".join(part for part in parts if part)


def _score_element(query_norm: str, query_tokens: list[str], element: dict[str, Any]) -> float:
    best = 0.0
    for field, weight in _FIELD_WEIGHTS:
        candidate = _normalize(_clean_text(element.get(field)))
        if not candidate:
            continue
        best = max(best, weight * _score_text(query_norm, query_tokens, candidate))
    combined = _normalize(_combined_text(element))
    if combined:
        best = max(best, _COMBINED_WEIGHT * _score_text(query_norm, query_tokens, combined))
    return best


def find_element(
    query: str, elements: list[dict[str, Any]]
) -> tuple[int | None, dict[str, Any] | None]:
    """Find the element that best matches ``query``.

    Returns ``(index, element)`` where ``index`` is 1-based, or
    ``(None, None)`` when the query is blank, the list is empty, or no element
    is a plausible match.  Ties break deterministically toward the earliest
    element in reading order.
    """
    text = _clean_text(query)
    query_norm = _normalize(text)
    if not query_norm:
        return None, None
    normalized = normalize_elements(elements)
    if not normalized:
        return None, None
    query_tokens = query_norm.split()

    best_index: int | None = None
    best_element: dict[str, Any] | None = None
    best_score = 0.0
    for element in normalized:
        score = _score_element(query_norm, query_tokens, element)
        if score > best_score + _TIE_EPSILON:
            best_score = score
            best_index = int(element["index"])
            best_element = element
    if best_element is None or best_score < _MIN_SCORE:
        return None, None
    return best_index, best_element
