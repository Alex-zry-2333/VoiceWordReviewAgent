/**
 * TTS 引擎实现
 * - WinTtsEngine：调用 Windows 系统自带的 System.Speech 真实发声（PowerShell 子进程）
 * - ConsoleTtsEngine：不发声，只在控制台打印朗读内容（用于脚本演示 / 静默环境）
 */
import { spawn } from 'node:child_process';

export class WinTtsEngine {
  constructor() {
    this.proc = null;
    this.stateCb = null;
    this.progressCb = null;
  }

  async initialize(_config) {
    this.stateCb?.('initialized');
  }

  async speak(text, position) {
    const b64 = Buffer.from(text, 'utf8').toString('base64');
    const script = [
      'Add-Type -AssemblyName System.Speech',
      '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer',
      '$s.Rate = -1; $s.Volume = 90',
      "try { $s.SelectVoice('Microsoft Huihui Desktop') } catch {}",
      `$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('${b64}'))`,
      '$s.Speak($t)',
    ].join('; ');

    console.log(`   🔊 [朗读中] ${text}`);
    this.proc = spawn('powershell.exe', ['-NoProfile', '-Command', script], { stdio: 'ignore' });
    this.stateCb?.('speaking');

    await new Promise((resolve) => {
      this.proc.on('exit', resolve);
    });
    this.proc = null;
    this.progressCb?.({
      paragraphIndex: position?.paragraphIndex ?? 0,
      charOffset: text.length,
      paragraphProgress: 1,
      overallProgress: position?.overallProgress ?? 1,
    });
    this.stateCb?.('idle');
  }

  _kill() {
    if (this.proc) {
      try { this.proc.kill(); } catch { /* already exited */ }
      this.proc = null;
    }
  }

  pause() { this._kill(); this.stateCb?.('paused'); }
  resume() { this.stateCb?.('resumed'); }
  stop() { this._kill(); this.stateCb?.('stopped'); }
  interrupt() { this._kill(); this.stateCb?.('interrupted'); }
  isSpeaking() { return this.proc !== null; }
  getVoices() { return ['Microsoft Huihui Desktop']; }
  onStateChange(cb) { this.stateCb = cb; }
  onProgress(cb) { this.progressCb = cb; }
}

export class ConsoleTtsEngine {
  constructor() {
    this.stateCb = null;
    this.progressCb = null;
    this.speaking = false;
  }

  async initialize(_config) { this.stateCb?.('initialized'); }

  async speak(text, position) {
    this.speaking = true;
    console.log(`   🔊 [模拟朗读] ${text}`);
    this.stateCb?.('speaking');
    await new Promise((r) => setTimeout(r, 50));
    this.speaking = false;
    this.progressCb?.({
      paragraphIndex: position?.paragraphIndex ?? 0,
      charOffset: text.length,
      paragraphProgress: 1,
      overallProgress: position?.overallProgress ?? 1,
    });
    this.stateCb?.('idle');
  }

  pause() { this.stateCb?.('paused'); }
  resume() { this.stateCb?.('resumed'); }
  stop() { this.speaking = false; this.stateCb?.('stopped'); }
  interrupt() { this.speaking = false; this.stateCb?.('interrupted'); }
  isSpeaking() { return this.speaking; }
  getVoices() { return ['console']; }
  onStateChange(cb) { this.stateCb = cb; }
  onProgress(cb) { this.progressCb = cb; }
}
