"""Tool wrapper exposing desktop command scripts to the orchestrator."""

from __future__ import annotations

import re
from typing import Any

from jarvis.act import service as act_service
from jarvis.act.models import ActRunResult
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolResult, ToolVerdict

_DESCRIPTION = (
    "Run desktop command script: one command per line. Commands include move, click, "
    "double, drag, scroll, type, press, hold, release, wait, inspect, copy, find, open, "
    "focus, say, done, note, annotations (point, box, highlight, circle, ellipse, arrow, "
    "step, label, clear), and task add/done/activate/list. Use #N to refer to an element "
    "from the current accessibility list, and quote text arguments. In dry-run nothing "
    "executes; in background pointer movement is blocked; guide draws annotations only; "
    "drive executes for real. Drive is the default mode; risky commands pause for user "
    "confirmation."
)

_SCRIPT_DESCRIPTION = (
    "Line-oriented command script (maximum 64 lines). One command per line; blank lines "
    "and lines starting with # are ignored. Quote text arguments with double quotes."
)
_ELEMENT_HINT = re.compile(r"#\d+|^\s*find\b", re.IGNORECASE | re.MULTILINE)
_SENSITIVE_VERB_HINT = re.compile(
    r"^\s*(?:type|inspect|copy)\b", re.IGNORECASE | re.MULTILINE
)


def _summary_message(result: ActRunResult) -> tuple[ToolVerdict, str, bool]:  # noqa: PLR0912
    verdict: ToolVerdict
    pending = result.pending
    if pending is not None:
        message = (
            f"Confirmation required for line {pending.command_line} "
            f"({pending.command_raw}): {pending.reason}"
        )
        verdict = "ask"
        return (verdict, message, True)

    counts: dict[str, int] = {}
    for outcome in result.outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    done = counts.get("done", 0)
    planned = counts.get("planned", 0)
    annotated = counts.get("annotated", 0)
    blocked = counts.get("blocked", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)

    mode = result.mode
    if mode == "dry_run":
        message = f"Dry run: {planned} command(s) planned; nothing was executed."
        if annotated:
            message += f" {annotated} annotation(s) prepared."
    elif mode == "guide":
        message = (
            f"Guide mode: annotations only ({annotated} annotated); "
            "no actions were taken."
        )
        if skipped:
            message += f" {skipped} action(s) skipped."
    elif mode == "background":
        message = (
            f"Background mode: {done} action(s) done, {blocked} blocked; "
            "pointer movement requires Drive mode or element references."
        )
        if failed:
            message += f" {failed} failed."
    else:
        message = f"Drive mode: {done} action(s) completed."
        if blocked:
            message += f" {blocked} blocked."
        if failed:
            message += f" {failed} failed."

    if not result.ok:
        detail = next(
            (
                outcome.message
                for outcome in result.outcomes
                if outcome.status in {"failed", "blocked"} and outcome.message
            ),
            "",
        )
        if detail:
            message = f"{message} {detail}"
        elif failed or blocked:
            message = f"{message} The script did not fully complete."
    verdict = "done" if result.ok else "failed"
    return (verdict, message, result.ok)


class ActTool(Tool):
    """Run a desktop command script through the singleton ActService."""

    def __init__(self) -> None:
        super().__init__(
            ToolDefinition(
                id="act",
                description=_DESCRIPTION,
                input_schema={
                    "type": "object",
                    "properties": {
                        "script": {
                            "type": "string",
                            "description": _SCRIPT_DESCRIPTION,
                        },
                    },
                    "required": ["script"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="desktop_control",
                timeout_s=120.0,
            )
        )

    def execute(self, args: dict[str, Any]) -> ToolResult:
        script = args.get("script") if isinstance(args, dict) else None
        if not isinstance(script, str):
            return ToolResult(
                tool_id="act",
                ok=False,
                verdict="failed",
                message="The act tool requires a string 'script' argument.",
                error_code="invalid_args",
            )
        # Confirmations are approved only by the user through the UI pill /
        # POST /v1/act/confirm. A model-supplied "confirmed" argument must never
        # bypass the SafetyGate.
        try:
            service = act_service.get_act_service()
            needs_elements = bool(
                _ELEMENT_HINT.search(script) or _SENSITIVE_VERB_HINT.search(script)
            )
            elements = service.elements_snapshot() if needs_elements else None
            result = service.run_script(script, elements=elements)
        except Exception as exc:  # noqa: BLE001 - convert unexpected failures to a result
            return ToolResult(
                tool_id="act",
                ok=False,
                verdict="failed",
                message=f"The desktop script could not be run: {exc}",
                error_code="act_failed",
            )
        verdict, message, ok = _summary_message(result)
        return ToolResult(
            tool_id="act",
            ok=ok or result.pending is not None,
            verdict=verdict,
            message=message,
            result=result.to_dict(),
        )
