# Lanceur du superviseur d'app OpenCodeProxy (021 T002).
# Enveloppe mince autour de scripts/app_supervisor.py pour une tâche
# planifiée au logon. Aucune fenêtre : pythonw uniquement ; si pythonw
# est absent, on journalise et on sort — jamais python.exe visible.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root

$log = Join-Path $Root "logs\app-supervisor.log"
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
$pythonw = $null
if ($python) {
    $candidate = Join-Path (Split-Path -Parent $python) "pythonw.exe"
    if (Test-Path $candidate) { $pythonw = $candidate }
}
if (-not $pythonw) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $pythonw = $cmd.Source }
}
if (-not $pythonw) {
    $line = "{0} run_app_supervisor: pythonw.exe introuvable, superviseur non lance (aucune console ouverte)." -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss')
    Add-Content -Path $log -Value $line -ErrorAction SilentlyContinue
    exit 1
}

& $pythonw -u (Join-Path $PSScriptRoot "app_supervisor.py") *>> $log
exit $LASTEXITCODE
