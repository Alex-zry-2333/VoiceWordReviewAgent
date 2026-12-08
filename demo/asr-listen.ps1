# 服务器端语音识别 — Windows 系统语音识别（System.Speech.Recognition）
# 聆听一次（最长 TimeoutSec 秒），识别到的中文文本以 Base64 输出到 stdout
param([int]$TimeoutSec = 12)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech

$engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine((New-Object System.Globalization.CultureInfo('zh-CN')))
try {
  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.SetInputToDefaultAudioDevice()
  $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(6)
  $engine.BabbleTimeout = [TimeSpan]::FromSeconds(3)
  $engine.EndSilenceTimeout = [TimeSpan]::FromSeconds(1.2)
  $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromSeconds(1.0)

  $result = $engine.Recognize([TimeSpan]::FromSeconds($TimeoutSec))
  if ($null -ne $result -and $result.Text.Length -gt 0) {
    [Console]::Out.Write([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($result.Text)))
  }
} finally {
  $engine.Dispose()
}
