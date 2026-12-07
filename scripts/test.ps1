$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONIOENCODING = 'utf-8'
Push-Location $root
try { & "$env:LOCALAPPDATA\dejima\venv\Scripts\python.exe" -m pytest @args } finally { Pop-Location }
