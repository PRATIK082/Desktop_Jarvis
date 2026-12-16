<#
.SYNOPSIS
    Drive a running Microsoft Office application through COM.

.DESCRIPTION
    JARVIS launches Excel/Word with open_application but cannot then act inside
    the document: the assistant had no way to add a worksheet, fill cells, draw
    a chart or write a document. Keyboard injection alone cannot do it either
    (renaming a sheet needs the ribbon).

    This script is a FIXED program. The caller passes a JSON payload on stdin;
    no code from the model is ever evaluated. Every action is one of the
    allowlisted operations below.

    Payload:
      { "app": "excel" | "word",
        "action": "new_workbook" | "add_sheet" | "write_cells" | "add_chart"
                  | "sample_chart" | "new_document" | "write_text",
        "name": "<sheet name>",
        "sheet": "<existing sheet, optional>",
        "cell": "A1",
        "rows": [["Month", "Revenue"], ["Jan", 1200]],
        "range": "A1:B7",
        "chart_type": "line" | "column" | "bar" | "pie" | "area",
        "title": "<chart title>",
        "text": "<paragraphs separated by newlines>" }

    Output: one JSON object on stdout, { ok, detail, workbook, sheet, document }.
#>

$ErrorActionPreference = 'Stop'

function Get-OfficeApp([string] $progId) {
    try {
        return [Runtime.InteropServices.Marshal]::GetActiveObject($progId)
    } catch {
        return New-Object -ComObject $progId
    }
}

function Get-ExcelSheet($workbook, $app, [string] $sheetName) {
    if ([string]::IsNullOrWhiteSpace($sheetName)) {
        return $app.ActiveSheet
    }
    return $workbook.Worksheets.Item($sheetName)
}

function Write-ExcelRows($sheet, [string] $start, $rows) {
    $anchor = $sheet.Range($start)
    $row0 = $anchor.Row
    $col0 = $anchor.Column
    for ($r = 0; $r -lt $rows.Count; $r++) {
        $row = @($rows[$r])
        for ($c = 0; $c -lt $row.Count; $c++) {
            $value = $row[$c]
            if ($null -eq $value) { continue }
            $target = $sheet.Cells.Item($row0 + $r, $col0 + $c)
            # Assigning a boxed Int32 straight to Value2 throws "Unable to cast
            # Int32 to String" through the COM binder, so numbers are widened.
            if ($value -is [string]) {
                $target.Value2 = [string] $value
            } else {
                $target.Value2 = [double] $value
            }
        }
    }
}

function Add-ExcelChart($sheet, [string] $source, [string] $chartType, [string] $title) {
    # Excel XlChartType constants; line is the finance default.
    $types = @{ line = 4; column = 51; bar = 57; pie = 5; area = 1 }
    $code = 4
    if ($types.ContainsKey($chartType)) {
        $code = $types[$chartType]
    }
    $existing = $sheet.ChartObjects().Count
    $box = $sheet.ChartObjects().Add(340, 20 + ($existing * 40), 460, 300)
    $chart = $box.Chart
    $chart.SetSourceData($sheet.Range($source))
    $chart.ChartType = $code
    if (-not [string]::IsNullOrWhiteSpace($title)) {
        $chart.HasTitle = $true
        $chart.ChartTitle.Text = $title
    }
}

$raw = [Console]::In.ReadToEnd()
if ([string]::IsNullOrWhiteSpace($raw)) {
    '{"ok":false,"detail":"no payload on stdin"}' | Write-Output
    exit 1
}

$result = [ordered]@{ ok = $false; detail = ''; workbook = ''; sheet = ''; document = '' }

