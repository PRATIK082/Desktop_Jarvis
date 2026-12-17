<#
.SYNOPSIS
    Drive a running Microsoft Office application through COM.

.DESCRIPTION
    JARVIS launches Excel/Word with open_application but cannot then act inside
    the document: the assistant had no way to add a worksheet, fill cells, draw
    a chart, close/select workbooks, edit sheets or write a document. Keyboard
    injection alone cannot do it either (renaming a sheet needs the ribbon).

    This script is a FIXED program. The caller passes a JSON payload on stdin;
    no code from the model is ever evaluated. Every action is one of the
    allowlisted operations below. The model only ever supplies data.

    Excel continuity: every Excel action works on the active workbook and the
    active or explicitly named sheet. It NEVER creates a new workbook
    implicitly for add_sheet/write_cells/add_chart/format_range/clear_range/
    delete_rows/delete_sheet. If no workbook is open the result is
    { ok: false, error: "no_workbook_open", detail: ... }.

    Payload (all fields are data, never code):
      { "app": "excel" | "word",
        "action": "new_workbook" | "add_sheet" | "write_cells" | "add_chart"
                  | "sample_chart" | "list_workbooks" | "select_workbook"
                  | "list_sheets" | "select_sheet" | "close_workbook"
                  | "close_other_workbooks" | "delete_sheet" | "clear_range"
                  | "delete_rows" | "format_range"
                  | "new_document" | "write_text",
        "name": "<sheet / workbook selector>",
        "sheet": "<existing sheet, optional>",
        "cell": "A1",
        "values": [[1, 2], [3, 4]],
        "rows": [["Month", "Revenue"], ["Jan", 1200]],
        "range": "A1:B7",
        "row": 3,
        "count": 1,
        "bold": true,
        "number_format": "0.00",
        "fill_color": "#FFF2CC",
        "font_color": "#1F4E78",
        "keep": "<workbook selector>",
        "save": false,
        "chart_type": "line" | "column" | "bar" | "pie" | "area",
        "title": "<chart title>",
        "text": "<paragraphs separated by newlines>" }

    Output: one JSON object on stdout, the last line of stdout
    { ok, error, detail, workbook, sheet, document, ...action fields }.
    close_workbook and close_other_workbooks include an honest boolean
    "saved" (true only when save was requested and Excel reported Saved).
#>

$ErrorActionPreference = 'Stop'

$ExcelActions = @(
    'new_workbook',
    'add_sheet',
    'write_cells',
    'add_chart',
    'sample_chart',
    'list_workbooks',
    'select_workbook',
    'list_sheets',
    'select_sheet',
    'close_workbook',
    'close_other_workbooks',
    'delete_sheet',
    'clear_range',
    'delete_rows',
    'format_range'
)
$WordActions = @('new_document', 'write_text')

function Stop-OfficeAction([string] $code, [string] $detail) {
    $exception = New-Object System.Exception($detail)
    $exception.Data['error'] = $code
    throw $exception
}

function Get-OfficeApp([string] $progId) {
    try {
        return [Runtime.InteropServices.Marshal]::GetActiveObject($progId)
    } catch {
        return New-Object -ComObject $progId
    }
}

