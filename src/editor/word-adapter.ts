/**
 * Word 编辑适配器 — 封装 dsh-office 的 COM 操作
 * 
 * 提供高层编辑接口，底层通过 dsh-office 的 stdin/stdout JSON 协议
 * 与 C# OfficeHelper 通信，最终调用 Word COM 对象模型。
 * 
 * @module editor/word-adapter
 */

import {
  EditOperation,
  EditOperationType,
  EditTarget,
  ExecutionResult,
  FormatInstruction,
} from '../types/index.js';

// ============================================================================
// dsh-office 工具接口（底层 JSON 协议）
// ============================================================================

/** dsh-office 工具调用请求 */
interface DshOfficeRequest {
  tool: string;
  params: Record<string, unknown>;
}

/** dsh-office 工具调用响应 */
interface DshOfficeResponse {
  success: boolean;
  data?: unknown;
  error?: string;
}

/** dsh-office 已提供的工具 */
export const DSH_OFFICE_TOOLS = {
  READ: 'office_read',
  EDIT: 'office_edit',
  SAVE: 'office_save',
  FIND: 'office_find',
  SELECT: 'office_select',
  FORMAT: 'office_format',
  INSERT: 'office_insert',
  DELETE: 'office_delete',
  UNDO: 'office_undo',
  GET_SELECTION: 'office_get_selection',
} as const;

// ============================================================================
// 适配器接口
// ============================================================================

/** 底层通信接口（可替换为 mock 用于测试） */
export interface OfficeTransport {
  call(request: DshOfficeRequest): Promise<DshOfficeResponse>;
}

/** 文档段落结构 */
export interface DocumentParagraph {
  index: number;
  text: string;
  hash: string;
  style?: string;
}

/** 文档结构 */
export interface DocumentStructure {
  paragraphs: DocumentParagraph[];
  totalCount: number;
  wordCount: number;
}

// ============================================================================
// Word 编辑适配器
// ============================================================================

export class WordAdapter {
  private transport: OfficeTransport;
  private documentPath: string | null = null;
  private structureCache: DocumentStructure | null = null;
  private cacheDirty: boolean = true;

  constructor(transport: OfficeTransport) {
    this.transport = transport;
  }

