@echo off
REM Core server launcher (hidden). Default mode: mock; switch to real Word in the browser UI.
REM Logs: logs\server.log
setlocal
set ROOT=%~dp0..
if not exist "%ROOT%\logs" mkdir "%ROOT%\logs"
REM Skip start if the server is already listening on 7100
powershell -NoProfile -Command "if (Test-NetConnection -ComputerName 127.0.0.1 -Port 7100 -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (exit /b 0)
cd /d "%ROOT%\server"
start "" /b "%ROOT%\.venv\Scripts\pythonw.exe" -m app.server --mode mock --port 7100 --llm-endpoint http://10.10.1.183:11434/v1 --llm-model vwr-classifier > "%ROOT%\logs\server.log" 2>&1
endlocal
