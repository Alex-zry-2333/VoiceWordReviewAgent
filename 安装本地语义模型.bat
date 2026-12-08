@echo off
chcp 65001 >nul
echo ============================================
echo  安装本地语义小模型（Ollama + qwen2.5:3b）
echo  用于评审发言的语义理解与标准化
echo ============================================
echo.

where ollama >nul 2>nul
if %errorlevel% neq 0 (
    echo [1/3] 安装 Ollama（通过 winget）...
    winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
    if %errorlevel% neq 0 (
        echo winget 安装失败，请手动到 https://ollama.com/download 下载安装
        pause
        exit /b 1
    )
    echo Ollama 安装完成，请重新打开本窗口后继续（PATH 需刷新）
    pause
    exit /b 0
) else (
    echo [1/3] Ollama 已安装
)

echo [2/3] 下载模型 qwen2.5:3b（约 2GB，只需下载一次）...
ollama pull qwen2.5:3b

echo [3/3] 验证服务...
curl -s http://localhost:11434/v1/models >nul 2>nul
if %errorlevel% equ 0 (
    echo.
    echo 完成！启动评审服务时会自动探测并使用小模型语义引擎。
    echo 界面右上角"语义引擎"显示 🧠 小模型 即表示已启用。
) else (
    echo Ollama 服务未响应，请先运行: ollama serve
)
pause
