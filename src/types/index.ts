/**
 * 核心数据类型定义 — AI 语音修改 Word 助手
 * 
 * @module types
 */

// ============================================================================
// 基础枚举
// ============================================================================

/** 发言类型 */
export enum UtteranceType {
  /** 修改建议 */
  PROPOSAL = 'proposal',
  /** 同意 */
  AGREEMENT = 'agreement',
  /** 反对 */
  OBJECTION = 'objection',
  /** 裁决（组长） */
  VERDICT = 'verdict',
  /** 定位引用 */
  REFERENCE = 'reference',
  /** 朗读指令 */
  READ_ALOUD = 'read_aloud',
  /** 打断 */
  INTERRUPTION = 'interruption',
  /** 无关/闲聊 */
  IRRELEVANT = 'irrelevant',
  /** 未分类 */
  UNKNOWN = 'unknown',
}

/** 议题状态 */
export enum TopicStatus {
  PROPOSED = 'PROPOSED',
  DISCUSSING = 'DISCUSSING',
  CONFLICTED = 'CONFLICTED',
  CONFIRMED = 'CONFIRMED',
  EXECUTING = 'EXECUTING',
  APPLIED = 'APPLIED',
  VERIFIED = 'VERIFIED',
  REVOKED = 'REVOKED',
  FAILED = 'FAILED',
}

/** 编辑操作类型 */
export enum EditOperationType {
  REPLACE = 'replace',
  DELETE = 'delete',
  INSERT = 'insert',
  FORMAT = 'format',
  INSERT_PARAGRAPH = 'insert_paragraph',
  DELETE_PARAGRAPH = 'delete_paragraph',
}

/** 说话人角色 */
export enum SpeakerRole {
  CHAIRPERSON = 'chairperson',  // 组长
  EXPERT = 'expert',            // 专家
  SECRETARY = 'secretary',      // 秘书
  UNKNOWN = 'unknown',          // 未识别
}

/** 风险等级 */
export enum RiskLevel {
  LOW = 'low',
  MEDIUM = 'medium',
  HIGH = 'high',
  CRITICAL = 'critical',
}

/** 决议执行状态 */
export enum ExecutionStatus {
  PENDING = 'pending',
  GUARD_CHECKING = 'guard_checking',
  AWAITING_CONFIRM = 'awaiting_confirm',
  EXECUTING = 'executing',
  VERIFYING = 'verifying',
  COMPLETED = 'completed',
  FAILED = 'failed',
  REVOKED = 'revoked',
}

// ============================================================================
// 核心数据结构
// ============================================================================

/** 发言（单次转写单元） */
export interface Utterance {
  /** 唯一 ID */
  id: string;
  /** 时间戳 ISO8601 */
  timestamp: string;
  /** 说话人 ID（可能为临时 ID） */
  speakerId: string;
  /** 说话人显示名 */
  speakerName?: string;
  /** 说话人角色 */
  speakerRole: SpeakerRole;
  /** 转写文本 */
  text: string;
  /** 发言类型 */
  type: UtteranceType;
  /** ASR 置信度 0-1 */
  confidence: number;
  /** 是否最终（非中间结果） */
  isFinal: boolean;
  /** 是否与前一发言重叠 */
  isOverlapping: boolean;
  /** 关联的议题 ID */
  relatedTopicId?: string;
  /** 关联的提案 ID */
  relatedProposalId?: string;
  /** 语义分析元数据 */
  metadata?: UtteranceMetadata;
}

/** 发言语义元数据 */
export interface UtteranceMetadata {
  /** 提取的目标段落引用（如 "第二条"） */
  targetReference?: string;
  /** 提取的原文片段 */
  quotedText?: string;
  /** 提取的修改后文本 */
  suggestedText?: string;
  /** 情感倾向：positive / negative / neutral */
  sentiment?: 'positive' | 'negative' | 'neutral';
  /** 紧急程度 */
  urgency?: number;
}

/** 说话人 */
export interface Speaker {
  id: string;
  /** 显示名称（如 "专家A"） */
  name: string;
  /** 角色 */
  role: SpeakerRole;
  /** 声纹特征向量（可选，用于 diarization） */
  voiceprint?: number[];
  /** 发言次数统计 */
  utteranceCount: number;
  /** 首次发言时间 */
  firstSeen: string;
  /** 最后发言时间 */
  lastSeen: string;
}

