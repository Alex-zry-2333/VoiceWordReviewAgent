/**
 * 决议管理器单元测试
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { ProposalManager, DecisionManager } from '../src/meeting/decision-manager.js';
import {
  ProposalStatus,
  RiskLevel,
  EditOperationType,
  ExecutionStatus,
} from '../src/types/index.js';

describe('ProposalManager', () => {
  let pm: ProposalManager;

  beforeEach(() => {
    pm = new ProposalManager();
  });

  it('should create proposal', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      { searchText: '原文' },
      '原文',
      '新文',
      'expert_01',
    );

    expect(p.id).toMatch(/^P-/);
    expect(p.status).toBe(ProposalStatus.ACTIVE);
    expect(p.supporters).toContain('expert_01');
  });

  it('should update proposal', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      { searchText: '原文' },
      '原文',
      '新文',
      'expert_01',
    );

    const updated = pm.update(p.id, { newText: '更新的文本' });
    expect(updated?.newText).toBe('更新的文本');
  });

  it('should track support and opposition', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      {},
      '原文',
      '新文',
      'expert_01',
    );

    pm.addSupport(p.id, 'expert_02');
    pm.addOpposition(p.id, 'expert_03');

    expect(p.supporters).toEqual(['expert_01', 'expert_02']);
    expect(p.opposers).toEqual(['expert_03']);
  });

  it('should detect consensus with chairperson', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      {},
      '原文',
      '新文',
      'expert_01',
    );
    pm.addSupport(p.id, 'chair_01');

    const roles = new Map([
      ['expert_01', 'expert'],
      ['chair_01', 'chairperson'],
    ]);

    const result = pm.checkConsensus(p.id, roles);
    expect(result.reached).toBe(true);
    expect(result.strong).toBe(true);
  });

  it('should detect weak consensus with 2+ supporters', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      {},
      '原文',
      '新文',
      'expert_01',
    );
    pm.addSupport(p.id, 'expert_02');

    const roles = new Map([
      ['expert_01', 'expert'],
      ['expert_02', 'expert'],
    ]);

    const result = pm.checkConsensus(p.id, roles);
    expect(result.reached).toBe(true);
    expect(result.strong).toBe(false);
  });

  it('should not reach consensus with objections', () => {
    const p = pm.create(
      'T-001',
      EditOperationType.REPLACE,
      {},
      '原文',
      '新文',
      'expert_01',
    );
    pm.addSupport(p.id, 'expert_02');
    pm.addOpposition(p.id, 'expert_03');

    const roles = new Map([
      ['expert_01', 'expert'],
      ['expert_02', 'expert'],
      ['expert_03', 'expert'],
    ]);

    const result = pm.checkConsensus(p.id, roles);
    expect(result.reached).toBe(false);
    expect(result.reason).toContain('objections');
  });

  it('should supersede old proposal', () => {
    const old = pm.create('T-001', EditOperationType.REPLACE, {}, '原文', '新文1', 'expert_01');
    const newP = pm.create('T-001', EditOperationType.REPLACE, {}, '原文', '新文2', 'expert_02');

    pm.supersede(old.id, newP);
    expect(pm.get(old.id)?.status).toBe(ProposalStatus.SUPERSEDED);
    expect(pm.get(newP.id)?.status).toBe(ProposalStatus.ACTIVE);
  });
});

describe('DecisionManager', () => {
  let dm: DecisionManager;

  beforeEach(() => {
    dm = new DecisionManager({
      onGuardCheck: async () => ({
        passed: true,
        riskLevel: RiskLevel.LOW,
        requiresHumanConfirm: false,
        riskReasons: [],
        suggestions: [],
      }),
      onExecute: async () => ({
        success: true,
        verified: true,
        durationMs: 100,
      }),
    });
  });

  it('should create decision from proposal', async () => {
    const proposal = {
      id: 'P-001',
      topicId: 'T-001',
      sourceUtteranceIds: ['U-001'],
      operation: EditOperationType.REPLACE,
      target: { searchText: '原文' },
      oldText: '原文',
      newText: '新文',
      proposedBy: 'expert_01',
      proposedAt: new Date().toISOString(),
      status: ProposalStatus.ACTIVE,
      supporters: ['expert_01'],
      opposers: [],
      riskLevel: RiskLevel.LOW,
    };

    const topic = {
      id: 'T-001',
      title: '测试议题',
      proposalHistory: [],
      objections: [],
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      utteranceChain: [],
      status: 'CONFIRMED' as const,
    };

    const decision = await dm.createFromProposal(proposal, topic, 'chair_01');
    expect(decision.id).toMatch(/^D-/);
    expect(decision.executionStatus).toBe(ExecutionStatus.PENDING);
    expect(decision.isHighRisk).toBe(false);
  });

  it('should execute decision with guard → execute → verify flow', async () => {
    const proposal = {
      id: 'P-001',
      topicId: 'T-001',
      sourceUtteranceIds: [],
      operation: EditOperationType.REPLACE,
      target: {},
      oldText: '原文',
      newText: '新文',
      proposedBy: 'e01',
      proposedAt: new Date().toISOString(),
      status: ProposalStatus.APPROVED,
      supporters: [],
      opposers: [],
      riskLevel: RiskLevel.LOW,
    };

    const topic = {
      id: 'T-001',
      title: '测试',
      proposalHistory: [],
      objections: [],
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      utteranceChain: [],
      status: 'CONFIRMED' as const,
    };

    const decision = await dm.createFromProposal(proposal, topic, 'chair');
    const result = await dm.execute(decision.id);

    expect(result.success).toBe(true);
    expect(result.verified).toBe(true);
    expect(decision.executionStatus).toBe(ExecutionStatus.COMPLETED);
    expect(decision.executedAt).toBeDefined();
    expect(decision.verifiedAt).toBeDefined();
  });

  it('should require human confirm for high risk', async () => {
    let confirmRequested = false;

    const highRiskDm = new DecisionManager({
      onGuardCheck: async () => ({
        passed: true,
        riskLevel: RiskLevel.HIGH,
        requiresHumanConfirm: true,
        riskReasons: ['高风险内容'],
        suggestions: [],
      }),
      onExecute: async () => ({
        success: true,
        verified: true,
      }),
      onConfirmRequest: async () => {
        confirmRequested = true;
        return true;
      },
    });

    const proposal = {
      id: 'P-001',
      topicId: 'T-001',
      sourceUtteranceIds: [],
      operation: EditOperationType.REPLACE,
      target: {},
      oldText: '国际领先水平',
      newText: '国内先进水平',
      proposedBy: 'e01',
      proposedAt: new Date().toISOString(),
      status: ProposalStatus.APPROVED,
      supporters: [],
      opposers: [],
      riskLevel: RiskLevel.HIGH,
    };

    const topic = {
      id: 'T-001',
      title: '测试',
      proposalHistory: [],
      objections: [],
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      utteranceChain: [],
      status: 'CONFIRMED' as const,
    };

    const decision = await highRiskDm.createFromProposal(proposal, topic, 'chair');
    expect(decision.isHighRisk).toBe(true);

    const result = await highRiskDm.execute(decision.id);
    expect(confirmRequested).toBe(true);
    expect(result.success).toBe(true);
  });

  it('should fail when human rejects high risk edit', async () => {
    const rejectDm = new DecisionManager({
      onGuardCheck: async () => ({
        passed: true,
        riskLevel: RiskLevel.HIGH,
        requiresHumanConfirm: true,
        riskReasons: [],
        suggestions: [],
      }),
      onExecute: async () => ({
        success: true,
        verified: true,
      }),
      onConfirmRequest: async () => false, // 拒绝
    });

    const proposal = {
      id: 'P-001',
      topicId: 'T-001',
      sourceUtteranceIds: [],
      operation: EditOperationType.REPLACE,
      target: {},
      oldText: '原文',
      newText: '新文',
      proposedBy: 'e01',
      proposedAt: new Date().toISOString(),
      status: ProposalStatus.APPROVED,
      supporters: [],
      opposers: [],
      riskLevel: RiskLevel.HIGH,
    };

    const topic = {
      id: 'T-001',
      title: '测试',
      proposalHistory: [],
      objections: [],
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      utteranceChain: [],
      status: 'CONFIRMED' as const,
    };

    const decision = await rejectDm.createFromProposal(proposal, topic, 'chair');
    const result = await rejectDm.execute(decision.id);

    expect(result.success).toBe(false);
    expect(result.errorCode).toBe('HUMAN_REJECTED');
    expect(decision.executionStatus).toBe(ExecutionStatus.REVOKED);
  });
});
