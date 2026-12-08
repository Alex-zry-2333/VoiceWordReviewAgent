/**
 * 会议协调器 — 串起所有模块的核心引擎
 * 
 * 职责：
 * 1. 接收 ASR 转写文本，驱动语义分类
 * 2. 协调议题管理、决议管理、编辑守卫
 * 3. 管理朗读模块的启停和打断
 * 4. 维护会议会话状态
 * 
 * @module meeting/coordinator
 */

import { EventEmitter } from 'events';
import {
  MeetingSession,
  MeetingStatus,
  MeetingConfig,
  DEFAULT_CONFIG,
  Utterance,
  UtteranceType,
  Speaker,
  SpeakerRole,
  Topic,
  Proposal,
  Decision,
  EditOperation,
  EditOperationType,
  EditTarget,
  ExecutionResult,
  ExecutionStatus,
  RiskLevel,
  AuditEntry,
  AuditEventType,
  MeetingEvent,
} from '../types/index.js';
import { TopicManager, TopicStateMachine } from './state-machine.js';
import { DecisionManager, ProposalManager, DecisionManagerCallbacks } from './decision-manager.js';
import { EditGuard, GuardCheckInput, GuardCheckOutput } from '../guard/edit-guard.js';
import { WordAdapter } from '../editor/word-adapter.js';
import { DocumentReader, ReaderState } from '../reader/document-reader.js';

// ============================================================================
// ASR 输出 → 语义分类
// ============================================================================

/** 语义分类器接口 */
export interface SemanticClassifier {
  classify(utterance: Utterance, context: ClassificationContext): Promise<ClassifiedUtterance>;
}

export interface ClassificationContext {
  currentTopics: Topic[];
  recentUtterances: Utterance[];
  speakers: Map<string, Speaker>;
  documentContent: string;
}

export interface ClassifiedUtterance extends Utterance {
  /** 提取的目标文本 */
  extractedTarget?: string;
  /** 提取的修改建议 */
  extractedSuggestion?: string;
  /** 引用的段落 */
  referencedParagraph?: number;
  /** 置信度评分 */
  classificationScore: number;
}

/** 基于规则的快速分类器（不依赖 LLM） */
export class RuleBasedClassifier implements SemanticClassifier {
  private keywords: Map<UtteranceType, RegExp[]> = new Map([
    [UtteranceType.AGREEMENT, [
      /^(好的?|可以|同意|就这么[定办]|行|没问题|赞成|支持)/,
      /我(觉得|认为|看)(可以|行|没问题)/,
      /就这样(吧|定)/,
    ]],
    [UtteranceType.OBJECTION, [
      /^(不行|不同意|反对|不能这样|不妥|我不同意)/,
      /我(觉得|认为)(不|不能|应该)/,
      /这样(不妥|不合适|不行)/,
    ]],
    [UtteranceType.VERDICT, [
      /^( majority|少数服从多数|就按|以.*为准)/,
      /(组长|主任|主席)(说|认为|决定|意见)/,
      /(最后|最终)(决定|意见|按)/,
    ]],
    [UtteranceType.INTERRUPTION, [
      /^(等一下|停|等等|稍等|打住|暂停)/,
      /(先|别)(说|念|改)/,
    ]],
    [UtteranceType.READ_ALOUD, [
      /(念|读)(一遍|一下|出来)/,
      /(从头|重新|再)(念|读)/,
      /(朗读|宣读)/,
      /从(第|这)(一|二|三|四|五|这条|段)(开始|念|读)/,
    ]],
    [UtteranceType.REFERENCE, [
      /(第[一二三四五六七八九十\d]+条)/,
      /(刚才|之前|上面|下面)(那句|那个|这条|这段)/,
    ]],
  ]);

