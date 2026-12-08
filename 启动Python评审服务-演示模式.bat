@echo off
chcp 65001 >nul
REM 演示模式：内置样例文档，不需要 Word / word-agent，适合先体验界面与流程
cd /d %~dp0server
.venv\Scripts\python.exe -m app.server --mode mock --port 7100
