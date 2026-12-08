/**
 * 真实文件传输层 — 实现 OfficeTransport 接口
 * 把 WordAdapter 的读写操作落到磁盘上的真实文本文件，
 * 修改立即写入文件，可以用记事本/VS Code 打开看到结果。
 */
import fs from 'node:fs';

const TOOLS = {
  READ: 'office_read',
  EDIT: 'office_edit',
  SAVE: 'office_save',
  FIND: 'office_find',
  INSERT: 'office_insert',
  DELETE: 'office_delete',
  UNDO: 'office_undo',
  GET_SELECTION: 'office_get_selection',
  SET_REVISIONS: 'office_set_revisions',
};

export class FileTransport {
  constructor(filePath) {
    this.path = filePath;
    this.history = []; // 简单一层撤销栈
  }

  _read() {
    return fs.readFileSync(this.path, 'utf8');
  }

  _write(text) {
    fs.writeFileSync(this.path, text, 'utf8');
  }

  _structure(text) {
    return text.split('\n').map((line, i) => ({
      index: i + 1,
      text: line,
      hash: String(i + 1),
    }));
  }

  async call(request) {
    const doc = this._read();
    const structure = this._structure(doc);

    switch (request.tool) {
      case TOOLS.READ: {
        if (request.params.format === 'structured') {
          return {
            success: true,
            data: { paragraphs: structure, totalCount: structure.length, wordCount: doc.length },
          };
        }
        return { success: true, data: { text: doc } };
      }

      case TOOLS.FIND: {
        const needle = request.params.text;
        const matches = [];
        for (const para of structure) {
          let idx = para.text.indexOf(needle);
          while (idx !== -1) {
            matches.push({ paragraph: para.index, offset: idx });
            idx = para.text.indexOf(needle, idx + 1);
          }
        }
        return { success: true, data: { matches } };
      }

      case TOOLS.EDIT: {
        const { oldText, newText } = request.params;
        if (!doc.includes(oldText)) return { success: false, error: 'Old text not found' };
        this.history.push(doc);
        this._write(doc.replace(oldText, newText));
        return { success: true };
      }

      case TOOLS.DELETE: {
        const { oldText } = request.params;
        if (oldText) {
          if (!doc.includes(oldText)) return { success: false, error: 'Text not found' };
          this.history.push(doc);
          this._write(doc.replace(oldText, ''));
        }
        return { success: true };
      }

      case TOOLS.INSERT: {
        const { text } = request.params;
        this.history.push(doc);
        this._write(doc + text);
        return { success: true };
      }

      case TOOLS.UNDO: {
        const prev = this.history.pop();
        if (prev === undefined) return { success: false, error: 'Nothing to undo' };
        this._write(prev);
        return { success: true };
      }

      case TOOLS.SAVE:
        return { success: true }; // 已实时写盘

      case TOOLS.SET_REVISIONS:
        return { success: true }; // 文本文件无修订模式，接受即可

      case TOOLS.GET_SELECTION:
        return { success: false, error: 'No selection in file mode' };

      default:
        return { success: false, error: `Unknown tool: ${request.tool}` };
    }
  }
}
