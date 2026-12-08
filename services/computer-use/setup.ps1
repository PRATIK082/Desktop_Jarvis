# Local-only setup for the Microsoft UFO computer-use service.
# Everything runs on this PC; no cloud credentials are used.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path "ufo\ufo\ufo.py")) {
    throw "UFO source missing. Clone https://github.com/microsoft/UFO into services/computer-use/ufo"
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    uv python install 3.11
    uv venv --python 3.11 .venv
}

# Relax UFO's pandas==1.4.3 pin: only the Excel app client uses pandas and
# that pin has no wheels for Python 3.11+.
(Get-Content "ufo\requirements.txt") -replace '^pandas==1\.4\.3.*$', 'pandas>=2.2' | Set-Content "requirements-ufo.txt"
uv pip install --python .venv\Scripts\python.exe -r requirements-ufo.txt

# Point every UFO agent at the local Ollama endpoint (no cloud API keys).
$model = if ($env:UFO_LOCAL_MODEL) { $env:UFO_LOCAL_MODEL } else { "qwen3-vl:8b" }
$src = Get-Content "ufo\config\ufo\agents.yaml.template" -Raw
$src = $src -replace '(?m)^(\s{2})API_TYPE: "openai"', '$1API_TYPE: "ollama"'
$src = $src -replace '(?m)^(\s{2})API_BASE: "https://api\.openai\.com/v1/chat/completions"', '$1API_BASE: "http://localhost:11434"'
$src = $src -replace '(?m)^(\s{2})API_KEY: "sk-YOUR_KEY_HERE"', '$1API_KEY: "ollama"'
$src = $src -replace '(?m)^(\s{2})API_MODEL: "gpt-4o"', "`$1API_MODEL: `"$model`""
$src = $src -replace '(?m)^(\s{2})API_MODEL: "gpt-4-vision-preview"', "`$1API_MODEL: `"$model`""
$src | Set-Content "ufo\config\ufo\agents.yaml"

Write-Host "UFO is ready (model: $model). Start the bridge with:"
Write-Host "  .venv\Scripts\python.exe server.py"
