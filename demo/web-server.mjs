/**
 * Web 交互界面服务器 — 完整交互式评审会
 *
 * 用法: node demo/web-server.mjs [--port 7100] [--doc <path.docx>]
 *
 * 功能：
 * - 浏览器会话式界面（发言、议题、决议、审计、文档预览）
 * - 浏览器麦克风语音识别（Web Speech API，zh-CN）
 * - 浏览器 TTS 朗读（speechSynthesis），支持打断
 * - 真实 Word COM 编辑（开启修订痕迹），文档修改可见可保存
 */
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { MeetingCoordinator } from '../dist/meeting/coordinator.js';
import { WordAdapter } from '../dist/editor/word-adapter.js';
import { DocumentReader } from '../dist/reader/document-reader.js';
import { UtteranceType, SpeakerRole } from '../dist/types/index.js';
import { WordComTransport } from './word-com-transport.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SAMPLE = path.join(__dirname, '评审样例.docx');
const WORK = path.join(__dirname, '实测-评审文档.docx');
const INDEX_HTML = path.join(__dirname, 'public', 'index.html');

// ── 参数 ──────────────────────────────────────────────────────────────────
const args = process.argv.slice(2);
function argValue(name, fallback) {
  const i = args.indexOf(`--${name}`);
  return i >= 0 && args[i + 1] ? args[i + 1] : fallback;
}
const PORT = Number(argValue('port', process.env.PORT ?? 7100));
const HOST = argValue('host', process.env.HOST ?? '127.0.0.1');
const DOC_PATH = path.resolve(argValue('doc', SAMPLE));

// ── 浏览器 TTS 引擎（通过 SSE 让网页发声）─────────────────────────────────
class RemoteTtsEngine {
  constructor(broadcast) {
    this.broadcast = broadcast;
    this.pending = new Map(); // id -> resolve
    this.seq = 0;
    this.stateCb = null;
    this.progressCb = null;
  }
  async initialize() { this.stateCb?.('initialized'); }
  speak(text, position) {
    const id = `tts-${++this.seq}`;
    ttsSpeaking = true;
    this.broadcast({ type: 'tts', action: 'speak', id, text });
    this.stateCb?.('speaking');
    return new Promise((resolve) => {
      const timeout = setTimeout(() => { this.pending.delete(id); done(); },
        Math.min(30000, 3000 + text.length * 250));
      const done = () => {
        clearTimeout(timeout);
        ttsSpeaking = this.pending.size > 0;
        this.progressCb?.({
          paragraphIndex: position?.paragraphIndex ?? 0,
          charOffset: text.length,
          paragraphProgress: 1,
          overallProgress: position?.overallProgress ?? 1,
        });
        this.stateCb?.('idle');
        resolve();
      };
      this.pending.set(id, done);
    });
  }
  done(id) { const d = this.pending.get(id); if (d) { this.pending.delete(id); d(); } }
  _stopAll(action) {
    this.broadcast({ type: 'tts', action });
    for (const [id, d] of this.pending) { this.pending.delete(id); d(); }
    ttsSpeaking = false;
  }
  pause() { this._stopAll('pause'); this.stateCb?.('paused'); }
  resume() { this.stateCb?.('resumed'); }
  stop() { this._stopAll('stop'); this.stateCb?.('stopped'); }
  interrupt() { this._stopAll('stop'); this.stateCb?.('interrupted'); }
  isSpeaking() { return this.pending.size > 0; }
  getVoices() { return ['browser']; }
  onStateChange(cb) { this.stateCb = cb; }
  onProgress(cb) { this.progressCb = cb; }
}

// ── 系统装配 ──────────────────────────────────────────────────────────────
const SPEAKERS = {
  '组长': { id: 'chair', role: SpeakerRole.CHAIRPERSON },
  '专家A': { id: 'expert-a', role: SpeakerRole.EXPERT },
  '专家B': { id: 'expert-b', role: SpeakerRole.EXPERT },
  '秘书': { id: 'secretary', role: SpeakerRole.SECRETARY },
};

let utteranceSeq = 0;
let confirmSeq = 0;
const pendingConfirms = new Map(); // cid -> resolve

let transport = null;
let adapter = null;
let coordinator = null;
let ttsEngine = null;
let sseClients = new Set();

// 直接执行模式：提案自动确认共识并立即执行（高风险仍弹窗人工确认）
let directMode = true;

// 持续聆听状态
let listenProc = null;
let ttsSpeaking = false; // TTS 播放期间丢弃 ASR 结果，防止回声自触发

function broadcast(obj) {
  const data = `data: ${JSON.stringify(obj)}\n\n`;
  for (const res of sseClients) {
    try { res.write(data); } catch { sseClients.delete(res); }
  }
}

