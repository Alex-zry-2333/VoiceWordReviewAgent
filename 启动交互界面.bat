@echo off
chcp 65001 >nul
cd /d %~dp0
start "" cmd /c "timeout /t 3 >nul & start http://localhost:7100/"
node demo\web-server.mjs --port 7100
pause