try {
    $payload = $raw | ConvertFrom-Json
    $appName = ([string] $payload.app).ToLowerInvariant()
    $action = ([string] $payload.action).ToLowerInvariant()

    if ($appName -eq 'excel') {
        $excel = Get-OfficeApp 'Excel.Application'
        $excel.Visible = $true
        if ($excel.Workbooks.Count -eq 0) {
            $excel.Workbooks.Add() | Out-Null
        }
        $workbook = $excel.ActiveWorkbook

        switch ($action) {
            'new_workbook' {
                $workbook = $excel.Workbooks.Add()
                $result.detail = 'created a new workbook'
            }
            'add_sheet' {
                $sheetName = [string] $payload.name
                if ([string]::IsNullOrWhiteSpace($sheetName)) {
                    throw 'a sheet name is required'
                }
                # Add(Before, After, Count, Type): after the last sheet.
                $sheet = $workbook.Worksheets.Add(
                    [Type]::Missing,
                    $workbook.Worksheets.Item($workbook.Worksheets.Count)
                )
                $sheet.Name = $sheetName
                $sheet.Activate()
                $result.detail = "added sheet '$sheetName'"
                # Optional starter table: "create a sheet called Finance
                # Expense and add the standard columns" is one action, not two.
                $starter = @($payload.rows)
                if ($starter.Count -gt 0) {
                    Write-ExcelRows $sheet 'A1' $starter
                    $result.detail = "added sheet '$sheetName' with $($starter.Count) row(s)"
                }
                $result.sheet = $sheetName
            }
            'write_cells' {
                $sheet = Get-ExcelSheet $workbook $excel ([string] $payload.sheet)
                $start = 'A1'
                if (-not [string]::IsNullOrWhiteSpace([string] $payload.cell)) {
                    $start = [string] $payload.cell
                }
                $rows = $payload.rows
                if ($null -eq $rows -or $rows.Count -eq 0) {
                    throw 'rows is required for write_cells'
                }
                Write-ExcelRows $sheet $start $rows
                $sheet.Activate()
                $result.detail = "wrote $($rows.Count) row(s) at $start"
                $result.sheet = $sheet.Name
            }
            'add_chart' {
                $sheet = Get-ExcelSheet $workbook $excel ([string] $payload.sheet)
                $source = [string] $payload.range
                if ([string]::IsNullOrWhiteSpace($source)) {
                    $source = $sheet.UsedRange.Address()
                }
                $chartType = ([string] $payload.chart_type).ToLowerInvariant()
                Add-ExcelChart $sheet $source $chartType ([string] $payload.title)
                $sheet.Activate()
                $result.detail = "added a $chartType chart from $source"
                $result.sheet = $sheet.Name
            }
            'sample_chart' {
                # "create a standard finance chart": a labelled sample table plus
                # its chart, so the request produces something visible instead of
                # an empty chart over an empty sheet.
                $sheetName = [string] $payload.name
                if ([string]::IsNullOrWhiteSpace($sheetName)) {
                    $sheetName = 'Finance'
                }
                $sheet = $null
                foreach ($candidate in $workbook.Worksheets) {
                    if ($candidate.Name -eq $sheetName) {
                        $sheet = $candidate
                        break
                    }
                }
                if ($null -eq $sheet) {
                    $sheet = $workbook.Worksheets.Add(
                        [Type]::Missing,
                        $workbook.Worksheets.Item($workbook.Worksheets.Count)
                    )
                    $sheet.Name = $sheetName
                }
                $table = @(
                    @('Month', 'Revenue', 'Cost'),
                    @('Jan', 120000, 74000),
                    @('Feb', 132000, 78000),
                    @('Mar', 141000, 81000),
                    @('Apr', 155000, 88000),
                    @('May', 162000, 91000),
                    @('Jun', 171000, 95000)
                )
                Write-ExcelRows $sheet 'A1' $table
                $source = "A1:C$($table.Count)"
                $chartType = ([string] $payload.chart_type).ToLowerInvariant()
                if ([string]::IsNullOrWhiteSpace($chartType)) {
                    $chartType = 'line'
                }
                $title = [string] $payload.title
                if ([string]::IsNullOrWhiteSpace($title)) {
                    $title = 'Sample finance chart'
                }
                Add-ExcelChart $sheet $source $chartType $title
                $sheet.Activate()
                $result.detail = "created a sample finance chart on sheet '$sheetName'"
                $result.sheet = $sheetName
            }
            default {
                throw "unsupported excel action: $action"
            }
        }
        $result.workbook = $workbook.Name
        $result.ok = $true
    }
    elseif ($appName -eq 'word') {
        $word = Get-OfficeApp 'Word.Application'
        $word.Visible = $true
        if ($word.Documents.Count -eq 0) {
            $word.Documents.Add() | Out-Null
        }
        $document = $word.ActiveDocument

        switch ($action) {
            'new_document' {
                $document = $word.Documents.Add()
                $result.detail = 'created a new document'
            }
            'write_text' {
                $text = [string] $payload.text
                if ([string]::IsNullOrWhiteSpace($text)) {
                    throw 'text is required for write_text'
                }
                $selection = $word.Selection
                # wdStory = 6: append at the end instead of overwriting.
                $selection.EndKey(6) | Out-Null
                $lines = $text -split "`r?`n"
                foreach ($line in $lines) {
                    if ([string]::IsNullOrWhiteSpace($line)) {
                        $selection.TypeParagraph()
                    } else {
                        $selection.TypeText($line)
                        $selection.TypeParagraph()
                    }
                }
                $result.detail = "wrote $($lines.Count) line(s)"
            }
            default {
                throw "unsupported word action: $action"
            }
        }
        $result.document = $document.Name
        $result.ok = $true
    }
    else {
        throw "unsupported app: $appName"
    }
} catch {
    $result.ok = $false
    $result.detail = $_.Exception.Message
}

$result | ConvertTo-Json -Compress -Depth 4 | Write-Output
