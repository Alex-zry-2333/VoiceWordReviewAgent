"""Word 编辑适配器 — 由 src/editor/word-adapter.ts 1:1 迁移。

提供高层编辑接口。P1 阶段底层仍是可注入的 OfficeTransport
（测试用 MockOfficeTransport）；P3 将替换为连接 word-agent 的 WebSocket transport，
适配器本身逻辑不变。
"""

from __future__ import annotations

import time
from typing import Any, Optional, Protocol

from pydantic import BaseModel, Field

from .models import (
    EditOperation,
    EditOperationType,
    EditTarget,
    ExecutionResult,
    FormatInstruction,
)

# ============================================================================
# 底层 JSON 协议（对齐 dsh-office 工具）
# ============================================================================


class DshOfficeRequest(BaseModel):
    tool: str
    params: dict[str, Any] = Field(default_factory=dict)


class DshOfficeResponse(BaseModel):
    success: bool
    data: Any = None
    error: Optional[str] = None


class DshOfficeTools:
    READ = "office_read"
    EDIT = "office_edit"
    SAVE = "office_save"
    FIND = "office_find"
    SELECT = "office_select"
    FORMAT = "office_format"
    INSERT = "office_insert"
    DELETE = "office_delete"
    UNDO = "office_undo"
    GET_SELECTION = "office_get_selection"


class OfficeTransport(Protocol):
    async def call(self, request: DshOfficeRequest) -> DshOfficeResponse: ...


class DocumentParagraph(BaseModel):
    index: int
    text: str
    hash: str
    style: Optional[str] = None


class DocumentStructure(BaseModel):
    paragraphs: list[DocumentParagraph] = Field(default_factory=list)
    total_count: int = 0
    word_count: int = 0


class TextMatch(BaseModel):
    paragraph: int
    offset: int


class ResolvedTarget(BaseModel):
    paragraph: int
    offset: int
    length: int = 0


# ============================================================================
# Word 编辑适配器
# ============================================================================


