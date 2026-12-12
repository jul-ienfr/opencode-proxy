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
REM Identite : allume (effet verifie en live sur les stations).
REM TLS : eteint tant qu'il n'a pas ete mesure seul (un levier a la fois,
REM sinon un format_429 ne dit pas lequel est fautif).
REM Mesure live au reset UTC : scripts\measure_free_levers.py
set OPENCODE_FREE_IDENTITY_DIVERSITY=1
set OPENCODE_FREE_TLS_DIVERSITY=0

REM --- Lancer le proxy (silencieux : pythonw = aucune fenetre MS-DOS) ---
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" /B pythonw opencode.py
) else (
    python opencode.py
)