  async classify(
    utterance: Utterance,
    context: ClassificationContext,
  ): Promise<ClassifiedUtterance> {
    const text = utterance.text.trim();

    // 修改建议优先于 REFERENCE，但必须有明确修改目标 — 
    // "把第二条改成X" 是提案；"同意，可以这么改" 只是含"改"字的附议
    const hasEditKeywords = /(改|修改|删除|去掉|换成|增加|添加|调整为|改为)/.test(text);
    const hasTarget = /(第[一二三四五六七八九十\d]+条|这段|这句|这个|那条)/.test(text);

    if (hasEditKeywords && hasTarget) {
      return {
        ...utterance,
        type: UtteranceType.PROPOSAL,
        classificationScore: 0.85,
        extractedTarget: this.extractTarget(text),
        extractedSuggestion: this.extractSuggestion(text),
      };
    }

    // 按优先级匹配关键词
    for (const [type, patterns] of this.keywords) {
      for (const pattern of patterns) {
        if (pattern.test(text)) {
          return {
            ...utterance,
            type,
            classificationScore: 0.8,
          };
        }
      }
    }

    // 无明确目标但含修改动词 → 仍是提案（如 "把升级改造改成提质升级"）
    if (hasEditKeywords) {
      return {
        ...utterance,
        type: UtteranceType.PROPOSAL,
        classificationScore: 0.7,
        extractedSuggestion: this.extractSuggestion(text),
      };
    }

    // 低置信度 → 未分类
    return {
      ...utterance,
      type: utterance.type === UtteranceType.UNKNOWN ? UtteranceType.IRRELEVANT : utterance.type,
      classificationScore: 0.3,
    };
  }

  private extractTarget(text: string): string | undefined {
    const match = text.match(/第[一二三四五六七八九十\d]+条/);
    return match?.[0];
  }