class WordAdapter:
    def __init__(self, transport: OfficeTransport) -> None:
        self._transport = transport
        self._document_path: str | None = None
        self._structure_cache: DocumentStructure | None = None
        self._cache_dirty = True

    async def connect(self, document_path: str | None = None) -> bool:
        if document_path:
            self._document_path = document_path

        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.READ, params={"path": self._document_path})
        )

        if response.success:
            self._cache_dirty = True
            await self.refresh_structure()

        return response.success

    async def refresh_structure(self) -> DocumentStructure:
        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.READ, params={"format": "structured"})
        )

        if not response.success or response.data is None:
            raise RuntimeError(f"Failed to read document structure: {response.error}")

        data = response.data
        self._structure_cache = DocumentStructure(
            paragraphs=[DocumentParagraph(**p) for p in data["paragraphs"]],
            total_count=data.get("totalCount", data.get("total_count", len(data["paragraphs"]))),
            word_count=data.get("wordCount", data.get("word_count", 0)),
        )
        self._cache_dirty = False
        return self._structure_cache

    async def get_text(self) -> str:
        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.READ, params={"format": "plain"})
        )

        if not response.success:
            raise RuntimeError(f"Failed to read document: {response.error}")

        return response.data["text"]

    async def get_structure(self) -> DocumentStructure:
        if self._cache_dirty or self._structure_cache is None:
            return await self.refresh_structure()
        return self._structure_cache

    async def execute_edit(self, operation: EditOperation) -> ExecutionResult:
        """执行编辑操作（核心接口）。流程：定位 → 校验 → 执行 → 回读。"""
        start_time = time.perf_counter()

        def elapsed_ms() -> float:
            return (time.perf_counter() - start_time) * 1000

        try:
            # Step 1: 定位目标
            target = await self._resolve_target(operation.target, operation.old_text)
            if target is None:
                return ExecutionResult(
                    success=False,
                    verified=False,
                    error=f'Cannot locate target text: "{operation.old_text[:50]}"',
                    error_code="TARGET_NOT_FOUND",
                    duration_ms=elapsed_ms(),
                )

            # Step 2: 执行编辑
            if operation.type == EditOperationType.REPLACE:
                response = await self._replace_text(target, operation.old_text, operation.new_text or "")
            elif operation.type == EditOperationType.DELETE:
                response = await self._delete_text(target, operation.old_text)
            elif operation.type == EditOperationType.INSERT:
                response = await self._insert_text(target, operation.new_text or "")
            elif operation.type == EditOperationType.FORMAT:
                response = await self._apply_format(target, operation.format or FormatInstruction())
            elif operation.type == EditOperationType.INSERT_PARAGRAPH:
                response = await self._insert_paragraph(target, operation.new_text or "")
            elif operation.type == EditOperationType.DELETE_PARAGRAPH:
                response = await self._delete_paragraph(target)
            else:
                return ExecutionResult(
                    success=False,
                    verified=False,
                    error=f"Unknown operation type: {operation.type}",
                    error_code="UNKNOWN_OPERATION",
                    duration_ms=elapsed_ms(),
                )

            if not response.success:
                return ExecutionResult(
                    success=False,
                    verified=False,
                    error=response.error or "Edit operation failed",
                    error_code="EDIT_FAILED",
                    duration_ms=elapsed_ms(),
                )

            # Step 3: 标记缓存失效
            self._cache_dirty = True

            return ExecutionResult(
                success=True,
                verified=False,  # 由调用方进行回读验证
                actual_old_text=operation.old_text,
                actual_new_text=operation.new_text,
                duration_ms=elapsed_ms(),
            )
        except Exception as error:  # noqa: BLE001 — 与 TS catch 对齐
            return ExecutionResult(
                success=False,
                verified=False,
                error=f"Edit exception: {error}",
                error_code="EDIT_EXCEPTION",
                duration_ms=elapsed_ms(),
            )

    async def verify_edit(self, operation: EditOperation) -> bool:
        """回读验证。"""
        text = await self.get_text()

        if operation.type == EditOperationType.DELETE:
            return operation.old_text not in text

        if operation.type == EditOperationType.REPLACE:
            old_gone = operation.old_text not in text
            new_present = (operation.new_text or "") in text
            return old_gone and new_present

        if operation.type == EditOperationType.INSERT:
            return (operation.new_text or "") in text

        return True  # FORMAT 等操作不做文本验证

    async def find_text(self, search_text: str, scope: list[int] | None = None) -> list[TextMatch]:
        response = await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.FIND, params={"text": search_text, "scope": scope}
            )
        )

        if not response.success:
            return []
        return [TextMatch(**m) for m in response.data["matches"]]

    async def undo(self) -> bool:
        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.UNDO, params={})
        )
        self._cache_dirty = True
        return response.success

    async def save(self) -> bool:
        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.SAVE, params={})
        )
        return response.success

    async def set_track_revisions(self, enable: bool) -> bool:
        response = await self._transport.call(
            DshOfficeRequest(tool="office_set_revisions", params={"enabled": enable})
        )
        return response.success

    async def get_selection(self) -> dict[str, Any] | None:
        response = await self._transport.call(
            DshOfficeRequest(tool=DshOfficeTools.GET_SELECTION, params={})
        )
        if not response.success or response.data is None:
            return None
        return response.data

    # ========================================================================
    # 私有方法：具体操作实现
    # ========================================================================

    async def _resolve_target(
        self, target: EditTarget, old_text: str
    ) -> ResolvedTarget | None:
        # 优先使用段落定位
        if target.paragraph_index is not None and target.paragraph_start_text:
            structure = await self.get_structure()
            idx = target.paragraph_index - 1  # 1-based
            para = structure.paragraphs[idx] if 0 <= idx < len(structure.paragraphs) else None

            if para is None:
                return None

            # 校验段落内容
            if target.paragraph_start_text not in para.text:
                return None  # 段落内容已变化

            offset = para.text.find(old_text)
            if offset == -1:
                return None

            return ResolvedTarget(
                paragraph=target.paragraph_index, offset=offset, length=len(old_text)
            )

        # 使用搜索文本定位
        if target.search_text:
            matches = await self.find_text(target.search_text, target.search_scope)
            if len(matches) == 1:
                offset = target.search_text.find(old_text)
                return ResolvedTarget(
                    paragraph=matches[0].paragraph,
                    offset=matches[0].offset + max(0, offset),
                    length=len(old_text),
                )
            return None

        # 全局搜索 oldText
        matches = await self.find_text(old_text)
        if len(matches) == 1:
            return ResolvedTarget(
                paragraph=matches[0].paragraph,
                offset=matches[0].offset,
                length=len(old_text),
            )

        return None

    async def _replace_text(
        self, target: ResolvedTarget, old_text: str, new_text: str
    ) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.EDIT,
                params={
                    "action": "replace",
                    "paragraph": target.paragraph,
                    "offset": target.offset,
                    "length": target.length,
                    "oldText": old_text,  # 用于校验
                    "newText": new_text,
                },
            )
        )

    async def _delete_text(self, target: ResolvedTarget, old_text: str) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.DELETE,
                params={
                    "paragraph": target.paragraph,
                    "offset": target.offset,
                    "length": target.length,
                    "oldText": old_text,
                },
            )
        )

    async def _insert_text(self, target: ResolvedTarget, text: str) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.INSERT,
                params={
                    "paragraph": target.paragraph,
                    "offset": target.offset,
                    "text": text,
                },
            )
        )

    async def _apply_format(
        self, target: ResolvedTarget, format_: FormatInstruction
    ) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.FORMAT,
                params={
                    "paragraph": target.paragraph,
                    "offset": target.offset,
                    "length": target.length,
                    **format_.model_dump(exclude_none=True, by_alias=True),
                },
            )
        )

    async def _insert_paragraph(self, target: ResolvedTarget, text: str) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.INSERT,
                params={
                    "action": "paragraph",
                    "afterParagraph": target.paragraph,
                    "text": text,
                },
            )
        )

    async def _delete_paragraph(self, target: ResolvedTarget) -> DshOfficeResponse:
        return await self._transport.call(
            DshOfficeRequest(
                tool=DshOfficeTools.DELETE,
                params={"action": "paragraph", "paragraph": target.paragraph},
            )
        )


