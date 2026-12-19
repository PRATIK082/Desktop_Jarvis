"""Hermetic tests for the OfficeControl contract (Excel/Word via COM).

The fixed PowerShell script is never executed: ``_run_office_script`` is
replaced with a capture stub. These tests pin schema coverage, clean
validation verdicts, data-only payloads and human-friendly messages.
"""

from __future__ import annotations

import re
import sys
from datetime import datetime
from types import ModuleType
from typing import Any

import pytest

import jarvis.tools.registry as registry_module
from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel
from jarvis.tools.registry import OfficeControl, build_default_registry

NEW_ACTIONS = (
    "list_workbooks",
    "select_workbook",
    "list_sheets",
    "select_sheet",
    "close_workbook",
    "close_other_workbooks",
    "delete_sheet",
    "clear_range",
    "delete_rows",
    "format_range",
)
LEGACY_ACTIONS = (
    "new_workbook",
    "add_sheet",
    "write_cells",
    "add_chart",
    "sample_chart",
    "new_document",
    "write_text",
)
NEW_SCHEMA_PROPERTIES = (
    "values",
    "rows",
    "save",
    "keep",
    "bold",
    "number_format",
    "fill_color",
    "font_color",
    "row",
    "count",
)


def _office_tool() -> Any:
    tool = build_default_registry().get("office_document")
    assert tool is not None
    return tool


def _capture(
    monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _fake(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return reply

    monkeypatch.setattr(registry_module, "_run_office_script", _fake)
    return calls


def _forbid_script(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(payload: dict[str, Any]) -> dict[str, Any]:
        message = f"script must not run: {payload}"
        raise AssertionError(message)

    monkeypatch.setattr(registry_module, "_run_office_script", _boom)


# ── schema and policy ───────────────────────────────────────────────────


def test_office_schema_includes_all_actions_and_new_properties() -> None:
    tool = _office_tool()
    schema = tool.definition.input_schema
    action_enum = schema["properties"]["action"]["enum"]
    for action in (*LEGACY_ACTIONS, *NEW_ACTIONS):
        assert action in action_enum
    for prop in (
        "app",
        "action",
        "name",
        "sheet",
        "cell",
        "range",
        "chart_type",
        "title",
        "text",
        "values",
        "rows",
        "save",
        "keep",
        "bold",
        "number_format",
        "fill_color",
        "font_color",
        "row",
        "count",
    ):
        assert prop in schema["properties"], prop
    assert schema["required"] == ["app", "action"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["save"]["type"] == "boolean"
    assert schema["properties"]["bold"]["type"] == "boolean"
    assert schema["properties"]["row"]["type"] == "integer"
    assert schema["properties"]["count"]["type"] == "integer"
    assert schema["properties"]["values"]["type"] == "array"
    assert schema["properties"]["rows"]["type"] == "array"

    for prop in NEW_SCHEMA_PROPERTIES:
        assert prop in schema["properties"]


def test_office_document_metadata_and_level2_auto_allow() -> None:
    tool = _office_tool()
    definition = tool.definition
    assert definition.id == "office_document"
    assert definition.risk_level == RiskLevel.LEVEL_2
    assert definition.permission_category == "document:write"
    assert isinstance(tool, OfficeControl)

    engine = PolicyEngine()
    for action in (*LEGACY_ACTIONS, *NEW_ACTIONS):
        allowed = engine.evaluate(
            tool_id="office_document",
            args={"app": "excel", "action": action},
            risk_level=RiskLevel.LEVEL_2,
            permission_category="document:write",
        )
        assert allowed.decision is PolicyDecision.ALLOW, action
        assert allowed.requires_approval is False

    wrong = engine.evaluate(
        tool_id="office_document",
        args={"app": "excel", "action": "delete_sheet", "sheet": "Sheet1"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:delete",
    )
    assert wrong.decision is PolicyDecision.REQUIRE_APPROVAL


# ── validation (clean ask/failed verdicts, script never runs) ───────────


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ({"app": "excel", "action": "select_workbook"}, "workbook name"),
        ({"app": "excel", "action": "select_sheet"}, "sheet name"),
        ({"app": "excel", "action": "delete_sheet"}, "sheet name"),
        ({"app": "excel", "action": "clear_range"}, "range or cell"),
        ({"app": "excel", "action": "delete_rows"}, "row number"),
        ({"app": "excel", "action": "format_range"}, "range"),
        ({"app": "excel", "action": "write_cells"}, "rows or values"),
        ({"app": "excel", "action": "add_sheet"}, "needs a name"),
        ({"app": "word", "action": "write_text"}, "text to write"),
        ({"app": "word", "action": "select_sheet", "sheet": "X"}, "Word supports"),
        ({"app": "excel", "action": "new_document"}, "Excel does not support"),
    ],
)
def test_missing_or_unsupported_fields_ask_without_running_script(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    needle: str,
) -> None:
    _forbid_script(monkeypatch)

    result = _office_tool().execute(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert needle.lower() in (result.message or "").lower()


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        (
            {"app": "excel", "action": "write_cells", "rows": [["only"], "bad-row"]},
            "non-empty table",
        ),
        (
            {"app": "excel", "action": "write_cells", "values": [{"not": "a row"}]},
            "non-empty table",
        ),
        (
            {"app": "excel", "action": "write_cells", "values": []},
            "non-empty table",
        ),
        (
            {"app": "excel", "action": "delete_rows", "row": 0},
            "positive whole number",
        ),
        (
            {"app": "excel", "action": "delete_rows", "row": True},
            "positive whole number",
        ),
        (
            {"app": "excel", "action": "delete_rows", "row": 2, "count": -1},
            "positive whole number",
        ),
        (
            {"app": "excel", "action": "close_workbook", "save": "yes"},
            "true or false",
        ),
        (
            {"app": "excel", "action": "format_range", "range": "A1:B2", "bold": 1},
            "true or false",
        ),
    ],
)
def test_invalid_field_values_ask_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    needle: str,
) -> None:
    _forbid_script(monkeypatch)

    result = _office_tool().execute(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert needle.lower() in (result.message or "").lower()


def test_payload_never_contains_code_or_unknown_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"ok": True, "detail": "done"})

    _office_tool().execute(
        {
            "app": "excel",
            "action": "write_cells",
            "cell": "A1",
            "rows": [["Month", "Revenue"], ["Jan", 120000]],
            "save": False,
            "script": "Remove-Item C:\\ -Recurse",
            "command": "calc.exe",
        }
    )

    assert len(calls) == 1
    allowed = {
        "app",
        "action",
        "name",
        "sheet",
        "cell",
        "range",
        "chart_type",
        "title",
        "text",
        "rows",
        "values",
        "save",
        "keep",
        "bold",
        "number_format",
        "fill_color",
        "font_color",
        "row",
        "count",
    }
    assert set(calls[0]) <= allowed
    assert "script" not in calls[0]
    assert "command" not in calls[0]
    assert calls[0]["rows"] == [["Month", "Revenue"], ["Jan", 120000]]
    assert calls[0]["save"] is False


