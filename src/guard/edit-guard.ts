/**
 * 编辑守卫 — 防止 AI 擅自修改高风险内容
 * 
 * 职责：
 * 1. 检查编辑目标是否命中高风险模式
 * 2. 校验目标文本在文档中存在且唯一
 * 3. 修改后回读验证
 * 4. 执行频率限制和重复检测
 * 
 * @module guard/edit-guard
 */

import {
  EditOperation,
  EditTarget,
  RiskLevel,
  Decision,
  ExecutionResult,
  EditOperationType,
} from '../types/index.js';

// ============================================================================
// 高风险模式定义
// ============================================================================

interface RiskPattern {
  pattern: RegExp;
  level: RiskLevel;
  description: string;
}

const HIGH_RISK_PATTERNS: RiskPattern[] = [
  {
    pattern: /\d+(\.\d+)?\s*(ms|s|min|h|km|m|mm|cm|GHz|MHz|dB|dBZ|m\/s|km\/h|°|℃|°C|kW|MW)/i,
    level: RiskLevel.HIGH,
    description: '物理量及单位',
  },
  {
    pattern: /第[一二三四五六七八九十百\d]+条/,
    level: RiskLevel.MEDIUM,
    description: '条款编号引用',
  },
  {
    pattern: /(通过|不通过|合格|不合格|优秀|良好|达标|未达标)/,
    level: RiskLevel.HIGH,
    description: '验收结论性用语',
  },
  {
    pattern: /[0-9]+(\.[0-9]+)?\s*(万元|亿元|万|亿|元)/,
    level: RiskLevel.HIGH,
    description: '经费金额',
  },
  {
    pattern: /(国际领先|国内领先|国际先进|国内先进|世界领先|国际一流)/,
    level: RiskLevel.HIGH,
    description: '技术水平评级',
  },
  {
    pattern: /(同意|不同意|建议|要求|决定|批准|驳回)/,
    level: RiskLevel.MEDIUM,
    description: '决策性用语',
  },
  {
    pattern: /\d+(\.\d+)?%/,
    level: RiskLevel.MEDIUM,
    description: '百分比数据',
  },
];

const CRITICAL_PATTERNS: RiskPattern[] = [
  {
    pattern: /(同意通过验收|不同意通过验收|建议通过|不建议通过)/,
    level: RiskLevel.CRITICAL,
    description: '最终验收结论',
  },
  {
    pattern: /(签字|签名|盖章|公章)/,
    level: RiskLevel.CRITICAL,
    description: '签署相关',
  },
];

// ============================================================================
// 守卫接口
// ============================================================================

export interface GuardCallbacks {
  /** 读取文档当前内容（用于验证目标存在） */
  readDocument?: () => Promise<string>;
  /** 读取指定段落 */
  readParagraph?: (index: number) => Promise<string>;
  /** 审计日志 */
  onAudit?: (event: string, payload: Record<string, unknown>) => void;
}

export interface GuardCheckInput {
  operation: EditOperation;
  decision?: Decision;
}

export interface GuardCheckOutput {
  passed: boolean;
  riskLevel: RiskLevel;
  requiresHumanConfirm: boolean;
  riskReasons: string[];
  suggestions: string[];
}

// ============================================================================
// 编辑守卫实现
// ============================================================================

export class EditGuard {
  private callbacks: GuardCallbacks;
  private recentEdits: Map<string, number> = new Map(); // 用于重复检测
  private maxEditsPerMinute: number;

  constructor(callbacks: GuardCallbacks = {}, maxEditsPerMinute = 10) {
    this.callbacks = callbacks;
    this.maxEditsPerMinute = maxEditsPerMinute;
  }

