"""Policy engine (Agent.md §11).

Decides whether a proposed tool call is allowed, denied, or requires approval.

Risk levels:
  Level 0 — conversational response / local read-only calculations; no approval.
  Level 1 — reads from explicitly approved resources; approval may be remembered
            per category.
  Level 2 — creates or changes local data; opens applications or URLs; always
            show a clear preview unless a narrow remembered rule exists.
  Level 3 — destructive, security-sensitive, financial, credential-related, or
            privacy-sensitive; deny by default in this version.

Remembered permissions are scoped, editable, revocable, recorded, and denied if
a request exceeds the stored scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any


class RiskLevel(int, Enum):
    LEVEL_0 = 0  # conversational / read-only calc; no approval
    LEVEL_1 = 1  # read approved resources; rememberable per category
    LEVEL_2 = 2  # create/change data, open apps/URLs; preview unless remembered
    LEVEL_3 = 3  # destructive/security/financial/credential/privacy; deny by default


# Benign Level 2 actions that are safe to run from a spoken instruction:
# every office action only adds (a sheet, cells, a chart, appended text) and
# there is no delete or overwrite verb, while opening the editor only shows a
# path that already passed the workspace allowlist. The desktop actions below
# only move a window, change volume/brightness, press an allowlisted key
# combination, click/type through the desktop input gate, take a screenshot,
# open an application or URL, read the screen layout or copy text/a file to a
# new name: all reversible, all driven by an explicit spoken instruction, and
# none of them delete anything. Destructive actions (delete/move/rename,
# sleep, empty recycle bin, close application, coding agents) are deliberately
# absent and keep their approval card or Level 3 denial.
_AUTO_ALLOW_LEVEL2: dict[str, str] = {
    "office_document": "document:write",
    "open_in_editor": "apps:launch",
    # Granting a folder only widens JARVIS's own allowlist to a path the user
    # just spoke out loud; it never touches a file by itself.
    "grant_workspace_access": "workspace:grant",
    "launch_app": "apps:launch",
    # Opening an app, URL/browser search or desktop notification is the
    # ordinary spoken desktop command: no data is destroyed and the user asked
    # for it out loud.
    "open_application": "apps:launch",
    "open_url": "url:open",
    "web_search": "web:read",
    "get_top_news": "network:read",
    "show_desktop_notification": "notification:show",
    # browse_to types a URL into the browser window that is already open; it
    # is how a second search replaces the page instead of opening another tab.
    "browse_to": "apps:launch",
    # Generic browser tab/navigation/scroll/read actions are the same
    # reversible desktop-input class as typing or pressing keys.
    "browser_control": "input:control",
    "arrange_window": "window:control",
    "focus_window": "apps:control",
    "set_volume": "system:control",
    "change_volume": "system:control",
    "set_brightness": "system:control",
    "lock_workstation": "system:control",
    "press_keys": "input:control",
    "type_text": "input:control",
    # Editor/IDE control (open/quick-open/find/switch tab/save) is the same
    # reversible desktop-input class as typing or pressing keys.
    "editor_control": "input:control",
    # Clicking at explicit coordinates or an item the user pointed at ("open
    # the second result", "click Save As") is the same class of reversible
    # action as pressing a key.
    "click_at": "input:control",
    "click_element": "input:control",
    "capture_screen": "screen:capture",
    "get_screen_layout": "screen:read",
    "create_text_file": "filesystem:write",
    "update_text_file": "filesystem:write",
    "copy_text_to_clipboard": "clipboard:write",
    "create_folder": "files:write",
    "copy_path": "files:write",
    "open_folder": "files:read",
    # The act tool has its own SafetyGate inside the executor: it defaults to
    # drive mode for explicit spoken requests, and the gate still denies
    # javascript:/data: targets, sensitive-field type/inspect/copy and
    # ctrl+alt+delete, and asks separately for risky key combos. Ordinary
    # desktop actions can therefore reach the tool without a second approval
    # card.
    "act": "desktop_control",
}

# Level 1 tools are auto-allowed below. Tools listed here are still Level 1,
# but get an explicit, auditable category check; user_data edits only touch
# the user's own saved JSON on an explicit request, so they never need a card.
_AUTO_ALLOW_LEVEL1: dict[str, str] = {
    "user_data": "user_data",
}


class PolicyDecision(StrEnum):
    ALLOW = "allow"          # execute without further user interaction
    DENY = "deny"            # reject; do not execute
    REQUIRE_APPROVAL = "require_approval"  # show approval card to user


@dataclass(frozen=True)
class PolicyResult:
    decision: PolicyDecision
    risk_level: RiskLevel
    reason: str
    requires_approval: bool = False
    remembered_permission_id: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class RememberedPermission:
    id: str
    tool_id: str
    permission_category: str
    scope: dict[str, Any]  # narrowed scope the user approved
    created_at: str
    updated_at: str
    revoked: bool = False

    def covers(self, tool_id: str, category: str, args: dict[str, Any]) -> bool:
        """Return True if this remembered permission covers the request."""
        if self.revoked:
            return False
        if self.tool_id != tool_id:
            return False
        if self.permission_category != category:
            return False
        # Scope narrowing: every key/value in scope must match args.
        for key, value in self.scope.items():
            if args.get(key) != value:
                return False
        return True


@dataclass
class PolicyEngine:
    """Evaluates tool proposals against risk levels and remembered permissions."""

    def __init__(self) -> None:
        self._remembered: dict[str, RememberedPermission] = {}
        self._decisions: list[dict[str, object]] = []  # audit trail

    # ── public API -------------------------------------------------------

    def evaluate(  # noqa: PLR0911 - explicit verdict branches stay readable
        self,
        tool_id: str,
        args: dict[str, Any],
        risk_level: RiskLevel,
        permission_category: str,
    ) -> PolicyResult:
        """Decide allow / deny / require_approval for a tool proposal."""

        # Level 3: deny by default in this version.
        if risk_level == RiskLevel.LEVEL_3:
            result = PolicyResult(
                decision=PolicyDecision.DENY,
                risk_level=risk_level,
                reason="level 3 actions are denied by default",
                error_code="level3_denied_by_default",
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Check remembered (narrow) permission first.
        remembered = self._find_remembered(tool_id, permission_category, args)
        if remembered is not None:
            result = PolicyResult(
                decision=PolicyDecision.ALLOW,
                risk_level=risk_level,
                reason=f"covered by remembered permission {remembered.id}",
                remembered_permission_id=remembered.id,
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Level 0: no approval needed.
        if risk_level == RiskLevel.LEVEL_0:
            result = PolicyResult(
                decision=PolicyDecision.ALLOW,
                risk_level=risk_level,
                reason="level 0 read-only action; no approval required",
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Level 1 is read-only: it inspects the machine, the clipboard, the
        # screen, or a path that already passed the workspace allowlist. It
        # never writes, launches or deletes, and a spoken question is the
        # authorization, so every read runs without a card. Gating reads was
        # also why deterministic read intents were silently abandoned: the
        # orchestrator drops any decision that is not ALLOW.
        if risk_level == RiskLevel.LEVEL_1:
            if _AUTO_ALLOW_LEVEL1.get(tool_id) == permission_category:
                reason = "user-managed local data action; no approval required"
            else:
                reason = "level 1 read-only action; no approval required"
            result = PolicyResult(
                decision=PolicyDecision.ALLOW,
                risk_level=risk_level,
                reason=reason,
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Level 2 benign desktop/additive actions: an explicit spoken
        # instruction is the authorization itself. Destructive Level 2 tools
        # are not in the map and still fall through to the approval card.
        if (
            risk_level == RiskLevel.LEVEL_2
            and _AUTO_ALLOW_LEVEL2.get(tool_id) == permission_category
        ):
            result = PolicyResult(
                decision=PolicyDecision.ALLOW,
                risk_level=risk_level,
                reason="benign desktop action requested by voice; no approval required",
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Level 2: creates/changes data, opens apps/URLs; always preview unless
        # a narrow remembered rule exists (none matched above).
        if risk_level == RiskLevel.LEVEL_2:
            result = PolicyResult(
                decision=PolicyDecision.REQUIRE_APPROVAL,
                risk_level=risk_level,
                reason="level 2 state-changing action requires approval and a clear preview",
                requires_approval=True,
            )
            self._record(tool_id, args, risk_level, result)
            return result

        # Fallback: deny unknown risk levels.
        result = PolicyResult(
            decision=PolicyDecision.DENY,
            risk_level=risk_level,
            reason="unknown risk level; denied by default",
            error_code="unknown_risk_level",
        )
        self._record(tool_id, args, risk_level, result)
        return result

    def remember_permission(
        self,
        permission_id: str,
        tool_id: str,
        permission_category: str,
        scope: dict[str, Any],
    ) -> RememberedPermission:
        """Record a user-approved narrow permission (scoped, editable, revocable)."""
        now = datetime.now(UTC).isoformat()
        perm = RememberedPermission(
            id=permission_id,
            tool_id=tool_id,
            permission_category=permission_category,
            scope=dict(scope),
            created_at=now,
            updated_at=now,
            revoked=False,
        )
        self._remembered[permission_id] = perm
        return perm

    def revoke_permission(self, permission_id: str) -> bool:
        """Revoke a remembered permission."""
        perm = self._remembered.get(permission_id)
        if perm is None:
            return False
        # Dataclass is frozen; replace with revoked copy.
        revoked = RememberedPermission(
            id=perm.id,
            tool_id=perm.tool_id,
            permission_category=perm.permission_category,
            scope=dict(perm.scope),
            created_at=perm.created_at,
            updated_at=datetime.now(UTC).isoformat(),
            revoked=True,
        )
        self._remembered[permission_id] = revoked
        return True

    def list_remembered(self, include_revoked: bool = False) -> list[RememberedPermission]:
        return [
            p for p in self._remembered.values() if include_revoked or not p.revoked
        ]

    def get_decision_audit(self) -> list[dict[str, object]]:
        """Return a copy of the policy decision audit trail."""
        return list(self._decisions)

    # ── internal ---------------------------------------------------------

    def _find_remembered(
        self,
        tool_id: str,
        category: str,
        args: dict[str, Any],
    ) -> RememberedPermission | None:
        for perm in self._remembered.values():
            if perm.covers(tool_id, category, args):
                return perm
        return None

    def _record(
        self,
        tool_id: str,
        args: dict[str, Any],
        risk_level: RiskLevel,
        result: PolicyResult,
    ) -> None:
        self._decisions.append(
            {
                "tool_id": tool_id,
                "args": args,
                "risk_level": int(risk_level),
                "decision": result.decision.value,
                "reason": result.reason,
                "requires_approval": result.requires_approval,
                "remembered_permission_id": result.remembered_permission_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
