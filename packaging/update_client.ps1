<#
.SYNOPSIS
    Rebuild the Windows client from this checkout and update the installed app.

.DESCRIPTION
    Builds with PyInstaller, checks that the new build starts, then swaps it into
    %LOCALAPPDATA%\Programs\WisprDragon, where the shortcuts point. The version it
    replaces is kept in WisprDragon.previous next to it. A Start menu entry is
    created (or refreshed), the same one the installer makes. If the swap fails, the
    old version is put back. Settings and logs (%LOCALAPPDATA%\WisprDragon) are
    not touched.

.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File packaging\update_client.ps1
#>
[CmdletBinding()]
param(
    [string]$Python = "$env:USERPROFILE\.venvs\wispr_dragon\Scripts\python.exe",
    [string]$InstallDir = "$env:LOCALAPPDATA\Programs\WisprDragon",
    [string]$WorkDir = "$env:USERPROFILE\wd_build",
    [string]$StartMenuDir = (Join-Path ([Environment]::GetFolderPath('Programs')) 'Wispr Dragon'),
    # Start the client afterwards even if it wasn't running before.
    [switch]$Start
)
$ErrorActionPreference = 'Stop'

$exeName = 'WisprDragonClient.exe'
$spec = Join-Path $PSScriptRoot 'wispr_dragon_client.spec'
$built = Join-Path $WorkDir 'dist\WisprDragonClient'
$previous = "$InstallDir.previous"
$exe = Join-Path $InstallDir $exeName

Write-Host 'Building the client...'
$log = Join-Path $WorkDir 'build.log'
New-Item -ItemType Directory -Force $WorkDir | Out-Null
& $Python -m PyInstaller --noconfirm --workpath "$WorkDir\build" --distpath "$WorkDir\dist" $spec *> $log
if ($LASTEXITCODE -ne 0) { throw "The build failed; see $log. The installed app was not changed." }

# Imports the whole client and loads PortAudio, without opening a tray icon.
$check = Start-Process (Join-Path $built $exeName) '--list-devices' -PassThru -WindowStyle Hidden
if (-not $check.WaitForExit(60000)) {
    $check.Kill()
    throw 'The new build did not finish its start-up check. The installed app was not changed.'
}
if ($check.ExitCode -ne 0) {
    throw "The new build failed its start-up check (exit $($check.ExitCode)). The installed app was not changed."
}

# Running clients: the installed app, or one started from source with python.
$running = @(Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -eq $exe -or
    ($_.Name -in 'python.exe', 'pythonw.exe' -and $_.CommandLine -match '-m\s+wispr_dragon\.client(\s|$)')
})
if ($running) {
    Write-Host 'Closing the running client...'
    $running | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $running | ForEach-Object { Wait-Process -Id $_.ProcessId -Timeout 10 -ErrorAction SilentlyContinue }
}

Write-Host 'Replacing the installed app...'
$hadOld = Test-Path $InstallDir
if ($hadOld) {
    if (Test-Path $previous) { Remove-Item -Recurse -Force $previous }
    # The file lock can outlive the process briefly.
    for ($try = 1; ; $try++) {
        try { Move-Item $InstallDir $previous; break }
        catch { if ($try -ge 10) { throw }; Start-Sleep -Milliseconds 500 }
    }
}
try {
    Copy-Item -Recurse $built $InstallDir
} catch {
    if (Test-Path $InstallDir) { Remove-Item -Recurse -Force $InstallDir }
    if ($hadOld) { Move-Item $previous $InstallDir }
    throw
}

New-Item -ItemType Directory -Force $StartMenuDir | Out-Null
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut(
    (Join-Path $StartMenuDir 'Wispr Dragon Client.lnk'))
$shortcut.TargetPath = $exe
$shortcut.WorkingDirectory = $InstallDir
$shortcut.IconLocation = "$exe,0"
$shortcut.Save()

if ($running -or $Start) { Start-Process $exe -WorkingDirectory $InstallDir }
$version = & $Python -c 'import wispr_dragon; print(wispr_dragon.__version__)'
Write-Host "Installed Wispr Dragon Client $version in $InstallDir"
