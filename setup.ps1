<#
.SYNOPSIS
    One-click Windows installer for Breeze Voice Input (Breeze-ASR-25 + Qwen3.5-4B).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\setup.ps1
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipLLM
#>
[CmdletBinding()]
param(
    [string]$PythonPath = "",
    [switch]$SkipLLM,
    [switch]$SkipModels
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

Write-Host "=== Local Traditional Chinese Voice Input Setup ===" -ForegroundColor Cyan

# 1. Locate Python 3.11 (recommended for pinned Windows wheels)
function Find-Python {
    param([string]$Hint)
    if ($Hint -and (Test-Path -LiteralPath $Hint)) { return $Hint }

    # Prefer Python 3.11 via py launcher if present
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        try {
            $p311 = (& py -3.11 -c "import sys; print(sys.executable)" 2>$null).Trim()
            if ($p311 -and (Test-Path -LiteralPath $p311)) { return $p311 }
        } catch {}
    }

    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        try {
            $resolved = (& python -c "import sys; print(sys.executable)" 2>$null).Trim()
            if ($resolved -and (Test-Path -LiteralPath $resolved)) { return $resolved }
        } catch {}
    }
    throw "Python 3.11 not found. Please install Python 3.11 (64-bit) or pass -PythonPath 'C:\path\to\python.exe'."
}

$BasePython = Find-Python -Hint $PythonPath
$PyVer = (& $BasePython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')").Trim()
Write-Host "[1/5] Using Python $PyVer ($BasePython)" -ForegroundColor Green
if ($PyVer -ne "3.11") {
    Write-Warning "Detected Python $PyVer. Python 3.11 is recommended for pinned Windows wheels (ctranslate2==4.6.0, onnxruntime==1.20.1)."
}

# Check NVIDIA GPU availability
$HasNvidia = $false
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    try {
        $gpuInfo = (& nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null)
        if ($LASTEXITCODE -eq 0 -and $gpuInfo) {
            $HasNvidia = $true
            Write-Host "      Detected NVIDIA GPU: $gpuInfo" -ForegroundColor DarkGray
        }
    } catch {}
}
if (-not $HasNvidia) {
    Write-Warning "No NVIDIA GPU detected via nvidia-smi. App will automatically fall back to CPU mode."
}

# 2. Create virtual environment
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[2/5] Creating virtual environment (.venv)..." -ForegroundColor Green
    & $BasePython -m venv (Join-Path $ProjectRoot ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Failed to create .venv" }
} else {
    Write-Host "[2/5] Reusing existing virtual environment (.venv)" -ForegroundColor Green
}

# 3. Install dependencies
Write-Host "[3/5] Installing Python dependencies..." -ForegroundColor Green
& $VenvPython -m pip install --upgrade pip -r (Join-Path $ProjectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# 4. Download models
if (-not $SkipModels) {
    Write-Host "[4/5] Downloading Breeze-ASR-25 CTranslate2 model (~2.87 GB)..." -ForegroundColor Green
    & $VenvPython (Join-Path $ProjectRoot "scripts\download_model.py")
    if ($LASTEXITCODE -ne 0) { throw "scripts\download_model.py failed" }

    if (-not $SkipLLM) {
        Write-Host "      Downloading llama.cpp CUDA 12.4 & Qwen3.5-4B-Q4_K_M.gguf (~2.55 GB)..." -ForegroundColor Green
        & $VenvPython (Join-Path $ProjectRoot "scripts\download_llm.py")
        if ($LASTEXITCODE -ne 0) { throw "scripts\download_llm.py failed" }
    } else {
        Write-Host "      Skipped LLM download (-SkipLLM)." -ForegroundColor Yellow
    }
} else {
    Write-Host "[4/5] Skipped model downloads (-SkipModels)." -ForegroundColor Yellow
}

# 5. Initialize config.json & hotwords.txt if missing
Write-Host "[5/5] Checking config.json and hotwords.txt..." -ForegroundColor Green
$CfgDst = Join-Path $ProjectRoot "config.json"
$CfgSrc = Join-Path $ProjectRoot "config.example.json"
if (-not (Test-Path -LiteralPath $CfgDst) -and (Test-Path -LiteralPath $CfgSrc)) {
    Copy-Item -LiteralPath $CfgSrc -Destination $CfgDst
    if (-not $HasNvidia) {
        $cfg = Get-Content -LiteralPath $CfgDst -Raw -Encoding UTF8 | ConvertFrom-Json
        $cfg.device = "cpu"
        $cfg.compute_type = "int8"
        $cfg.llm_gpu_layers = 0
        $cfg | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $CfgDst -Encoding UTF8
        Write-Host "      Configured CPU defaults in config.json." -ForegroundColor Yellow
    }
}
$HwDst = Join-Path $ProjectRoot "hotwords.txt"
$HwSrc = Join-Path $ProjectRoot "hotwords.example.txt"
if (-not (Test-Path -LiteralPath $HwDst) -and (Test-Path -LiteralPath $HwSrc)) {
    Copy-Item -LiteralPath $HwSrc -Destination $HwDst
}

Write-Host ""
Write-Host "Setup complete!" -ForegroundColor Cyan
Write-Host "Launch (background): Double-click start_background.vbs (or 啟動語音輸入_背景.vbs)" -ForegroundColor White
Write-Host "Launch (console)   : Double-click start_console.bat (or 啟動語音輸入.bat)" -ForegroundColor White
