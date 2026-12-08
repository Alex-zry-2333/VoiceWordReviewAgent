"""Word Agent WebSocket transport — core 侧实现 OfficeTransport 协议。

对应架构文档 §4.2 `/ws/word-agent`：
- S→Agent  {"id":"op-12","tool":"office_edit","params":{...}}
- Agent→S  {"id":"op-12","success":true}

Agent 掉线时指令进入离线队列（Redis List 或内存），重连后按序补发。
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any, Awaitable, Callable, Optional

from fastapi import WebSocket

from .core.word_adapter import DshOfficeRequest, DshOfficeResponse

PROTOCOL_VERSION = "1"

# 入队函数签名：把请求持久化到离线队列
EnqueueFunc = Callable[[DshOfficeRequest], Awaitable[None]]
# 取回全部排队请求（并按序清除）
DrainQueueFunc = Callable[[], Awaitable[list[DshOfficeRequest]]]


class WordAgentTransport:
    """实现 OfficeTransport：把 dsh-office 工具调用经 WebSocket 发给 word-agent。"""

    def __init__(self, timeout: float = 30.0) -> None:
        self._ws: WebSocket | None = None
        self._pending: dict[str, asyncio.Future[DshOfficeResponse]] = {}
        self._seq = itertools.count(1)
        self._timeout = timeout
        self._enqueue: EnqueueFunc | None = None
        self._drain: DrainQueueFunc | None = None
        self._memory_queue: list[DshOfficeRequest] = []  # 无 Redis 时的内存降级

    # ── 连接管理 ──────────────────────────────────────────────────────────

    def set_queue_hooks(
        self, enqueue: EnqueueFunc | None, drain: DrainQueueFunc | None
    ) -> None:
        """P4 接入 Redis 后由 server 注入；不注入则用内存队列。"""
        self._enqueue = enqueue
        self._drain = drain

    @property
    def connected(self) -> bool:
        return self._ws is not None

    async def attach(self, ws: WebSocket) -> None:
        """绑定新接入的 word-agent，并补发离线期间排队的指令。"""
        # 旧连接上的 pending 请求全部失败化，避免悬挂
        if self._ws is not None:
            self._fail_all("word-agent reconnected")
            try:
                await self._ws.close()
            except Exception:
                pass
        self._ws = ws

        queued = await self._drain_queued()
        for request in queued:
            # 补发不 await：响应由 WS 接收循环经 handle_response 异步配对，
            # attach 本身常在该接收循环启动之前被调用，await 会死锁
            asyncio.get_event_loop().create_task(self._send_request(request))

    async def detach(self) -> None:
        self._ws = None

    def handle_response(self, message: dict[str, Any]) -> None:
        """word-agent 回包入口（由 WS 路由调用）。"""
        op_id = str(message.get("id", ""))
        future = self._pending.pop(op_id, None)
        if future and not future.done():
            future.set_result(
                DshOfficeResponse(
                    success=bool(message.get("success")),
                    data=message.get("data"),
                    error=message.get("error"),
                )
            )

    # ── OfficeTransport 协议 ───────────────────────────────────────────────

    async def call(self, request: DshOfficeRequest) -> DshOfficeResponse:
        if not self._ws:
            # Agent 掉线：编辑类指令入离线队列，重连后补发；读类指令直接失败
            if request.tool != "office_read":
                await self._enqueue_request(request)
                return DshOfficeResponse(
                    success=False, error="word-agent offline, request queued"
                )
            return DshOfficeResponse(success=False, error="word-agent offline")

        return await self._send_request(request)

    # ── 内部实现 ──────────────────────────────────────────────────────────

    async def _send_request(self, request: DshOfficeRequest) -> DshOfficeResponse:
        assert self._ws is not None
        op_id = f"op-{next(self._seq)}"
        loop = asyncio.get_event_loop()
        future: asyncio.Future[DshOfficeResponse] = loop.create_future()
        self._pending[op_id] = future

        try:
            await self._ws.send_json(
                {"id": op_id, "tool": request.tool, "params": request.params}
            )
        except Exception as error:
            self._pending.pop(op_id, None)
            return DshOfficeResponse(success=False, error=f"send failed: {error}")

        try:
            return await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            self._pending.pop(op_id, None)
            return DshOfficeResponse(success=False, error="word-agent timeout")

    async def _enqueue_request(self, request: DshOfficeRequest) -> None:
        if self._enqueue:
            await self._enqueue(request)
        else:
            self._memory_queue.append(request)

    async def _drain_queued(self) -> list[DshOfficeRequest]:
        if self._drain:
            queued = await self._drain()
        else:
            queued, self._memory_queue = self._memory_queue, []
        return queued

    def _fail_all(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_result(DshOfficeResponse(success=False, error=reason))
        self._pending.clear()
