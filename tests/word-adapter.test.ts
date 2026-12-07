/**
 * Word 适配器单元测试
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { WordAdapter, MockOfficeTransport } from '../src/editor/word-adapter.js';
import { EditOperationType } from '../src/types/index.js';

const SAMPLE_DOC = `项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容。
二、系统主要技术指标达到国际领先水平。
三、专家组一致认为项目成果优秀。
四、建议进一步开展系统长期运行稳定性验证。`;

describe('WordAdapter', () => {
  let adapter: WordAdapter;
  let transport: MockOfficeTransport;

  beforeEach(() => {
    transport = new MockOfficeTransport(SAMPLE_DOC);
    adapter = new WordAdapter(transport);
  });

  it('should connect and read document', async () => {
    await adapter.connect();
    const text = await adapter.getText();
    expect(text).toContain('项目验收专家意见');
    expect(text).toContain('国际领先水平');
  });

  it('should read document structure', async () => {
    await adapter.connect();
    const structure = await adapter.getStructure();
    expect(structure.paragraphs.length).toBeGreaterThan(3);
    expect(structure.paragraphs[0].text).toBe('项目验收专家意见');
  });

  it('should execute replace edit', async () => {
    await adapter.connect();

    const result = await adapter.executeEdit({
      type: EditOperationType.REPLACE,
      target: { searchText: '国际领先水平' },
      oldText: '国际领先水平',
      newText: '满足任务书要求',
    });

    expect(result.success).toBe(true);

    const newText = await adapter.getText();
    expect(newText).toContain('满足任务书要求');
    expect(newText).not.toContain('国际领先水平');
  });

  it('should verify edit correctly', async () => {
    await adapter.connect();

    const operation = {
      type: EditOperationType.REPLACE,
      target: { searchText: '国际领先水平' },
      oldText: '国际领先水平',
      newText: '满足任务书要求',
    };

    await adapter.executeEdit(operation);
    const verified = await adapter.verifyEdit(operation);
    expect(verified).toBe(true);
  });

  it('should fail edit for non-existent text', async () => {
    await adapter.connect();

    const result = await adapter.executeEdit({
      type: EditOperationType.REPLACE,
      target: {},
      oldText: '不存在的文字',
      newText: '替换',
    });

    expect(result.success).toBe(false);
    expect(result.errorCode).toBe('TARGET_NOT_FOUND');
  });

  it('should delete text', async () => {
    await adapter.connect();

    const result = await adapter.executeEdit({
      type: EditOperationType.DELETE,
      target: { searchText: '国际领先水平' },
      oldText: '国际领先水平',
    });

    expect(result.success).toBe(true);
    const text = await adapter.getText();
    expect(text).not.toContain('国际领先水平');
  });

  it('should find text occurrences', async () => {
    await adapter.connect();

    const matches = await adapter.findText('国际领先水平');
    expect(matches.length).toBe(1);
    expect(matches[0].paragraph).toBeGreaterThan(0);
  });

  it('should handle paragraph-targeted edit with validation', async () => {
    await adapter.connect();

    // 段落定位 + 起始文本校验
    const result = await adapter.executeEdit({
      type: EditOperationType.REPLACE,
      target: {
        paragraphIndex: 4,
        paragraphStartText: '二、系统主要技术指标',
        searchText: '国际领先水平',
      },
      oldText: '国际领先水平',
      newText: '满足任务书规定的要求',
    });

    expect(result.success).toBe(true);
    const text = await adapter.getText();
    expect(text).toContain('满足任务书规定的要求');
  });

  it('should reject paragraph edit when content has changed', async () => {
    await adapter.connect();

    // 段落定位但起始文本不匹配
    const result = await adapter.executeEdit({
      type: EditOperationType.REPLACE,
      target: {
        paragraphIndex: 4,
        paragraphStartText: '已被修改的内容',
        searchText: '国际领先水平',
      },
      oldText: '国际领先水平',
      newText: '替换',
    });

    expect(result.success).toBe(false);
    expect(result.errorCode).toBe('TARGET_NOT_FOUND');
  });
});

describe('MockOfficeTransport', () => {
  it('should track all calls', async () => {
    const transport = new MockOfficeTransport('测试文本');
    const adapter = new WordAdapter(transport);
    await adapter.connect();

    await adapter.executeEdit({
      type: EditOperationType.REPLACE,
      target: { searchText: '测试' },
      oldText: '测试',
      newText: '验证',
    });

    const log = transport.getCallLog();
    expect(log.length).toBeGreaterThan(1);
    expect(log[0].tool).toBe('office_read');
  });

  it('should set and get document', () => {
    const transport = new MockOfficeTransport();
    transport.setDocument('第一段\n第二段\n第三段');
    expect(transport.getDocumentText()).toBe('第一段\n第二段\n第三段');
  });
});
