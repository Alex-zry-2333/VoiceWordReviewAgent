/**
 * 会议协调器集成测试
 * 
 * 模拟完整的评审会议场景：
 * 专家提出修改建议 → 讨论 → 共识 → 确认 → 执行 → 朗读 → 打断 → 再次修改
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { MeetingCoordinator, RuleBasedClassifier } from '../src/meeting/coordinator.js';
import { WordAdapter, MockOfficeTransport } from '../src/editor/word-adapter.js';
import {
  DocumentReader,
  MockTtsEngine,
  VadInterruptionDetector,
  ReaderState,
} from '../src/reader/document-reader.js';
import { Utterance, UtteranceType, SpeakerRole, AuditEventType } from '../src/types/index.js';

const SAMPLE_DOC = `项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容。
二、系统主要技术指标达到国际领先水平。
三、专家组一致认为项目成果优秀。
四、建议进一步开展系统长期运行稳定性验证。`;

function makeUtterance(
  text: string,
  speakerId: string,
  type: UtteranceType = UtteranceType.UNKNOWN,
  confidence: number = 0.95,
): Utterance {
  return {
    id: `U-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    timestamp: new Date().toISOString(),
    speakerId,
    speakerRole: SpeakerRole.EXPERT,
    text,
    type,
    confidence,
    isFinal: true,
    isOverlapping: false,
  };
}

describe('MeetingCoordinator Integration', () => {
  let coordinator: MeetingCoordinator;
  let wordAdapter: WordAdapter;
  let transport: MockOfficeTransport;
  let reader: DocumentReader;
  let ttsEngine: MockTtsEngine;

  beforeEach(async () => {
    transport = new MockOfficeTransport(SAMPLE_DOC);
    wordAdapter = new WordAdapter(transport);

    const mockProvider = {
      getText: async () => transport.getDocumentText(),
      getParagraph: async (i: number) => transport.getDocumentText().split('\n')[i] ?? '',
      getParagraphCount: async () => transport.getDocumentText().split('\n').length,
      getAllParagraphs: async () => transport.getDocumentText().split('\n'),
    };

    ttsEngine = new MockTtsEngine();
    reader = new DocumentReader(mockProvider);
    reader.setTtsEngine(ttsEngine);
    reader.setInterruptionDetector(new VadInterruptionDetector(0.7));

    coordinator = new MeetingCoordinator({
      classifier: new RuleBasedClassifier(),
      wordAdapter,
      reader,
    });

    await coordinator.startMeeting('测试评审会', '/test/document.docx');
  });

  it('should process full meeting flow: proposal → agreement → confirm → execute', async () => {
    // 1. 专家提出修改建议
    await coordinator.processUtterance(
      makeUtterance('把"国际领先水平"改成"满足任务书要求"', 'expert_01'),
    );

    let topics = coordinator.getTopics();
    expect(topics.length).toBe(1);
    expect(topics[0].title).toContain('国际领先水平');

    // 2. 另一位专家同意
    await coordinator.processUtterance(
      makeUtterance('同意，可以这么改', 'expert_02'),
    );

    // 3. 组长确认
    await coordinator.processUtterance(
      makeUtterance('就按这个意见修改', 'chair_01'),
    );

    // 检查决议是否创建
    const decisions = coordinator.getDecisions();
    expect(decisions.length).toBe(1);

    // 4. 手动执行（editMode 默认 manual）
    const result = await coordinator.executeDecision(decisions[0].id);
    expect(result.success).toBe(true);

    // 验证文档已修改
    const newText = transport.getDocumentText();
    expect(newText).toContain('满足任务书要求');
    expect(newText).not.toContain('国际领先水平');
  });

  it('should handle objection and chair verdict', async () => {
    // 自动确认高风险编辑（"良好" 可能触发质量评价高风险模式）
    coordinator.on('confirmRequested', (data: any) => data.resolve(true));

    // 1. 提出建议
    await coordinator.processUtterance(
      makeUtterance('把"优秀"改成"良好"', 'expert_01'),
    );

    // 2. 另一位专家反对
    await coordinator.processUtterance(
      makeUtterance('我不同意，应该保留"优秀"', 'expert_02'),
    );

    let topics = coordinator.getTopics();
    expect(topics[0].status).toBe('CONFLICTED');
    expect(topics[0].objections.length).toBe(1);

    // 3. 组长裁决
    await coordinator.processUtterance(
      makeUtterance('少数服从多数，改成良好', 'chair_01'),
    );

    topics = coordinator.getTopics();
    expect(topics[0].status).toBe('CONFIRMED');

    // 执行修改
    const decisions = coordinator.getDecisions();
    const result = await coordinator.executeDecision(decisions[0].id);
    expect(result.success).toBe(true);

    const text = transport.getDocumentText();
    expect(text).toContain('良好');
  });

  it('should handle read aloud instruction', async () => {
    const stateChanges: string[] = [];
    reader.on('stateChanged', (state: string) => stateChanges.push(state));

    await coordinator.processUtterance(
      makeUtterance('把现在的意见念一遍', 'chair_01'),
    );

    // reader.start() 是异步的，等待朗读启动
    await new Promise((r) => setTimeout(r, 200));

    expect(ttsEngine.getSpeakLog().length).toBeGreaterThan(0);
    expect(stateChanges).toContain('reading');
  });

  it('should handle interruption during reading', async () => {
    // 开始朗读
    await coordinator.processUtterance(
      makeUtterance('念一遍', 'chair_01'),
    );

    expect(reader.getState()).toBe(ReaderState.READING);

    // 打断
    await coordinator.processUtterance(
      makeUtterance('等一下', 'expert_01'),
    );

    expect(reader.getState()).toBe(ReaderState.PAUSED);
  });

  it('should generate audit log', async () => {
    await coordinator.processUtterance(
      makeUtterance('把"国际领先"改成"国内先进"', 'expert_01'),
    );

    const auditLog = coordinator.getAuditLog();
    expect(auditLog.length).toBeGreaterThan(0);

    const eventTypes = auditLog.map((e) => e.eventType);
    expect(eventTypes).toContain(AuditEventType.MEETING_STARTED);
    expect(eventTypes).toContain(AuditEventType.UTTERANCE_RECEIVED);
    expect(eventTypes).toContain(AuditEventType.UTTERANCE_CLASSIFIED);
  });

  it('should skip low confidence utterances', async () => {
    await coordinator.processUtterance(
      makeUtterance('把"优秀"改成"良好"', 'expert_01', UtteranceType.UNKNOWN, 0.3),
    );

    expect(coordinator.getTopics().length).toBe(0);
  });

  it('should handle delete suggestion', async () => {
    coordinator.on('confirmRequested', (data: any) => data.resolve(true));

    await coordinator.processUtterance(
      makeUtterance('把"国际领先水平"去掉', 'expert_01'),
    );

    await coordinator.processUtterance(
      makeUtterance('同意', 'expert_02'),
    );

    await coordinator.processUtterance(
      makeUtterance('可以，删了', 'chair_01'),
    );

    const decisions = coordinator.getDecisions();
    expect(decisions.length).toBe(1);

    const result = await coordinator.executeDecision(decisions[0].id);
    expect(result.success).toBe(true);

    const text = transport.getDocumentText();
    expect(text).not.toContain('国际领先水平');
  });

  it('should track multiple topics independently', async () => {
    // 议题 1
    await coordinator.processUtterance(
      makeUtterance('把"国际领先水平"改成"满足任务书要求"', 'expert_01'),
    );

    // 议题 2
    await coordinator.processUtterance(
      makeUtterance('在"稳定性验证"后面增加"及业务适用性测试"', 'expert_02'),
    );

    const topics = coordinator.getTopics();
    expect(topics.length).toBe(2);
  });
});

describe('RuleBasedClassifier', () => {
  const classifier = new RuleBasedClassifier();

  it('should classify agreement', async () => {
    const result = await classifier.classify(
      makeUtterance('同意', 'e01'),
      { currentTopics: [], recentUtterances: [], speakers: new Map(), documentContent: '' },
    );
    expect(result.type).toBe(UtteranceType.AGREEMENT);
  });

  it('should classify read aloud', async () => {
    const result = await classifier.classify(
      makeUtterance('念一遍', 'e01'),
      { currentTopics: [], recentUtterances: [], speakers: new Map(), documentContent: '' },
    );
    expect(result.type).toBe(UtteranceType.READ_ALOUD);
  });

  it('should classify interruption', async () => {
    const result = await classifier.classify(
      makeUtterance('等一下', 'e01'),
      { currentTopics: [], recentUtterances: [], speakers: new Map(), documentContent: '' },
    );
    expect(result.type).toBe(UtteranceType.INTERRUPTION);
  });

  it('should classify proposal with target', async () => {
    const result = await classifier.classify(
      makeUtterance('把"国际领先水平"改成"满足任务书要求"', 'e01'),
      { currentTopics: [], recentUtterances: [], speakers: new Map(), documentContent: '' },
    );
    expect(result.type).toBe(UtteranceType.PROPOSAL);
    expect(result.classificationScore).toBeGreaterThan(0.5);
  });

  it('should classify objection', async () => {
    const result = await classifier.classify(
      makeUtterance('不同意这样改', 'e01'),
      { currentTopics: [], recentUtterances: [], speakers: new Map(), documentContent: '' },
    );
    expect(result.type).toBe(UtteranceType.OBJECTION);
  });
});
