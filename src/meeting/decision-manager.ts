/**
 * 决议管理器 — 从提案到执行的全流程管理
 * 
 * 职责：
 * 1. 将已确认的提案转为正式决议
 * 2. 管理决议的执行状态流转
 * 3. 协调守卫检查和人工确认
 * 4. 跟踪执行结果和验证状态
 * 
 * @module meeting/decision-manager
 */

import {
  Decision,
  Proposal,
  Topic,
  EditOperation,
  EditTarget,
  ExecutionResult,
  ExecutionStatus,
  RiskLevel,
  AuditEntry,
  AuditEventType,
  TopicStatus,
  ProposalStatus,
} from '../types/index.js';
import { TopicManager } from './state-machine.js';

// ============================================================================
// 决议管理器
// ============================================================================

export interface DecisionManagerCallbacks {
  onAudit?: (entry: Omit<AuditEntry, 'seq' | 'timestamp'>) => void;
  onGuardCheck?: (decision: Decision) => Promise<GuardCheckResult>;
  onExecute?: (decision: Decision) => Promise<ExecutionResult>;
  onConfirmRequest?: (decision: Decision, reason: string) => Promise<boolean>;
}

export interface GuardCheckResult {
  passed: boolean;
  riskLevel: RiskLevel;
  requiresHumanConfirm: boolean;
  reason?: string;
}

export class DecisionManager {
  private decisions: Map<string, Decision> = new Map();
  private seqCounter: number = 0;
  private callbacks: DecisionManagerCallbacks;

  constructor(callbacks: DecisionManagerCallbacks = {}) {
    this.callbacks = callbacks;
  }

  /**
   * 从已确认的提案创建决议
   */
  async createFromProposal(
    proposal: Proposal,
    topic: Topic,
    confirmedBy: string,
  ): Promise<Decision> {
    const id = `D-${++this.seqCounter}-${Date.now()}`;
    const now = new Date().toISOString();

    const operation: EditOperation = {
      type: proposal.operation,
      target: proposal.target,
      oldText: proposal.oldText,
      newText: proposal.newText,
    };

    const decision: Decision = {
      id,
      topicId: topic.id,
      proposalId: proposal.id,
      operation,
      confirmedBy,
      confirmedAt: now,
      executionStatus: ExecutionStatus.PENDING,
      isHighRisk: proposal.riskLevel === RiskLevel.HIGH || proposal.riskLevel === RiskLevel.CRITICAL,
    };

    this.decisions.set(id, decision);

    this.callbacks.onAudit?.({
      eventType: AuditEventType.PROPOSAL_APPROVED,
      relatedId: proposal.id,
      payload: {
        decisionId: id,
        topicId: topic.id,
        operation: proposal.operation,
        oldText: proposal.oldText,
        newText: proposal.newText,
        confirmedBy,
        riskLevel: proposal.riskLevel,
      },
      actor: 'human',
    });

    return decision;
  }

