/**
 * 议题状态机 — 管理每条评审意见的生命周期
 * 
 * 状态转换规则：
 * 
 *   PROPOSED ──讨论──→ DISCUSSING ──反对──→ CONFLICTED ──裁决──→ CONFIRMED
 *      │                   │                    │                  │
 *      │                   │←──澄清/撤回────────┘                  │
 *      │                   │                                       │
 *      │←────撤回──────────────────────────────────────────────────┤
 *      │                                                           │
 *      └──────────────────直接同意─────────────────────────────→    │
 *                                                                  ▼
 *                                                            EXECUTING ──成功──→ APPLIED ──验证──→ VERIFIED
 *                                                                  │                │
 *                                                                  ├──失败──→ FAILED│
 *                                                                  │                │
 *                                                                  └──撤销──────────→ REVOKED
 * 
 * @module meeting/state-machine
 */

import {
  Topic,
  TopicStatus,
  Proposal,
  Decision,
  Objection,
  AuditEntry,
  AuditEventType,
  ExecutionStatus,
  Utterance,
} from '../types/index.js';

// ============================================================================
// 状态转换表
// ============================================================================

type Transition = {
  from: TopicStatus[];
  to: TopicStatus;
  trigger: string;
  guard?: (topic: Topic, context?: unknown) => boolean;
};

const TRANSITIONS: Transition[] = [
  // 提案创建 → 讨论中
  {
    from: [TopicStatus.PROPOSED],
    to: TopicStatus.DISCUSSING,
    trigger: 'discussion_started',
  },
  // 提案创建 → 直接确认（无异议时）
  {
    from: [TopicStatus.PROPOSED],
    to: TopicStatus.CONFIRMED,
    trigger: 'direct_confirm',
    guard: (topic) => !topic.objections.length,
  },
  // 讨论中 → 冲突（出现反对）
  {
    from: [TopicStatus.DISCUSSING, TopicStatus.PROPOSED],
    to: TopicStatus.CONFLICTED,
    trigger: 'objection_raised',
  },
  // 冲突 → 讨论中（反对被澄清/撤回）
  {
    from: [TopicStatus.CONFLICTED],
    to: TopicStatus.DISCUSSING,
    trigger: 'objection_resolved',
  },
  // 冲突 → 确认（组长裁决）
  {
    from: [TopicStatus.CONFLICTED, TopicStatus.DISCUSSING, TopicStatus.PROPOSED],
    to: TopicStatus.CONFIRMED,
    trigger: 'chair_verdict',
  },
  // 确认 → 执行中
  {
    from: [TopicStatus.CONFIRMED],
    to: TopicStatus.EXECUTING,
    trigger: 'execution_started',
  },
  // 执行中 → 已应用
  {
    from: [TopicStatus.EXECUTING],
    to: TopicStatus.APPLIED,
    trigger: 'edit_success',
  },
  // 执行中 → 失败
  {
    from: [TopicStatus.EXECUTING],
    to: TopicStatus.FAILED,
    trigger: 'edit_failed',
  },
  // 已应用 → 已验证
  {
    from: [TopicStatus.APPLIED],
    to: TopicStatus.VERIFIED,
    trigger: 'readback_verified',
  },
  // 已应用/已验证 → 已撤销
  {
    from: [TopicStatus.APPLIED, TopicStatus.VERIFIED, TopicStatus.CONFIRMED],
    to: TopicStatus.REVOKED,
    trigger: 'revoked',
  },
  // 失败 → 讨论中（重新讨论）
  {
    from: [TopicStatus.FAILED],
    to: TopicStatus.DISCUSSING,
    trigger: 'retry_discussion',
  },
];

// ============================================================================
// 状态机实现
// ============================================================================

/** 状态转换事件回调 */
export interface StateMachineCallbacks {
  onTransition?: (topic: Topic, from: TopicStatus, to: TopicStatus, trigger: string) => void;
  onAudit?: (entry: Omit<AuditEntry, 'seq' | 'timestamp'>) => void;
}

export class TopicStateMachine {
  private callbacks: StateMachineCallbacks;

  constructor(callbacks: StateMachineCallbacks = {}) {
    this.callbacks = callbacks;
  }

  /**
   * 尝试状态转换
   * 
   * @param topic 议题对象
   * @param trigger 触发事件
   * @param context 可选上下文
   * @returns 转换是否成功
   */
  transition(
    topic: Topic,
    trigger: string,
    context?: unknown,
  ): boolean {
    const rule = TRANSITIONS.find(
      (t) => t.trigger === trigger && t.from.includes(topic.status),
    );

    if (!rule) {
      this.callbacks.onAudit?.({
        eventType: AuditEventType.ERROR_OCCURRED,
        relatedId: topic.id,
        payload: {
          error: `Invalid transition: ${topic.status} --[${trigger}]--> ?`,
          currentStatus: topic.status,
          trigger,
        },
        actor: 'system',
      });
      return false;
    }

    // 守卫检查
    if (rule.guard && !rule.guard(topic, context)) {
      this.callbacks.onAudit?.({
        eventType: AuditEventType.ERROR_OCCURRED,
        relatedId: topic.id,
        payload: {
          error: `Guard rejected transition: ${topic.status} --[${trigger}]--> ${rule.to}`,
        },
        actor: 'system',
      });
      return false;
    }

    const fromStatus = topic.status;
    topic.status = rule.to;
    topic.updatedAt = new Date().toISOString();

    this.callbacks.onTransition?.(topic, fromStatus, rule.to, trigger);
    this.callbacks.onAudit?.({
      eventType: AuditEventType.TOPIC_STATE_CHANGED,
      relatedId: topic.id,
      payload: {
        from: fromStatus,
        to: rule.to,
        trigger,
        title: topic.title,
      },
      actor: 'system',
    });

    return true;
  }

