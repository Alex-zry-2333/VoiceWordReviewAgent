/**
 * 剧本式一键演示 — 不用敲键盘，完整跑一遍四种风险级别的修改流程
 *
 * 用法：node demo/scripted.mjs
 *
 * 场景：模拟一场评审会，覆盖：
 *   1. LOW 风险修改（普通措辞）→ 共识后直接执行
 *   2. MEDIUM 风险（百分比数据）→ 执行+记录
 *   3. HIGH 风险（金额）→ 守卫拦截，人工确认后执行
 *   4. CRITICAL 风险（验收结论）→ 守卫硬拦截，拒绝执行（v0.1.0 行为）
 *   5. 反对意见 → 议题进入冲突状态
 *   6. 朗读回听（控制台模拟 TTS）
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createSystem, makeUtterance, printLastClassification, printDocument } from './common.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SAMPLE = path.join(__dirname, 'sample-doc.txt');
const WORK = path.join(__dirname, '演示-评审文档.txt');

fs.copyFileSync(SAMPLE, WORK);

const { coordinator, transport } = createSystem(WORK, { realTts: false });

// ── 事件接线 ──────────────────────────────────────────────────────────────
coordinator.on('proposalReceived', ({ topic, suggestion }) => {
  console.log(`   📋 新议题: ${topic.title}`);
  console.log(`   ✏️  提案: [${suggestion.operation}] "${suggestion.oldText}" → "${suggestion.newText ?? '(删除)'}"`);
});

coordinator.on('decisionConfirmed', ({ decision }) => {
  console.log(`   ✅ 决议达成 [高风险:${decision.isHighRisk ? '是' : '否'}]: "${decision.operation.oldText}" → "${decision.operation.newText ?? '(删除)'}"`);
});

// 剧本模式：决议自动执行
coordinator.on('awaitingExecution', async ({ decision }) => {
  console.log(`   ⏳ 决议 ${decision.id} 待执行，自动执行…`);
  await coordinator.executeDecision(decision.id);
});

// 剧本模式：高风险确认 — HIGH 人工确认，CRITICAL 在 v0.1.0 中被守卫硬拦截（不会走到这一步）
coordinator.on('confirmRequested', ({ decision, reason, resolve }) => {
  console.log(`   ⚠️  守卫要求确认 [${decision.isHighRisk ? '高风险' : '守卫触发'}]: ${reason}`);
  console.log(`       "${decision.operation.oldText}" → "${decision.operation.newText ?? '(删除)'}"`);
  console.log('       👤 人工确认：同意执行');
  resolve(true);
});

coordinator.on('editExecuted', ({ result }) => {
  console.log(result.success
    ? `   💾 已写盘${result.verified ? '（回读验证通过）' : ''}`
    : `   ❌ 修改失败: ${result.error}`);
});

coordinator.on('objectionRaised', ({ topic }) => {
  console.log(`   🚫 议题进入冲突状态: ${topic.title}`);
});

// ── 剧本 ──────────────────────────────────────────────────────────────────
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function say(speaker, text) {
  console.log(`\n🎤 [${speaker}] ${text}`);
  await coordinator.processUtterance(makeUtterance(speaker, text));
  printLastClassification(coordinator);
  await sleep(300); // 给异步事件（决议确认/守卫/执行）留出处理时间
}

async function main() {
  console.log('╔══════════════════════════════════════════════╗');
  console.log('║   VoiceWordReviewAgent 剧本演示（自动跑全程） ║');
  console.log('╚══════════════════════════════════════════════╝');
  console.log(`  文档: ${WORK}\n`);
  printDocument(transport);

  await coordinator.startMeeting('剧本演示评审会', WORK);

  console.log('━━ 场景 1：LOW 风险修改（普通措辞） ━━');
  await say('专家A', '把"升级改造"改成"提质升级"');
  await say('专家B', '同意');

  console.log('\n━━ 场景 2：MEDIUM 风险（百分比数据） ━━');
  await say('专家A', '把"99.9%"改成"99.95%"');
  await say('组长', '可以');

  console.log('\n━━ 场景 3：HIGH 风险（经费金额） ━━');
  await say('专家B', '把"120万元"改成"150万元"');
  await say('组长', '同意');

  console.log('\n━━ 场景 4：CRITICAL 风险（验收结论，守卫硬拦截） ━━');
  await say('专家A', '把"建议通过"改成"同意通过验收"');
  await say('组长', '就这么定');

  console.log('\n━━ 场景 5：反对意见 → 冲突 ━━');
  await say('专家B', '把"六个月"改成"三个月"');
  await say('专家A', '不行，工期太短');
  await say('组长', '就按六个月为准');

  console.log('\n━━ 场景 6：朗读回听 ━━');
  await say('秘书', '把最终稿念一遍');
  await sleep(1500); // 等朗读完成

  const s = await coordinator.endMeeting();
  console.log('\n═══════ 会议总结 ═══════');
  console.log(`  发言数: ${s.utteranceCount} | 议题数: ${coordinator.getTopics().length} | 实际修改: ${s.appliedEditsCount}`);

  const ds = coordinator.getDecisions();
  console.log('\n  决议列表:');
  for (const d of ds) {
    console.log(`    ${d.id} [${d.executionStatus}] 高风险:${d.isHighRisk ? '是' : '否'}  "${d.operation.oldText}" → "${d.operation.newText ?? '(删除)'}"`);
  }

  printDocument(transport);
  console.log('演示结束。上面就是修改后的真实文件内容。\n');
}

main().catch((err) => {
  console.error('出错:', err);
  process.exit(1);
});