/** 修改提案（候选修改） */
export interface Proposal {
  id: string;
  /** 所属议题 */
  topicId: string;
  /** 来源发言 ID 列表 */
  sourceUtteranceIds: string[];
  /** 操作类型 */
  operation: EditOperationType;
  /** 目标段落定位信息 */
  target: EditTarget;
  /** 修改前的文本（用于校验） */
  oldText: string;
  /** 修改后的文本 */
  newText?: string;
  /** 提案提出者 */
  proposedBy: string;
  /** 提案时间 */
  proposedAt: string;
  /** 状态 */
  status: ProposalStatus;
  /** 附议者 ID 列表 */
  supporters: string[];
  /** 反对者 ID 列表 */
  opposers: string[];
  /** 风险等级 */
  riskLevel: RiskLevel;
}

export enum ProposalStatus {
  DRAFT = 'draft',
  ACTIVE = 'active',
  SUPERSEDED = 'superseded',   // 被更新的提案替代
  WITHDRAWN = 'withdrawn',     // 被撤回
  APPROVED = 'approved',       // 已通过共识
  REJECTED = 'rejected',       // 被否决
}

/** 编辑目标定位 */
export interface EditTarget {
  /** 段落编号（从 1 开始） */
  paragraphIndex?: number;
  /** 段落起始文本（用于校验） */
  paragraphStartText?: string;
  /** 段落内容哈希（SHA-256 前 16 位） */
  paragraphHash?: string;
  /** 文本内字符偏移 */
  charOffset?: number;
  /** 搜索文本（在文档中搜索定位） */
  searchText?: string;
  /** 搜索范围（段落限定） */
  searchScope?: number[];
}

/** 议题（一条评审意见的讨论单元） */
export interface Topic {
  id: string;
  /** 议题标题（自动提取或人工标注） */
  title: string;
  /** 目标段落（Word 中的位置） */
  targetParagraph?: EditTarget;
  /** 当前状态 */
  status: TopicStatus;
  /** 当前活跃提案 ID */
  activeProposalId?: string;
  /** 历史提案 ID 列表（按时间序） */
  proposalHistory: string[];
  /** 当前反对意见 */
  objections: Objection[];
  /** 创建时间 */
  createdAt: string;
  /** 最后更新时间 */
  updatedAt: string;
  /** 已确认并执行的决议 */
  decision?: Decision;
  /** 关联的发言 ID 链 */
  utteranceChain: string[];
}

/** 反对意见 */
export interface Objection {
  id: string;
  /** 反对者 ID */
  raisedBy: string;
  /** 反对理由 */
  reason: string;
  /** 反对时间 */
  raisedAt: string;
  /** 是否已解决 */
  resolved: boolean;
  /** 解决方式（如 "组长裁决"） */
  resolution?: string;
}

/** 决议（已确认的最终修改） */
export interface Decision {
  id: string;
  /** 来源议题 */
  topicId: string;
  /** 最终采纳的提案 */
  proposalId: string;
  /** 编辑操作 */
  operation: EditOperation;
  /** 确认人（组长或秘书） */
  confirmedBy: string;
  /** 确认时间 */
  confirmedAt: string;
  /** 执行状态 */
  executionStatus: ExecutionStatus;
  /** 执行结果 */
  executionResult?: ExecutionResult;
  /** 执行时间 */
  executedAt?: string;
  /** 验证时间 */
  verifiedAt?: string;
  /** 是否高风险（需要额外确认） */
  isHighRisk: boolean;
}

/** 编辑操作 */
export interface EditOperation {
  type: EditOperationType;
  target: EditTarget;
  oldText: string;
  newText?: string;
  /** 格式指令（type=FORMAT 时使用） */
  format?: FormatInstruction;
  /** 是否在执行前强制保存 */
  forceSave?: boolean;
}

/** 格式指令 */
export interface FormatInstruction {
  font?: string;
  fontSize?: number;
  bold?: boolean;
  italic?: boolean;
  underline?: boolean;
  color?: string;
  alignment?: 'left' | 'center' | 'right' | 'justify';
}

/** 执行结果 */
export interface ExecutionResult {
  success: boolean;
  /** 回读验证是否一致 */
  verified: boolean;
  /** 实际修改前的文本（从 Word 回读） */
  actualOldText?: string;
  /** 实际修改后的文本（从 Word 回读） */
  actualNewText?: string;
  /** 错误信息 */
  error?: string;
  /** 错误码 */
  errorCode?: string;
  /** 执行耗时 ms */
  durationMs?: number;
}

/** 审计条目（不可变） */
export interface AuditEntry {
  /** 自增序号 */
  seq: number;
  /** 时间戳 */
  timestamp: string;
  /** 事件类型 */
  eventType: AuditEventType;
  /** 关联对象 ID */
  relatedId?: string;
  /** 事件详情 JSON */
  payload: Record<string, unknown>;
  /** 触发者（AI / 人工 / 系统） */
  actor: 'ai' | 'human' | 'system';
}