def test_control_characters_in_text_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_script(monkeypatch)

    result = _office_tool().execute(
        {"app": "excel", "action": "format_range", "range": "A1", "number_format": "0\x00"}
    )

    assert result.verdict == "ask"
    assert "control characters" in (result.message or "")


# ── new Excel actions: payload + human-friendly messages ────────────────


def test_list_workbooks_lists_names_sheets_and_active(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "detail": "found 2 workbooks",
            "workbooks": [
                {"name": "Book1", "full_name": "C:\\Book1.xlsx", "sheets": ["Sheet1"]},
                {"name": "Budget.xlsx", "sheets": ["Q1", "Q2"]},
            ],
            "active_workbook": "Book1",
        },
    )

    result = _office_tool().execute({"app": "excel", "action": "list_workbooks"})

    assert result.ok is True
    assert result.verdict == "done"
    assert calls == [{"app": "excel", "action": "list_workbooks"}]
    assert result.result["workbooks"] == [
        {"name": "Book1", "full_name": "C:\\Book1.xlsx", "sheets": ["Sheet1"]},
        {"name": "Budget.xlsx", "sheets": ["Q1", "Q2"]},
    ]
    assert result.result["active_workbook"] == "Book1"
    message = result.message or ""
    assert "Book1" in message and "Budget.xlsx" in message
    assert "Active workbook: Book1" in message


def test_list_workbooks_empty_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, {"ok": True, "detail": "none", "workbooks": [], "active_workbook": ""})

    result = _office_tool().execute({"app": "excel", "action": "list_workbooks"})

    assert result.verdict == "done"
    assert "No Excel workbooks are open" in (result.message or "")


