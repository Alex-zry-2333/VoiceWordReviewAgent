/**
 * 公共装配 — 把协调器、真实文件传输层、朗读器、TTS 引擎接起来
 */
import { MeetingCoordinator } from '../dist/meeting/coordinator.js';
import { WordAdapter } from '../dist/editor/word-adapter.js';
import { DocumentReader } from '../dist/reader/document-reader.js';
import { UtteranceType, SpeakerRole } from '../dist/types/index.js';
import { FileTransport } from './file-transport.mjs';
import { WinTtsEngine, ConsoleTtsEngine } from './tts-engines.mjs';

export const SPEAKERS = {
  '组长': { id: 'chair', role: SpeakerRole.CHAIRPERSON },
  '专家A': { id: 'expert-a', role: SpeakerRole.EXPERT },
  '专家B': { id: 'expert-b', role: SpeakerRole.EXPERT },
  '秘书': { id: 'secretary', role: SpeakerRole.SECRETARY },
};

let utteranceSeq = 0;

export function makeUtterance(speakerName, text) {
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

/**
 * @param {string} docPath 真实文档路径（txt）
 * @param {{ realTts?: boolean }} options realTts=true 用 Windows 系统语音真实发声
 */
export function createSystem(docPath, { realTts = false } = {}) {
  const transport = new FileTransport(docPath);
  const adapter = new WordAdapter(transport);

  const docProvider = {
    getText: () => adapter.getText(),
    getParagraph: async (i) => (await adapter.getStructure()).paragraphs[i]?.text ?? '',
    getParagraphCount: async () => (await adapter.getStructure()).totalCount,
    getAllParagraphs: async () => (await adapter.getStructure()).paragraphs.map((p) => p.text),
  };

  const reader = new DocumentReader(docProvider, { paragraphPauseMs: 300, syncWordView: false });
  reader.setTtsEngine(realTts ? new WinTtsEngine() : new ConsoleTtsEngine());

  const coordinator = new MeetingCoordinator({ wordAdapter: adapter, reader });

  return { coordinator, transport, adapter, reader };
}

/** 打印最近一次语义分类的审计记录 */
export function printLastClassification(coordinator) {
  const log = coordinator.getAuditLog();
  const last = [...log].reverse().find((e) => String(e.eventType).includes('classified'));
  if (last) {
    const p = last.payload;
    console.log(`   🧠 语义分类: ${p.classifiedType} (置信度 ${p.score})` +
      (p.extractedTarget ? ` | 目标: ${p.extractedTarget}` : ''));
  }
}

/** 打印当前文档 */
export function printDocument(transport) {
  console.log('\n─────── 当前文档内容 ───────');
  transport._read().split('\n').forEach((line, i) => {
    if (line.trim()) console.log(`  ${String(i + 1).padStart(2)} | ${line}`);
  });
  console.log('────────────────────────────\n');
}
