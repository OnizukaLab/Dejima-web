# Creates the runtime environment outside the repository (the repository may live in a shared folder):
#   %LOCALAPPDATA%\dejima\venv  (Python 3.12 + pinned dependencies + Playwright Chromium)
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$home_ = if ($env:DEJIMA_HOME) { $env:DEJIMA_HOME } else { Join-Path $env:LOCALAPPDATA 'dejima' }
$venv = Join-Path $home_ 'venv'
$env:PYTHONDONTWRITEBYTECODE = '1'
if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) {
    New-Item -ItemType Directory -Force $home_ | Out-Null
    & py -3.12 -m venv $venv
}
$py = Join-Path $venv 'Scripts\python.exe'
& $py -m pip install --upgrade pip
& $py -m pip install -r (Join-Path $root 'requirements.lock')
& $py -m playwright install chromium
$params = Join-Path $home_ 'params.yaml'
if (-not (Test-Path $params)) {
    "# Local, machine-specific parameters (not in the repository). See configs/params.defaults.yaml.`n# MATERIALS_ROOT: 'C:\path\to\lecture\materials'" | Out-File -Encoding utf8 $params
    Write-Host "created $params (set MATERIALS_ROOT etc. there)"
}
Write-Host "ok: $py"