  /**
   * 执行完整守卫检查
   */
  async check(input: GuardCheckInput): Promise<GuardCheckOutput> {
    const { operation } = input;
    const riskReasons: string[] = [];
    const suggestions: string[] = [];
    let maxRiskLevel = RiskLevel.LOW;

    // ── 检查 1: 风险模式匹配（仅评估新文本 — 替换掉高风险旧文本是降风险操作） ──
    const riskText = operation.newText ?? '';
    for (const rp of [...CRITICAL_PATTERNS, ...HIGH_RISK_PATTERNS]) {
      if (rp.pattern.test(riskText)) {
        riskReasons.push(`${rp.description} (${rp.level})`);
        if (this.compareRisk(rp.level, maxRiskLevel) > 0) {
          maxRiskLevel = rp.level;
        }
      }
    }

    // ── 检查 2: 目标文本存在性 ──
    if (this.callbacks.readDocument) {
      const docContent = await this.callbacks.readDocument();
      const occurrences = this.countOccurrences(docContent, operation.oldText);

      if (occurrences === 0) {
        return {
          passed: false,
          riskLevel: maxRiskLevel,
          requiresHumanConfirm: false,
          riskReasons: [...riskReasons, `目标文本不存在于文档中: "${operation.oldText.substring(0, 50)}..."`],
          suggestions: ['请重新确认目标文本', '文档可能已被手动修改'],
        };
      }

      if (occurrences > 1) {
        return {
          passed: false,
          riskLevel: maxRiskLevel,
          requiresHumanConfirm: false,
          riskReasons: [...riskReasons, `目标文本在文档中出现 ${occurrences} 次，无法唯一定位`],
          suggestions: ['请提供更多上下文', '建议指定段落范围'],
        };
      }
    }

    // ── 检查 3: 目标段落校验（如果有段落定位信息） ──
    if (operation.target.paragraphIndex !== undefined && this.callbacks.readParagraph) {
      const paragraphContent = await this.callbacks.readParagraph(operation.target.paragraphIndex);
      if (operation.target.paragraphStartText) {
        const expected = operation.target.paragraphStartText.substring(0, 20);
        const actual = paragraphContent.substring(0, 20);
        if (!actual.includes(expected) && !expected.includes(actual)) {
          return {
            passed: false,
            riskLevel: maxRiskLevel,
            requiresHumanConfirm: false,
            riskReasons: [...riskReasons, `段落校验失败: P${operation.target.paragraphIndex} 内容已变化`],
            suggestions: ['段落可能已被手动编辑', '请重新读取文档'],
          };
        }
      }
    }

    // ── 检查 4: 频率限制 ──
    const now = Date.now();
    const editKey = `${operation.type}:${operation.oldText.substring(0, 30)}`;
    const recentCount = this.recentEdits.get(editKey) ?? 0;

    if (recentCount >= this.maxEditsPerMinute) {
      return {
        passed: false,
        riskLevel: maxRiskLevel,
        requiresHumanConfirm: false,
        riskReasons: [...riskReasons, '编辑频率过高，可能存在循环'],
        suggestions: ['请人工检查最近的修改记录'],
      };
    }

    // ── 汇总 ──
    const requiresHumanConfirm =
      maxRiskLevel === RiskLevel.HIGH ||
      maxRiskLevel === RiskLevel.CRITICAL;

    if (maxRiskLevel === RiskLevel.CRITICAL) {
      suggestions.push('⚠️ 涉及最终结论或签署，强烈建议逐字确认');
    }

    const result: GuardCheckOutput = {
      passed: riskReasons.length === 0 || maxRiskLevel !== RiskLevel.CRITICAL,
      riskLevel: maxRiskLevel,
      requiresHumanConfirm,
      riskReasons,
      suggestions,
    };

    // 记录本次检查
    this.recentEdits.set(editKey, recentCount + 1);
    setTimeout(() => {
      const count = this.recentEdits.get(editKey);
      if (count && count > 0) {
        this.recentEdits.set(editKey, count - 1);
      }
    }, 60000);

    this.callbacks.onAudit?.(
      result.passed ? 'guard.passed' : 'guard.failed',
      {
        operationType: operation.type,
        riskLevel: maxRiskLevel,
        riskReasons,
      },
    );

    return result;
  }

  /**
   * 回读验证 — 修改后确认结果一致
   */
  async verify(
    operation: EditOperation,
    readDocument: () => Promise<string>,
  ): Promise<ExecutionResult> {
    const startTime = Date.now();

    try {
      const content = await readDocument();

      // 检查 oldText 已被替换
      const oldStillExists = content.includes(operation.oldText);
      // 检查 newText 已存在
      const newExists = operation.newText ? content.includes(operation.newText) : true;

      if (oldStillExists) {
        return {
          success: false,
          verified: false,
          error: `修改后原文本仍存在: "${operation.oldText.substring(0, 50)}..."`,
          errorCode: 'VERIFY_OLD_STILL_EXISTS',
          durationMs: Date.now() - startTime,
        };
      }

      if (!newExists) {
        return {
          success: false,
          verified: false,
          error: `修改后新文本未找到: "${operation.newText?.substring(0, 50)}..."`,
          errorCode: 'VERIFY_NEW_NOT_FOUND',
          durationMs: Date.now() - startTime,
        };
      }

      return {
        success: true,
        verified: true,
        actualOldText: operation.oldText,
        actualNewText: operation.newText,
        durationMs: Date.now() - startTime,
      };
    } catch (error) {
      return {
        success: false,
        verified: false,
        error: `Verification error: ${error}`,
        errorCode: 'VERIFY_ERROR',
        durationMs: Date.now() - startTime,
      };
    }
  }

  /** 比较风险等级 */
  private compareRisk(a: RiskLevel, b: RiskLevel): number {
    const order = { [RiskLevel.LOW]: 0, [RiskLevel.MEDIUM]: 1, [RiskLevel.HIGH]: 2, [RiskLevel.CRITICAL]: 3 };
    return order[a] - order[b];
  }

  /** 统计文本出现次数 */
  private countOccurrences(haystack: string, needle: string): number {
    if (!needle) return 0;
    return haystack.split(needle).length - 1;
  }
}

// ============================================================================
// 便捷函数
// ============================================================================

/** 快速风险检测（不读取文档） */
export function quickRiskCheck(text: string): { level: RiskLevel; reasons: string[] } {
  let level = RiskLevel.LOW;
  const reasons: string[] = [];

  for (const rp of [...CRITICAL_PATTERNS, ...HIGH_RISK_PATTERNS]) {
    if (rp.pattern.test(text)) {
      reasons.push(rp.description);
      const order = { [RiskLevel.LOW]: 0, [RiskLevel.MEDIUM]: 1, [RiskLevel.HIGH]: 2, [RiskLevel.CRITICAL]: 3 };
      if (order[rp.level] > order[level]) {
        level = rp.level;
      }
    }
  }

  return { level, reasons };
}