  /** 获取当前可用的转换 */
  getAvailableTransitions(topic: Topic): string[] {
    return TRANSITIONS.filter((t) => t.from.includes(topic.status)).map((t) => t.trigger);
  }

  /** 检查是否可以转换 */
  canTransition(topic: Topic, trigger: string): boolean {
    return TRANSITIONS.some(
      (t) => t.trigger === trigger && t.from.includes(topic.status),
    );
  }
}

// ============================================================================
// 议题管理器
// ============================================================================

/** 议题管理器 — 管理所有议题的生命周期 */
export class TopicManager {
  private topics: Map<string, Topic> = new Map();
  private stateMachine: TopicStateMachine;
  private seqCounter: number = 0;

  constructor(callbacks: StateMachineCallbacks = {}) {
    this.stateMachine = new TopicStateMachine(callbacks);
  }

  /** 创建新议题 */
  createTopic(
    title: string,
    targetParagraph?: Topic['targetParagraph'],
    sourceUtterance?: Utterance,
  ): Topic {
    const id = `T-${++this.seqCounter}-${Date.now()}`;
    const now = new Date().toISOString();

    const topic: Topic = {
      id,
      title,
      targetParagraph,
      status: TopicStatus.PROPOSED,
      proposalHistory: [],
      objections: [],
      createdAt: now,
      updatedAt: now,
      utteranceChain: sourceUtterance ? [sourceUtterance.id] : [],
    };

    this.topics.set(id, topic);
    return topic;
  }

  /** 获取议题 */
  getTopic(id: string): Topic | undefined {
    return this.topics.get(id);
  }

  /** 获取所有议题 */
  getAllTopics(): Topic[] {
    return Array.from(this.topics.values());
  }

  /** 按状态筛选议题 */
  getTopicsByStatus(status: TopicStatus): Topic[] {
    return this.getAllTopics().filter((t) => t.status === status);
  }

  /** 触发状态转换 */
  transitionTopic(topicId: string, trigger: string, context?: unknown): boolean {
    const topic = this.topics.get(topicId);
    if (!topic) return false;
    return this.stateMachine.transition(topic, trigger, context);
  }

  /** 添加反对意见 */
  addObjection(topicId: string, objection: Objection): boolean {
    const topic = this.topics.get(topicId);
    if (!topic) return false;

    topic.objections.push(objection);
    topic.updatedAt = new Date().toISOString();

    // 有反对意见时，自动转换到 CONFLICTED
    if (
      topic.status === TopicStatus.DISCUSSING ||
      topic.status === TopicStatus.PROPOSED
    ) {
      this.stateMachine.transition(topic, 'objection_raised');
    }

    return true;
  }

  /** 解决反对意见 */
  resolveObjection(topicId: string, objectionId: string, resolution: string): boolean {
    const topic = this.topics.get(topicId);
    if (!topic) return false;

    const obj = topic.objections.find((o) => o.id === objectionId);
    if (!obj) return false;

    obj.resolved = true;
    obj.resolution = resolution;
    topic.updatedAt = new Date().toISOString();

    // 所有反对都解决后，回到 DISCUSSING
    const allResolved = topic.objections.every((o) => o.resolved);
    if (allResolved && topic.status === TopicStatus.CONFLICTED) {
      this.stateMachine.transition(topic, 'objection_resolved');
    }

    return true;
  }

  /** 关联发言到议题 */
  linkUtterance(topicId: string, utteranceId: string): void {
    const topic = this.topics.get(topicId);
    if (topic && !topic.utteranceChain.includes(utteranceId)) {
      topic.utteranceChain.push(utteranceId);
    }
  }

  /** 关联提案到议题 */
  linkProposal(topicId: string, proposalId: string): void {
    const topic = this.topics.get(topicId);
    if (topic) {
      if (topic.activeProposalId) {
        topic.proposalHistory.push(topic.activeProposalId);
      }
      topic.activeProposalId = proposalId;
      topic.updatedAt = new Date().toISOString();
    }
  }

  /** 绑定决议 */
  bindDecision(topicId: string, decision: Decision): boolean {
    const topic = this.topics.get(topicId);
    if (!topic) return false;

    topic.decision = decision;
    topic.updatedAt = new Date().toISOString();
    return true;
  }

  /** 获取活跃议题数 */
  getActiveCount(): number {
    return this.getAllTopics().filter((t) =>
      [TopicStatus.PROPOSED, TopicStatus.DISCUSSING, TopicStatus.CONFLICTED].includes(t.status),
    ).length;
  }

  /** 导出全部议题（用于持久化） */
  export(): Topic[] {
    return this.getAllTopics();
  }
}