function feedItem(kind, who, text, extra = {}) {
  broadcast({ type: 'feed', item: { kind, who, text, time: new Date().toLocaleTimeString('zh-CN'), ...extra } });
}

function pushState() {
  if (!coordinator) return;
  broadcast({
    type: 'state',
    topics: coordinator.getTopics().map((t) => ({ id: t.id, title: t.title, status: t.status, objections: t.objections?.length ?? 0 })),
    decisions: coordinator.getDecisions().map((d) => ({
      id: d.id, status: d.executionStatus, isHighRisk: d.isHighRisk,
      oldText: d.operation.oldText, newText: d.operation.newText ?? '(删除)',
    })),
    utteranceCount: coordinator.utteranceCount,
  });
}

async function pushDoc() {
  try {
    const text = await adapter.getText();
    broadcast({ type: 'doc', text: text.replace(/[\r\v\x07\x0b\x0c]+/g, '\n').replace(/\n{2,}/g, '\n') });
  } catch { /* ignore */ }
}

async function buildSystem(docPath) {
  transport = new WordComTransport();
  adapter = new WordAdapter(transport);

  const docProvider = {
    getText: () => adapter.getText(),
    getParagraph: async (i) => (await adapter.getStructure()).paragraphs[i]?.text ?? '',
    getParagraphCount: async () => (await adapter.getStructure()).totalCount,
    getAllParagraphs: async () => (await adapter.getStructure()).paragraphs.map((p) => p.text),
  };
  const reader = new DocumentReader(docProvider, { paragraphPauseMs: 400, syncWordView: false });
  ttsEngine = new RemoteTtsEngine(broadcast);
  reader.setTtsEngine(ttsEngine);

  coordinator = new MeetingCoordinator({
    wordAdapter: adapter,
    reader,
    meetingConfig: { editMode: 'auto' }, // 共识达成后自动执行（守卫拦截仍生效）
  });

  coordinator.on('proposalReceived', ({ topic, suggestion }) => {
    feedItem('proposal', '系统', `新议题「${topic.title}」：${suggestion.oldText} → ${suggestion.newText ?? '(删除)'}`);
    pushState();
  });
  coordinator.on('decisionConfirmed', ({ decision }) => {
    feedItem('decision', '系统', `决议达成 ${decision.id}（高风险:${decision.isHighRisk ? '是' : '否'}）`);
    pushState();
  });
  coordinator.on('awaitingExecution', ({ decision }) => {
    feedItem('awaiting', '系统', `决议 ${decision.id} 待执行，请在右侧面板点击「执行」`);
    pushState();
  });
  coordinator.on('confirmRequested', ({ decision, reason, resolve }) => {
    const cid = `c-${++confirmSeq}`;
    pendingConfirms.set(cid, resolve);
    broadcast({
      type: 'confirm', cid, reason,
      oldText: decision.operation.oldText,
      newText: decision.operation.newText ?? '(删除)',
    });
  });
  coordinator.on('editExecuted', async ({ result }) => {
    if (result.success) {
      await adapter.save(); // 立即写盘，防止 Word 异常关闭丢失修改
    }
    feedItem(result.success ? 'ok' : 'error', '系统',
      result.success ? `文档已修改并保存${result.verified ? '（回读验证通过）' : ''}` : `修改失败: ${result.error}`);
    await pushDoc();
    pushState();
  });
  coordinator.on('objectionRaised', ({ topic }) => {
    feedItem('objection', '系统', `议题「${topic.title}」进入冲突状态`);
    pushState();
  });

  await coordinator.startMeeting('Web 评审会', docPath);

  // 健康检查：确认 Word 文档真的打开了，失败时重连一次并在界面上明示
  try {
    await adapter.getText();
  } catch (e) {
    console.error('首次读取失败，尝试重连 Word…', e);
    try {
      await adapter.connect(docPath);
      await adapter.getText();
      console.error('重连成功');
    } catch (e2) {
      console.error('Word 打开失败:', e2);
      feedItem('error', '系统', `Word 文档打开失败：${e2.message ?? e2}。请检查文档是否被其他程序占用，然后点「重置文档」或重启服务。`);
    }
  }

  await pushDoc();
  pushState();
}

function makeUtterance(speakerName, text) {
  const sp = SPEAKERS[speakerName] ?? { id: `sp-${speakerName}`, role: SpeakerRole.EXPERT };
  return {
    id: `U-${++utteranceSeq}`,
    timestamp: new Date().toISOString(),
    speakerId: sp.id,
    speakerName,
    speakerRole: sp.role,
    text,
    type: UtteranceType.UNKNOWN,
    confidence: 0.95,
    isFinal: true,
    isOverlapping: false,
  };
}

// makeUtterance 的第三参数仅为兼容标记，无实际作用

// ── HTTP 服务器 ───────────────────────────────────────────────────────────
let asrBusy = false;

