' 停止所有评审服务进程（core / word-agent / 交互界面）
Set sh = CreateObject("WScript.Shell")
ps = "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'app\.server|web-server\.mjs|word-agent.agent\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
sh.Run "powershell -NoProfile -WindowStyle Hidden -Command """ & ps & """", 0, True
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh2 = CreateObject("WScript.Shell")
sh2.Popup "评审服务已全部停止。", 3, "VoiceWordReviewAgent", 64