# ============================================================================
# Mock Transport（用于开发和测试）
# ============================================================================


class MockOfficeTransport:
    def __init__(self, initial_text: str = "") -> None:
        self._document_text = ""
        self._structure: list[dict[str, Any]] = []
        self._call_log: list[DshOfficeRequest] = []
        self.set_document(initial_text)

    def set_document(self, text: str) -> None:
        self._document_text = text
        self._structure = [
            {"index": i + 1, "text": line, "hash": _simple_hash(line)}
            for i, line in enumerate(text.split("\n"))
        ]

    def get_document_text(self) -> str:
        return self._document_text

    def get_call_log(self) -> list[DshOfficeRequest]:
        return self._call_log

    def clear_log(self) -> None:
        self._call_log = []

    async def call(self, request: DshOfficeRequest) -> DshOfficeResponse:
        self._call_log.append(request)
        params = request.params

        if request.tool == DshOfficeTools.READ:
            if params.get("format") == "structured":
                return DshOfficeResponse(
                    success=True,
                    data={
                        "paragraphs": self._structure,
                        "totalCount": len(self._structure),
                        "wordCount": len(self._document_text),
                    },
                )
            return DshOfficeResponse(success=True, data={"text": self._document_text})

        if request.tool == DshOfficeTools.FIND:
            text = params["text"]
            matches: list[dict[str, int]] = []
            for para in self._structure:
                idx = para["text"].find(text)
                while idx != -1:
                    matches.append({"paragraph": para["index"], "offset": idx})
                    idx = para["text"].find(text, idx + 1)
            return DshOfficeResponse(success=True, data={"matches": matches})

        if request.tool == DshOfficeTools.EDIT:
            old_text = params["oldText"]
            new_text = params["newText"]
            if old_text not in self._document_text:
                return DshOfficeResponse(success=False, error="Old text not found")
            # 对齐 JS String.replace(string)：仅替换第一个匹配
            self.set_document(self._document_text.replace(old_text, new_text, 1))
            return DshOfficeResponse(success=True)

        if request.tool == DshOfficeTools.DELETE:
            old_text = params.get("oldText")
            if old_text:
                if old_text not in self._document_text:
                    return DshOfficeResponse(success=False, error="Text not found")
                self.set_document(self._document_text.replace(old_text, "", 1))
            return DshOfficeResponse(success=True)

        if request.tool == DshOfficeTools.INSERT:
            text = params["text"]
            self.set_document(self._document_text + text)
            return DshOfficeResponse(success=True)

        if request.tool == DshOfficeTools.SAVE:
            return DshOfficeResponse(success=True)

        if request.tool == DshOfficeTools.UNDO:
            return DshOfficeResponse(success=True)

        return DshOfficeResponse(success=False, error=f"Unknown tool: {request.tool}")


def _simple_hash(s: str) -> str:
    """对齐 TS 的 32 位整数 hash → base36（仅用于段落标识，不保证跨进程一致）。"""
    h = 0
    for ch in s:
        h = ((h << 5) - h + ord(ch)) & 0xFFFFFFFF
    if h >= 0x80000000:
        h -= 0x100000000  # 转为有符号 32 位

    if h == 0:
        return "0"
    negative = h < 0
    h = abs(h)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while h:
        out = digits[h % 36] + out
        h //= 36
    return ("-" if negative else "") + out
