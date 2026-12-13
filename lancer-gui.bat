@echo off
setlocal
cd /d "%~dp0"

REM Lanceur GUI silencieux : delegation au .vbs cache (pythonw --gui),
REM la fenetre cmd se ferme immediatement. Erreurs dans logs\.

if not exist "logs" mkdir "logs" >nul 2>nul
where python >nul 2>nul
if errorlevel 1 (
    echo [%date% %time%] Python introuvable dans le PATH.>>"logs\boot-error.log"
    exit /b 1
)

if not exist ".env" (
    if exist ".env.example" copy ".env.example" ".env" >nul
)

python -c "import fastapi, uvicorn, httpx, rich, tiktoken, pystray, PIL, webview" >nul 2>nul
if errorlevel 1 (
    python -m pip install -r requirements.txt >>"logs\boot-pip.log" 2>&1
    if errorlevel 1 (
        echo [%date% %time%] Echec installation des dependances.>>"logs\boot-error.log"
        exit /b 1
    )
)

set OPENCODE_FREE_IDENTITY_DIVERSITY=1
set OPENCODE_FREE_TLS_DIVERSITY=1

start "" /b wscript.exe "%~dp0lancer-silent.vbs" --gui
exit /b 0
