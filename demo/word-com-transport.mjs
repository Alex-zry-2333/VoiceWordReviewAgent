/**
 * Word COM 传输层 — 实现 OfficeTransport 接口
 * 通过常驻 PowerShell 进程（word-bridge.ps1）驱动真实 Microsoft Word，
 * 修改直接发生在真实 .docx 里，Word 窗口可见。
 */
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BRIDGE = path.join(__dirname, 'word-bridge.ps1');

export class WordComTransport {
  constructor() {
    this.proc = null;
    this.waiters = [];   // FIFO: 协议是严格的请求-响应串行
    this.buffer = '';
    this.opened = false;
  }

  _ensureProcess() {
    if (this.proc) return;
    this.proc = spawn('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', BRIDGE], {
      stdio: ['pipe', 'pipe', 'inherit'],
    });
    this.proc.stdout.on('data', (chunk) => {
      this.buffer += chunk.toString('utf8');
      let nl;
      while ((nl = this.buffer.indexOf('\n')) >= 0) {
        const line = this.buffer.slice(0, nl).trim();
        this.buffer = this.buffer.slice(nl + 1);
        if (!line) continue;
        const resolve = this.waiters.shift();
        if (!resolve) continue;
        try {
          const json = Buffer.from(line, 'base64').toString('utf8');
          resolve(JSON.parse(json));
        } catch (err) {
          resolve({ success: false, error: `Bridge decode error: ${err}` });
        }
      }
    });
    this.proc.on('exit', () => {
      this.proc = null;
      while (this.waiters.length) this.waiters.shift()({ success: false, error: 'Word bridge exited' });
    });
  }

  async _send(req) {
    this._ensureProcess();
    const b64 = Buffer.from(JSON.stringify(req), 'utf8').toString('base64');
    return new Promise((resolve) => {
      this.waiters.push(resolve);
      this.proc.stdin.write(b64 + '\n');
    });
  }

  async call(request) {
    // WordAdapter.connect(path) 会发 office_read {path}：先真正打开文档
    if (request.tool === 'office_read' && request.params.path) {
      const abs = path.resolve(String(request.params.path));
      const openRes = await this._send({ tool: 'open', params: { path: abs } });
      if (!openRes.success) return openRes;
      this.opened = true;
      const { path: _omit, ...rest } = request.params;
      return this._send({ tool: 'office_read', params: rest });
    }
    return this._send(request);
  }

  close() {
    if (this.proc) {
      try { this.proc.stdin.end(); } catch { /* ignore */ }
      try { this.proc.kill(); } catch { /* ignore */ }
      this.proc = null;
    }
  }
}
