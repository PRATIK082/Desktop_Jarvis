"""Hermetic tests for the opt-in top-news tool.

No network traffic happens at import time or registry construction; the RSS
fetch happens only when the tool is explicitly executed. All fetches here are
mocked, and the failure path must never produce headlines or call a model.
"""

from __future__ import annotations

import io
from typing import Any

import pytest

import jarvis.tools.registry as registry_mod
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    MAX_NEWS_ITEMS,
    MAX_NEWS_ITEMS_REQUEST,
    MAX_NEWS_QUERY_LENGTH,
    NEWS_FETCH_TIMEOUT_S,
    build_default_registry,
)


def _rss(count: int) -> bytes:
    items = "".join(
        f"<item><title>Story {i}</title><link>https://example.invalid/{i}</link>"
        f"<pubDate>Mon, 09 Dec 2026 10:00:00 GMT</pubDate>"
        f"<source url='https://example.invalid'>Example News</source></item>"
        for i in range(count)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>Feed</title>' + items + "</channel></rss>"
    ).encode("utf-8")


def test_get_top_news_returns_network_unavailable_on_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def offline(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        message = "offline: name resolution failed"
        raise OSError(message)

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", offline)

    result = build_default_registry().execute("get_top_news", {})

    assert result.ok is False
    assert result.error_code == "network_unavailable"
    assert result.verdict == "failed"
    assert result.result.get("items") in (None, [])
    assert len(calls) <= 1  # no retry storm and no fallback feed/cloud call
    assert "offline" in (result.message or "").lower() or "network" in (
        result.message or ""
    ).lower()


def test_get_top_news_parses_rss_and_caps_items(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def fetch(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return io.BytesIO(_rss(20))

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", fetch)

    result = build_default_registry().execute("get_top_news", {})

    assert result.ok is True
    assert result.verdict == "done"
    items = result.result["items"]
    assert len(items) == MAX_NEWS_ITEMS
    assert items[0]["title"] == "Story 0"
    assert items[0]["link"] == "https://example.invalid/0"
    assert items[0]["source"] == "Example News"
    assert items[0]["published"] == "Mon, 09 Dec 2026 10:00:00 GMT"
    assert len(calls) == 1


def test_get_top_news_ignores_model_supplied_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fetch(request: Any, *_args: Any, **_kwargs: Any) -> Any:
        seen.append(str(getattr(request, "full_url", request)))
        return io.BytesIO(_rss(1))

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", fetch)

    result = build_default_registry().execute(
        "get_top_news", {"url": "https://attacker.invalid/rss"}
    )

    assert result.ok is True
    assert len(seen) == 1
    assert "attacker.invalid" not in seen[0]
    assert result.result["feed"] in seen[0]


def test_get_top_news_rejects_overlong_query(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no fetch may run for an invalid query"
        raise AssertionError(message)

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", fail_if_called)

    result = build_default_registry().execute(
        "get_top_news", {"query": "x" * (MAX_NEWS_QUERY_LENGTH + 1)}
    )

    assert result.ok is False
    assert result.error_code == "invalid_query"
    assert result.verdict == "failed"
    assert result.result.get("items") in (None, [])


def test_registry_construction_does_no_network_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no network call allowed during registry construction"
        raise AssertionError(message)

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", fail_if_called)
    registry = build_default_registry()

    assert registry.get("get_top_news") is not None


def test_news_tool_metadata_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        message = "no network call allowed while reading tool metadata"
        raise AssertionError(message)

    monkeypatch.setattr(registry_mod.urllib.request, "urlopen", fail_if_called)

    definition = next(
        tool
        for tool in build_default_registry().list_tools()
        if tool.id == "get_top_news"
    )
    assert definition.risk_level == RiskLevel.LEVEL_1
    assert definition.permission_category == "network:read"
    assert definition.timeout_s <= NEWS_FETCH_TIMEOUT_S

    schema = definition.input_schema
    properties = schema.get("properties", {})
    # The model supplies free-form search text, never a URL or a fixed feed
    # category; the tool builds the Google News RSS search URL itself.
    assert "url" not in properties
    assert "category" not in properties
    assert "query" in properties and "topic" in properties
    assert "enum" not in properties["query"]
    assert "enum" not in properties["topic"]
    assert properties["query"]["maxLength"] == MAX_NEWS_QUERY_LENGTH
    assert properties["topic"]["maxLength"] == MAX_NEWS_QUERY_LENGTH
    assert properties["limit"]["maximum"] == MAX_NEWS_ITEMS_REQUEST
    assert "category" not in schema.get("required", [])
    assert "query" not in schema.get("required", [])
    assert "topic" not in schema.get("required", [])