  /** 连接 Word 文档 */
  async connect(documentPath?: string): Promise<boolean> {
    if (documentPath) {
      this.documentPath = documentPath;
    }

    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.READ,
      params: { path: this.documentPath },
    });

    if (response.success) {
      this.cacheDirty = true;
      await this.refreshStructure();
    }

    return response.success;
  }

  /** 刷新文档结构缓存 */
  async refreshStructure(): Promise<DocumentStructure> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.READ,
      params: { format: 'structured' },
    });

    if (!response.success || !response.data) {
      throw new Error(`Failed to read document structure: ${response.error}`);
    }

    this.structureCache = response.data as DocumentStructure;
    this.cacheDirty = false;
    return this.structureCache;
  }

  /** 获取文档纯文本 */
  async getText(): Promise<string> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.READ,
      params: { format: 'plain' },
    });

    if (!response.success) {
      throw new Error(`Failed to read document: ${response.error}`);
    }

    return (response.data as { text: string }).text;
  }

  /** 获取文档结构 */
  async getStructure(): Promise<DocumentStructure> {
    if (this.cacheDirty || !this.structureCache) {
      return this.refreshStructure();
    }
    return this.structureCache;
  }

  /**
   * 执行编辑操作（核心接口）
   * 
   * 流程：定位 → 校验 → 执行 → 回读
   */
  async executeEdit(operation: EditOperation): Promise<ExecutionResult> {
    const startTime = Date.now();

    try {
      // Step 1: 定位目标
      const target = await this.resolveTarget(operation.target, operation.oldText);
      if (!target) {
        return {
          success: false,
          verified: false,
          error: `Cannot locate target text: "${operation.oldText.substring(0, 50)}"`,
          errorCode: 'TARGET_NOT_FOUND',
          durationMs: Date.now() - startTime,
        };
      }

      // Step 2: 执行编辑
      let response: DshOfficeResponse;
      switch (operation.type) {
        case EditOperationType.REPLACE:
          response = await this.replaceText(target, operation.oldText, operation.newText ?? '');
          break;
        case EditOperationType.DELETE:
          response = await this.deleteText(target, operation.oldText);
          break;
        case EditOperationType.INSERT:
          response = await this.insertText(target, operation.newText ?? '');
          break;
        case EditOperationType.FORMAT:
          response = await this.applyFormat(target, operation.format!);
          break;
        case EditOperationType.INSERT_PARAGRAPH:
          response = await this.insertParagraph(target, operation.newText ?? '');
          break;
        case EditOperationType.DELETE_PARAGRAPH:
          response = await this.deleteParagraph(target);
          break;
        default:
          return {
            success: false,
            verified: false,
            error: `Unknown operation type: ${operation.type}`,
            errorCode: 'UNKNOWN_OPERATION',
            durationMs: Date.now() - startTime,
          };
      }

      if (!response.success) {
        return {
          success: false,
          verified: false,
          error: response.error ?? 'Edit operation failed',
          errorCode: 'EDIT_FAILED',
          durationMs: Date.now() - startTime,
        };
      }

      // Step 3: 标记缓存失效
      this.cacheDirty = true;

      return {
        success: true,
        verified: false, // 由调用方进行回读验证
        actualOldText: operation.oldText,
        actualNewText: operation.newText,
        durationMs: Date.now() - startTime,
      };
    } catch (error) {
      return {
        success: false,
        verified: false,
        error: `Edit exception: ${error}`,
        errorCode: 'EDIT_EXCEPTION',
        durationMs: Date.now() - startTime,
      };
    }
  }

  /**
   * 回读验证
   */
  async verifyEdit(operation: EditOperation): Promise<boolean> {
    const text = await this.getText();

    if (operation.type === EditOperationType.DELETE) {
      return !text.includes(operation.oldText);
    }

    if (operation.type === EditOperationType.REPLACE) {
      const oldGone = !text.includes(operation.oldText);
      const newPresent = text.includes(operation.newText ?? '');
      return oldGone && newPresent;
    }

    if (operation.type === EditOperationType.INSERT) {
      return text.includes(operation.newText ?? '');
    }

    return true; // FORMAT 等操作不做文本验证
  }

  /** 搜索文本位置 */
  async findText(
    searchText: string,
    scope?: number[],
  ): Promise<{ paragraph: number; offset: number }[]> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.FIND,
      params: { text: searchText, scope },
    });

    if (!response.success) return [];
    return (response.data as { matches: { paragraph: number; offset: number }[] }).matches;
  }

  /** 撤销上次编辑 */
  async undo(): Promise<boolean> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.UNDO,
      params: {},
    });
    this.cacheDirty = true;
    return response.success;
  }

  /** 保存文档 */
  async save(): Promise<boolean> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.SAVE,
      params: {},
    });
    return response.success;
  }

  /** 设置修订痕迹 */
  async setTrackRevisions(enable: boolean): Promise<boolean> {
    const response = await this.transport.call({
      tool: 'office_set_revisions',
      params: { enabled: enable },
    });
    return response.success;
  }

  /** 获取当前选中区域 */
  async getSelection(): Promise<{ text: string; paragraph: number; start: number; end: number } | null> {
    const response = await this.transport.call({
      tool: DSH_OFFICE_TOOLS.GET_SELECTION,
      params: {},
    });

    if (!response.success || !response.data) return null;
    return response.data as { text: string; paragraph: number; start: number; end: number };
  }

  // ============================================================================
  // 私有方法：具体操作实现
  // ============================================================================

  /** 解析编辑目标 */
  private async resolveTarget(
    target: EditTarget,
    oldText: string,
  ): Promise<{ paragraph: number; offset: number; length: number } | null> {
    // 优先使用段落定位
    if (target.paragraphIndex !== undefined && target.paragraphStartText) {
      const structure = await this.getStructure();
      const para = structure.paragraphs[target.paragraphIndex - 1]; // 1-based

      if (!para) return null;

      // 校验段落内容
      if (!para.text.includes(target.paragraphStartText)) {
        return null; // 段落内容已变化
      }

      const offset = para.text.indexOf(oldText);
      if (offset === -1) return null;

      return { paragraph: target.paragraphIndex, offset, length: oldText.length };
    }

    // 使用搜索文本定位
    if (target.searchText) {
      const matches = await this.findText(target.searchText, target.searchScope);
      if (matches.length === 1) {
        const offset = target.searchText.indexOf(oldText);
        return {
          paragraph: matches[0].paragraph,
          offset: matches[0].offset + Math.max(0, offset),
          length: oldText.length,
        };
      }
      return null;
    }

    // 全局搜索 oldText
    const matches = await this.findText(oldText);
    if (matches.length === 1) {
      return {
        paragraph: matches[0].paragraph,
        offset: matches[0].offset,
        length: oldText.length,
      };
    }

    return null;
  }

  /** 替换文本 */
  private async replaceText(
    target: { paragraph: number; offset: number; length: number },
    oldText: string,
    newText: string,
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.EDIT,
      params: {
        action: 'replace',
        paragraph: target.paragraph,
        offset: target.offset,
        length: target.length,
        oldText, // 用于校验
        newText,
      },
    });
  }

  /** 删除文本 */
  private async deleteText(
    target: { paragraph: number; offset: number; length: number },
    oldText: string,
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.DELETE,
      params: {
        paragraph: target.paragraph,
        offset: target.offset,
        length: target.length,
        oldText,
      },
    });
  }

  /** 插入文本 */
  private async insertText(
    target: { paragraph: number; offset: number },
    text: string,
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.INSERT,
      params: {
        paragraph: target.paragraph,
        offset: target.offset,
        text,
      },
    });
  }

  /** 应用格式 */
  private async applyFormat(
    target: { paragraph: number; offset: number; length: number },
    format: FormatInstruction,
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.FORMAT,
      params: {
        paragraph: target.paragraph,
        offset: target.offset,
        length: target.length,
        ...format,
      },
    });
  }

  /** 插入段落 */
  private async insertParagraph(
    target: { paragraph: number },
    text: string,
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.INSERT,
      params: {
        action: 'paragraph',
        afterParagraph: target.paragraph,
        text,
      },
    });
  }

  /** 删除段落 */
  private async deleteParagraph(
    target: { paragraph: number },
  ): Promise<DshOfficeResponse> {
    return this.transport.call({
      tool: DSH_OFFICE_TOOLS.DELETE,
      params: {
        action: 'paragraph',
        paragraph: target.paragraph,
      },
    });
  }
}