  private extractSuggestion(text: string): string | undefined {
    // 提取 "把 X 改成 Y" 中的 X 和 Y
    const match = text.match(/把?[「"'](.+?)[」"']\s*(改成|改为|换成|替换成)\s*[「"'](.+?)[」"']/);
    if (match) {
      return JSON.stringify({ old: match[1], new: match[3] });
    }
    return undefined;
  }
}

// ============================================================================
// 会议协调器
// ============================================================================

export interface CoordinatorConfig {
  meetingConfig?: Partial<MeetingConfig>;
  classifier?: SemanticClassifier;
  wordAdapter?: WordAdapter;
  reader?: DocumentReader;
}

export class MeetingCoordinator extends EventEmitter {
  // 核心状态
  private session: MeetingSession | null = null;
  private config: MeetingConfig;
  private status: MeetingStatus = MeetingStatus.IDLE;

  // 模块
  private topicManager: TopicManager;
  private proposalManager: ProposalManager;
  private decisionManager: DecisionManager;
  private editGuard: EditGuard;
  private classifier: SemanticClassifier;
  private wordAdapter: WordAdapter | null = null;
  private reader: DocumentReader | null = null;

  // 上下文
  private utteranceHistory: Utterance[] = [];
  private speakers: Map<string, Speaker> = new Map();
  private auditLog: AuditEntry[] = [];
  private auditSeq: number = 0;

  constructor(coordConfig: CoordinatorConfig = {}) {
    super();
    this.config = { ...DEFAULT_CONFIG, ...coordConfig.meetingConfig };
    this.classifier = coordConfig.classifier ?? new RuleBasedClassifier();
    this.wordAdapter = coordConfig.wordAdapter ?? null;
    this.reader = coordConfig.reader ?? null;

    // 初始化模块
    const callbacks: DecisionManagerCallbacks = {
      onAudit: (entry) => this.addAudit(entry),
      onGuardCheck: async (decision) => this.runGuardCheck(decision),
      onExecute: async (decision) => this.executeEdit(decision),
      onConfirmRequest: async (decision, reason) => this.requestHumanConfirm(decision, reason),
    };

    this.topicManager = new TopicManager({ onAudit: (e) => this.addAudit(e) });
    this.proposalManager = new ProposalManager(callbacks);
    this.decisionManager = new DecisionManager(callbacks);
    this.editGuard = new EditGuard({
      readDocument: async () => this.wordAdapter?.getText() ?? '',
      onAudit: (event, payload) => this.addAudit({
        eventType: AuditEventType.GUARD_CHECK_PASSED,
        payload,
        actor: 'system',
      }),
    });
  }

  // ============================================================================
  // 会议生命周期
  // ============================================================================

  /** 开始会议 */
  async startMeeting(title: string, documentPath: string): Promise<MeetingSession> {
    if (this.status !== MeetingStatus.IDLE && this.status !== MeetingStatus.ENDED) {
      throw new Error(`Cannot start meeting in status: ${this.status}`);
    }

    const id = `M-${Date.now()}`;
    const now = new Date().toISOString();

    this.session = {
      id,
      title,
      startedAt: now,
      documentPath,
      speakers: new Map(),
      topics: new Map(),
      utteranceCount: 0,
      appliedEditsCount: 0,
      status: MeetingStatus.LISTENING,
      config: { ...this.config },
    };

    this.status = MeetingStatus.LISTENING;
    this.utteranceHistory = [];
    this.speakers.clear();
    this.auditLog = [];

    // 连接 Word
    if (this.wordAdapter) {
      await this.wordAdapter.connect(documentPath);
      await this.wordAdapter.setTrackRevisions(this.config.trackRevisions);
    }

    this.addAudit({
      eventType: AuditEventType.MEETING_STARTED,
      payload: { title, documentPath },
      actor: 'human',
    });

    this.emit('meetingStarted', this.session);
    return this.session;
  }

  /** 结束会议 */
  async endMeeting(): Promise<MeetingSession> {
    if (!this.session) throw new Error('No active meeting');

    // 停止朗读
    this.reader?.stop();

    // 停止监听
    this.status = MeetingStatus.ENDED;
    this.session.status = MeetingStatus.ENDED;
    this.session.endedAt = new Date().toISOString();

    this.addAudit({
      eventType: AuditEventType.MEETING_ENDED,
      payload: {
        duration: this.session.endedAt,
        utteranceCount: this.utteranceCount,
        appliedEdits: this.session.appliedEditsCount,
        topicsCount: this.topicManager.getAllTopics().length,
      },
      actor: 'human',
    });

    this.emit('meetingEnded', this.session);
    return this.session;
  }

  // ============================================================================
  // 核心处理流程：接收发言
  // ============================================================================

  /**
   * 处理新发言（ASR 转写结果入口）
   * 
   * 这是系统的核心入口，每段转写文本都经过以下管线：
   * 1. 更新说话人信息
   * 2. 语义分类
   * 3. 路由到对应处理器
   * 4. 触发相应动作
   */
  async processUtterance(utterance: Utterance): Promise<void> {
    if (!this.session) throw new Error('No active meeting');

    this.utteranceHistory.push(utterance);
    this.session.utteranceCount++;

    this.addAudit({
      eventType: AuditEventType.UTTERANCE_RECEIVED,
      relatedId: utterance.id,
      payload: {
        speakerId: utterance.speakerId,
        text: utterance.text,
        confidence: utterance.confidence,
      },
      actor: 'system',
    });

    // 低置信度发言不处理
    if (utterance.confidence < this.config.confidenceThreshold) {
      return;
    }

    // 注册/更新说话人
    if (!this.speakers.has(utterance.speakerId)) {
      this.speakers.set(utterance.speakerId, {
        id: utterance.speakerId,
        name: utterance.speakerId,
        role: utterance.speakerRole,
        utteranceCount: 1,
        firstSeen: utterance.timestamp,
        lastSeen: utterance.timestamp,
      });
    } else {
      const sp = this.speakers.get(utterance.speakerId)!;
      sp.lastSeen = utterance.timestamp;
      sp.utteranceCount++;
    }

    // 语义分类
    const classified = await this.classifier.classify(utterance, {
      currentTopics: this.topicManager.getAllTopics(),
      recentUtterances: this.utteranceHistory.slice(-10),
      speakers: this.speakers,
      documentContent: await this.wordAdapter?.getText() ?? '',
    });

    this.addAudit({
      eventType: AuditEventType.UTTERANCE_CLASSIFIED,
      relatedId: utterance.id,
      payload: {
        originalType: utterance.type,
        classifiedType: classified.type,
        score: classified.classificationScore,
        extractedTarget: classified.extractedTarget,
        extractedSuggestion: classified.extractedSuggestion,
      },
      actor: 'ai',
    });

    // 路由处理
    await this.routeUtterance(classified);
  }

  /** 根据发言类型路由到处理器 */
  private async routeUtterance(utterance: ClassifiedUtterance): Promise<void> {
    switch (utterance.type) {
      case UtteranceType.PROPOSAL:
        await this.handleProposal(utterance);
        break;

      case UtteranceType.AGREEMENT:
        await this.handleAgreement(utterance);
        break;

      case UtteranceType.OBJECTION:
        await this.handleObjection(utterance);
        break;

      case UtteranceType.VERDICT:
        await this.handleVerdict(utterance);
        break;

      case UtteranceType.READ_ALOUD:
        await this.handleReadAloud(utterance);
        break;

      case UtteranceType.INTERRUPTION:
        await this.handleInterruption(utterance);
        break;

      case UtteranceType.IRRELEVANT:
      default:
        // 闲聊/无关发言，仅记录
        break;
    }
  }

  // ============================================================================
  // 发言处理器
  // ============================================================================

  /** 处理修改建议 */
  private async handleProposal(u: ClassifiedUtterance): Promise<void> {
    // 提取修改内容
    const suggestion = this.parseSuggestion(u);
    if (!suggestion) return;

    // 查找或创建议题
    let topic = this.findRelatedTopic(u, suggestion);
    if (!topic) {
      topic = this.topicManager.createTopic(
        suggestion.target ?? u.extractedTarget ?? u.text.slice(0, 30),
        undefined,
        u,
      );
      this.topicManager.transitionTopic(topic.id, 'discussion_started');
    }

    // 创建或更新提案
    const existingProposal = topic.activeProposalId
      ? this.proposalManager.get(topic.activeProposalId)
      : null;

    if (existingProposal && existingProposal.status === 'active') {
      // 更新现有提案
      this.proposalManager.update(existingProposal.id, {
        newText: suggestion.newText ?? existingProposal.newText,
      });
      this.proposalManager.addSupport(existingProposal.id, u.speakerId);
    } else {
      // 创建新提案
      const target: EditTarget = {
        searchText: suggestion.oldText,
      };

      const proposal = this.proposalManager.create(
        topic.id,
        suggestion.operation,
        target,
        suggestion.oldText,
        suggestion.newText,
        u.speakerId,
        [u.id],
      );

      this.topicManager.linkProposal(topic.id, proposal.id);
    }

    this.topicManager.linkUtterance(topic.id, u.id);

    this.emit('proposalReceived', {
      topic,
      utterance: u,
      suggestion,
    });
  }

  /** 处理同意 */
  private async handleAgreement(u: ClassifiedUtterance): Promise<void> {
    // 找到最近的活跃议题
    const activeTopics = this.topicManager.getTopicsByStatus('DISCUSSING' as Topic['status']);
    if (activeTopics.length === 0) return;

    // 取最近更新的议题
    const topic = activeTopics.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];

    if (topic.activeProposalId) {
      this.proposalManager.addSupport(topic.activeProposalId, u.speakerId);
      this.topicManager.linkUtterance(topic.id, u.id);

      // 检查共识
      const consensus = this.proposalManager.checkConsensus(
        topic.activeProposalId,
        new Map(Array.from(this.speakers.entries()).map(([k, v]) => [k, v.role])),
      );

      if (consensus.reached) {
        await this.confirmTopic(topic, u.speakerId);
      }
    }
  }

  /** 处理反对 */
  private async handleObjection(u: ClassifiedUtterance): Promise<void> {
    const activeTopics = this.topicManager.getTopicsByStatus('DISCUSSING' as Topic['status']);
    if (activeTopics.length === 0) return;

    const topic = activeTopics.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];

    this.topicManager.addObjection(topic.id, {
      id: `OBJ-${Date.now()}`,
      raisedBy: u.speakerId,
      reason: u.text,
      raisedAt: u.timestamp,
      resolved: false,
    });

    this.topicManager.linkUtterance(topic.id, u.id);

    this.emit('objectionRaised', { topic, utterance: u });
  }

