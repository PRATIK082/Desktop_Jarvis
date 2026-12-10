"""Office automation tool tests.

The tool never accepts code: the model supplies data, the fixed PowerShell
script does the COM work. These tests pin that contract without touching a
real Excel or Word process.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from jarvis.tools import registry as registry_module
from jarvis.tools.registry import build_default_registry


def _office_tool() -> Any:
    tool = build_default_registry().get("office_document")
    assert tool is not None
    return tool


def _capture(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _fake(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return reply

    monkeypatch.setattr(registry_module, "_run_office_script", _fake)
    return calls


def test_add_sheet_reports_what_excel_did(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture(
        monkeypatch,
        {"ok": True, "detail": "added sheet 'Pratik'", "workbook": "Book1", "sheet": "Pratik"},
    )

    result = _office_tool().execute({"app": "excel", "action": "add_sheet", "name": "Pratik"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.message == "added sheet 'Pratik' in Excel"
    assert calls == [{"app": "excel", "action": "add_sheet", "name": "Pratik"}]


def test_the_script_only_ever_receives_data(monkeypatch: pytest.MonkeyPatch) -> None:
    # Anything code-shaped in the payload would turn a fixed script into an
    # arbitrary command runner, so only known data keys may survive.
    calls = _capture(monkeypatch, {"ok": True, "detail": "wrote 2 row(s) at A1"})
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
    }

    _office_tool().execute(
        {
            "app": "excel",
            "action": "write_cells",
            "cell": "A1",
            "rows": [["Month", "Revenue"], ["Jan", 120000]],
            "script": "Remove-Item C:\\ -Recurse",
            "command": "calc.exe",
        }
    )

    assert set(calls[0]) <= allowed
    assert "script" not in calls[0]
    assert calls[0]["rows"] == [["Month", "Revenue"], ["Jan", 120000]]


def test_a_refused_action_is_reported_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch, {"ok": False, "detail": "Excel is busy"})

    result = _office_tool().execute({"app": "excel", "action": "new_workbook"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "office_action_failed"
    assert "Excel is busy" in result.message


def test_a_hung_excel_is_reported_as_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(payload: dict[str, Any]) -> dict[str, Any]:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=45.0)

    monkeypatch.setattr(registry_module, "_run_office_script", _boom)

    result = _office_tool().execute({"app": "excel", "action": "new_workbook"})

    assert result.verdict == "failed"
    assert result.error_code == "office_timeout"
    assert "did not respond in time" in result.message


def test_a_missing_powershell_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = "powershell not found"

    def _boom(payload: dict[str, Any]) -> dict[str, Any]:
        raise OSError(missing)

    monkeypatch.setattr(registry_module, "_run_office_script", _boom)

    result = _office_tool().execute({"app": "word", "action": "new_document"})

    assert result.verdict == "failed"
    assert result.error_code == "office_unavailable"
    assert "Word could not be automated" in result.message


def test_a_sheet_without_a_name_asks_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"ok": True, "detail": "should not run"})

    result = _office_tool().execute({"app": "excel", "action": "add_sheet"})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert "needs a name" in result.message
    assert calls == []


def test_word_text_without_text_asks_instead_of_writing_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"ok": True, "detail": "should not run"})

    result = _office_tool().execute({"app": "word", "action": "write_text"})

    assert result.verdict == "ask"
    assert calls == []


def test_an_unknown_action_is_rejected_before_the_script_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture(monkeypatch, {"ok": True, "detail": "should not run"})

    result = _office_tool().execute({"app": "excel", "action": "delete_everything"})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert calls == []
