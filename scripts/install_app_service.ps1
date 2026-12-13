# Installe le superviseur d'app au logon Windows (021 T002).
# Usage : powershell -ExecutionPolicy Bypass -File scripts\install_app_service.ps1
# La tâche lance directement pythonw.exe (filtre -WindowStyle Hidden sur
# le ProcessStartInfo de la tâche) : aucune console, même au premier tick.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$supervisor = Join-Path $Root "scripts\app_supervisor.py"
if (-not (Test-Path $supervisor)) { throw "supervisor introuvable: $supervisor" }

$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $pythonw = $cmd.Source }
}
if (-not (Test-Path $pythonw)) {
    throw "pythonw.exe introuvable : tâche refusee (elle lancerait python.exe console, donc une fenetre visible)."
}

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument "`"$supervisor`"" `
    -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 365) `
    -Hidden

Register-ScheduledTask `
    -TaskName "OpenCodeProxyAppSupervisor" `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Maintient opencode.py (proxy free) en vie via app_supervisor.py" `
    -Force | Out-Null

Write-Output "Tâche planifiée 'OpenCodeProxyAppSupervisor' installée (au logon, pythonw cache)."
