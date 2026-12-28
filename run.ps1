#!/usr/bin/env pwsh
# Launcher for the Autonomous Computer Agent on Windows.
# Usage: .\run.ps1 [--setup | --doctor | --probe-deepseek | --task "..."]
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venv = Join-Path $PSScriptRoot ".venv-win"
$python = Join-Path $venv "Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "[INFO] First run: creating Windows virtualenv and installing dependencies..."
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv venv $venv --python 3.14
        uv pip install -r requirements.txt --python $python
    } else {
        py -3.14 -m venv $venv
        & $python -m pip install --upgrade pip
        & $python -m pip install -r requirements.txt
    }
    & $python -m playwright install firefox
}

& $python -m computer_agent.main @args
exit $LASTEXITCODE
