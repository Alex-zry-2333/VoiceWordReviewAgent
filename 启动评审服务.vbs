' 评审服务唯一入口（无窗口）：双击启动服务并自动打开浏览器
' 演示 / 真实 Word 模式在浏览器界面右上角切换
' 日志在 logs\server.log；停止服务用「停止评审服务.vbs」
Set sh = CreateObject("WScript.Shell")
root = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
sh.Run """" & root & "\scripts\run-server-hidden.bat""", 0, False
WScript.Sleep 4000
sh.Run "http://localhost:7100/", 1, False
