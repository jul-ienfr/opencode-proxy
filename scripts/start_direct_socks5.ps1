# Start the direct-egress SOCKS5 bridge used as the second free station.
# Idempotent: exits 0 if the port is already listening.
# pythonw.exe only + -WindowStyle Hidden: never opens a visible console.
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$port = 11084

$existing = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "direct SOCKS5 bridge already listening on 127.0.0.1:$port"
    exit 0
}

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    $python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if ($python) {
        $candidate = Join-Path (Split-Path -Parent $python) "pythonw.exe"
        if (Test-Path $candidate) { $pythonw = $candidate }
    }
}
if (-not $pythonw) {
    Write-Error "pythonw.exe introuvable dans le PATH (python.exe console refuse)"
    exit 1
}

Start-Process -FilePath $pythonw -ArgumentList "scripts\direct_socks5.py --port $port" -WorkingDirectory $root -WindowStyle Hidden
Start-Sleep -Seconds 2

$listening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    Write-Error "le pont direct n'ecoute pas sur 127.0.0.1:$port"
    exit 1
}

Write-Host "direct SOCKS5 bridge listening on 127.0.0.1:$port"
