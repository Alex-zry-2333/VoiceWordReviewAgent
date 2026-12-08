# 持续语音识别 — Windows 系统语音识别（System.Speech.Recognition）
# 持续聆听整场会议：同步循环，每识别出一句立即以 Base64 行输出到 stdout
# 退出方式：由 Node 端结束进程（proc.kill）
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech

$engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine((New-Object System.Globalization.CultureInfo('zh-CN')))
try {
  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.SetInputToDefaultAudioDevice()
  $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(30)   # 开局允许长时间安静
  $engine.BabbleTimeout = [TimeSpan]::FromSeconds(2)
  $engine.EndSilenceTimeout = [TimeSpan]::FromSeconds(1.2)
  $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromSeconds(0.8)

  while ($true) {
    $result = $engine.Recognize([TimeSpan]::FromSeconds(20))
    if ($null -ne $result -and $result.Text.Trim().Length -gt 0) {
      [Console]::Out.WriteLine([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($result.Text)))
      [Console]::Out.Flush()
    }
  }
} finally {
  $engine.Dispose()
}
