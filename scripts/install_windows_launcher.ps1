<#
.SYNOPSIS
    Idempotent Windows OS launcher installer for Numbana.

.DESCRIPTION
    Installs Numbana into %LOCALAPPDATA%\Numbana\:
      - Generates %LOCALAPPDATA%\Numbana\numbana.ico via icon_gen.ensure_numbana_ico()
      - Creates %LOCALAPPDATA%\Numbana\bin\numbana.cmd (`numbana`, `numbana settings`,
        `numbana stop`, `numbana debug`)
      - Adds %LOCALAPPDATA%\Numbana\bin to User PATH safely (without duplicates)
      - Creates Start Menu and Desktop shortcuts launching .venv\Scripts\pythonw.exe
        with `-m gesture_media_panel --bubble` (zero console window)
      - Optionally registers HKCU Run autostart (-AutoStart) or removes everything (-Uninstall)

.PARAMETER AutoStart
    Register Numbana to start automatically on Windows user sign-in
    (HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Numbana). Off by default.

.PARAMETER Uninstall
    Remove Start Menu/Desktop shortcuts, autostart registry entry, launcher wrapper,
    and the User PATH entry cleanly.
#>
[CmdletBinding()]
param(
    [switch]$AutoStart,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonw = Join-Path $VenvDir "Scripts\pythonw.exe"

$InstallDir = Join-Path $env:LOCALAPPDATA "Numbana"
$BinDir = Join-Path $InstallDir "bin"
$IconPath = Join-Path $InstallDir "numbana.ico"
$CmdPath = Join-Path $BinDir "numbana.cmd"

$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$StartMenuShortcut = Join-Path $StartMenuDir "Numbana.lnk"

$DesktopDir = Join-Path $env:USERPROFILE "Desktop"
if (-not (Test-Path -LiteralPath $DesktopDir)) {
    $ResolvedDesktop = [Environment]::GetFolderPath("Desktop")
    if (-not [string]::IsNullOrWhiteSpace($ResolvedDesktop)) {
        $DesktopDir = $ResolvedDesktop
    }
}
$DesktopShortcut = Join-Path $DesktopDir "Numbana.lnk"

$RunRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RunRegName = "Numbana"

function Normalize-PathEntry {
    param([string]$Entry)
    if ([string]::IsNullOrWhiteSpace($Entry)) {
        return ""
    }
    return $Entry.Trim().TrimEnd('\')
}

function Add-UserPathEntry {
    param([string]$TargetDir)

    $normalizedTarget = Normalize-PathEntry $TargetDir
    $currentPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($null -eq $currentPath) {
        $currentPath = ""
    }

    $entries = @($currentPath -split ';' | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    foreach ($entry in $entries) {
        if ((Normalize-PathEntry $entry).Equals($normalizedTarget, [System.StringComparison]::OrdinalIgnoreCase)) {
            Write-Host "[numbana] User PATH already contains '$TargetDir'."
            return
        }
    }

    $updatedEntries = $entries + @($TargetDir)
    $newPath = ($updatedEntries -join ';')
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
    Write-Host "[numbana] Added '$TargetDir' to User PATH."
}

function Remove-UserPathEntry {
    param([string]$TargetDir)

    $normalizedTarget = Normalize-PathEntry $TargetDir
    $currentPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ([string]::IsNullOrWhiteSpace($currentPath)) {
        return
    }

    $entries = @($currentPath -split ';' | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    $filtered = @(
        $entries | Where-Object {
            -not (Normalize-PathEntry $_).Equals($normalizedTarget, [System.StringComparison]::OrdinalIgnoreCase)
        }
    )

    if ($filtered.Count -ne $entries.Count) {
        [Environment]::SetEnvironmentVariable("Path", ($filtered -join ';'), "User")
        Write-Host "[numbana] Removed '$TargetDir' from User PATH."
    }
}

function New-NumbanaShortcut {
    param(
        [string]$ShortcutPath,
        [string]$TargetPath,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [string]$IconLocation
    )

    $parentDir = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }

    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($ShortcutPath)
    $shortcut.TargetPath = $TargetPath
    $shortcut.Arguments = $Arguments
    $shortcut.WorkingDirectory = $WorkingDirectory
    $shortcut.IconLocation = "$IconLocation,0"
    $shortcut.Description = "Numbana - Asistente de Voz y Gestos"
    $shortcut.Save()
    Write-Host "[numbana] Created shortcut: $ShortcutPath"
}

if ($Uninstall) {
    Write-Host "[numbana] Uninstalling Windows launcher integration..."

    foreach ($shortcutPath in @($StartMenuShortcut, $DesktopShortcut)) {
        if (Test-Path -LiteralPath $shortcutPath) {
            Remove-Item -LiteralPath $shortcutPath -Force
            Write-Host "[numbana] Removed shortcut: $shortcutPath"
        }
    }

    if (Test-Path -LiteralPath $RunRegPath) {
        $existingRun = Get-ItemProperty -LiteralPath $RunRegPath -Name $RunRegName -ErrorAction SilentlyContinue
        if ($null -ne $existingRun) {
            Remove-ItemProperty -LiteralPath $RunRegPath -Name $RunRegName -Force
            Write-Host "[numbana] Removed autostart entry: $RunRegPath\$RunRegName"
        }
    }

    foreach ($filePath in @($CmdPath, $IconPath)) {
        if (Test-Path -LiteralPath $filePath) {
            Remove-Item -LiteralPath $filePath -Force
            Write-Host "[numbana] Removed file: $filePath"
        }
    }

    Remove-UserPathEntry -TargetDir $BinDir

    if ((Test-Path -LiteralPath $BinDir) -and (@(Get-ChildItem -LiteralPath $BinDir -Force).Count -eq 0)) {
        Remove-Item -LiteralPath $BinDir -Force
    }
    if ((Test-Path -LiteralPath $InstallDir) -and (@(Get-ChildItem -LiteralPath $InstallDir -Force).Count -eq 0)) {
        Remove-Item -LiteralPath $InstallDir -Force
    }

    Write-Host "[numbana] Uninstall complete."
    exit 0
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Error "Virtual environment Python not found at '$VenvPython'. Run scripts\run_windows.ps1 -Install first."
    exit 1
}
if (-not (Test-Path -LiteralPath $VenvPythonw)) {
    Write-Error "Virtual environment pythonw.exe not found at '$VenvPythonw'."
    exit 1
}

New-Item -ItemType Directory -Path $BinDir -Force | Out-Null

Write-Host "[numbana] Generating Numbana icon at '$IconPath'..."
& $VenvPython -c "from gesture_media_panel.adapters.desktop.icon_gen import ensure_numbana_ico; ensure_numbana_ico()"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to generate Numbana icon."
    exit 1
}

$CmdContent = @"
@echo off
setlocal
set "NUMBANA_ROOT=$ProjectRoot"
set "NUMBANA_PYTHON=$VenvPython"
set "NUMBANA_PYTHONW=$VenvPythonw"

if /I "%~1"=="" goto :launch
if /I "%~1"=="settings" goto :settings
if /I "%~1"=="stop" goto :stop
if /I "%~1"=="debug" goto :debug
if /I "%~1"=="help" goto :usage
if /I "%~1"=="-h" goto :usage
if /I "%~1"=="--help" goto :usage

start "" /D "%NUMBANA_ROOT%" "%NUMBANA_PYTHONW%" -m gesture_media_panel --bubble %*
exit /b 0

:launch
start "" /D "%NUMBANA_ROOT%" "%NUMBANA_PYTHONW%" -m gesture_media_panel --bubble
exit /b 0

:settings
start "" "http://127.0.0.1:8765/"
exit /b 0

:stop
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { `$_.Name -match '^pythonw?\.exe$' -and `$_.CommandLine -like '*gesture_media_panel*' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
exit /b %ERRORLEVEL%

:debug
shift
pushd "%NUMBANA_ROOT%"
"%NUMBANA_PYTHON%" -m gesture_media_panel --bubble --log-level INFO %1 %2 %3 %4 %5 %6 %7 %8 %9
set "EXIT_CODE=%ERRORLEVEL%"
popd
exit /b %EXIT_CODE%

:usage
echo Usage: numbana [settings ^| stop ^| debug]
echo   numbana           Launch Numbana floating orb detached (no console window)
echo   numbana settings  Open Numbana web settings panel (http://127.0.0.1:8765/)
echo   numbana stop      Stop running Numbana / gesture_media_panel Python processes
echo   numbana debug     Launch Numbana in foreground with INFO console logs
exit /b 0
"@

# Write without UTF-8 BOM so cmd.exe executes @echo off cleanly.
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($CmdPath, $CmdContent, $Utf8NoBom)
Write-Host "[numbana] Wrote launcher wrapper: $CmdPath"

Add-UserPathEntry -TargetDir $BinDir

$ShortcutArgs = "-m gesture_media_panel --bubble"
New-NumbanaShortcut `
    -ShortcutPath $StartMenuShortcut `
    -TargetPath $VenvPythonw `
    -Arguments $ShortcutArgs `
    -WorkingDirectory $ProjectRoot `
    -IconLocation $IconPath

New-NumbanaShortcut `
    -ShortcutPath $DesktopShortcut `
    -TargetPath $VenvPythonw `
    -Arguments $ShortcutArgs `
    -WorkingDirectory $ProjectRoot `
    -IconLocation $IconPath

if ($AutoStart) {
    if (-not (Test-Path -LiteralPath $RunRegPath)) {
        New-Item -Path $RunRegPath -Force | Out-Null
    }
    $AutoStartCommand = "`"$VenvPythonw`" -m gesture_media_panel --bubble"
    Set-ItemProperty -LiteralPath $RunRegPath -Name $RunRegName -Value $AutoStartCommand
    Write-Host "[numbana] Registered autostart at $RunRegPath\$RunRegName"
}

Write-Host "[numbana] Installation complete. Open a new terminal and run 'numbana' or use the Desktop/Start Menu shortcut."
