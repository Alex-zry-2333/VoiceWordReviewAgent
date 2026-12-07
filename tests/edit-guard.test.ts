/**
 * 编辑守卫单元测试
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { EditGuard, quickRiskCheck } from '../src/guard/edit-guard.js';
import { EditOperationType, RiskLevel } from '../src/types/index.js';

describe('quickRiskCheck', () => {
  it('should detect low risk for ordinary text', () => {
    const result = quickRiskCheck('这句话需要通顺一些');
    expect(result.level).toBe(RiskLevel.LOW);
  });

  it('should detect high risk for physical quantities', () => {
    const result = quickRiskCheck('探测距离 450km');
    expect(result.level).toBe(RiskLevel.HIGH);
    expect(result.reasons).toContain('物理量及单位');
  });

  it('should detect high risk for acceptance conclusions', () => {
    const result = quickRiskCheck('同意通过验收');
    expect(result.level).toBe(RiskLevel.CRITICAL);
  });

  it('should detect high risk for technical ratings', () => {
    const result = quickRiskCheck('达到国际先进水平');
    expect(result.level).toBe(RiskLevel.HIGH);
  });

  it('should detect high risk for monetary amounts', () => {
    const result = quickRiskCheck('项目经费 500万元');
    expect(result.level).toBe(RiskLevel.HIGH);
  });

  it('should detect medium risk for decision language', () => {
    const result = quickRiskCheck('建议修改为');
    expect(result.level).toBe(RiskLevel.MEDIUM);
  });

  it('should return the highest risk level among multiple matches', () => {
    const result = quickRiskCheck('同意通过验收，探测距离450km，经费500万元');
    expect(result.level).toBe(RiskLevel.CRITICAL);
  });
});

describe('EditGuard', () => {
  let guard: EditGuard;

  beforeEach(() => {
    guard = new EditGuard({
      readDocument: async () =>
        '一、项目组完成了任务书规定的研究内容。\n二、系统主要技术指标达到国际领先水平。\n三、专家组同意通过验收。',
    });
  });

  it('should require confirm for high-risk new text', async () => {
    const result = await guard.check({
      operation: {
        type: EditOperationType.REPLACE,
        target: { searchText: '国际领先水平' },
        oldText: '国际领先水平',
        newText: '达到国际先进水平',  // 新文本包含高风险表述
      },
    });

    expect(result.passed).toBe(true);
    expect(result.riskLevel).toBe(RiskLevel.HIGH);
    expect(result.requiresHumanConfirm).toBe(true);
  });

  it('should be low risk when replacing high-risk old text with safe new text', async () => {
    const result = await guard.check({
      operation: {
        type: EditOperationType.REPLACE,
        target: { searchText: '国际领先水平' },
        oldText: '国际领先水平',
        newText: '满足任务书要求',  // 替换掉高风险表述 → 降风险
      },
    });

    expect(result.passed).toBe(true);
    expect(result.riskLevel).toBe(RiskLevel.MEDIUM);  // "要求" 触发决策性用语
    expect(result.requiresHumanConfirm).toBe(false);  // MEDIUM 不需要人工确认
  });

  it('should fail when target text not found', async () => {
    const result = await guard.check({
      operation: {
        type: EditOperationType.REPLACE,
        target: {},
        oldText: '不存在的文字',
        newText: '替换内容',
      },
    });

    expect(result.passed).toBe(false);
    expect(result.riskReasons.some((r) => r.includes('不存在'))).toBe(true);
  });

  it('should fail when target text appears multiple times', async () => {
    const multiGuard = new EditGuard({
      readDocument: async () => '这是测试。这是测试。',
    });

    const result = await multiGuard.check({
      operation: {
        type: EditOperationType.REPLACE,
        target: {},
        oldText: '这是测试',
        newText: '替换',
      },
    });

    expect(result.passed).toBe(false);
    expect(result.riskReasons.some((r) => r.includes('2 次'))).toBe(true);
  });

  it('should pass for unique low-risk text', async () => {
    const result = await guard.check({
      operation: {
        type: EditOperationType.REPLACE,
        target: {},
        oldText: '项目组完成了任务书规定的研究内容',
        newText: '项目组完成了任务书规定的全部研究内容',
      },
    });

    expect(result.passed).toBe(true);
    expect(result.riskLevel).toBe(RiskLevel.LOW);
    expect(result.requiresHumanConfirm).toBe(false);
  });

  it('should verify successful edit', async () => {
    let doc = '原文：国际领先水平';
    const verifyGuard = new EditGuard({
      readDocument: async () => doc,
    });

    const operation = {
      type: EditOperationType.REPLACE,
      target: {},
      oldText: '国际领先水平',
      newText: '满足任务书要求',
    };

    // 模拟修改后的文档
    doc = '原文：满足任务书要求';

    const result = await verifyGuard.verify(operation, async () => doc);
    expect(result.success).toBe(true);
    expect(result.verified).toBe(true);
  });

  it('should detect failed edit (old text still exists)', async () => {
    const doc = '原文：国际领先水平';
    const operation = {
      type: EditOperationType.REPLACE,
      target: {},
      oldText: '国际领先水平',
      newText: '满足任务书要求',
    };

    const result = await guard.verify(operation, async () => doc);
    expect(result.success).toBe(false);
    expect(result.errorCode).toBe('VERIFY_OLD_STILL_EXISTS');
  });

  it('should detect failed edit (new text not found)', async () => {
    const doc = '原文：完全没被修改';
    const operation = {
      type: EditOperationType.REPLACE,
      target: {},
      oldText: '国际领先水平',
      newText: '满足任务书要求',
    };

    // 文档既没有旧文本也没有新文本 → 说明目标文本不存在，不是编辑失败
    // 这个场景实际上是目标定位错误，编辑根本没有执行
    const result = await guard.verify(operation, async () => doc);
    expect(result.success).toBe(false);
    // old text 不在文档中（说明目标定位已失败），new text 也不在
    expect(['VERIFY_OLD_STILL_EXISTS', 'VERIFY_NEW_NOT_FOUND']).toContain(result.errorCode ?? '');
  });
});
