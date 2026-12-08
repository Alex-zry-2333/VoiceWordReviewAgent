"""word-agent — Windows 宿主机 Word COM 代理（P3）。

运行在本机，出站 WebSocket 连接 core（无需开端口）：
    python agent.py --server ws://127.0.0.1:7100/ws/word-agent --doc "C:\\path\\评审.docx"

职责：
- 接收 core 下发的 dsh-office 工具调用 → Word COM 执行 → 回读 → 回传结果
- 心跳 10s，断线指数退避重连（core 侧有离线队列，断网不丢决议）
- office_export：导出定稿（接受全部修订）与留痕（保留修订）docx，base64 回传

打包：pyinstaller --onefile agent.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import websockets

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("word-agent")

PROTOCOL_VERSION = "1"


# ============================================================================
# Word COM 封装（pywin32）
# ============================================================================


class WordCom:
    """对真实 Microsoft Word 的 COM 操作。所有方法在调用线程直接执行。"""

    def __init__(self, doc_path: str = "") -> None:
        self._word: Any = None
        self._doc: Any = None
        self._doc_path = doc_path

    # ── 连接 ────────────────────────────────────────────────────────────────

    def _ensure_word(self) -> Any:
        if self._word is None:
            import win32com.client

            self._word = win32com.client.Dispatch("Word.Application")
            self._word.Visible = True
        return self._word

    def _ensure_doc(self) -> Any:
        if self._doc is not None:
            return self._doc
        word = self._ensure_word()
        if not self._doc_path:
            raise RuntimeError("未指定文档路径")
        path = Path(self._doc_path)
        if not path.exists():
            raise RuntimeError(f"文档不存在: {path}")
        # 已在 Word 中打开则复用，否则打开
        for doc in word.Documents:
            try:
                if doc.FullName.lower() == str(path).lower():
                    self._doc = doc
                    break
            except Exception:
                continue
        if self._doc is None:
            self._doc = word.Documents.Open(str(path))
        return self._doc

    # ── 读 ──────────────────────────────────────────────────────────────────

    def read(self, fmt: str = "plain", path: str | None = None) -> dict[str, Any]:
        if path:
            self._doc_path = path
            self._doc = None  # 路径变化 → 重新打开
        doc = self._ensure_doc()

        if fmt == "structured":
            paragraphs = []
            for i in range(1, doc.Paragraphs.Count + 1):
                text = doc.Paragraphs(i).Range.Text
                clean = text.rstrip("\r\x07")
                paragraphs.append(
                    {
                        "index": i,
                        "text": clean,
                        "hash": hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16],
                    }
                )
            return {
                "paragraphs": paragraphs,
                "totalCount": len(paragraphs),
                "wordCount": doc.Characters.Count,
            }
        return {"text": doc.Content.Text}

    # ── 查找 ────────────────────────────────────────────────────────────────

    def find(self, text: str, scope: list[int] | None = None) -> dict[str, Any]:
        doc = self._ensure_doc()
        matches: list[dict[str, int]] = []
        scope_set = set(scope) if scope else None
        for i in range(1, doc.Paragraphs.Count + 1):
            if scope_set and i not in scope_set:
                continue
            para_text = doc.Paragraphs(i).Range.Text
            idx = para_text.find(text)
            while idx != -1:
                matches.append({"paragraph": i, "offset": idx})
                idx = para_text.find(text, idx + 1)
        return {"matches": matches}

    # ── 编辑 ────────────────────────────────────────────────────────────────

    def _range_at(self, paragraph: int, offset: int, length: int):
        doc = self._ensure_doc()
        para = doc.Paragraphs(paragraph)
        para_text = para.Range.Text
        if offset < 0 or offset + length > len(para_text):
            raise RuntimeError(
                f"范围越界: P{paragraph} offset={offset} length={length} 段落长={len(para_text)}"
            )
        start = para.Range.Start + offset
        return doc.Range(start, start + length), para_text

    def edit(self, params: dict[str, Any]) -> None:
        """替换：校验目标文本一致后替换（修订模式下 Word 自动留痕）。"""
        old_text = params["oldText"]
        new_text = params["newText"]
        rng, para_text = self._range_at(params["paragraph"], params["offset"], params["length"])
        actual = rng.Text
        if actual != old_text:
            # COM Range 可能含不可见字符差异，做一次宽松校验
            if para_text[params["offset"]: params["offset"] + params["length"]] != old_text:
                raise RuntimeError(
                    f"目标文本不一致: 期望 {old_text[:30]!r} 实际 {actual[:30]!r}"
                )
        rng.Text = new_text

    def delete(self, params: dict[str, Any]) -> None:
        if params.get("action") == "paragraph":
            doc = self._ensure_doc()
            doc.Paragraphs(params["paragraph"]).Range.Delete()
            return
        old_text = params.get("oldText", "")
        rng, _ = self._range_at(params["paragraph"], params["offset"], params["length"])
        if old_text and rng.Text != old_text:
            raise RuntimeError(f"目标文本不一致: 期望 {old_text[:30]!r} 实际 {rng.Text[:30]!r}")
        rng.Delete()

    def insert(self, params: dict[str, Any]) -> None:
        doc = self._ensure_doc()
        if params.get("action") == "paragraph":
            after = doc.Paragraphs(params["afterParagraph"]).Range
            after.Collapse(0)  # wdCollapseEnd
            after.InsertAfter("\r" + params["text"])
            return
        rng, _ = self._range_at(params["paragraph"], params["offset"], 0)
        rng.Text = params["text"]  # 折叠 Range 赋值即插入

    def replace_all(self, text: str) -> None:
        """全文替换（重置文档）。空文本拒绝 — 防空文档事故。"""
        if not text.strip():
            raise RuntimeError("空文本拒绝：replace_all 不允许清空文档")
        doc = self._ensure_doc()
        doc.Content.Text = text

    # ── 保存 / 撤销 / 修订 ─────────────────────────────────────────────────

    def save(self) -> None:
        self._ensure_doc().Save()

    def undo(self) -> None:
        self._ensure_doc().Undo(1)

    def set_revisions(self, enabled: bool) -> None:
        self._ensure_doc().TrackRevisions = enabled

    # ── 导出 ────────────────────────────────────────────────────────────────

    def export(self, base_name: str) -> dict[str, str]:
        """导出定稿（接受全部修订）与留痕（保留修订）docx，返回 base64。

        流程：保存当前文档 → 文件级复制一份作为留痕 → 打开副本接受修订
        另存为定稿 → 关闭副本（不影响正在评审的工作文档）。
        """
        doc = self._ensure_doc()
        doc.Save()
        src = Path(doc.FullName)

        tmp_dir = Path(tempfile.mkdtemp(prefix="vwr-export-"))
        tracked_path = tmp_dir / f"{base_name}-留痕.docx"
        final_path = tmp_dir / f"{base_name}-定稿.docx"
        try:
            shutil.copy2(src, tracked_path)

            word = self._ensure_word()
            copy_doc = word.Documents.Open(str(tracked_path), ReadOnly=False)
            try:
                copy_doc.AcceptAllRevisions()
                copy_doc.SaveAs2(str(final_path))
            finally:
                copy_doc.Close(SaveChanges=False)

            return {
                "final": base64.b64encode(final_path.read_bytes()).decode("ascii"),
                "tracked": base64.b64encode(tracked_path.read_bytes()).decode("ascii"),
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ============================================================================
# 工具分发
# ============================================================================


class ToolDispatcher:
    def __init__(self, com: WordCom) -> None:
        self._com = com

    def dispatch(self, tool: str, params: dict[str, Any]) -> Any:
        if tool == "office_read":
            return self._com.read(fmt=params.get("format", "plain"), path=params.get("path"))
        if tool == "office_find":
            return self._com.find(params["text"], params.get("scope"))
        if tool == "office_edit":
            self._com.edit(params)
            return None
        if tool == "office_delete":
            self._com.delete(params)
            return None
        if tool == "office_insert":
            self._com.insert(params)
            return None
        if tool == "office_save":
            self._com.save()
            return None
        if tool == "office_undo":
            self._com.undo()
            return None
        if tool == "office_set_revisions":
            self._com.set_revisions(bool(params.get("enabled")))
            return None
        if tool == "replace_all":
            self._com.replace_all(params.get("text", ""))
            return None
        if tool == "office_export":
            return self._com.export(params.get("baseName", "评审会"))
        raise RuntimeError(f"Unknown tool: {tool}")


# ============================================================================
# WebSocket 客户端（出站连接 core，断线重连）
# ============================================================================


async def run_agent(server_url: str, doc_path: str, token: str) -> None:
    com = WordCom(doc_path)
    dispatcher = ToolDispatcher(com)

    url = f"{server_url}?v={PROTOCOL_VERSION}"
    if token:
        url += f"&token={token}"

    backoff = 1.0
    while True:
        try:
            async with websockets.connect(url, ping_interval=None, max_size=64 * 1024 * 1024) as ws:
                logger.info("已连接 core: %s", server_url)
                backoff = 1.0
                heartbeat_task = asyncio.create_task(_heartbeat(ws))
                try:
                    async for raw in ws:
                        message = json.loads(raw)
                        if message.get("type") == "heartbeat":
                            continue
                        reply = await _execute(dispatcher, message)
                        await ws.send(json.dumps(reply, ensure_ascii=False))
                finally:
                    heartbeat_task.cancel()
        except (websockets.ConnectionClosed, OSError) as error:
            logger.warning("连接断开（%s），%.0f 秒后重连…", error, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
        except Exception as error:  # noqa: BLE001
            logger.exception("异常：%s", error)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


async def _heartbeat(ws: Any) -> None:
    while True:
        await asyncio.sleep(10)
        try:
            await ws.send(json.dumps({"type": "heartbeat", "ts": time.time()}))
        except Exception:
            return


async def _execute(dispatcher: ToolDispatcher, message: dict[str, Any]) -> dict[str, Any]:
    op_id = message.get("id", "")
    tool = message.get("tool", "")
    params = message.get("params", {}) or {}
    try:
        # COM 是线程亲和的阻塞调用，丢到线程里跑，避免卡住心跳
        data = await asyncio.to_thread(dispatcher.dispatch, tool, params)
        return {"id": op_id, "success": True, "data": data}
    except Exception as error:  # noqa: BLE001
        logger.warning("工具执行失败 %s: %s", tool, error)
        return {"id": op_id, "success": False, "error": str(error)}


def main() -> None:
    parser = argparse.ArgumentParser(description="VoiceWordReviewAgent word-agent")
    parser.add_argument("--server", default="ws://127.0.0.1:7100/ws/word-agent")
    parser.add_argument("--doc", default="", help="要评审的 .docx 绝对路径")
    parser.add_argument("--token", default="")
    args = parser.parse_args()

    if sys.platform != "win32":
        logger.error("word-agent 只能运行在装了 Microsoft Word 的 Windows 宿主机上")
        sys.exit(1)

    logger.info("word-agent 启动，文档: %s", args.doc or "（待 core 下发）")
    asyncio.run(run_agent(args.server, args.doc, args.token))


if __name__ == "__main__":
    main()
