<#
.SYNOPSIS
    Install the Haru-4B full-duplex speech model for JARVIS (opt-in voice engine).

.DESCRIPTION
    Haru-4B (https://huggingface.co/higurashi-ai/Haru-4B) is a 7.5 Hz
    full-duplex speech-to-speech model: it listens and speaks in the same
    133 ms frame, so it behaves like a phone call instead of a
    record-wait-reply loop.

    It is NOT an Ollama model. It is a separate PyTorch server on its own
    port, and it needs its own Python environment because it pulls a
    specific torch build.

    Everything is installed outside the git repository, in
    ~/.jarvis/haru, so no model weights or build output can be committed.

    Requirements:
      - NVIDIA GPU with ~12 GB of VRAM (RTX 3060 12 GB qualifies, but only
        when the Ollama models are unloaded first: JARVIS normally keeps
        qwen2.5:3b + lfm3-audio resident, which leaves too little room).
      - Python 3.11 or 3.12 (torch has no wheels for 3.14 yet).
      - ~20 GB of free disk (torch + the 10 GB checkpoint).

.PARAMETER Dir
    Install directory. Default: $env:USERPROFILE\.jarvis\haru

.PARAMETER PythonLauncher
    Launcher used to create the venv, e.g. "py -3.12". Default: "py -3.12"

.PARAMETER TorchIndex
    PyTorch wheel index. Default: cu126 (works on the CUDA 13 driver).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\setup-haru.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\setup-haru.ps1 -Dir D:\haru
#>
[CmdletBinding()]
param(
    [string] $Dir = (Join-Path $env:USERPROFILE ".jarvis\haru"),
    [string] $PythonLauncher = "py -3.12",
    [string] $TorchIndex = "https://download.pytorch.org/whl/cu126"
)

$ErrorActionPreference = "Continue"

function Write-Step($text) { Write-Host "`n=== $text ===" -ForegroundColor Cyan }
function Write-Ok($text) { Write-Host "  OK   $text" -ForegroundColor Green }
function Write-Warn2($text) { Write-Host "  WARN $text" -ForegroundColor Yellow }
# Native tools (git, pip, python) write progress to stderr; with
# ErrorActionPreference=Stop PowerShell turns that into a terminating error.
# Every native call below is checked through $LASTEXITCODE instead.

# ---- 1. Preconditions -------------------------------------------------------
Write-Step "Checking preconditions"

$gpu = & nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null
if (-not $gpu) {
    throw "No NVIDIA GPU detected. Haru-4B needs a CUDA GPU (about 12 GB VRAM)."
}
Write-Ok "GPU: $gpu"

$parts = $PythonLauncher -split "\s+"
$pyExe = $parts[0]
$pyArgs = @()
if ($parts.Length -gt 1) { $pyArgs = $parts[1..($parts.Length - 1)] }
$pyVersion = & $pyExe @pyArgs --version 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "Python launcher '$PythonLauncher' not available. Install Python 3.12, or pass -PythonLauncher 'py -3.11'."
}
Write-Ok "Python: $pyVersion ($PythonLauncher)"

$drive = (Split-Path -Qualifier (Split-Path $Dir -Parent))
if (-not $drive) { $drive = "C:" }
$freeGb = [math]::Round((Get-PSDrive $drive.TrimEnd(':')).Free / 1GB, 1)
if ($freeGb -lt 20) {
    throw "Only $freeGb GB free on $drive. Haru needs about 20 GB (torch + checkpoint)."
}
Write-Ok "Free disk: $freeGb GB on $drive"

# ---- 2. Clone ---------------------------------------------------------------
Write-Step "Repository"
$repo = Join-Path $Dir "Haru"
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
if (Test-Path (Join-Path $repo ".git")) {
    Write-Ok "Already cloned at $repo"
    & git -C $repo pull --ff-only
} else {
    & git clone --depth 1 https://github.com/higurashi-ai/Haru.git $repo
    if ($LASTEXITCODE -ne 0) { throw "git clone failed." }
    Write-Ok "Cloned to $repo"
}

# ---- 3. Virtual environment -------------------------------------------------
Write-Step "Virtual environment"
$venv = Join-Path $Dir ".venv"
if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    & $pyExe @pyArgs -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the venv." }
}
$vpy = Join-Path $venv "Scripts\python.exe"
Write-Ok "venv: $venv"

& $vpy -m pip install --upgrade pip | Out-Null

# ---- 4. Torch (CUDA build) --------------------------------------------------
Write-Step "PyTorch (CUDA)"
& $vpy -c "import torch" *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "  Downloading torch (~2.5 GB)..."
    & $vpy -m pip install --index-url $TorchIndex "torch>=2.6"
    if ($LASTEXITCODE -ne 0) { throw "torch install failed." }
}
& $vpy -c "import torch; print('torch', torch.__version__, 'cuda', torch.cuda.is_available())"
if ($LASTEXITCODE -ne 0) { throw "torch is not usable in the venv." }
Write-Ok "torch ready"

# ---- 5. Haru ----------------------------------------------------------------
Write-Step "Haru package"
& $vpy -m pip install -e (Join-Path $repo "haru")
if ($LASTEXITCODE -ne 0) { throw "haru install failed." }
Write-Ok "haru-speech installed"

# ---- 6. Weights -------------------------------------------------------------
Write-Step "Model weights (~10 GB)"
# Haru's loader (haru/models/loaders.py) calls snapshot_download() with no
# cache_dir and does not read HARU_HOME, so the checkpoint lives in the
# standard Hugging Face cache (HF_HOME, default %USERPROFILE%\.cache\huggingface).
# Downloading to the default cache keeps the runtime lookup consistent.
& $vpy -c @"
from huggingface_hub import snapshot_download
p = snapshot_download('higurashi-ai/Haru-4B')
print('weights cached at:', p)
"@
if ($LASTEXITCODE -ne 0) { throw "Checkpoint download failed." }
Write-Ok "checkpoint cached"

# ---- 7. Smoke test ----------------------------------------------------------
Write-Step "Import smoke test"
& $vpy -c "import haru, torch; print('haru', haru.__version__); print('cuda available:', torch.cuda.is_available()); print('vram GB:', round(torch.cuda.get_device_properties(0).total_memory/1e9, 1) if torch.cuda.is_available() else 'n/a')"
if ($LASTEXITCODE -ne 0) { throw "Haru import failed." }

Write-Host @"

Setup complete.

Start the duplex server (it needs the GPU mostly to itself):

  1. Free the GPU - JARVIS keeps chat + STT models resident:
       ollama stop qwen2.5:3b
       ollama stop lfm3-audio:latest
     (or close JARVIS, which stops the sidecar and its models)

  2. Run the server:
       $vpy -m haru.server --hf-repo higurashi-ai/Haru-4B

  3. Open http://localhost:8998, pick a character, and give it a voice
     clip (3 s - 3 min, one speaker, clean). Haru ships with no voices.

Notes:
  - Haru-4B is a research base model: it holds a natural conversation but
    does not follow instructions like an assistant and cannot call JARVIS
    tools (news, PC control, files). Keep the standard pipeline for those.
  - Wired headphones and a wired mic are recommended; Bluetooth adds 100 ms+.
"@ -ForegroundColor Gray
