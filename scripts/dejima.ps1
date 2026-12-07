# Wrapper: runs dejima from the venv outside Dropbox, keeps bytecode out of the shared folder.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = Join-Path $root 'src'
& "$env:LOCALAPPDATA\dejima\venv\Scripts\python.exe" -m dejima @args