  /**
   * 执行决议（完整流程：守卫 → 确认 → 执行 → 验证）
   */
  async execute(decisionId: string): Promise<ExecutionResult> {
    const decision = this.decisions.get(decisionId);
    if (!decision) {
      return { success: false, verified: false, error: 'Decision not found', errorCode: 'NOT_FOUND' };
    }

    // Step 1: 守卫检查
    decision.executionStatus = ExecutionStatus.GUARD_CHECKING;
    const guardResult = await this.callbacks.onGuardCheck?.(decision);

    if (guardResult && !guardResult.passed) {
      decision.executionStatus = ExecutionStatus.FAILED;
      const result: ExecutionResult = {
        success: false,
        verified: false,
        error: `Guard check failed: ${guardResult.reason}`,
        errorCode: 'GUARD_REJECTED',
      };
      decision.executionResult = result;

      this.callbacks.onAudit?.({
        eventType: AuditEventType.GUARD_CHECK_FAILED,
        relatedId: decisionId,
        payload: { reason: guardResult.reason },
        actor: 'system',
      });

      return result;
    }

    // Step 2: 人工确认（高风险或守卫要求）
    if (guardResult?.requiresHumanConfirm || decision.isHighRisk) {
      decision.executionStatus = ExecutionStatus.AWAITING_CONFIRM;
      const confirmed = await this.callbacks.onConfirmRequest?.(
        decision,
        decision.isHighRisk ? '高风险修改需要确认' : (guardResult?.reason ?? '守卫要求确认'),
      );

      if (!confirmed) {
        decision.executionStatus = ExecutionStatus.REVOKED;
        const result: ExecutionResult = {
          success: false,
          verified: false,
          error: 'Human confirmation denied',
          errorCode: 'HUMAN_REJECTED',
        };
        decision.executionResult = result;

        this.callbacks.onAudit?.({
          eventType: AuditEventType.GUARD_CHECK_FAILED,
          relatedId: decisionId,
          payload: { reason: 'Human rejected' },
          actor: 'human',
        });

        return result;
      }
    }

    // Step 3: 执行编辑
    decision.executionStatus = ExecutionStatus.EXECUTING;
    const result = await this.callbacks.onExecute?.(decision) ?? {
      success: false,
      verified: false,
      error: 'No executor configured',
      errorCode: 'NO_EXECUTOR',
    };

    decision.executionResult = result;

    if (result.success) {
      decision.executionStatus = ExecutionStatus.COMPLETED;
      decision.executedAt = new Date().toISOString();

      if (result.verified) {
        decision.verifiedAt = new Date().toISOString();
      }

      this.callbacks.onAudit?.({
        eventType: result.verified ? AuditEventType.EDIT_VERIFIED : AuditEventType.EDIT_EXECUTED,
        relatedId: decisionId,
        payload: {
          success: result.success,
          verified: result.verified,
          durationMs: result.durationMs,
          actualOldText: result.actualOldText,
          actualNewText: result.actualNewText,
        },
        actor: 'ai',
      });
    } else {
      decision.executionStatus = ExecutionStatus.FAILED;

      this.callbacks.onAudit?.({
        eventType: AuditEventType.EDIT_FAILED,
        relatedId: decisionId,
        payload: {
          error: result.error,
          errorCode: result.errorCode,
        },
        actor: 'system',
      });
    }

    return result;
  }

  /** 获取决议 */
  getDecision(id: string): Decision | undefined {
    return this.decisions.get(id);
  }

  /** 获取所有决议 */
  getAllDecisions(): Decision[] {
    return Array.from(this.decisions.values());
  }

  /** 按执行状态筛选 */
  getDecisionsByStatus(status: ExecutionStatus): Decision[] {
    return this.getAllDecisions().filter((d) => d.executionStatus === status);
  }

  /** 获取待确认的决议 */
  getPendingConfirmations(): Decision[] {
    return this.getDecisionsByStatus(ExecutionStatus.AWAITING_CONFIRM);
  }

  /** 导出全部决议 */
  export(): Decision[] {
    return this.getAllDecisions();
  }
}

// ============================================================================
// 提案管理器
// ============================================================================

export class ProposalManager {
  private proposals: Map<string, Proposal> = new Map();
  private seqCounter: number = 0;
  private callbacks: DecisionManagerCallbacks;

  constructor(callbacks: DecisionManagerCallbacks = {}) {
    this.callbacks = callbacks;
  }

  /**
   * 创建提案
   */
  create(
    topicId: string,
    operation: Proposal['operation'],
    target: EditTarget,
    oldText: string,
    newText: string | undefined,
    proposedBy: string,
    sourceUtteranceIds: string[] = [],
    riskLevel: RiskLevel = RiskLevel.LOW,
  ): Proposal {
    const id = `P-${++this.seqCounter}-${Date.now()}`;
    const now = new Date().toISOString();

    const proposal: Proposal = {
      id,
      topicId,
      sourceUtteranceIds,
      operation,
      target,
      oldText,
      newText,
      proposedBy,
      proposedAt: now,
      status: ProposalStatus.ACTIVE,
      supporters: [proposedBy],
      opposers: [],
      riskLevel,
    };

    this.proposals.set(id, proposal);

    this.callbacks.onAudit?.({
      eventType: AuditEventType.PROPOSAL_CREATED,
      relatedId: id,
      payload: {
        topicId,
        operation,
        oldText,
        newText,
        proposedBy,
        riskLevel,
      },
      actor: 'ai',
    });

    return proposal;
  }

