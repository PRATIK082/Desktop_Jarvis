<#
.SYNOPSIS
    Stop every stale JARVIS process and launch a fresh desktop app + sidecar.

.DESCRIPTION
    Only JARVIS processes are touched:
      - jarvis-desktop.exe windows from an older run (hidden previous binary)
      - Python interpreters running the assistant sidecar main.py, matched by
        the checkout path OR as a bare `python main.py` (the latter used to slip
        past the built-in cleanup and kept old thresholds alive).
    Other Python apps and MCP servers are never killed.

.PARAMETER DryRun
    Report what would be stopped, change nothing, do not launch the app.

.PARAMETER KillOnly
    Stop stale processes but do not launch the app.
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$KillOnly
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Get-StaleProcesses {
    $stale = [System.Collections.Generic.List[object]]::new()

    # 1. Other instances of the desktop app (stale hidden windows).
    $apps = @(Get-CimInstance Win32_Process -Filter "Name='jarvis-desktop.exe'" -ErrorAction SilentlyContinue)
    foreach ($p in $apps) {
        $stale.Add([pscustomobject]@{
            ProcessId   = $p.ProcessId
            CommandLine = [string]$p.CommandLine
            Kind        = "app"
        })
    }

    # 2. Orphan sidecars. Two shapes are recognized:
    #    * absolute/relative checkout path ending in services/assistant/main.py
    #    * a bare `python main.py` started from the assistant directory
    $pythons = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='py.exe'" -ErrorAction SilentlyContinue)
    foreach ($p in $pythons) {
        $cl = [string]$p.CommandLine
        if ([string]::IsNullOrWhiteSpace($cl)) { continue }
        $isJarvisPath = ($cl -like '*services*assistant*main.py*') -or
                        ($cl -like '*Desktop_Jarvis*main.py*')
        $argCount = @($cl -split '\s+' | Where-Object { $_ }).Count
        $isBareMain = ($cl -match '\s+main\.py\s*$') -and ($argCount -le 2)
        if ($isJarvisPath -or $isBareMain) {
            $stale.Add([pscustomobject]@{
                ProcessId   = $p.ProcessId
                CommandLine = $cl
                Kind        = "sidecar"
            })
        }
    }
    return $stale
}

$targets = @(Get-StaleProcesses)

if ($targets.Count -eq 0) {
    Write-Host "No stale JARVIS app windows or sidecars found." -ForegroundColor Green
} else {
    foreach ($t in $targets) {
        $label = $t.CommandLine
        if ($label.Length -gt 110) { $label = $label.Substring(0, 110) + "..." }
        if ($DryRun) {
            Write-Host ("[dry-run] would stop {0} PID {1}: {2}" -f $t.Kind, $t.ProcessId, $label) -ForegroundColor Yellow
        } else {
            Write-Host ("Stopping {0} PID {1}: {2}" -f $t.Kind, $t.ProcessId, $label) -ForegroundColor Cyan
            Stop-Process -Id $t.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
}

if (-not $DryRun) {
    # Give the OS a moment to release the port before the new instance binds.
    Start-Sleep -Milliseconds 500
}

if ($DryRun -or $KillOnly) {
    Write-Host "Dry-run / kill-only complete. Nothing launched." -ForegroundColor Green
    exit 0
}

if (-not (Test-Path (Join-Path $repoRoot "node_modules"))) {
    Write-Host "Dependencies are not installed. Run scripts\setup.bat or 'npm run bootstrap' first." -ForegroundColor Red
    exit 1
}

# Free the Vite dev port if a dead dev server still holds it.
$portOwner = @(Get-NetTCPConnection -LocalPort 5173 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -First 1)
if ($portOwner.Count -gt 0 -and $portOwner[0]) {
    Write-Host "Freeing port 5173 (PID $($portOwner[0]))..." -ForegroundColor Cyan
    Stop-Process -Id $portOwner[0] -Force -ErrorAction SilentlyContinue
}

Write-Host "Starting JARVIS Desktop fresh..." -ForegroundColor Green
Set-Location $repoRoot
npm run dev:tauri
if ($LASTEXITCODE -ne 0) {
    Write-Host "npm run dev:tauri exited with code $LASTEXITCODE" -ForegroundColor Red
    exit $LASTEXITCODE
}
