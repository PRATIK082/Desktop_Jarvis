@echo off
:: Double-click entry point for scripts\restart-jarvis.ps1
:: Stops stale JARVIS app/sidecars, then starts the desktop app fresh.
:: Pass -DryRun to only preview, or -KillOnly to stop without launching.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\restart-jarvis.ps1" %*
exit /b %errorlevel%
