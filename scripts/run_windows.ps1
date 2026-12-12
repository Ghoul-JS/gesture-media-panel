<#
.SYNOPSIS
    Bootstrap and launcher script for Gesture Media Panel on Windows (Python >=3.10,<3.13).

.DESCRIPTION
    Validates that the selected Python interpreter is compatible with MediaPipe on Windows
    (Python >=3.10,<3.13), creates .venv if missing, optionally installs dependencies,
    and launches `python -m gesture_media_panel`.

.PARAMETER PythonPath
    Explicit path to a Python 3.10-3.12 executable.
    Defaults to C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe.

.PARAMETER Install
    Install or update editable package dependencies inside .venv before running.

.PARAMETER Dev
    When combined with -Install, also installs [dev] dependencies (pytest, ruff, httpx).

.PARAMETER WithSmtc
    When combined with -Install, also installs optional [smtc] Windows Now Playing dependencies.

.PARAMETER AppArgs
    Additional arguments forwarded to `python -m gesture_media_panel` (e.g. --headless).
#>
[CmdletBinding()]
param(
    [string]$PythonPath = "",
    [switch]$Install,
    [switch]$Dev,
    [switch]$WithSmtc,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AppArgs = @()
)

$ErrorActionPreference = "Stop"

$DefaultPython310 = "C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

function Resolve-CandidatePython {
    param([string]$ExplicitPath)

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath)) {
            Write-Error "Specified Python executable not found: '$ExplicitPath'."
            exit 1
        }
        return $ExplicitPath
    }

    if (Test-Path -LiteralPath $DefaultPython310) {
        return $DefaultPython310
    }

    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -ne $pythonCmd) {
        return $pythonCmd.Source
    }

    Write-Error (
        "No compatible Python interpreter found. " +
        "Install Python 3.10-3.12 (x64) or pass -PythonPath 'C:\path\to\python310\python.exe'."
    )
    exit 1
}

function Assert-SupportedPythonVersion {
    param([string]$ExePath)

    $versionRaw = & $ExePath -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to query Python version from '$ExePath': $versionRaw"
        exit 1
    }

    $versionStr = ($versionRaw | Select-Object -Last 1).ToString().Trim()
    if ($versionStr -notmatch '^(\d+)\.(\d+)\.(\d+)$') {
        Write-Error "Unexpected Python version format from '$ExePath': '$versionStr'"
        exit 1
    }

    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    $isSupported = ($major -eq 3) -and ($minor -ge 10) -and ($minor -lt 13)

    if (-not $isSupported) {
        [Console]::Error.WriteLine(
            "ERROR: Unsupported Python version $versionStr at '$ExePath'.`n" +
            "Gesture Media Panel requires Python >=3.10,<3.13 (64-bit) because official MediaPipe " +
            "wheels on Windows do not support Python >=3.13 (such as Python 3.14.x).`n" +
            "Action: Re-run using Python 3.10-3.12, for example:`n" +
            "  .\scripts\run_windows.ps1 -PythonPath `"$DefaultPython310`" -Install"
        )
        exit 1
    }

    return $versionStr
}

$ResolvedPython = Resolve-CandidatePython -ExplicitPath $PythonPath
$DetectedVersion = Assert-SupportedPythonVersion -ExePath $ResolvedPython
Write-Host "[gesture-media-panel] Verified Python $DetectedVersion ($ResolvedPython)"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[gesture-media-panel] Creating virtual environment at '$VenvDir'..."
    & $ResolvedPython -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to create virtual environment at '$VenvDir'."
        exit 1
    }
}

$VenvVersion = Assert-SupportedPythonVersion -ExePath $VenvPython
Write-Host "[gesture-media-panel] Using .venv Python $VenvVersion ($VenvPython)"

if ($Install) {
    $extras = @()
    if ($Dev) { $extras += "dev" }
    if ($WithSmtc) { $extras += "smtc" }

    $targetSpec = if ($extras.Count -gt 0) { ".[$($extras -join ',')]" } else { "." }
    Write-Host "[gesture-media-panel] Installing editable package ($targetSpec)..."
    Push-Location $ProjectRoot
    try {
        & $VenvPython -m pip install -e $targetSpec
        if ($LASTEXITCODE -ne 0) {
            Write-Error "pip install failed with exit code $LASTEXITCODE."
            exit 1
        }
    }
    finally {
        Pop-Location
    }
}

Write-Host "[gesture-media-panel] Starting application..."
Push-Location $ProjectRoot
try {
    & $VenvPython -m gesture_media_panel @AppArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
