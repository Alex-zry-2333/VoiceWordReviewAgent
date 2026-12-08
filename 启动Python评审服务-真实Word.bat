@echo off
chcp 65001 >nul
setlocal
set ROOT=%~dp0
set DOC=%ROOT%demo\实测-评审文档.docx

REM 工作文档不存在时从样例恢复
if not exist "%DOC%" copy /y "%ROOT%demo\评审样例.docx" "%DOC%" >nul

echo 启动 core 服务（agent 模式，7100 端口）...
start "vwr-core" cmd /k "cd /d %ROOT%server && .venv\Scripts\python.exe -m app.server --mode agent --doc ""%DOC%"" --port 7100"

timeout /t 3 >nul

echo 启动 word-agent（真实 Word）...
start "vwr-word-agent" cmd /k "cd /d %ROOT%word-agent && %ROOT%server\.venv\Scripts\python.exe agent.py --server ws://127.0.0.1:7100/ws/word-agent --doc ""%DOC%"""

echo.
echo 用 Edge 打开 http://localhost:7100/ 开始评审会
echo 关闭两个命令行窗口即停止服务
endlocal
