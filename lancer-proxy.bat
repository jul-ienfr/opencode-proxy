@echo off
setlocal
cd /d "%~dp0"

REM Lanceur silencieux : la fenetre cmd ne doit jamais rester ouverte.
REM On prepare l'environnement ici, puis on delegue au .vbs cache
REM (pythonw) et on sort immediatement. Les erreurs vont dans logs\.

if exist "logs\boot-error.log" del /q "logs\boot-error.log" >nul 2>nul
if not exist "logs" mkdir "logs" >nul 2>nul

where python >nul 2>nul
if errorlevel 1 (
    echo [%date% %time%] Python introuvable dans le PATH.>>"logs\boot-error.log"
    exit /b 1
)

if not exist ".env" (
    if exist ".env.example" copy ".env.example" ".env" >nul
)

python -c "import fastapi, uvicorn, httpx, rich, tiktoken" >nul 2>nul
if errorlevel 1 (
    python -m pip install -r requirements.txt >>"logs\boot-pip.log" 2>&1
    if errorlevel 1 (
        echo [%date% %time%] Echec installation des dependances.>>"logs\boot-error.log"
        exit /b 1
    )
)

REM -- Leviers d'identite free (mesures live le 2026-12-12).
set OPENCODE_FREE_IDENTITY_DIVERSITY=1
set OPENCODE_FREE_TLS_DIVERSITY=1

REM Delegation cachee : lancer-silent.vbs lance pythonw (opencode.py +
REM fresh_chain_supervisor.py) sans console, environnement herite.
start "" /b wscript.exe "%~dp0lancer-silent.vbs"
exit /b 0
