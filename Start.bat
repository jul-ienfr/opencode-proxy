@echo off
chcp 65001 >nul 2>&1
title OpenCode Proxy

REM --- Vérifier si OpenVPN est installé ---
where openvpn >nul 2>&1
if errorlevel 1 (
    if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" (
        set PATH=%PATH%;C:\Program Files\OpenVPN\bin
    ) else if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" (
        set PATH=%PATH%;C:\Program Files (x86)\OpenVPN\bin
    )
)

REM --- Leviers d'identite free ---
REM Les deux sont allumes et MESURES en live le 2026-12-12 (200 avec contenu
REM sur trois egress distincts, un levier a la fois puis ensemble).
REM Remesure : scripts\measure_free_wire.py --proxy ... --label ... --ip ...
set OPENCODE_FREE_IDENTITY_DIVERSITY=1
set OPENCODE_FREE_TLS_DIVERSITY=1

REM --- Lancer le proxy (silencieux : pythonw = aucune fenetre MS-DOS) ---
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" /B pythonw opencode.py
) else (
    python opencode.py
)