  /**
   * 更新提案内容（新发言带来修改）
   */
  update(id: string, updates: Partial<Pick<Proposal, 'newText' | 'oldText' | 'operation' | 'target'>>): Proposal | undefined {
    const proposal = this.proposals.get(id);
    if (!proposal || proposal.status !== ProposalStatus.ACTIVE) return undefined;

    // 保存旧版本到历史
    Object.assign(proposal, updates);

    this.callbacks.onAudit?.({
      eventType: AuditEventType.PROPOSAL_UPDATED,
      relatedId: id,
      payload: { updates },
      actor: 'ai',
    });

    return proposal;
  }

  /**
   * 记录支持
   */
  addSupport(id: string, supporterId: string): boolean {
    const proposal = this.proposals.get(id);
    if (!proposal) return false;

    if (!proposal.supporters.includes(supporterId)) {
      proposal.supporters.push(supporterId);
    }
    return true;
  }

  /**
   * 记录反对
   */
  addOpposition(id: string, opposerId: string): boolean {
    const proposal = this.proposals.get(id);
    if (!proposal) return false;

    if (!proposal.opposers.includes(opposerId)) {
      proposal.opposers.push(opposerId);
    }
    return true;
  }

  /**
   * 检查共识
   * 
   * 规则：
   * - 组长（chairperson）明确同意 → 直接共识
   * - ≥2 位专家同意且无反对 → 弱共识
   * - 有反对 → 无共识
   */
  checkConsensus(id: string, speakerRoles: Map<string, string>): ConsensusResult {
    const proposal = this.proposals.get(id);
    if (!proposal) return { reached: false, reason: 'Proposal not found' };

    if (proposal.status !== ProposalStatus.ACTIVE) {
      return { reached: false, reason: `Proposal status: ${proposal.status}` };
    }

    // 有反对则未达成
    if (proposal.opposers.length > 0) {
      return { reached: false, reason: `${proposal.opposers.length} objections` };
    }

    // 组长支持
    const chairSupported = proposal.supporters.some(
      (s) => speakerRoles.get(s) === 'chairperson',
    );

    if (chairSupported) {
      return { reached: true, strong: true, reason: 'Chairperson approved' };
    }

    // ≥2 位支持者（含提出者）
    if (proposal.supporters.length >= 2) {
      return { reached: true, strong: false, reason: `${proposal.supporters.length} supporters` };
    }

    return { reached: false, reason: 'Insufficient supporters' };
  }

  /**
   * 标记为已通过
   */
  approve(id: string): boolean {
    const proposal = this.proposals.get(id);
    if (!proposal) return false;
    proposal.status = ProposalStatus.APPROVED;
    return true;
  }

  /**
   * 标记为已否决
   */
  reject(id: string): boolean {
    const proposal = this.proposals.get(id);
    if (!proposal) return false;
    proposal.status = ProposalStatus.REJECTED;
    return true;
  }

  /** 用新提案替代旧提案 */
  supersede(oldId: string, newProposal: Proposal): boolean {
    const old = this.proposals.get(oldId);
    if (!old) return false;
    old.status = ProposalStatus.SUPERSEDED;
    return true;
  }

  /** 获取提案 */
  get(id: string): Proposal | undefined {
    return this.proposals.get(id);
  }

  /** 获取指定议题的所有提案 */
  getByTopicId(topicId: string): Proposal[] {
    return Array.from(this.proposals.values()).filter((p) => p.topicId === topicId);
  }
}

export interface ConsensusResult {
  reached: boolean;
  strong?: boolean;
  reason: string;
}