function Get-ExcelInstance([switch] $CreateIfMissing) {
    # Best effort: GetActiveObject attaches to the registered active Excel
    # instance (when several instances are open Windows exposes one). A new
    # instance is only created for explicit creation/demo actions.
    try {
        $active = [Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
        return @{ app = $active; attached = $true }
    } catch {
        if (-not $CreateIfMissing) {
            return $null
        }
        try {
            $created = New-Object -ComObject 'Excel.Application'
            return @{ app = $created; attached = $false }
        } catch {
            throw "Excel could not be started: $($_.Exception.Message)"
        }
    }
}

function Get-ActiveWorkbook($excel) {
    try {
        if ($excel.Workbooks.Count -gt 0) {
            $workbook = $excel.ActiveWorkbook
            if ($null -ne $workbook) {
                return $workbook
            }
        }
    } catch {
    }
    Stop-OfficeAction 'no_workbook_open' 'no workbook is open in Excel'
}

function Get-ActiveSheetName($workbook) {
    if ($null -eq $workbook) {
        return ''
    }
    try {
        return [string] $workbook.ActiveSheet.Name
    } catch {
        try {
            return [string] $workbook.Worksheets.Item(1).Name
        } catch {
            return ''
        }
    }
}

function Get-WorkbookSheetNames($workbook) {
    $names = @()
    if ($null -eq $workbook) {
        return $names
    }
    foreach ($worksheet in $workbook.Worksheets) {
        $names += [string] $worksheet.Name
    }
    return $names
}

function Find-ExcelWorkbooks($excel, [string] $selector) {
    # Matches exact full path, exact filename, then filename/full-path fragment.
    $needle = $selector.Trim()
    if ([string]::IsNullOrWhiteSpace($needle)) {
        return @()
    }
    $exact = @()
    $partial = @()
    foreach ($candidate in $excel.Workbooks) {
        $name = [string] $candidate.Name
        $full = ''
        try {
            $full = [string] $candidate.FullName
        } catch {
            $full = ''
        }
        if ($name -ieq $needle -or $full -ieq $needle) {
            $exact += $candidate
            continue
        }
        $nameHit = $name.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
        $fullHit = $full.IndexOf($needle, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
        if ($nameHit -or $fullHit) {
            $partial += $candidate
        }
    }
    if ($exact.Count -gt 0) {
        return $exact
    }
    return $partial
}

function Get-ExcelSheet($workbook, $app, [string] $sheetName) {
    if ([string]::IsNullOrWhiteSpace($sheetName)) {
        $sheet = $null
        try {
            $sheet = $workbook.ActiveSheet
        } catch {
            $sheet = $null
        }
        if ($null -eq $sheet) {
            try {
                $sheet = $app.ActiveSheet
            } catch {
                $sheet = $null
            }
        }
        if ($null -eq $sheet) {
            Stop-OfficeAction 'no_workbook_open' 'no active sheet is available'
        }
        return $sheet
    }
    $needle = $sheetName.Trim()
    foreach ($candidate in $workbook.Worksheets) {
        if ([string] $candidate.Name -ieq $needle) {
            return $candidate
        }
    }
    $bookName = ''
    try {
        $bookName = [string] $workbook.Name
    } catch {
        $bookName = ''
    }
    Stop-OfficeAction 'not_found' "sheet '$needle' was not found in workbook '$bookName'"
}

function Get-SheetSelector($payload) {
    $name = [string] $payload.sheet
    if ([string]::IsNullOrWhiteSpace($name)) {
        $name = [string] $payload.name
    }
    return $name
}

function ConvertTo-BoolValue($value) {
    if ($null -eq $value) {
        return $false
    }
    if ($value -is [bool]) {
        return $value
    }
    $text = ([string] $value).Trim().ToLowerInvariant()
    return @('true', '1', 'yes', 'y', 'on') -contains $text
}

function Save-ExcelWorkbookForClose($workbook, [bool] $saveRequested) {
    if (-not $saveRequested) {
        return $false
    }
    $bookPath = ''
    try {
        $bookPath = [string] $workbook.Path
    } catch {
        $bookPath = ''
    }
    if ([string]::IsNullOrWhiteSpace($bookPath)) {
        # A never-saved workbook triggers an interactive Save As dialog on
        # Save(). Best effort: leave it unsaved and report saved=false.
        return $false
    }
    $workbook.Save() | Out-Null
    try {
        return [bool] $workbook.Saved
    } catch {
        return $false
    }
}

function Test-PayloadValue($payload, [string] $key) {
    $property = $payload.PSObject.Properties[$key]
    if ($null -eq $property) {
        return $false
    }
    $value = $property.Value
    if ($null -eq $value) {
        return $false
    }
    if ($value -is [string] -and [string]::IsNullOrWhiteSpace($value)) {
        return $false
    }
    return $true
}

function ConvertTo-PositiveInt($value, [string] $fieldName) {
    $text = ([string] $value).Trim()
    $number = 0
    if (-not [int]::TryParse($text, [ref] $number) -or $number -lt 1) {
        Stop-OfficeAction 'invalid_request' "$fieldName must be a positive integer"
    }
    return $number
}

function ConvertTo-ExcelColor([string] $value, [string] $fieldName) {
    $text = $value.Trim()
    if ([string]::IsNullOrWhiteSpace($text)) {
        Stop-OfficeAction 'invalid_request' "$fieldName needs a color value"
    }
    if ($text -match '^[0-9A-Fa-f]{6}$') {
        $text = '#' + $text
    }
    try {
        Add-Type -AssemblyName System.Drawing -ErrorAction Stop
        $color = [System.Drawing.ColorTranslator]::FromHtml($text)
        # Excel COM colors are BGR integers.
        return [int] ($color.R + ($color.G * 256) + ($color.B * 65536))
    } catch {
        Stop-OfficeAction 'invalid_request' "invalid $fieldName color: $text"
    }
}

function Get-RowCount($rows) {
    if ($null -eq $rows) {
        return 0
    }
    $outer = @($rows)
    if ($outer.Count -eq 0) {
        return 0
    }
    $first = $outer[0]
    if ($first -is [System.Array] -or $first -is [System.Collections.IList]) {
        return $outer.Count
    }
    return 1
}

function Write-ExcelRowsAt($sheet, [int] $row0, [int] $col0, $rows) {
    if ($null -eq $rows) {
        return
    }
    $outer = @($rows)
    if ($outer.Count -eq 0) {
        return
    }
    $first = $outer[0]
    if ($first -is [System.Array] -or $first -is [System.Collections.IList]) {
        $matrix = $outer
    } else {
        # A flat one-dimensional array is accepted as a single row.
        $matrix = @(,$outer)
    }
    for ($r = 0; $r -lt $matrix.Count; $r++) {
        $row = @($matrix[$r])
        for ($c = 0; $c -lt $row.Count; $c++) {
            $value = $row[$c]
            if ($null -eq $value) {
                continue
            }
            $target = $sheet.Cells.Item($row0 + $r, $col0 + $c)
            # Assigning a boxed Int32 straight to Value2 throws "Unable to cast
            # Int32 to String" through the COM binder, so numbers are widened.
            if ($value -is [string]) {
                $target.Value2 = [string] $value
            } elseif ($value -is [bool]) {
                $target.Value2 = [bool] $value
            } elseif ($value -is [double] -or $value -is [int] -or $value -is [long] -or
                $value -is [decimal] -or $value -is [single]) {
                $target.Value2 = [double] $value
            } else {
                $target.Value2 = [string] $value
            }
        }
    }
}

function Write-ExcelRows($sheet, [string] $start, $rows) {
    $anchor = $sheet.Range($start).Cells.Item(1, 1)
    Write-ExcelRowsAt $sheet ([int] $anchor.Row) ([int] $anchor.Column) $rows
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
    '{"ok":false,"error":"no_payload","detail":"no payload on stdin"}' | Write-Output
    exit 1
}

$result = [ordered]@{
    ok = $false
    error = ''
    detail = ''
    workbook = ''
    sheet = ''
    document = ''
}

try {
    $payload = $raw | ConvertFrom-Json
    $appName = ([string] $payload.app).ToLowerInvariant()
    $action = ([string] $payload.action).ToLowerInvariant()

    if ($appName -eq 'excel') {
        if ($ExcelActions -notcontains $action) {
            Stop-OfficeAction 'unsupported_action' "unsupported excel action: $action"
        }
        $createApp = ($action -eq 'new_workbook' -or $action -eq 'sample_chart')
        $excelInfo = Get-ExcelInstance -CreateIfMissing:$createApp
        if ($null -eq $excelInfo) {
            if ($action -eq 'list_workbooks') {
                $result.workbooks = @()
                $result.active_workbook = ''
                $result.detail = 'no Excel instance is running'
                $result.ok = $true
            } else {
                Stop-OfficeAction 'no_workbook_open' 'no workbook is open in Excel'
            }
        } else {
            $excel = $excelInfo['app']
            try {
                $excel.Visible = $true
            } catch {
            }

            $workbook = $null
            if ($action -ne 'list_workbooks' -and $action -ne 'new_workbook' -and $action -ne 'sample_chart') {
                $workbook = Get-ActiveWorkbook $excel
            }

            switch ($action) {
                'list_workbooks' {
                    $items = @()
                    $activeWorkbookName = ''
                    try {
                        $activeWorkbookName = [string] $excel.ActiveWorkbook.Name
                    } catch {
                        $activeWorkbookName = ''
                    }
                    foreach ($candidate in $excel.Workbooks) {
                        $sheets = @(Get-WorkbookSheetNames $candidate)
                        $fullName = ''
                        try {
                            $fullName = [string] $candidate.FullName
                        } catch {
                            $fullName = ''
                        }
                        $items += [ordered]@{
                            name = [string] $candidate.Name
                            full_name = $fullName
                            sheets = $sheets
                            active_sheet = Get-ActiveSheetName $candidate
                        }
                    }
                    $result.workbooks = @($items)
                    $result.active_workbook = $activeWorkbookName
                    $result.workbook = $activeWorkbookName
                    $result.detail = "found $($items.Count) open workbook(s)"
                }
                'new_workbook' {
                    $newBook = $excel.Workbooks.Add()
                    $result.workbook = [string] $newBook.Name
                    $result.sheet = Get-ActiveSheetName $newBook
                    $result.detail = 'created a new workbook'
                }
                'select_workbook' {
                    $selector = ([string] $payload.name).Trim()
                    if ([string]::IsNullOrWhiteSpace($selector)) {
                        Stop-OfficeAction 'invalid_request' 'name is required for select_workbook'
                    }
                    $matches = @(Find-ExcelWorkbooks $excel $selector)
                    if ($matches.Count -eq 0) {
                        Stop-OfficeAction 'not_found' "no open workbook matches '$selector'"
                    }
                    $chosen = $matches[0]
                    try {
                        $active = $excel.ActiveWorkbook
                        $activeName = [string] $active.Name
                        $activeFull = [string] $active.FullName
                        foreach ($match in $matches) {
                            $matchFull = ''
                            try {
                                $matchFull = [string] $match.FullName
                            } catch {
                                $matchFull = ''
                            }
                            if ([string] $match.Name -ieq $activeName -and $matchFull -ieq $activeFull) {
                                $chosen = $match
                                break
                            }
                        }
                    } catch {
                    }
                    $chosen.Activate() | Out-Null
                    $result.workbook = [string] $chosen.Name
                    $result.sheet = Get-ActiveSheetName $chosen
                    $result.active_sheet = $result.sheet
                    $result.detail = "selected workbook '$($result.workbook)'"
                }
                'list_sheets' {
                    $sheets = @(Get-WorkbookSheetNames $workbook)
                    $activeSheet = Get-ActiveSheetName $workbook
                    $result.sheets = @($sheets)
                    $result.active_sheet = $activeSheet
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = $activeSheet
                    $result.detail = "workbook '$($result.workbook)' has $($sheets.Count) sheet(s)"
                }
                'select_sheet' {
                    $targetName = Get-SheetSelector $payload
                    if ([string]::IsNullOrWhiteSpace($targetName)) {
                        Stop-OfficeAction 'invalid_request' 'sheet or name is required for select_sheet'
                    }
                    $sheet = Get-ExcelSheet $workbook $excel $targetName
                    $sheet.Activate() | Out-Null
                    $sheetName = [string] $sheet.Name
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = $sheetName
                    $result.active_sheet = $sheetName
                    $result.detail = "selected sheet '$sheetName' in workbook '$($result.workbook)'"
                }
                'add_sheet' {
                    $sheetName = ([string] $payload.name).Trim()
                    if ([string]::IsNullOrWhiteSpace($sheetName)) {
                        Stop-OfficeAction 'invalid_request' 'a sheet name is required'
                    }
                    # Add(Before, After, Count, Type): after the last sheet in
                    # the active workbook. Never creates a workbook.
                    $lastSheet = $workbook.Worksheets.Item($workbook.Worksheets.Count)
                    $sheet = $workbook.Worksheets.Add([Type]::Missing, $lastSheet)
                    $sheet.Name = $sheetName
                    $sheet.Activate() | Out-Null
                    $result.detail = "added sheet '$sheetName'"
                    $starter = $null
                    if ((Get-RowCount $payload.values) -gt 0) {
                        $starter = $payload.values
                    } elseif ((Get-RowCount $payload.rows) -gt 0) {
                        $starter = $payload.rows
                    }
                    $starterCount = Get-RowCount $starter
                    if ($starterCount -gt 0) {
                        Write-ExcelRows $sheet 'A1' $starter
                        $result.detail = "added sheet '$sheetName' with $starterCount row(s)"
                    }
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = $sheetName
                    $result.active_sheet = $sheetName
                }
                'write_cells' {
                    $sheet = Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)
                    $writeRows = $null
                    $rowCount = Get-RowCount $payload.values
                    if ($rowCount -gt 0) {
                        $writeRows = $payload.values
                    } else {
                        $rowCount = Get-RowCount $payload.rows
                        if ($rowCount -gt 0) {
                            $writeRows = $payload.rows
                        }
                    }
                    if ($null -eq $writeRows -or $rowCount -eq 0) {
                        Stop-OfficeAction 'invalid_request' 'values or rows is required for write_cells'
                    }
                    $start = 'A1'
                    if (-not [string]::IsNullOrWhiteSpace([string] $payload.cell)) {
                        $start = ([string] $payload.cell).Trim()
                    } elseif (-not [string]::IsNullOrWhiteSpace([string] $payload.range)) {
                        $start = ([string] $payload.range).Trim()
                    }
                    $anchor = $sheet.Range($start).Cells.Item(1, 1)
                    Write-ExcelRowsAt $sheet ([int] $anchor.Row) ([int] $anchor.Column) $writeRows
                    $sheet.Activate() | Out-Null
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = [string] $sheet.Name
                    $result.detail = "wrote $rowCount row(s) at $start on sheet '$($sheet.Name)'"
                }
                'add_chart' {
                    $sheet = Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)
                    $source = [string] $payload.range
                    if ([string]::IsNullOrWhiteSpace($source)) {
                        $source = [string] $sheet.UsedRange.Address()
                    }
                    $chartType = ([string] $payload.chart_type).ToLowerInvariant()
                    if ([string]::IsNullOrWhiteSpace($chartType)) {
                        $chartType = 'line'
                    }
                    Add-ExcelChart $sheet $source $chartType ([string] $payload.title)
                    $sheet.Activate() | Out-Null
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = [string] $sheet.Name
                    $result.detail = "added a $chartType chart from $source on sheet '$($sheet.Name)'"
                }
                'sample_chart' {
                    # "create a standard finance chart": a labelled sample table
                    # plus its chart, so the request produces something visible
                    # instead of an empty chart over an empty sheet. Uses the
                    # active workbook when one is open; demo only.
                    $sampleBook = $null
                    try {
                        if ($excel.Workbooks.Count -gt 0) {
                            $sampleBook = $excel.ActiveWorkbook
                        }
                    } catch {
                        $sampleBook = $null
                    }
                    if ($null -eq $sampleBook) {
                        $sampleBook = $excel.Workbooks.Add()
                    }
                    $sheetName = [string] $payload.name
                    if ([string]::IsNullOrWhiteSpace($sheetName)) {
                        $sheetName = 'Finance'
                    }
                    $sheet = $null
                    foreach ($candidate in $sampleBook.Worksheets) {
                        if ([string] $candidate.Name -ieq $sheetName) {
                            $sheet = $candidate
                            break
                        }
                    }
                    if ($null -eq $sheet) {
                        $sheet = $sampleBook.Worksheets.Add(
                            [Type]::Missing,
                            $sampleBook.Worksheets.Item($sampleBook.Worksheets.Count)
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
                    $sheet.Activate() | Out-Null
                    $result.workbook = [string] $sampleBook.Name
                    $result.sheet = $sheetName
                    $result.detail = "created a sample finance chart on sheet '$sheetName' in workbook '$($result.workbook)'"
                }
                'close_workbook' {
                    $selector = ([string] $payload.name).Trim()
                    $targets = @()
                    if ([string]::IsNullOrWhiteSpace($selector)) {
                        $targets = @($workbook)
                    } else {
                        $targets = @(Find-ExcelWorkbooks $excel $selector)
                    }
                    if ($targets.Count -eq 0) {
                        Stop-OfficeAction 'not_found' "no open workbook matches '$selector'"
                    }
                    $saveFirst = ConvertTo-BoolValue $payload.save
                    $closedNames = @()
                    $savedCount = 0
                    $previousAlerts = $true
                    $alertsChanged = $false
                    try {
                        try {
                            $previousAlerts = [bool] $excel.DisplayAlerts
                            $excel.DisplayAlerts = $false
                            $alertsChanged = $true
                        } catch {
                        }
                        foreach ($candidate in $targets) {
                            $candidateName = [string] $candidate.Name
                            $candidateSaved = Save-ExcelWorkbookForClose $candidate $saveFirst
                            $candidate.Close($false) | Out-Null
                            $closedNames += $candidateName
                            if ($candidateSaved) {
                                $savedCount++
                            }
                        }
                    } finally {
                        if ($alertsChanged) {
                            try {
                                $excel.DisplayAlerts = $previousAlerts
                            } catch {
                            }
                        }
                    }
                    $remaining = ''
                    try {
                        if ($excel.Workbooks.Count -gt 0) {
                            $remaining = [string] $excel.ActiveWorkbook.Name
                        }
                    } catch {
                        $remaining = ''
                    }
                    $result.closed = @($closedNames)
                    $result.saved = ($saveFirst -and $closedNames.Count -gt 0 -and $savedCount -eq $closedNames.Count)
                    if ($closedNames.Count -eq 1) {
                        $result.workbook = $closedNames[0]
                    } else {
                        $result.workbook = $closedNames -join ', '
                    }
                    $result.active_workbook = $remaining
                    if ($remaining -ne '') {
                        try {
                            $result.sheet = Get-ActiveSheetName $excel.ActiveWorkbook
                        } catch {
                            $result.sheet = ''
                        }
                    }
                    $result.detail = "closed workbook(s): $($closedNames -join ', ')"
                }
                'close_other_workbooks' {
                    $keepSelector = ([string] $payload.keep).Trim()
                    if ([string]::IsNullOrWhiteSpace($keepSelector)) {
                        $keepSelector = ([string] $payload.name).Trim()
                    }
                    $keepBook = $workbook
                    if (-not [string]::IsNullOrWhiteSpace($keepSelector)) {
                        $keepMatches = @(Find-ExcelWorkbooks $excel $keepSelector)
                        if ($keepMatches.Count -eq 0) {
                            Stop-OfficeAction 'not_found' "no open workbook matches '$keepSelector'"
                        }
                        $keepBook = $keepMatches[0]
                    }
                    $keepName = [string] $keepBook.Name
                    $keepFull = ''
                    try {
                        $keepFull = [string] $keepBook.FullName
                    } catch {
                        $keepFull = ''
                    }
                    $others = @()
                    foreach ($candidate in $excel.Workbooks) {
                        $candidateName = [string] $candidate.Name
                        $candidateFull = ''
                        try {
                            $candidateFull = [string] $candidate.FullName
                        } catch {
                            $candidateFull = ''
                        }
                        if ($candidateName -ieq $keepName -and $candidateFull -ieq $keepFull) {
                            continue
                        }
                        $others += $candidate
                    }
                    $saveFirst = ConvertTo-BoolValue $payload.save
                    $closedNames = @()
                    $savedCount = 0
                    $previousAlerts = $true
                    $alertsChanged = $false
                    try {
                        try {
                            $previousAlerts = [bool] $excel.DisplayAlerts
                            $excel.DisplayAlerts = $false
                            $alertsChanged = $true
                        } catch {
                        }
                        foreach ($candidate in $others) {
                            $candidateName = [string] $candidate.Name
                            $candidateSaved = Save-ExcelWorkbookForClose $candidate $saveFirst
                            $candidate.Close($false) | Out-Null
                            $closedNames += $candidateName
                            if ($candidateSaved) {
                                $savedCount++
                            }
                        }
                    } finally {
                        if ($alertsChanged) {
                            try {
                                $excel.DisplayAlerts = $previousAlerts
                            } catch {
                            }
                        }
                    }
                    $keepBook.Activate() | Out-Null
                    $result.kept = $keepName
                    $result.closed = @($closedNames)
                    $result.saved = ($saveFirst -and $closedNames.Count -gt 0 -and $savedCount -eq $closedNames.Count)
                    $result.workbook = $keepName
                    $result.active_workbook = $keepName
                    $result.sheet = Get-ActiveSheetName $keepBook
                    $result.detail = "kept workbook '$keepName' and closed $($closedNames.Count) other workbook(s)"
                }
                'delete_sheet' {
                    $targetName = (Get-SheetSelector $payload).Trim()
                    if ([string]::IsNullOrWhiteSpace($targetName)) {
                        Stop-OfficeAction 'invalid_request' 'sheet is required for delete_sheet'
                    }
                    $sheet = Get-ExcelSheet $workbook $excel $targetName
                    $sheetName = [string] $sheet.Name
                    $targetVisible = $true
                    try {
                        $targetVisible = ([int] $sheet.Visible -eq -1)
                    } catch {
                        $targetVisible = $true
                    }
                    $visibleCount = 0
                    foreach ($candidate in $workbook.Worksheets) {
                        try {
                            if ([int] $candidate.Visible -eq -1) {
                                $visibleCount++
                            }
                        } catch {
                            $visibleCount++
                        }
                    }
                    if ($targetVisible -and $visibleCount -le 1) {
                        Stop-OfficeAction 'last_visible_sheet' "cannot delete the last visible sheet '$sheetName' in workbook '$([string] $workbook.Name)'"
                    }
                    $previousAlerts = $true
                    $alertsChanged = $false
                    try {
                        try {
                            $previousAlerts = [bool] $excel.DisplayAlerts
                            $excel.DisplayAlerts = $false
                            $alertsChanged = $true
                        } catch {
                        }
                        $sheet.Delete() | Out-Null
                    } finally {
                        if ($alertsChanged) {
                            try {
                                $excel.DisplayAlerts = $previousAlerts
                            } catch {
                            }
                        }
                    }
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = $sheetName
                    $result.active_sheet = Get-ActiveSheetName $workbook
                    $result.detail = "deleted sheet '$sheetName' from workbook '$($result.workbook)'"
                }
                'clear_range' {
                    $sheet = Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)
                    $targetText = ([string] $payload.range).Trim()
                    if ([string]::IsNullOrWhiteSpace($targetText)) {
                        $targetText = ([string] $payload.cell).Trim()
                    }
                    if ([string]::IsNullOrWhiteSpace($targetText)) {
                        Stop-OfficeAction 'invalid_request' 'range or cell is required for clear_range'
                    }
                    $target = $sheet.Range($targetText)
                    $target.ClearContents() | Out-Null
                    $target.ClearFormats() | Out-Null
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = [string] $sheet.Name
                    $result.detail = "cleared range '$targetText' on sheet '$($sheet.Name)'"
                }
                'delete_rows' {
                    $sheet = Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)
                    if (-not (Test-PayloadValue $payload 'row')) {
                        Stop-OfficeAction 'invalid_request' 'row is required for delete_rows'
                    }
                    $rowNumber = ConvertTo-PositiveInt $payload.row 'row'
                    $count = 1
                    if (Test-PayloadValue $payload 'count') {
                        $count = ConvertTo-PositiveInt $payload.count 'count'
                    }
                    $endRow = $rowNumber + $count - 1
                    $rowRange = "{0}:{1}" -f $rowNumber, $endRow
                    $sheet.Rows.Item($rowRange).Delete() | Out-Null
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = [string] $sheet.Name
                    $result.detail = "deleted $count row(s) starting at row $rowNumber on sheet '$($sheet.Name)'"
                }
                'format_range' {
                    $sheet = Get-ExcelSheet $workbook $excel (Get-SheetSelector $payload)
                    $targetText = ([string] $payload.range).Trim()
                    if ([string]::IsNullOrWhiteSpace($targetText)) {
                        $targetText = ([string] $payload.cell).Trim()
                    }
                    if ([string]::IsNullOrWhiteSpace($targetText)) {
                        Stop-OfficeAction 'invalid_request' 'range is required for format_range'
                    }
                    $target = $sheet.Range($targetText)
                    $applied = @()
                    if (Test-PayloadValue $payload 'bold') {
                        $bold = ConvertTo-BoolValue $payload.bold
                        $target.Font.Bold = $bold
                        if ($bold) {
                            $applied += 'bold'
                        } else {
                            $applied += 'not bold'
                        }
                    }
                    if (Test-PayloadValue $payload 'number_format') {
                        $target.NumberFormat = [string] $payload.number_format
                        $applied += 'number_format'
                    }
                    if (Test-PayloadValue $payload 'fill_color') {
                        $fill = ConvertTo-ExcelColor ([string] $payload.fill_color) 'fill_color'
                        try {
                            $target.Interior.Pattern = 1
                        } catch {
                        }
                        $target.Interior.Color = $fill
                        $applied += 'fill_color'
                    }
                    if (Test-PayloadValue $payload 'font_color') {
                        $font = ConvertTo-ExcelColor ([string] $payload.font_color) 'font_color'
                        $target.Font.Color = $font
                        $applied += 'font_color'
                    }
                    $summary = 'no formatting options supplied'
                    if ($applied.Count -gt 0) {
                        $summary = $applied -join ', '
                    }
                    $result.workbook = [string] $workbook.Name
                    $result.sheet = [string] $sheet.Name
                    $result.detail = "formatted range '$targetText' on sheet '$($sheet.Name)' ($summary)"
                }
                default {
                    Stop-OfficeAction 'unsupported_action' "unsupported excel action: $action"
                }
            }
            $result.ok = $true
        }
    }
    elseif ($appName -eq 'word') {
        if ($WordActions -notcontains $action) {
            Stop-OfficeAction 'unsupported_action' "unsupported word action: $action"
        }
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
    $errorCode = ''
    try {
        if ($_.Exception.Data.Contains('error')) {
            $errorCode = [string] $_.Exception.Data['error']
        }
    } catch {
        $errorCode = ''
    }
    if ([string]::IsNullOrWhiteSpace($errorCode)) {
        $errorCode = 'office_error'
    }
    $result.error = $errorCode
}

$result | ConvertTo-Json -Compress -Depth 6 | Write-Output
