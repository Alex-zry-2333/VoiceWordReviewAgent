/**
 * 交互式实测 CLI — 模拟评审会现场
 *
 * 用法：
 *   node demo/interactive.mjs
 *
 * 输入格式：
 *   [发言人] 发言内容      —— 例如  [专家A] 把"升级改造"改成"提质升级"
 *   发言内容               —— 不带 [发言人] 时默认专家A
 *
 * 发言人：组长 / 专家A / 专家B / 秘书（组长拥有裁决权）
 *
 * 指令：
 *   /doc       显示当前文档内容
 *   /topics    列出议题及状态
 *   /decisions 列出决议
 *   /audit     显示最近 15 条审计日志
 *   /end       结束会议并输出总结
 *   /quit      退出
 *
 * 试这些（对应不同风险级别）：
 *   [专家A] 把"升级改造"改成"提质升级"        → LOW 风险，共识后可直接执行
 *   [专家B] 同意
 *   [专家A] 把"99.9%"改成"99.95%"            → MEDIUM（百分比）
 *   [组长] 把"120万元"改成"150万元"          → HIGH（金额），需人工确认
 *   [专家B] 把"建议通过"改成"同意通过验收"    → CRITICAL（验收结论），守卫硬拦截
 *   念一遍                                   → 真实 TTS 朗读全文（边念边可打断）
 *   等一下                                   → 打断朗读
 */
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline/promises';
import { fileURLToPath } from 'node:url';
import { createSystem, makeUtterance, printLastClassification, printDocument } from './common.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SAMPLE = path.join(__dirname, 'sample-doc.txt');
const WORK = path.join(__dirname, '实测-评审文档.txt');

// 每次启动都从样例复制一份，保证初始状态干净
fs.copyFileSync(SAMPLE, WORK);

const { coordinator, transport } = createSystem(WORK, { realTts: true });

const rl = readline.createInterface({ input: process.stdin, output: process.stdout });

// ── 输入队列（兼容终端交互和管道脚本输入）────────────────────────────────
const lineQueue = [];
let lineWaiter = null;
rl.on('line', (l) => {
  if (lineWaiter) { const w = lineWaiter; lineWaiter = null; w(l); }
  else lineQueue.push(l);
});
let closed = false;
rl.on('close', () => { closed = true; if (lineWaiter) { const w = lineWaiter; lineWaiter = null; w(null); } });

function ask(prompt) {
  process.stdout.write(prompt);
  if (lineQueue.length > 0) return Promise.resolve(lineQueue.shift());
  if (closed) return Promise.resolve(null);
  return new Promise((resolve) => { lineWaiter = resolve; });
}

// ── 事件接线 ──────────────────────────────────────────────────────────────
coordinator.on('proposalReceived', ({ topic, suggestion }) => {
  console.log(`   📋 新议题: ${topic.title}`);
  console.log(`   ✏️  提案: [${suggestion.operation}] "${suggestion.oldText}" → "${suggestion.newText ?? '(删除)'}"`);
});

coordinator.on('decisionConfirmed', ({ decision }) => {
  console.log(`   ✅ 决议达成: ${decision.id} [高风险:${decision.isHighRisk ? '是' : '否'}] — "${decision.operation.oldText}" → "${decision.operation.newText ?? '(删除)'}"`);
});

const pendingExecutions = [];
coordinator.on('awaitingExecution', ({ decision }) => {
  pendingExecutions.push(decision);
});

const pendingConfirms = [];
coordinator.on('confirmRequested', ({ decision, reason, resolve }) => {
  pendingConfirms.push({ decision, reason, resolve });
});

coordinator.on('editExecuted', ({ result }) => {
  if (result.success) {
    console.log(`   💾 文档已修改并写盘${result.verified ? '（回读验证通过）' : ''}`);
  } else {
    console.log(`   ❌ 修改失败: ${result.error}`);
  }
});

