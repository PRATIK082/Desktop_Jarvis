"""Read-only informational tools need no approval card.

Asking the user to confirm "what time is it" or "read me the news" is pure
friction; the spoken request is the authorization. Nothing here writes,
launches or changes state, so it stays LEVEL_1 auto-allowed like open_url.
"""

from __future__ import annotations

import pytest

from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel

_AUTO_ALLOWED = [
    ("get_top_news", "network:read"),
    ("get_network_status", "network:read"),
    ("get_cpu_memory_disk_status", "system:read"),
    ("get_system_information", "system:read"),
    ("open_web_browser", "url:open"),
]


@pytest.mark.parametrize(("tool_id", "category"), _AUTO_ALLOWED)
def test_read_only_spoken_tools_are_auto_approved(tool_id: str, category: str) -> None:
    result = PolicyEngine().evaluate(
        tool_id=tool_id,
        args={},
        risk_level=RiskLevel.LEVEL_1,
        permission_category=category,
    )
    assert result.decision is PolicyDecision.ALLOW


def test_bumping_the_risk_level_restores_the_approval_card() -> None:
    result = PolicyEngine().evaluate(
        tool_id="get_network_status",
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="network:read",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL


def test_benign_news_read_is_still_auto_approved_at_level2() -> None:
    """get_top_news is on the benign desktop map, so a bump still allows it."""
    result = PolicyEngine().evaluate(
        tool_id="get_top_news",
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="network:read",
    )
    assert result.decision is PolicyDecision.ALLOW