  /** 处理裁决（组长意见） */
  private async handleVerdict(u: ClassifiedUtterance): Promise<void> {
    // 找到冲突中的议题
    const conflicted = this.topicManager.getTopicsByStatus('CONFLICTED' as Topic['status']);
    if (conflicted.length === 0) return;

    const topic = conflicted.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];

    // 组长的裁决即共识
    if (topic.activeProposalId) {
      this.proposalManager.addSupport(topic.activeProposalId, u.speakerId);
      await this.confirmTopic(topic, u.speakerId);
    }

    this.topicManager.linkUtterance(topic.id, u.id);
  }

  /** 处理朗读指令 */
  private async handleReadAloud(u: ClassifiedUtterance): Promise<void> {
    if (!this.reader) return;

    const readerState = this.reader.getState();

    if (readerState === ReaderState.READING) {
      // 已在朗读 → 可能是"重新念"或"从头念"
      const fromStart = /从头|重新|开始/.test(u.text);
      if (fromStart) {
        this.reader.stop();
        this.reader.start(0).catch(() => {});
      }
      return;
    }

    if (readerState === ReaderState.PAUSED || readerState === ReaderState.INTERRUPTED) {
      this.reader.resume();
      return;
    }

    // 检查是否指定了起始段落
    const paragraphMatch = u.text.match(/从第([一二三四五六七八九十\d]+)(条|段)/);
    let fromParagraph = 0;
    if (paragraphMatch) {
      fromParagraph = this.chineseNumberToInt(paragraphMatch[1]) - 1;
    }

    // 不阻塞 — 朗读在后台进行，打断/后续发言异步处理
    this.reader.start(fromParagraph).catch((err) => {
      this.addAudit({
        eventType: AuditEventType.ERROR_OCCURRED,
        payload: { error: `Reader failed: ${err}` },
        actor: 'system',
      });
    });
    this.status = MeetingStatus.READING;

    this.addAudit({
      eventType: AuditEventType.READ_STARTED,
      payload: { fromParagraph, utterance: u.text },
      actor: 'human',
    });
  }

  /** 处理打断 */
  private async handleInterruption(u: ClassifiedUtterance): Promise<void> {
    if (this.reader && this.reader.getState() === ReaderState.READING) {
      // 打断朗读
      this.reader.pause();
      this.status = MeetingStatus.LISTENING;

      this.addAudit({
        eventType: AuditEventType.READ_INTERRUPTED,
        payload: { by: u.speakerId, text: u.text },
        actor: 'human',
      });

      // 打断后可能跟着新的修改建议，已在后续发言中处理
    }
  }

  // ============================================================================
  // 决议确认与执行
  // ============================================================================

  /** 确认议题并创建决议 */
  private async confirmTopic(topic: Topic, confirmedBy: string): Promise<void> {
    if (!topic.activeProposalId) return;

    // 状态转换：→ CONFIRMED
    this.topicManager.transitionTopic(topic.id, 'chair_verdict');

    // 提案通过
    this.proposalManager.approve(topic.activeProposalId);

    // 创建决议
    const proposal = this.proposalManager.get(topic.activeProposalId)!;
    const decision = await this.decisionManager.createFromProposal(
      proposal,
      topic,
      confirmedBy,
    );

    this.topicManager.bindDecision(topic.id, decision);

    this.emit('decisionConfirmed', { topic, decision });

    // 根据配置决定是否自动执行
    const shouldAutoExecute =
      this.config.editMode === 'auto' ||
      (this.config.editMode === 'semi_auto' &&
       proposal.riskLevel === RiskLevel.LOW &&
       this.config.autoExecuteLowRisk);

    if (shouldAutoExecute) {
      await this.executeDecision(decision.id);
    } else {
      // 等待人工触发执行
      this.emit('awaitingExecution', { topic, decision });
    }
  }

  /** 执行决议（由人工触发或自动） */
  async executeDecision(decisionId: string): Promise<ExecutionResult> {
    const result = await this.decisionManager.execute(decisionId);

    if (result.success) {
      // 更新议题状态
      const decision = this.decisionManager.getDecision(decisionId);
      if (decision) {
        this.topicManager.transitionTopic(decision.topicId, 'edit_success');
        if (result.verified) {
          this.topicManager.transitionTopic(decision.topicId, 'readback_verified');
        }
        if (this.session) {
          this.session.appliedEditsCount++;
        }
      }
    } else {
      const decision = this.decisionManager.getDecision(decisionId);
      if (decision) {
        this.topicManager.transitionTopic(decision.topicId, 'edit_failed');
      }
    }

    this.emit('editExecuted', { decisionId, result });
    return result;
  }

  // ============================================================================
  // 回调实现
  // ============================================================================

  /** 运行守卫检查 */
  private async runGuardCheck(decision: Decision): Promise<GuardCheckOutput> {
    const input: GuardCheckInput = { operation: decision.operation, decision };
    return this.editGuard.check(input);
  }

  /** 执行编辑 */
  private async executeEdit(decision: Decision): Promise<ExecutionResult> {
    if (!this.wordAdapter) {
      return {
        success: false,
        verified: false,
        error: 'Word adapter not connected',
        errorCode: 'NO_ADAPTER',
      };
    }

    const result = await this.wordAdapter.executeEdit(decision.operation);

    if (result.success) {
      const verified = await this.wordAdapter.verifyEdit(decision.operation);
      result.verified = verified;
    }

    return result;
  }

  /** 请求人工确认 */
  private async requestHumanConfirm(decision: Decision, reason: string): Promise<boolean> {
    return new Promise((resolve) => {
      this.emit('confirmRequested', { decision, reason, resolve });
      // 如果 30 秒内无人响应，默认拒绝
      setTimeout(() => resolve(false), 30000);
    });
  }

  // ============================================================================
  // 工具方法
  // ============================================================================

  /** 解析修改建议 */
  private parseSuggestion(u: ClassifiedUtterance): {
    target?: string;
    operation: EditOperationType;
    oldText: string;
    newText?: string;
  } | null {
    const text = u.text;
    // 支持中文弯引号 ""、直角引号「」、直引号"'
    const Q = '[\u201C\u201D\u300C\u300D"\']';

    // 模式 1: 把 X 改成 Y（支持 "X"改成"Y"、「X」改成「Y」等变体）
    let match = text.match(new RegExp(`把?${Q}(.+?)${Q}\\s*(?:改成|改为|换成|替换成)\\s*${Q}(.+?)${Q}`));
    if (match) {
      return {
        operation: EditOperationType.REPLACE,
        oldText: match[1],
        newText: match[2],
        target: match[1],
      };
    }

    // 模式 2: 把 X 去掉/删掉
    match = text.match(new RegExp(`把?${Q}(.+?)${Q}\\s*(?:去掉|删掉|删除)`));
    if (match) {
      return {
        operation: EditOperationType.DELETE,
        oldText: match[1],
        target: match[1],
      };
    }

    // 模式 3: 在 X 后面增加 Y
    match = text.match(new RegExp(`在${Q}(.+?)${Q}\\s*后面?\\s*(?:增加|添加|插入)\\s*${Q}(.+?)${Q}`));
    if (match) {
      return {
        operation: EditOperationType.INSERT,
        oldText: match[1],
        newText: match[2],
        target: match[1],
      };
    }

    // 模式 4: 不用引号的口语变体 — "把X改成Y"（无引号）
    match = text.match(/把(.+?)(?:改成|改为|换成)(.+?)(?:$|，|。)/);
    if (match && match[1].length >= 2 && match[2].length >= 2) {
      return {
        operation: EditOperationType.REPLACE,
        oldText: match[1].trim(),
        newText: match[2].trim(),
        target: match[1].trim(),
      };
    }

    // 模式 5: 使用提取的 suggestion JSON
    if (u.extractedSuggestion) {
      try {
        const parsed = JSON.parse(u.extractedSuggestion);
        return {
          operation: EditOperationType.REPLACE,
          oldText: parsed.old,
          newText: parsed.new,
          target: parsed.old,
        };
      } catch {
        // ignore
      }
    }

    return null;
  }

  /** 查找关联议题 — 仅在修改目标与已有议题匹配时复用 */
  private findRelatedTopic(u: ClassifiedUtterance, suggestion?: { target?: string }): Topic | null {
    // 按目标文本匹配已有议题标题
    const topics = this.topicManager.getAllTopics();
    const target = suggestion?.target ?? u.extractedTarget;

    if (target) {
      const match = topics.find((t) => t.title.includes(target));
      if (match) return match;
      // 目标明确但不匹配已有议题 → 创建新议题（不复用无关议题）
      return null;
    }

    // 无明确目标时，返回最近的活跃议题
    const active = this.topicManager.getTopicsByStatus('DISCUSSING' as Topic['status']);
    if (active.length > 0) {
      return active.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];
    }

    return null;
  }

  /** 中文数字转整数 */
  private chineseNumberToInt(s: string): number {
    const map: Record<string, number> = {
      '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
      '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
    };
    if (/^\d+$/.test(s)) return parseInt(s, 10);
    if (s === '十') return 10;
    if (s.startsWith('十')) return 10 + (map[s[1]] ?? 0);
    if (s.endsWith('十')) return (map[s[0]] ?? 1) * 10;
    if (s.includes('十')) {
      const [tens, ones] = s.split('十');
      return (map[tens] ?? 1) * 10 + (map[ones] ?? 0);
    }
    return map[s] ?? 1;
  }

  /** 添加审计日志 */
  private addAudit(entry: Omit<AuditEntry, 'seq' | 'timestamp'>): void {
    this.auditLog.push({
      ...entry,
      seq: ++this.auditSeq,
      timestamp: new Date().toISOString(),
    });
  }

  // ============================================================================
  // 公开访问器
  // ============================================================================

  getStatus(): MeetingStatus { return this.status; }
  getSession(): MeetingSession | null { return this.session; }
  getTopics(): Topic[] { return this.topicManager.getAllTopics(); }
  getDecisions(): Decision[] { return this.decisionManager.getAllDecisions(); }
  getAuditLog(): AuditEntry[] { return [...this.auditLog]; }
  get utteranceCount(): number { return this.utteranceHistory.length; }
  getTopicManager(): TopicManager { return this.topicManager; }
  getProposalManager(): ProposalManager { return this.proposalManager; }
  getDecisionManager(): DecisionManager { return this.decisionManager; }
}