const ASR_SCRIPT = path.join(__dirname, 'asr-listen.ps1');

/** 调用 Windows 系统语音识别聆听一次，返回识别文本（无结果返回空串） */
function runAsrOnce(timeoutSec) {
  return new Promise((resolve, reject) => {
    const proc = spawn('powershell.exe', [
      '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ASR_SCRIPT,
      '-TimeoutSec', String(timeoutSec),
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    let out = '';
    let err = '';
    proc.stdout.on('data', (c) => (out += c));
    proc.stderr.on('data', (c) => (err += c));
    proc.on('error', reject);
    proc.on('exit', () => {
      const trimmed = out.trim();
      if (!trimmed) {
        resolve('');
        return;
      }
      try {
        resolve(Buffer.from(trimmed, 'base64').toString('utf8'));
      } catch {
        reject(new Error('ASR decode failed: ' + err.slice(0, 200)));
      }
    });
    // 硬超时保护
    setTimeout(() => { try { proc.kill(); } catch { /* ignore */ } }, (timeoutSec + 15) * 1000);
  });
}

// ── 持续聆听（整场会议）────────────────────────────────────────────────────
const ASR_CONTINUOUS_SCRIPT = path.join(__dirname, 'asr-continuous.ps1');

function startListening() {
  if (listenProc) return true;
  listenProc = spawn('powershell.exe', [
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ASR_CONTINUOUS_SCRIPT,
  ], { stdio: ['ignore', 'pipe', 'pipe'] });

  let buffer = '';
  listenProc.stdout.on('data', (chunk) => {
    buffer += chunk.toString('utf8');
    let nl;
    while ((nl = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, nl).trim();
      buffer = buffer.slice(nl + 1);
      if (!line) continue;
      if (ttsSpeaking) continue; // TTS 播放期间丢弃，防止回声自触发
      try {
        const text = Buffer.from(line, 'base64').toString('utf8').trim();
        if (text) broadcast({ type: 'asr', text });
      } catch { /* ignore bad line */ }
    }
  });
  listenProc.on('exit', () => {
    listenProc = null;
    broadcast({ type: 'listen', active: false });
  });
  broadcast({ type: 'listen', active: true });
  return true;
}

function stopListening() {
  if (listenProc) {
    try { listenProc.kill(); } catch { /* ignore */ }
    listenProc = null;
  }
  broadcast({ type: 'listen', active: false });
}

function readBody(req) {
  return new Promise((resolve) => {
    let data = '';
    req.on('data', (c) => (data += c));
    req.on('end', () => { try { resolve(JSON.parse(data || '{}')); } catch { resolve({}); } });
  });
}

function json(res, obj, code = 200) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(obj));
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`);

  if (req.method === 'GET' && url.pathname === '/') {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(fs.readFileSync(INDEX_HTML));
    return;
  }

  if (req.method === 'GET' && url.pathname === '/api/events') {
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
    });
    res.write('retry: 2000\n\n');
    sseClients.add(res);
    req.on('close', () => sseClients.delete(res));
    // 新连接立即推送当前文档和状态快照，避免页面停留在"加载中"
    (async () => {
      try {
        const text = await adapter.getText();
        res.write(`data: ${JSON.stringify({ type: 'doc', text: text.replace(/[\r\v\x07\x0b\x0c]+/g, '\n').replace(/\n{2,}/g, '\n') })}\n\n`);
      } catch { /* ignore */ }
      res.write(`data: ${JSON.stringify({
        type: 'state',
        topics: coordinator.getTopics().map((t) => ({ id: t.id, title: t.title, status: t.status, objections: t.objections?.length ?? 0 })),
        decisions: coordinator.getDecisions().map((d) => ({
          id: d.id, status: d.executionStatus, isHighRisk: d.isHighRisk,
          oldText: d.operation.oldText, newText: d.operation.newText ?? '(删除)',
        })),
        utteranceCount: coordinator.utteranceCount,
      })}\n\n`);
    })();
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/listen') {
    const body = await readBody(req);
    if (body.active) { startListening(); } else { stopListening(); }
    json(res, { ok: true, active: !!listenProc });
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/config') {
    const body = await readBody(req);
    if (typeof body.directMode === 'boolean') directMode = body.directMode;
    json(res, { ok: true, directMode });
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/asr') {
    const body = await readBody(req);
    const timeout = Math.min(Math.max(Number(body.timeout) || 12, 3), 30);
    if (asrBusy) { json(res, { ok: false, error: '正在识别上一段语音，请稍候' }, 429); return; }
    asrBusy = true;
    try {
      const text = await runAsrOnce(timeout);
      json(res, { ok: true, text });
    } catch (e) {
      json(res, { ok: false, error: String(e) }, 500);
    } finally {
      asrBusy = false;
    }
    return;
  }

  if (req.method === 'GET' && url.pathname === '/api/doc') {
    try {
      const text = await adapter.getText();
      json(res, { text: text.replace(/[\r\v\x07\x0b\x0c]+/g, '\n') });
    } catch (e) { json(res, { error: String(e) }, 500); }
    return;
  }

  if (req.method === 'GET' && url.pathname === '/api/state') {
    json(res, {
      topics: coordinator.getTopics().map((t) => ({ id: t.id, title: t.title, status: t.status })),
      decisions: coordinator.getDecisions().map((d) => ({
        id: d.id, status: d.executionStatus, isHighRisk: d.isHighRisk,
        oldText: d.operation.oldText, newText: d.operation.newText ?? '(删除)',
      })),
      utteranceCount: coordinator.utteranceCount,
    });
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/utterance') {
    const body = await readBody(req);
    const speaker = String(body.speaker ?? '专家A');
    const text = String(body.text ?? '').trim();
    if (!text) { json(res, { ok: false, error: 'empty' }, 400); return; }
    if (!body.synthetic) feedItem('utterance', speaker, text);
    try {
      await coordinator.processUtterance(makeUtterance(speaker, text));
      const log = coordinator.getAuditLog();
      const last = [...log].reverse().find((e) => String(e.eventType).includes('classified'));
      if (last && !body.synthetic) feedItem('classify', '语义分类', `${last.payload.classifiedType}（置信度 ${last.payload.classificationScore ?? last.payload.score}）`);

      // 直接执行模式：提案自动由组长确认共识 → editMode:auto 自动执行
      if (directMode && !body.synthetic && last?.payload?.classifiedType === 'proposal') {
        feedItem('classify', '直接执行模式', '自动确认共识，执行修改…');
        await coordinator.processUtterance(makeUtterance('组长', '同意', true));
      }

      pushState();
      json(res, { ok: true });
    } catch (e) {
      feedItem('error', '系统', String(e));
      json(res, { ok: false, error: String(e) }, 500);
    }
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/execute') {
    const body = await readBody(req);
    try {
      await coordinator.executeDecision(String(body.decisionId));
      json(res, { ok: true });
    } catch (e) { json(res, { ok: false, error: String(e) }, 500); }
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/confirm') {
    const body = await readBody(req);
    const resolve = pendingConfirms.get(String(body.cid));
    if (resolve) {
      pendingConfirms.delete(String(body.cid));
      resolve(Boolean(body.yes));
      json(res, { ok: true });
    } else json(res, { ok: false, error: 'confirm not found' }, 404);
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/tts-done') {
    const body = await readBody(req);
    ttsEngine?.done(String(body.id));
    json(res, { ok: true });
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/end') {
    try {
      const s = await coordinator.endMeeting();
      feedItem('decision', '系统', `会议结束：发言 ${s.utteranceCount}，议题 ${coordinator.getTopics().length}，修改 ${s.appliedEditsCount} 处`);
      json(res, { ok: true });
    } catch (e) { json(res, { ok: false, error: String(e) }, 500); }
    return;
  }

  if (req.method === 'POST' && url.pathname === '/api/reset') {
    try {
      // 不能覆盖 Word 正打开的文件 — 改为在打开的文档内整体替换内容
      const sampleText = fs.readFileSync(path.join(__dirname, 'sample-doc.txt'), 'utf8');
      if (!sampleText.trim()) throw new Error('样例文件为空，拒绝重置');
      const r = await transport.call({ tool: 'replace_all', params: { text: sampleText } });
      if (!r.success) throw new Error(r.error);
      feedItem('decision', '系统', '文档已重置为初始样例');
      await pushDoc();
      json(res, { ok: true });
    } catch (e) { json(res, { ok: false, error: String(e) }, 500); }
    return;
  }

  json(res, { error: 'not found' }, 404);
});

// ── 启动 ──────────────────────────────────────────────────────────────────
try {
  fs.copyFileSync(DOC_PATH, WORK);
  console.log(`工作文档: ${WORK}（由 ${DOC_PATH} 复制）`);
} catch (e) {
  // 文档可能被上一次运行的 Word 占用 — 直接使用现有工作文档
  console.log(`工作文档被占用，沿用现有文件: ${WORK}`);
}
console.log('正在打开 Word …');

buildSystem(WORK).then(() => {
  server.listen(PORT, HOST, () => {
    console.log(`✅ 交互界面已启动: http://localhost:${PORT}/`);
    console.log('   在浏览器中打开该地址即可开始评审会。Ctrl+C 停止。');
  });
}).catch((err) => {
  console.error('启动失败:', err);
  process.exit(1);
});

process.on('SIGINT', () => { transport?.close(); process.exit(0); });
process.on('SIGTERM', () => { transport?.close(); process.exit(0); });
