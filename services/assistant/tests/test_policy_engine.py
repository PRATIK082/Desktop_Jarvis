"""Policy engine approval rules (hermetic, no tool execution)."""

from __future__ import annotations

from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel


def test_allowlisted_app_launch_is_auto_approved() -> None:
    """open_application's name is enum-restricted to a fixed allowlist."""
    result = PolicyEngine().evaluate(
        tool_id="open_application",
        args={"name": "notepad"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="apps:launch",
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


def test_allowlisted_url_open_is_auto_approved() -> None:
    result = PolicyEngine().evaluate(
        tool_id="open_url",
        args={"url": "https://example.com"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="url:open",
    )
    assert result.decision is PolicyDecision.ALLOW
    assert result.requires_approval is False


def test_other_level1_tools_still_require_approval() -> None:
    result = PolicyEngine().evaluate(
        tool_id="clipboard_read",
        args={},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="clipboard:read",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL


def test_level2_tools_still_require_approval() -> None:
    """A future risk-level bump on open_application must not auto-allow it."""
    result = PolicyEngine().evaluate(
        tool_id="open_application",
        args={"name": "notepad"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="apps:launch",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL


def test_additive_document_writes_are_auto_approved() -> None:
    """Excel/Word opened but nothing happened: the intent was never allowed.

    Every office action only adds (a sheet, cells, a chart, appended text), so
    a spoken instruction is the authorization and no card is needed.
    """
    result = PolicyEngine().evaluate(
        tool_id="office_document",
        args={"app": "excel", "action": "add_sheet", "name": "Pratik"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:write",
    )
    assert result.decision is PolicyDecision.ALLOW


def test_granting_a_folder_needs_no_card() -> None:
    result = PolicyEngine().evaluate(
        tool_id="grant_workspace_access",
        args={"path": r"D:\Project\Api"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="workspace:grant",
    )
    assert result.decision is PolicyDecision.ALLOW


def test_a_wrong_category_does_not_ride_the_level2_allowlist() -> None:
    result = PolicyEngine().evaluate(
        tool_id="office_document",
        args={},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:delete",
    )
    assert result.decision is PolicyDecision.REQUIRE_APPROVAL
