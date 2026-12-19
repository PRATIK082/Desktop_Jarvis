"""Hermetic contract tests for the fixed Office COM PowerShell script.

These tests never touch Excel, Word, COM or the UI. They inspect the fixed
script text (and optionally run PowerShell's parser only, without executing the
script) so the JSON stdin/stdout protocol, allowlisted actions, active-workbook
continuity and safety properties stay pinned on every platform.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "jarvis"
    / "tools"
    / "office_control.ps1"
)

REQUIRED_EXCEL_ACTIONS = {
    "new_workbook",
    "add_sheet",
    "write_cells",
    "add_chart",
    "sample_chart",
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
}
REQUIRED_WORD_ACTIONS = {"new_document", "write_text"}

# Payload keys each action must honour (read from the JSON payload).
ACTION_PAYLOAD_KEYS: dict[str, tuple[str, ...]] = {
    "new_workbook": (),
    "add_sheet": ("name", "values", "rows"),
    "write_cells": ("sheet", "values", "rows", "cell", "range"),
    "add_chart": ("sheet", "range", "chart_type", "title"),
    "sample_chart": ("name", "chart_type", "title"),
    "list_workbooks": (),
    "select_workbook": ("name",),
    "list_sheets": (),
    "select_sheet": ("sheet", "name"),
    "close_workbook": ("name", "save"),
    "close_other_workbooks": ("keep", "name", "save"),
    "delete_sheet": ("sheet",),
    "clear_range": ("sheet", "range", "cell"),
    "delete_rows": ("sheet", "row", "count"),
    "format_range": (
        "sheet",
        "range",
        "bold",
        "number_format",
        "fill_color",
        "font_color",
    ),
}

# Result fields each successful action must publish in its JSON object.
ACTION_RESULT_FIELDS: dict[str, tuple[str, ...]] = {
    "new_workbook": ("workbook", "sheet"),
    "add_sheet": ("workbook", "sheet", "active_sheet"),
    "write_cells": ("workbook", "sheet"),
    "add_chart": ("workbook", "sheet"),
    "sample_chart": ("workbook", "sheet"),
    "list_workbooks": ("workbooks", "active_workbook", "workbook"),
    "select_workbook": ("workbook", "sheet", "active_sheet"),
    "list_sheets": ("workbook", "sheets", "active_sheet", "sheet"),
    "select_sheet": ("workbook", "sheet", "active_sheet"),
    "close_workbook": ("closed", "saved", "workbook", "active_workbook", "sheet"),
    "close_other_workbooks": (
        "kept",
        "closed",
        "saved",
        "workbook",
        "active_workbook",
        "sheet",
    ),
    "delete_sheet": ("workbook", "sheet", "active_sheet"),
    "clear_range": ("workbook", "sheet"),
    "delete_rows": ("workbook", "sheet"),
    "format_range": ("workbook", "sheet"),
}

# Actions that must never create a workbook or a worksheet implicitly.
NO_WORKBOOK_CREATION_ACTIONS = (
    "add_sheet",
    "write_cells",
    "add_chart",
    "clear_range",
    "delete_rows",
    "format_range",
    "delete_sheet",
)


@pytest.fixture(scope="module")
def script_text() -> str:
    return SCRIPT_PATH.read_text(encoding="utf-8")


def _balanced_body(text: str, open_brace: int) -> str:
    """Return the text inside ``{...}`` starting at open_brace, skipping strings."""
    depth = 0
    quote: str | None = None
    index = open_brace
    while index < len(text):
        char = text[index]
        if quote is not None:
            if quote == '"' and char == "`":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline
            continue
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1 : index]
        index += 1
    pytest.fail("unbalanced braces in office_control.ps1")


def _action_body(script: str, action: str) -> str:
    match = re.search(rf"(?m)^[ \t]*'{re.escape(action)}'[ \t]*\{{", script)
    assert match is not None, f"missing switch case for action {action!r}"
    open_brace = script.index("{", match.start())
    return _balanced_body(script, open_brace)


def _function_body(script: str, name: str) -> str:
    match = re.search(rf"(?ms)^function[ \t]+{re.escape(name)}\b[^{{]*\{{", script)
    assert match is not None, f"missing function {name!r}"
    open_brace = script.index("{", match.start())
    return _balanced_body(script, open_brace)


def _excel_action_allowlist(script: str) -> set[str]:
    match = re.search(r"(?ms)^\$ExcelActions\s*=\s*@\((.*?)\)", script)
    assert match is not None
    return set(re.findall(r"'([a-z_]+)'", match.group(1)))


def test_script_exists_and_is_a_fixed_json_stdin_stdout_program(script_text: str) -> None:
    assert SCRIPT_PATH.is_file()
    assert "[Console]::In.ReadToEnd()" in script_text
    assert "$payload = $raw | ConvertFrom-Json" in script_text
    assert "$result | ConvertTo-Json -Compress -Depth 6 | Write-Output" in script_text
    # The JSON result is the final thing the script emits.
    assert script_text.rstrip().endswith(
        "$result | ConvertTo-Json -Compress -Depth 6 | Write-Output"
    )
    # Only the JSON protocol uses Write-Output; no stray debug text on stdout.
    output_lines = [
        line.strip()
        for line in script_text.splitlines()
        if "Write-Output" in line
    ]
    assert output_lines == [
        "'{\"ok\":false,\"error\":\"no_payload\",\"detail\":\"no payload on stdin\"}' "
        "| Write-Output",
        "$result | ConvertTo-Json -Compress -Depth 6 | Write-Output",
    ]
    assert "Write-Host" not in script_text
    # Empty stdin fails honestly with a JSON line and non-zero exit.
    assert "no payload on stdin" in script_text
    assert "exit 1" in script_text


def test_result_object_has_honest_error_codes(script_text: str) -> None:
    for key in ("ok = $false", "error = ''", "detail = ''", "workbook = ''", "sheet = ''"):
        assert key in script_text
    for code in (
        "no_workbook_open",
        "not_found",
        "last_visible_sheet",
        "unsupported_action",
        "invalid_request",
        "no_payload",
    ):
        assert f"'{code}'" in script_text or f'"{code}"' in script_text
    # Exception payloads carry their error code into result.error.
    assert "System.Exception($detail)" in script_text
    assert "$exception.Data['error'] = $code" in script_text
    assert "$_.Exception.Data.Contains('error')" in script_text
    assert "$result.error = $errorCode" in script_text
    assert "$result.detail = $_.Exception.Message" in script_text


def test_script_safety_has_no_code_evaluation_or_process_killing(script_text: str) -> None:
    lowered = script_text.lower()
    for forbidden in (
        "invoke-expression",
        "invoke-command",
        "start-process",
        "stop-process",
        "kill ",
        "downloadstring",
        "frombase64string",
        "scriptblock]::create",
        "encodedcommand",
        "add-type -typedefinition",
        "add-type -path",
        "remove-item",
        "set-content",
        "out-file",
    ):
        assert forbidden not in lowered, f"forbidden construct: {forbidden}"
    assert re.search(r"(?i)\biex\b", script_text) is None
    assert re.search(r"&\s*\$payload", script_text) is None
    add_type_lines = [
        line.strip() for line in script_text.splitlines() if "add-type" in line.lower()
    ]
    assert add_type_lines == ["Add-Type -AssemblyName System.Drawing -ErrorAction Stop"]
    # Closing a workbook must never terminate Excel or any external process.
    assert ".quit(" not in lowered
    assert "$excel.ActiveWorkbook" in script_text
    # Fixed allowlist rejects unknown actions before doing COM work.
    assert "$ExcelActions -notcontains $action" in script_text
    assert "$WordActions -notcontains $action" in script_text


def test_excel_actions_allowlist_and_switch_cases_match_contract(script_text: str) -> None:
    actions = _excel_action_allowlist(script_text)
    assert REQUIRED_EXCEL_ACTIONS <= actions
    assert len(actions) == len(REQUIRED_EXCEL_ACTIONS)
    cases = set(re.findall(r"(?m)^[ \t]*'([a-z_]+)'[ \t]*\{", script_text))
    assert REQUIRED_EXCEL_ACTIONS <= cases
    word_match = re.search(r"(?ms)^\$WordActions\s*=\s*@\((.*?)\)", script_text)
    assert word_match is not None
    assert set(re.findall(r"'([a-z_]+)'", word_match.group(1))) == REQUIRED_WORD_ACTIONS
    assert REQUIRED_WORD_ACTIONS <= cases
    # Each action body exists and is non-empty.
    for action in REQUIRED_EXCEL_ACTIONS:
        assert _action_body(script_text, action).strip()
    # Unknown app still fails honestly.
    assert 'unsupported app: $appName' in script_text
    assert "default {" in script_text


@pytest.mark.parametrize("action", sorted(REQUIRED_EXCEL_ACTIONS))
def test_each_excel_action_references_its_payload_keys(script_text: str, action: str) -> None:
    body = _action_body(script_text, action)
    selector = _function_body(script_text, "Get-SheetSelector")
    for key in ACTION_PAYLOAD_KEYS[action]:
        direct = f"payload.{key}" in body
        via_selector = (
            key in ("sheet", "name")
            and "Get-SheetSelector $payload" in body
            and f"payload.{key}" in selector
        )
        assert direct or via_selector, f"{action} does not read payload.{key}"


@pytest.mark.parametrize("action", sorted(ACTION_RESULT_FIELDS))
def test_each_excel_action_returns_workbook_and_sheet_results(
    script_text: str, action: str
) -> None:
    body = _action_body(script_text, action)
    for field in ACTION_RESULT_FIELDS[action]:
        assert f"$result.{field}" in body, f"{action} does not populate result.{field}"


def test_no_implicit_workbook_creation_for_existing_workbook_actions(script_text: str) -> None:
    assert "$workbook = Get-ActiveWorkbook $excel" in script_text
    assert (
        "$action -ne 'list_workbooks' -and $action -ne 'new_workbook' "
        "-and $action -ne 'sample_chart'" in script_text
    )
    assert "$createApp = ($action -eq 'new_workbook' -or $action -eq 'sample_chart')" in script_text
    assert "Get-ExcelInstance -CreateIfMissing:$createApp" in script_text
    active_helper = _function_body(script_text, "Get-ActiveWorkbook")
    assert "Stop-OfficeAction 'no_workbook_open'" in active_helper
    instance_helper = _function_body(script_text, "Get-ExcelInstance")
    assert "GetActiveObject('Excel.Application')" in instance_helper
    assert "if (-not $CreateIfMissing)" in instance_helper
    assert "New-Object -ComObject 'Excel.Application'" in instance_helper

    for action in NO_WORKBOOK_CREATION_ACTIONS:
        body = _action_body(script_text, action)
        assert "Workbooks.Add" not in body, f"{action} must not create a workbook"
        assert "Worksheets.Add" not in body or action == "add_sheet"
        assert "New-Object -ComObject" not in body
    # add_sheet creates a sheet only inside the active workbook.
    add_sheet_body = _action_body(script_text, "add_sheet")
    assert "$workbook.Worksheets.Add(" in add_sheet_body
    assert "$sheet.Activate() | Out-Null" in add_sheet_body
    assert "$result.workbook = [string] $workbook.Name" in add_sheet_body
    assert "$result.sheet = $sheetName" in add_sheet_body
    assert "$result.active_sheet = $sheetName" in add_sheet_body
    assert "a sheet name is required" in add_sheet_body


def test_list_workbooks_contract_never_creates_a_workbook(script_text: str) -> None:
    body = _action_body(script_text, "list_workbooks")
    assert "$result.workbooks = @($items)" in body
    assert "$result.active_workbook = $activeWorkbookName" in body
    assert "name = [string] $candidate.Name" in body
    assert "full_name = $fullName" in body
    assert "sheets = $sheets" in body
    assert "active_sheet = Get-ActiveSheetName $candidate" in body
    assert "Workbooks.Add" not in body
    assert "Worksheets.Add" not in body
    # No running Excel instance means an honest empty list, not a new instance.
    assert "$result.workbooks = @()" in script_text
    assert "$result.active_workbook = ''" in script_text
    assert "'no Excel instance is running'" in script_text
    assert "$excel.Workbooks.Add()" in _action_body(script_text, "new_workbook")


def test_select_workbook_matches_and_activates_existing_workbooks(script_text: str) -> None:
    helper = _function_body(script_text, "Find-ExcelWorkbooks")
    assert "$name -ieq $needle -or $full -ieq $needle" in helper
    assert "IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase)" in helper
    body = _action_body(script_text, "select_workbook")
    assert "Find-ExcelWorkbooks $excel $selector" in body
    assert "Stop-OfficeAction 'not_found'" in body
    assert "$chosen.Activate() | Out-Null" in body
    assert "$result.workbook = [string] $chosen.Name" in body
    assert "$result.sheet = Get-ActiveSheetName $chosen" in body
    assert "Workbooks.Add" not in body


def test_list_and_select_sheet_contracts(script_text: str) -> None:
    list_body = _action_body(script_text, "list_sheets")
    assert "@(Get-WorkbookSheetNames $workbook)" in list_body
    assert "$activeSheet = Get-ActiveSheetName $workbook" in list_body
    assert "$result.sheets = @($sheets)" in list_body
    assert "$result.active_sheet = $activeSheet" in list_body
    assert "Workbooks.Add" not in list_body
    assert "Worksheets.Add" not in list_body

    select_body = _action_body(script_text, "select_sheet")
    assert "Get-SheetSelector $payload" in select_body
    assert "Get-ExcelSheet $workbook $excel $targetName" in select_body
    assert "$sheet.Activate() | Out-Null" in select_body
    assert "$result.workbook = [string] $workbook.Name" in select_body
    assert "$result.sheet = $sheetName" in select_body
    assert "$result.active_sheet = $sheetName" in select_body
    selector = _function_body(script_text, "Get-SheetSelector")
    assert selector.index("$payload.sheet") < selector.index("$payload.name")


def test_get_excel_sheet_uses_active_sheet_by_default_and_reports_not_found(
    script_text: str,
) -> None:
    helper = _function_body(script_text, "Get-ExcelSheet")
    assert "if ([string]::IsNullOrWhiteSpace($sheetName))" in helper
    assert "$workbook.ActiveSheet" in helper
    assert "$candidate.Name -ieq $needle" in helper
    assert "Stop-OfficeAction 'not_found'" in helper


def test_write_cells_accepts_values_or_rows_and_never_creates_a_workbook(
    script_text: str,
) -> None:
    body = _action_body(script_text, "write_cells")
    assert "Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)" in body
    assert "Get-RowCount $payload.values" in body
    assert "Get-RowCount $payload.rows" in body
    assert "$writeRows = $payload.values" in body
    assert "$writeRows = $payload.rows" in body
    assert "values or rows is required for write_cells" in body
    assert "payload.cell" in body
    assert "payload.range" in body
    assert "Write-ExcelRowsAt $sheet" in body
    assert "$result.workbook = [string] $workbook.Name" in body
    assert "$result.sheet = [string] $sheet.Name" in body
    assert "Workbooks.Add" not in body
    assert "Worksheets.Add" not in body
    # 2D matrix writer widens numeric values for the COM binder.
    writer = _function_body(script_text, "Write-ExcelRowsAt")
    assert "$target.Value2 = [double] $value" in writer
    assert "$target.Value2 = [string] $value" in writer
    assert "System.Collections.IList" in writer
    assert "Get-ExcelSheet $workbook $excel" in _action_body(script_text, "add_chart")


def test_add_chart_and_sample_chart_contracts(script_text: str) -> None:
    add_chart_body = _action_body(script_text, "add_chart")
    assert "Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)" in add_chart_body
    assert "Add-ExcelChart $sheet $source $chartType" in add_chart_body
    assert "$result.workbook = [string] $workbook.Name" in add_chart_body
    assert "$result.sheet = [string] $sheet.Name" in add_chart_body
    assert "Workbooks.Add" not in add_chart_body
    assert "Worksheets.Add" not in add_chart_body

    sample_body = _action_body(script_text, "sample_chart")
    assert "Finance" in sample_body
    assert "'Revenue'" in sample_body
    assert "$sampleBook.Worksheets.Add(" in sample_body
    assert "$result.workbook = [string] $sampleBook.Name" in sample_body
    assert "$result.sheet = $sheetName" in sample_body
    # Demo data lives only in sample_chart; no template tables in real actions.
    for action in REQUIRED_EXCEL_ACTIONS - {"sample_chart"}:
        body = _action_body(script_text, action)
        for marker in ("Finance", "'Revenue'", "'Month'"):
            assert marker not in body, f"{action} contains demo template marker {marker}"


def test_close_workbook_contract(script_text: str) -> None:
    body = _action_body(script_text, "close_workbook")
    assert "payload.name" in body
    assert "ConvertTo-BoolValue $payload.save" in body
    assert "$candidateSaved = Save-ExcelWorkbookForClose $candidate $saveFirst" in body
    assert "$candidate.Close($false) | Out-Null" in body
    assert "$result.closed = @($closedNames)" in body
    assert (
        "$result.saved = ($saveFirst -and $closedNames.Count -gt 0 "
        "-and $savedCount -eq $closedNames.Count)" in body
    )
    assert "Stop-OfficeAction 'not_found'" in body
    assert "DisplayAlerts" in body
    assert "$excel.DisplayAlerts = $previousAlerts" in body
    assert ".quit(" not in script_text.lower()


def test_close_other_workbooks_contract(script_text: str) -> None:
    body = _action_body(script_text, "close_other_workbooks")
    assert "payload.keep" in body
    assert "payload.name" in body
    assert "payload.save" in body
    assert "Find-ExcelWorkbooks $excel $keepSelector" in body
    assert "if ($candidateName -ieq $keepName -and $candidateFull -ieq $keepFull)" in body
    assert "continue" in body
    assert "$result.kept = $keepName" in body
    assert "$result.closed = @($closedNames)" in body
    assert (
        "$result.saved = ($saveFirst -and $closedNames.Count -gt 0 "
        "-and $savedCount -eq $closedNames.Count)" in body
    )
    assert "$keepBook.Activate() | Out-Null" in body
    assert "$candidateSaved = Save-ExcelWorkbookForClose $candidate $saveFirst" in body
    assert "$candidate.Close($false) | Out-Null" in body


def test_close_results_report_honest_saved_boolean(script_text: str) -> None:
    helper = _function_body(script_text, "Save-ExcelWorkbookForClose")
    assert "function Save-ExcelWorkbookForClose($workbook, [bool] $saveRequested)" in script_text
    # Nothing is claimed saved unless save was requested.
    assert "if (-not $saveRequested)" in helper
    assert "return $false" in helper
    # Never-saved workbooks have no path: avoid an interactive Save As dialog
    # and report saved=false instead of lying.
    assert "$bookPath = [string] $workbook.Path" in helper
    assert "if ([string]::IsNullOrWhiteSpace($bookPath))" in helper
    assert "Save As dialog" in helper
    # Only Excel's Saved property after an actual Save() can make saved true.
    assert "$workbook.Save() | Out-Null" in helper
    assert "return [bool] $workbook.Saved" in helper
    assert "$result.saved = $true" not in script_text
    assert "saved = $saveFirst" not in script_text
    for action in ("close_workbook", "close_other_workbooks"):
        body = _action_body(script_text, action)
        assert "$savedCount = 0" in body
        assert "if ($candidateSaved)" in body
        assert "$savedCount++" in body
        # saved is true only when all closed workbooks reported saved.
        assert "($saveFirst -and $closedNames.Count -gt 0" in body
        assert "$savedCount -eq $closedNames.Count)" in body
        assert "$candidate.Close($false) | Out-Null" in body
        assert "$candidate.Save() | Out-Null" not in body


def test_delete_sheet_refuses_last_visible_sheet_honestly(script_text: str) -> None:
    body = _action_body(script_text, "delete_sheet")
    assert "Get-ExcelSheet $workbook $excel $targetName" in body
    assert "[int] $sheet.Visible -eq -1" in body
    assert "[int] $candidate.Visible -eq -1" in body
    assert "if ($targetVisible -and $visibleCount -le 1)" in body
    assert "Stop-OfficeAction 'last_visible_sheet'" in body
    assert "$sheet.Delete() | Out-Null" in body
    assert "$result.workbook = [string] $workbook.Name" in body
    assert "$result.sheet = $sheetName" in body
    assert "$result.active_sheet = Get-ActiveSheetName $workbook" in body
    assert "Workbooks.Add" not in body
    assert "Worksheets.Add" not in body


def test_clear_range_contract(script_text: str) -> None:
    body = _action_body(script_text, "clear_range")
    assert "Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)" in body
    assert "payload.range" in body
    assert "payload.cell" in body
    assert "range or cell is required for clear_range" in body
    assert "$target.ClearContents() | Out-Null" in body
    assert "$target.ClearFormats() | Out-Null" in body
    assert "$result.workbook = [string] $workbook.Name" in body
    assert "$result.sheet = [string] $sheet.Name" in body
    assert "Workbooks.Add" not in body


def test_delete_rows_contract(script_text: str) -> None:
    body = _action_body(script_text, "delete_rows")
    assert "Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)" in body
    assert "Test-PayloadValue $payload 'row'" in body
    assert "ConvertTo-PositiveInt $payload.row 'row'" in body
    assert "$count = 1" in body
    assert "Test-PayloadValue $payload 'count'" in body
    assert "ConvertTo-PositiveInt $payload.count 'count'" in body
    assert "$endRow = $rowNumber + $count - 1" in body
    assert "$sheet.Rows.Item($rowRange).Delete() | Out-Null" in body
    assert "$result.workbook = [string] $workbook.Name" in body
    assert "$result.sheet = [string] $sheet.Name" in body
    assert "Workbooks.Add" not in body
    positive = _function_body(script_text, "ConvertTo-PositiveInt")
    assert "[int]::TryParse" in positive
    assert "$number -lt 1" in positive


def test_format_range_contract(script_text: str) -> None:
    body = _action_body(script_text, "format_range")
    assert "Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)" in body
    assert "payload.range" in body
    assert "range is required for format_range" in body
    assert "Test-PayloadValue $payload 'bold'" in body
    assert "ConvertTo-BoolValue $payload.bold" in body
    assert "$target.Font.Bold = $bold" in body
    assert "Test-PayloadValue $payload 'number_format'" in body
    assert "$target.NumberFormat = [string] $payload.number_format" in body
    assert "Test-PayloadValue $payload 'fill_color'" in body
    assert "$target.Interior.Color = $fill" in body
    assert "Test-PayloadValue $payload 'font_color'" in body
    assert "$target.Font.Color = $font" in body
    assert "$result.workbook = [string] $workbook.Name" in body
    assert "$result.sheet = [string] $sheet.Name" in body
    assert "Workbooks.Add" not in body
    color_helper = _function_body(script_text, "ConvertTo-ExcelColor")
    assert "ColorTranslator]::FromHtml($text)" in color_helper
    assert "$color.R + ($color.G * 256) + ($color.B * 65536)" in color_helper
    assert "Stop-OfficeAction 'invalid_request'" in color_helper


def test_multiple_excel_instances_are_handled_best_effort_honestly(script_text: str) -> None:
    helper = _function_body(script_text, "Get-ExcelInstance")
    assert "GetActiveObject('Excel.Application')" in helper
    assert "attached = $true" in helper
    assert "attached = $false" in helper
    assert "if (-not $CreateIfMissing)" in helper
    # Workbook-dependent actions fail honestly when no instance/workbook exists.
    assert "if ($null -eq $excelInfo)" in script_text
    assert "Stop-OfficeAction 'no_workbook_open'" in script_text
    # list_workbooks is the only action that returns ok with no Excel running.
    null_start = script_text.index("if ($null -eq $excelInfo)")
    null_end = script_text.index("} else {", null_start)
    null_branch = script_text[null_start:null_end]
    assert "if ($action -eq 'list_workbooks')" in null_branch
    assert "$result.ok = $true" in null_branch


def test_word_actions_are_preserved(script_text: str) -> None:
    assert "function Get-OfficeApp([string] $progId)" in script_text
    assert "Get-OfficeApp 'Word.Application'" in script_text
    new_doc = _action_body(script_text, "new_document")
    assert "$word.Documents.Add()" in new_doc
    write_text = _action_body(script_text, "write_text")
    assert "text is required for write_text" in write_text
    assert "$selection.TypeText($line)" in write_text
    assert "$result.document = $document.Name" in script_text


POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
def test_powershell_ast_parse_has_no_syntax_errors() -> None:
    assert POWERSHELL is not None
    script_literal = str(SCRIPT_PATH).replace("'", "''")
    parser = (
        "$tokens = $null; $errors = $null; "
        f"$null = [System.Management.Automation.Language.Parser]::ParseFile('{script_literal}', "
        "[ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { "
        "$errors | ForEach-Object { "
        "Write-Output ($_.Extent.StartLineNumber.ToString() + ': ' + $_.Message) }; "
        "exit 1 }"
    )
    completed = subprocess.run(  # noqa: S603 - fixed parser only, no script execution/COM
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", parser],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
