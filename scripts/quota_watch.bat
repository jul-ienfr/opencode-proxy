@echo off
REM Veille prioritaire : detecte et capture le premier 200 du chat gratuit.
REM Tache "OpenCodeQuotaWatch" toutes les 10 minutes, 9 minutes de veille.
REM Le verrou .watch.lock empeche deux instances simultanees.
REM pythonw.exe (sans console) : jamais de fenetre MS-DOS visible.
setlocal
cd /d "%~dp0.."
if not exist "logs\quota_reset_capture" mkdir "logs\quota_reset_capture"
where pythonw >nul 2>nul
if errorlevel 1 (
    echo [%date% %time%] pythonw introuvable, veille abandonnee.>>"logs\quota_reset_capture\watch.log"
    exit /b 1
)
pythonw scripts\quota_reset_capture.py --watch --max-seconds 540 >> "logs\quota_reset_capture\watch.log" 2>&1
endlocal
