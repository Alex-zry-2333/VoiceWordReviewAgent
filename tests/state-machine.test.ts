/**
 * 议题状态机单元测试
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { TopicManager, TopicStateMachine } from '../src/meeting/state-machine.js';
import { TopicStatus, Objection } from '../src/types/index.js';

describe('TopicStateMachine', () => {
  let sm: TopicStateMachine;
  let transitions: Array<{ from: string; to: string }> = [];

  beforeEach(() => {
    transitions = [];
    sm = new TopicStateMachine({
      onTransition: (_topic, from, to) => {
        transitions.push({ from, to });
      },
    });
  });

  it('should transition from PROPOSED to DISCUSSING', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    expect(topic.status).toBe(TopicStatus.PROPOSED);

    const result = tm.transitionTopic(topic.id, 'discussion_started');
    expect(result).toBe(true);
    expect(topic.status).toBe(TopicStatus.DISCUSSING);
  });

  it('should transition to CONFLICTED when objection raised', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    tm.transitionTopic(topic.id, 'discussion_started');

    const obj: Objection = {
      id: 'OBJ-1',
      raisedBy: 'expert_01',
      reason: '不同意',
      raisedAt: new Date().toISOString(),
      resolved: false,
    };
    tm.addObjection(topic.id, obj);
    expect(topic.status).toBe(TopicStatus.CONFLICTED);
  });

  it('should resolve objection and return to DISCUSSING', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    tm.transitionTopic(topic.id, 'discussion_started');
    tm.addObjection(topic.id, {
      id: 'OBJ-1',
      raisedBy: 'expert_01',
      reason: '不同意',
      raisedAt: new Date().toISOString(),
      resolved: false,
    });
    expect(topic.status).toBe(TopicStatus.CONFLICTED);

    tm.resolveObjection(topic.id, 'OBJ-1', '组长裁决通过');
    expect(topic.status).toBe(TopicStatus.DISCUSSING);
    expect(topic.objections[0].resolved).toBe(true);
  });

  it('should transition through full lifecycle: PROPOSED → DISCUSSING → CONFIRMED → EXECUTING → APPLIED → VERIFIED', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    const id = topic.id;

    tm.transitionTopic(id, 'discussion_started');
    expect(topic.status).toBe(TopicStatus.DISCUSSING);

    tm.transitionTopic(id, 'chair_verdict');
    expect(topic.status).toBe(TopicStatus.CONFIRMED);

    tm.transitionTopic(id, 'execution_started');
    expect(topic.status).toBe(TopicStatus.EXECUTING);

    tm.transitionTopic(id, 'edit_success');
    expect(topic.status).toBe(TopicStatus.APPLIED);

    tm.transitionTopic(id, 'readback_verified');
    expect(topic.status).toBe(TopicStatus.VERIFIED);
  });

  it('should handle failed edit and retry', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    const id = topic.id;

    tm.transitionTopic(id, 'discussion_started');
    tm.transitionTopic(id, 'chair_verdict');
    tm.transitionTopic(id, 'execution_started');
    tm.transitionTopic(id, 'edit_failed');
    expect(topic.status).toBe(TopicStatus.FAILED);

    tm.transitionTopic(id, 'retry_discussion');
    expect(topic.status).toBe(TopicStatus.DISCUSSING);
  });

  it('should support revocation from CONFIRMED', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    const id = topic.id;

    tm.transitionTopic(id, 'chair_verdict');
    expect(topic.status).toBe(TopicStatus.CONFIRMED);

    tm.transitionTopic(id, 'revoked');
    expect(topic.status).toBe(TopicStatus.REVOKED);
  });

  it('should reject invalid transitions', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    const id = topic.id;

    // PROPOSED 不能直接到 EXECUTING
    const result = tm.transitionTopic(id, 'execution_started');
    expect(result).toBe(false);
    expect(topic.status).toBe(TopicStatus.PROPOSED);
  });

  it('should list available transitions', () => {
    const tm = new TopicManager();
    const topic = tm.createTopic('测试议题');
    const available = tm.getTopicManager
      ? [] // skip
      : new TopicStateMachine().getAvailableTransitions(topic);

    expect(available).toContain('discussion_started');
    expect(available).toContain('direct_confirm');
    expect(available).toContain('objection_raised');
    expect(available).not.toContain('edit_success');
  });
});

describe('TopicManager', () => {
  let tm: TopicManager;

  beforeEach(() => {
    tm = new TopicManager();
  });

  it('should create topic with unique IDs', () => {
    const t1 = tm.createTopic('议题一');
    const t2 = tm.createTopic('议题二');
    expect(t1.id).not.toBe(t2.id);
  });

  it('should retrieve topics by status', () => {
    tm.createTopic('议题一');
    const t2 = tm.createTopic('议题二');
    tm.transitionTopic(t2.id, 'discussion_started');

    const proposed = tm.getTopicsByStatus(TopicStatus.PROPOSED);
    const discussing = tm.getTopicsByStatus(TopicStatus.DISCUSSING);

    expect(proposed).toHaveLength(1);
    expect(discussing).toHaveLength(1);
  });

  it('should link proposals correctly', () => {
    const topic = tm.createTopic('测试议题');
    tm.linkProposal(topic.id, 'P-001');
    expect(topic.activeProposalId).toBe('P-001');

    tm.linkProposal(topic.id, 'P-002');
    expect(topic.activeProposalId).toBe('P-002');
    expect(topic.proposalHistory).toContain('P-001');
  });

  it('should track utterance chain', () => {
    const topic = tm.createTopic('测试议题');
    tm.linkUtterance(topic.id, 'U-001');
    tm.linkUtterance(topic.id, 'U-002');
    tm.linkUtterance(topic.id, 'U-001'); // duplicate

    expect(topic.utteranceChain).toEqual(['U-001', 'U-002']);
  });

  it('should count active topics', () => {
    tm.createTopic('一');
    tm.createTopic('二');
    const t3 = tm.createTopic('三');
    tm.transitionTopic(t3.id, 'chair_verdict');
    tm.transitionTopic(t3.id, 'execution_started');
    tm.transitionTopic(t3.id, 'edit_success');

    expect(tm.getActiveCount()).toBe(2);
  });
});
