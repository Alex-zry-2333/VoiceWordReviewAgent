# Word COM 桥接进程 — 与 Node 端通过 stdin/stdout 的 Base64-JSON 行协议通信
# 每行一个请求（Base64 编码的 JSON），每行一个响应（同格式）
$ErrorActionPreference = 'Stop'

$word = New-Object -ComObject Word.Application
$word.Visible = $true
$word.DisplayAlerts = 0
$script:doc = $null

function Send-Result($obj) {
  $json = $obj | ConvertTo-Json -Compress -Depth 6
  $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($json))
  [Console]::Out.WriteLine($b64)
  [Console]::Out.Flush()
}

function Get-DocText {
  if ($null -eq $script:doc) { throw 'No document open' }
  return [string]$script:doc.Content.Text
}

function Get-Structure {
  $paras = @()
  $i = 0
  foreach ($p in $script:doc.Paragraphs) {
    $i++
    $t = [string]$p.Range.Text -replace '[\r\v\x07\x0b\x0c]', ''
    $paras += @{ index = $i; text = $t; hash = $i.ToString() }
  }
  return @{ paragraphs = $paras; totalCount = $paras.Count; wordCount = (Get-DocText).Length }
}

function Replace-First([string]$old, [string]$new) {
  $find = $script:doc.Content.Find
  $find.ClearFormatting() | Out-Null
  $find.Replacement.ClearFormatting() | Out-Null
  # 参数: FindText, MatchCase, MatchWholeWord, MatchWildcards, MatchSoundsLike,
  #       MatchAllWordForms, Forward, Wrap(wdFindContinue=1), Format, ReplaceWith, Replace(wdReplaceOne=1)
  $ok = $find.Execute($old, $false, $false, $false, $false, $false, $true, 1, $false, $new, 1)
  return [bool]$ok
}

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $line = $line.Trim()
  if ($line.Length -eq 0) { continue }
  try {
    $req = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)) | ConvertFrom-Json
    switch ($req.tool) {
      'open' {
        $p = [string]$req.params.path
        try {
          $script:doc = $word.Documents.Open($p)
        } catch {
          # Word 冷启动或文件锁残留时重试一次
          Start-Sleep -Seconds 2
          $script:doc = $word.Documents.Open($p)
        }
        $result = @{ success = $true }
      }
      'office_read' {
        if ($req.params.format -eq 'structured') {
          $result = @{ success = $true; data = (Get-Structure) }
        } else {
          $result = @{ success = $true; data = @{ text = (Get-DocText) } }
        }
      }
      'office_find' {
        $text = [string]$req.params.text
        $matches = @()
        $s = Get-Structure
        foreach ($p in $s.paragraphs) {
          $idx = $p.text.IndexOf($text)
          while ($idx -ge 0) {
            $matches += @{ paragraph = $p.index; offset = $idx }
            $idx = $p.text.IndexOf($text, $idx + 1)
          }
        }
        $result = @{ success = $true; data = @{ matches = $matches } }
      }
      'office_edit' {
        $ok = Replace-First ([string]$req.params.oldText) ([string]$req.params.newText)
        if ($ok) { $result = @{ success = $true } } else { $result = @{ success = $false; error = 'Old text not found' } }
      }
      'office_delete' {
        $ok = Replace-First ([string]$req.params.oldText) ''
        if ($ok) { $result = @{ success = $true } } else { $result = @{ success = $false; error = 'Text not found' } }
      }
      'office_insert' {
        $range = $script:doc.Content
        $range.Collapse(0) | Out-Null   # wdCollapseEnd
        $range.InsertAfter([string]$req.params.text)
        $result = @{ success = $true }
      }
      'office_save' { $script:doc.Save(); $result = @{ success = $true } }
      'office_undo' { $script:doc.Undo() | Out-Null; $result = @{ success = $true } }
      'office_set_revisions' { $script:doc.TrackRevisions = [bool]$req.params.enabled; $result = @{ success = $true } }
      'replace_all' {
        # 整体重置文档内容（用于"重置文档"功能，避免覆盖 Word 已打开的文件）
        $t = [string]$req.params.text
        if ($t.Trim().Length -eq 0) {
          $result = @{ success = $false; error = 'Refuse to replace with empty text' }
        } else {
          $script:doc.Content.Text = $t
          $script:doc.Save()
          $result = @{ success = $true }
        }
      }
      'ping' { $result = @{ success = $true; data = 'pong' } }
      default { $result = @{ success = $false; error = "Unknown tool: $($req.tool)" } }
    }
  } catch {
    $result = @{ success = $false; error = $_.Exception.Message }
  }
  Send-Result $result
}