// ── 主流程 ────────────────────────────────────────────────────────────────
async function main() {
  await coordinator.startMeeting('实测评审会', WORK);

  console.log('');
  console.log('╔════════════════════════════════════════════════╗');
  console.log('║   VoiceWordReviewAgent 交互实测（真实文件+真 TTS）║');
  console.log('╚════════════════════════════════════════════════╝');
  console.log(`  文档: ${WORK}`);
  console.log('  用记事本打开该文件，可以实时看到修改结果。');
  console.log('  输入 /help 查看用法。\n');
  printDocument(transport);

  while (true) {
    const line = (await ask('🎤 > ') ?? '').trim();
    if (!line) continue;

    if (line.startsWith('/')) {
      const done = await handleCommand(line);
      if (done) break;
      continue;
    }

    // 解析 [发言人] 前缀
    let speaker = '专家A';
    let text = line;
    const m = line.match(/^\[(.+?)\]\s*(.+)$/);
    if (m) { speaker = m[1]; text = m[2]; }

    await coordinator.processUtterance(makeUtterance(speaker, text));
    printLastClassification(coordinator);

    await drainPrompts();
  }
}

/** 处理排队中的「待执行决议」和「高风险确认」 */
async function drainPrompts() {
  while (pendingConfirms.length > 0) {
    const { decision, reason, resolve } = pendingConfirms.shift();
    console.log(`   ⚠️  守卫要求确认（高风险=${decision.isHighRisk ? '是' : '否'}）: ${reason}`);
    console.log(`       目标: "${decision.operation.oldText}" → "${decision.operation.newText ?? '(删除)'}"`);
    const ans = ((await ask('   确认执行？(y/n) > ')) ?? 'y').trim().toLowerCase();
    resolve(ans === 'y' || ans === 'yes' || ans === '');
  }

  while (pendingExecutions.length > 0) {
    const decision = pendingExecutions.shift();
    const ans = ((await ask(`   ⏳ 决议 ${decision.id} 待执行（"${decision.operation.oldText}" → "${decision.operation.newText ?? '(删除)'}"），执行？(y/n) > `)) ?? 'y').trim().toLowerCase();
    if (ans === 'y' || ans === 'yes' || ans === '') {
      await coordinator.executeDecision(decision.id);
    }
  }
}

async function handleCommand(line) {
  const cmd = line.split(/\s+/)[0];
  switch (cmd) {
    case '/help':
      console.log('  输入: [发言人] 发言内容（发言人：组长/专家A/专家B/秘书）');
      console.log('  /doc 显示文档 | /topics 议题 | /decisions 决议 | /audit 审计 | /end 结束会议 | /quit 退出');
      break;

    case '/doc':
      printDocument(transport);
      break;

    case '/topics': {
      const topics = coordinator.getTopics();
      if (topics.length === 0) { console.log('  （暂无议题）'); break; }
      for (const t of topics) {
        console.log(`  ${t.id} [${t.status}] ${t.title}  异议:${t.objections?.length ?? 0}`);
      }
      break;
    }

    case '/decisions': {
      const ds = coordinator.getDecisions();
      if (ds.length === 0) { console.log('  （暂无决议）'); break; }
      for (const d of ds) {
        console.log(`  ${d.id} [${d.executionStatus}] 高风险:${d.isHighRisk ? '是' : '否'}  "${d.operation.oldText}" → "${d.operation.newText ?? '(删除)'}"`);
      }
      break;
    }

    case '/audit': {
      const log = coordinator.getAuditLog().slice(-15);
      for (const e of log) {
        console.log(`  #${e.seq} ${e.timestamp.slice(11, 19)} ${e.eventType} ${JSON.stringify(e.payload).slice(0, 90)}`);
      }
      break;
    }

    case '/end': {
      await drainPrompts();
      const s = await coordinator.endMeeting();
      console.log('\n─────── 会议总结 ───────');
      console.log(`  发言数: ${s.utteranceCount} | 议题数: ${coordinator.getTopics().length} | 实际修改: ${s.appliedEditsCount}`);
      printDocument(transport);
      break;
    }

    case '/quit':
    case '/exit':
      await coordinator.endMeeting().catch(() => {});
      rl.close();
      return true;

    default:
      console.log('  未知指令，输入 /help 查看用法');
  }
  return false;
}

main().catch((err) => {
  console.error('出错:', err);
  process.exit(1);
});