def test_select_workbook_forwards_name_and_reports_workbook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "detail": "activated workbook",
            "workbook": "Budget.xlsx",
            "sheet": "Q1",
        },
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "select_workbook", "name": "Budget"}
    )

    assert result.ok is True
    assert result.verdict == "done"
    assert calls == [{"app": "excel", "action": "select_workbook", "name": "Budget"}]
    assert result.result["workbook"] == "Budget.xlsx"
    message = result.message or ""
    assert "Budget.xlsx" in message and "Q1" in message and "Excel" in message


def test_select_workbook_not_found_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {"ok": False, "error": "not_found", "detail": "no workbook matched 'Nope'"},
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "select_workbook", "name": "Nope"}
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "not_found"
    assert "could not find" in (result.message or "").lower()
    assert "Nope" in (result.message or "")


def test_list_sheets_reports_sheets_and_active(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {
            "ok": True,
            "detail": "listed sheets",
            "workbook": "Book1",
            "sheets": ["Sheet1", "Finance"],
            "active_sheet": "Finance",
        },
    )

    result = _office_tool().execute({"app": "excel", "action": "list_sheets"})

    assert result.ok is True
    assert result.result["sheets"] == ["Sheet1", "Finance"]
    assert result.result["active_sheet"] == "Finance"
    message = result.message or ""
    assert "Book1" in message
    assert "Sheet1" in message and "Finance" in message
    assert "active sheet: Finance" in message


def test_select_sheet_accepts_sheet_or_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "activated", "workbook": "Book1", "sheet": "Finance"},
    )

    by_sheet = _office_tool().execute(
        {"app": "excel", "action": "select_sheet", "sheet": "Finance"}
    )
    by_name = _office_tool().execute(
        {"app": "excel", "action": "select_sheet", "name": "Finance"}
    )

    assert by_sheet.verdict == "done"
    assert by_name.verdict == "done"
    assert calls[0]["sheet"] == "Finance"
    assert calls[1]["name"] == "Finance"
    message = by_sheet.message or ""
    assert "Finance" in message and "Book1" in message


def test_close_workbook_forwards_save_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "closed", "closed": "Book2", "saved": True},
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "close_workbook", "name": "Book2", "save": True}
    )

    assert result.ok is True
    assert calls == [
        {"app": "excel", "action": "close_workbook", "name": "Book2", "save": True}
    ]
    message = result.message or ""
    assert "Closed workbook Book2" in message
    assert "saved" in message


def test_close_other_workbooks_forwards_keep_and_lists_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "detail": "closed others",
            "kept": "Book1",
            "closed": ["Book2", "Book3"],
        },
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "close_other_workbooks", "keep": "Book1", "save": False}
    )

    assert result.ok is True
    assert calls[0]["keep"] == "Book1"
    assert calls[0]["save"] is False
    message = result.message or ""
    assert "Kept workbook Book1" in message
    assert "Book2" in message and "Book3" in message
    assert "2 other" in message


def test_delete_sheet_reports_sheet_and_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "deleted", "workbook": "Book1", "sheet": "Old"},
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "delete_sheet", "sheet": "Old"}
    )

    assert result.ok is True
    assert calls == [{"app": "excel", "action": "delete_sheet", "sheet": "Old"}]
    message = result.message or ""
    assert "Deleted sheet Old" in message
    assert "Book1" in message


def test_delete_sheet_last_sheet_failure_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(
        monkeypatch,
        {
            "ok": False,
            "detail": "cannot delete the last visible sheet",
            "workbook": "Book1",
        },
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "delete_sheet", "sheet": "Sheet1"}
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "office_action_failed"
    assert "last visible sheet" in (result.message or "")


def test_clear_range_accepts_range_or_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "cleared", "workbook": "Book1", "sheet": "Sheet1"},
    )

    by_range = _office_tool().execute(
        {"app": "excel", "action": "clear_range", "range": "A1:C5"}
    )
    by_cell = _office_tool().execute(
        {"app": "excel", "action": "clear_range", "cell": "B2", "sheet": "Sheet1"}
    )

    assert by_range.verdict == "done"
    assert by_cell.verdict == "done"
    assert calls[0] == {"app": "excel", "action": "clear_range", "range": "A1:C5"}
    assert calls[1]["cell"] == "B2" and calls[1]["sheet"] == "Sheet1"
    message = by_range.message or ""
    assert "Cleared A1:C5" in message
    assert "Book1" in message and "Sheet1" in message