// ============================================================================
// Mock Transport（用于开发和测试）
// ============================================================================

export class MockOfficeTransport implements OfficeTransport {
  private documentText: string = '';
  private structure: DocumentParagraph[] = [];
  private callLog: DshOfficeRequest[] = [];

  constructor(initialText: string = '') {
    this.setDocument(initialText);
  }

  setDocument(text: string): void {
    this.documentText = text;
    this.structure = text
      .split('\n')
      .map((line, i) => ({
        index: i + 1,
        text: line,
        hash: this.simpleHash(line),
      }));
  }

  getDocumentText(): string {
    return this.documentText;
  }

  getCallLog(): DshOfficeRequest[] {
    return this.callLog;
  }

  clearLog(): void {
    this.callLog = [];
  }

  async call(request: DshOfficeRequest): Promise<DshOfficeResponse> {
    this.callLog.push(request);

    switch (request.tool) {
      case DSH_OFFICE_TOOLS.READ:
        if (request.params.format === 'structured') {
          return {
            success: true,
            data: {
              paragraphs: this.structure,
              totalCount: this.structure.length,
              wordCount: this.documentText.length,
            },
          };
        }
        return { success: true, data: { text: this.documentText } };

      case DSH_OFFICE_TOOLS.FIND: {
        const text = request.params.text as string;
        const matches: { paragraph: number; offset: number }[] = [];
        for (const para of this.structure) {
          let idx = para.text.indexOf(text);
          while (idx !== -1) {
            matches.push({ paragraph: para.index, offset: idx });
            idx = para.text.indexOf(text, idx + 1);
          }
        }
        return { success: true, data: { matches } };
      }

      case DSH_OFFICE_TOOLS.EDIT: {
        const { oldText, newText } = request.params as { oldText: string; newText: string };
        if (!this.documentText.includes(oldText)) {
          return { success: false, error: 'Old text not found' };
        }
        this.documentText = this.documentText.replace(oldText, newText);
        this.setDocument(this.documentText);
        return { success: true };
      }

      case DSH_OFFICE_TOOLS.DELETE: {
        const { oldText } = request.params as { oldText?: string };
        if (oldText) {
          if (!this.documentText.includes(oldText)) {
            return { success: false, error: 'Text not found' };
          }
          this.documentText = this.documentText.replace(oldText, '');
          this.setDocument(this.documentText);
        }
        return { success: true };
      }

      case DSH_OFFICE_TOOLS.INSERT: {
        const { text } = request.params as { text: string };
        this.documentText += text;
        this.setDocument(this.documentText);
        return { success: true };
      }

      case DSH_OFFICE_TOOLS.SAVE:
        return { success: true };

      case DSH_OFFICE_TOOLS.UNDO:
        return { success: true };

      default:
        return { success: false, error: `Unknown tool: ${request.tool}` };
    }
  }

  private simpleHash(s: string): string {
    let hash = 0;
    for (let i = 0; i < s.length; i++) {
      const char = s.charCodeAt(i);
      hash = ((hash << 5) - hash + char) | 0;
    }
    return hash.toString(36);
  }
}
