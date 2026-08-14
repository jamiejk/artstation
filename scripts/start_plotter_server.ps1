# PEN CONTROL - plotter server launcher (Windows).
# Right-click -> "Run with PowerShell", or run from a terminal:
#   powershell -ExecutionPolicy Bypass -File scripts\start_plotter_server.ps1
$ErrorActionPreference = "Stop"

$projectDir = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $projectDir "scripts\pencontrol_server.py"

$py = Get-Command py -ErrorAction SilentlyContinue
$python = Get-Command python -ErrorAction SilentlyContinue

if ($py) {
    & py -3 $launcher
    exit $LASTEXITCODE
}
if ($python) {
    & $python.Source $launcher
    exit $LASTEXITCODE
}

Write-Host "Python 3.11 or newer is required." -ForegroundColor Red
Write-Host "Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH')."
exit 1
