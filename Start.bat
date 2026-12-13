@echo off
setlocal
cd /d "%~dp0"

REM Lanceur silencieux : prepare l'environnement puis delegue au .vbs
REM cache. Plus de start /B ni de repli interpreteur console visible.
if not exist "logs" mkdir "logs" >nul 2>nul
if not exist "logs\boot-error.log" echo Aucune erreur recente.>"logs\boot-error.log"

REM --- Leviers d'identite free (mesures live le 2026-12-12) ---
set OPENCODE_FREE_IDENTITY_DIVERSITY=1
set OPENCODE_FREE_TLS_DIVERSITY=1

start "" /b wscript.exe "%~dp0lancer-silent.vbs"
exit /b 0
