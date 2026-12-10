"""Deterministic intent dispatch: unambiguous speech bypasses the model.

A 3B model asked to choose one tool out of thirty-two answered with prose,
emitted bare tool names as text, or picked the wrong tool. These tests pin the
mapping for the requests that have exactly one correct answer.
"""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.orchestration.orchestrator import (
    DirectIntent,
    format_direct_result,
    plan_direct_intent,
)
from jarvis.tools.registry import MAX_NEWS_ITEMS_REQUEST, ToolResult


def _ok(result: dict[str, Any]) -> ToolResult:
    return ToolResult(tool_id="t", ok=True, result=result)


@pytest.mark.parametrize(
    ("utterance", "tool_id"),
    [
        ("Tell me the top 10 Indian news today", "get_top_news"),
        ("share market top 10 news of today", "get_top_news"),
        ("Browse the internet and tell me the top 10 Indian news today", "get_top_news"),
        ("try with Indian news", "get_top_news"),
        ("what is the date today", "get_current_datetime"),
        ("what is the current time", "get_current_datetime"),
        ("what is my network status", "get_network_status"),
        ("am I connected to wifi", "get_network_status"),
        ("how much ram is free", "get_cpu_memory_disk_status"),
        ("open the browser", "open_web_browser"),
        ("go to the internet", "open_web_browser"),
    ],
)
def test_unambiguous_requests_map_to_their_single_tool(
    utterance: str, tool_id: str
) -> None:
    intent = plan_direct_intent(utterance)
    assert intent is not None
    assert intent.tool_id == tool_id


@pytest.mark.parametrize(
    "utterance",
    [
        "hello jarvis can you hear me",
        "tell me about open source",
        "how do I control my weight",
        "my computer is slow",
        "thanks that was helpful",
    ],
)
def test_chatter_is_left_to_the_model(utterance: str) -> None:
    assert plan_direct_intent(utterance) is None


def test_news_category_and_count_come_from_the_utterance() -> None:
    intent = plan_direct_intent("give me the top 10 indian share market news")
    assert intent is not None
    assert intent.args == {"category": "business", "limit": 10}


def test_news_defaults_to_eight_headlines() -> None:
    intent = plan_direct_intent("tell me the news")
    assert intent is not None
    assert intent.args == {"category": "general", "limit": 8}


def test_news_count_is_clamped() -> None:
    intent = plan_direct_intent("give me top 99 news")
    assert intent is not None
    assert intent.args["limit"] == MAX_NEWS_ITEMS_REQUEST


def test_news_wins_over_opening_the_browser() -> None:
    intent = plan_direct_intent("browse the internet and tell me the news")
    assert intent is not None
    assert intent.tool_id == "get_top_news"


def test_news_result_is_spoken_as_numbered_headlines() -> None:
    intent = DirectIntent("get_top_news", {"category": "india", "limit": 2})
    spoken = format_direct_result(
        intent,
        _ok(
            {
                "items": [
                    {"title": "First headline"},
                    {"title": "Second headline"},
                ]
            }
        ),
    )
    assert spoken.startswith("Here are the Indian 2 headlines.")
    assert "1. First headline" in spoken
    assert "2. Second headline" in spoken


def test_datetime_result_is_spoken_in_words() -> None:
    intent = DirectIntent("get_current_datetime")
    spoken = format_direct_result(
        intent, _ok({"local_iso": "2026-12-09T18:33:01+05:30"})
    )
    assert spoken == "It is Wednesday 9 December 2026, 18:33."


def test_network_result_reports_connection_and_signal() -> None:
    intent = DirectIntent("get_network_status")
    assert (
        format_direct_result(
            intent, _ok({"connected": True, "ssid": "Airtel", "signal_percent": 78})
        )
        == "You are connected to Airtel with 78% signal."
    )
    assert (
        format_direct_result(intent, _ok({"connected": False}))
        == "You are not connected to Wi-Fi."
    )


def test_system_result_reports_load() -> None:
    intent = DirectIntent("get_cpu_memory_disk_status")
    spoken = format_direct_result(
        intent, _ok({"cpu_percent": 12.4, "memory_percent": 51.0, "disk_percent": 88.0})
    )
    assert spoken == "Current load: CPU 12%, memory 51%, disk 88%."


def test_offline_news_failure_says_what_is_needed() -> None:
    intent = DirectIntent("get_top_news", {"category": "india", "limit": 8})
    failure = ToolResult(
        tool_id="get_top_news",
        ok=False,
        error_code="network_unavailable",
        message="no internet connection",
    )
    assert "internet connection" in format_direct_result(intent, failure)