export enum AuditEventType {
  MEETING_STARTED = 'meeting.started',
  MEETING_ENDED = 'meeting.ended',
  UTTERANCE_RECEIVED = 'utterance.received',
  UTTERANCE_CLASSIFIED = 'utterance.classified',
  PROPOSAL_CREATED = 'proposal.created',
  PROPOSAL_UPDATED = 'proposal.updated',
  PROPOSAL_APPROVED = 'proposal.approved',
  PROPOSAL_REJECTED = 'proposal.rejected',
  TOPIC_STATE_CHANGED = 'topic.state_changed',
  GUARD_CHECK_PASSED = 'guard.passed',
  GUARD_CHECK_FAILED = 'guard.failed',
  GUARD_CONFIRM_REQUESTED = 'guard.confirm_requested',
  EDIT_EXECUTED = 'edit.executed',
  EDIT_VERIFIED = 'edit.verified',
  EDIT_FAILED = 'edit.failed',
  READ_STARTED = 'read.started',
  READ_PAUSED = 'read.paused',
  READ_RESUMED = 'read.resumed',
  READ_STOPPED = 'read.stopped',
  READ_INTERRUPTED = 'read.interrupted',
  CONFIG_CHANGED = 'config.changed',
  ERROR_OCCURRED = 'error.occurred',
}

/** 会议会话 */
export interface MeetingSession {
  id: string;
  /** 会议标题 */
  title: string;
  /** 开始时间 */
  startedAt: string;
  /** 结束时间 */
  endedAt?: string;
  /** 关联的 Word 文档路径 */
  documentPath: string;
  /** 参会说话人 */
  speakers: Map<string, Speaker>;
  /** 议题列表 */
  topics: Map<string, Topic>;
  /** 发言总数 */
  utteranceCount: number;
  /** 已执行修改数 */
  appliedEditsCount: number;
  /** 会议状态 */
  status: MeetingStatus;
  /** 全局配置快照 */
  config: MeetingConfig;
}

export enum MeetingStatus {
  IDLE = 'idle',
  LISTENING = 'listening',
  PROCESSING = 'processing',
  READING = 'reading',
  PAUSED = 'paused',
  ENDED = 'ended',
  ERROR = 'error',
}

/** 会议配置 */
export interface MeetingConfig {
  /** 自动执行低风险修改 */
  autoExecuteLowRisk: boolean;
  /** 高风险必须组长确认 */
  highRiskRequiresChair: boolean;
  /** 朗读前是否需要确认 */
  confirmBeforeRead: boolean;
  /** 启用 AEC */
  enableAEC: boolean;
  /** 启用打断检测 */
  enableInterruption: boolean;
  /** ASR 语言 */
  asrLanguage: string;
  /** 热词表 */
  hotwords: string[];
  /** TTS 引擎 */
  ttsEngine: 'system_speech' | 'edge_tts' | 'cosyvoice';
  /** TTS 语速 */
  ttsRate: number;
  /** 置信度阈值（低于此值不自动处理） */
  confidenceThreshold: number;
  /** 编辑模式 */
  editMode: 'manual' | 'semi_auto' | 'auto';
  /** 修订痕迹 */
  trackRevisions: boolean;
  /** 离线模式 */
  offlineMode: boolean;
}

/** 默认配置 */
export const DEFAULT_CONFIG: MeetingConfig = {
  autoExecuteLowRisk: false,
  highRiskRequiresChair: true,
  confirmBeforeRead: false,
  enableAEC: true,
  enableInterruption: true,
  asrLanguage: 'zh-CN',
  hotwords: [],
  ttsEngine: 'system_speech',
  ttsRate: -1,
  confidenceThreshold: 0.7,
  editMode: 'manual',
  trackRevisions: true,
  offlineMode: false,
};

// ============================================================================
// 事件定义（模块间通信）
// ============================================================================

/** 会议事件（用于 EventBus） */
export type MeetingEvent =
  | { type: 'utterance.received'; utterance: Utterance }
  | { type: 'utterance.classified'; utterance: Utterance }
  | { type: 'proposal.created'; proposal: Proposal }
  | { type: 'proposal.updated'; proposal: Proposal }
  | { type: 'topic.state_changed'; topic: Topic; from: TopicStatus; to: TopicStatus }
  | { type: 'decision.confirmed'; decision: Decision }
  | { type: 'edit.execute_request'; decision: Decision }
  | { type: 'edit.completed'; decision: Decision; result: ExecutionResult }
  | { type: 'read.start'; fromParagraph?: number }
  | { type: 'read.pause' }
  | { type: 'read.resume' }
  | { type: 'read.stop' }
  | { type: 'read.interrupted'; byUtterance: Utterance }
  | { type: 'meeting.start'; documentPath: string }
  | { type: 'meeting.end' }
  | { type: 'error'; error: Error; context?: string };