def test_delete_rows_forwards_row_and_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "deleted rows", "workbook": "Book1", "sheet": "Sheet1"},
    )

    result = _office_tool().execute(
        {"app": "excel", "action": "delete_rows", "row": 3, "count": 2}
    )

    assert result.ok is True
    assert calls == [
        {"app": "excel", "action": "delete_rows", "row": 3, "count": 2}
    ]
    message = result.message or ""
    assert "Deleted 2 row(s) starting at row 3" in message
    assert "Book1" in message and "Sheet1" in message


def test_format_range_forwards_format_options(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "formatted", "workbook": "Book1", "sheet": "Sheet1"},
    )

    result = _office_tool().execute(
        {
            "app": "excel",
            "action": "format_range",
            "range": "A1:B2",
            "bold": True,
            "number_format": "0.00%",
            "fill_color": "FFFF00",
            "font_color": "FF0000",
        }
    )

    assert result.ok is True
    assert calls == [
        {
            "app": "excel",
            "action": "format_range",
            "range": "A1:B2",
            "bold": True,
            "number_format": "0.00%",
            "fill_color": "FFFF00",
            "font_color": "FF0000",
        }
    ]
    message = result.message or ""
    assert "Formatted A1:B2" in message
    assert "Book1" in message and "Sheet1" in message


def test_write_cells_accepts_values_and_reports_workbook_sheet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(
        monkeypatch,
        {
            "ok": True,
            "detail": "wrote 2 row(s) at A1",
            "workbook": "Book1",
            "sheet": "Sheet1",
        },
    )

    result = _office_tool().execute(
        {
            "app": "excel",
            "action": "write_cells",
            "sheet": "Sheet1",
            "cell": "A1",
            "values": [["Month", "Revenue"], ["Jan", 120]],
        }
    )

    assert result.ok is True
    assert calls[0]["values"] == [["Month", "Revenue"], ["Jan", 120]]
    message = result.message or ""
    assert "wrote 2 row(s) at A1" in message
    assert "Book1" in message and "Sheet1" in message


def test_write_cells_no_workbook_open_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, {"ok": False, "detail": "no_workbook_open"})

    result = _office_tool().execute(
        {"app": "excel", "action": "write_cells", "rows": [["A"]]}
    )

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "no_workbook_open"
    assert "No Excel workbook is open" in (result.message or "")


def test_existing_legacy_add_sheet_message_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "added sheet 'Pratik'", "workbook": "Book1", "sheet": "Pratik"},
    )

    result = _office_tool().execute({"app": "excel", "action": "add_sheet", "name": "Pratik"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "added sheet 'Pratik' in Excel"
    assert calls == [{"app": "excel", "action": "add_sheet", "name": "Pratik"}]
    assert result.result["workbook"] == "Book1"
    assert result.result["sheet"] == "Pratik"


# ── GetCurrentDateTime human formatting ────────────────────────────────


def test_current_datetime_message_uses_humanize_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[datetime] = []
    fake_module = ModuleType("jarvis.orchestration.humanize")

    def _format(moment: datetime) -> str:
        seen.append(moment)
        return "It's Thursday, 17 December 2026, 9:34 PM."

    fake_module.format_spoken_datetime = _format  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.orchestration.humanize", fake_module)

    result = build_default_registry().execute("get_current_datetime", {})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "It's Thursday, 17 December 2026, 9:34 PM."
    assert result.result["spoken"] == result.message
    assert len(seen) == 1
    assert not re.search(r"\d{4}-\d{2}-\d{2}T|\d{2}:\d{2}:\d{2}", result.message or "")


def test_current_datetime_falls_back_without_humanize_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "jarvis.orchestration.humanize", None)

    result = build_default_registry().execute("get_current_datetime", {})

    assert result.ok is True
    assert result.verdict == "done"
    message = result.message or ""
    assert message.startswith("It's ")
    assert not re.search(r"\d{4}-\d{2}-\d{2}T|\d{2}:\d{2}:\d{2}", message)
    assert ":" in message and ("AM" in message or "PM" in message)


def test_current_datetime_falls_back_when_humanize_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_module = ModuleType("jarvis.orchestration.humanize")

    def _broken(moment: datetime) -> str:
        del moment
        message = "boom"
        raise RuntimeError(message)

    fake_module.format_spoken_datetime = _broken  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jarvis.orchestration.humanize", fake_module)

    result = build_default_registry().execute("get_current_datetime", {})

    assert result.ok is True
    assert result.message and result.message.startswith("It's ")
