"""浏览器远程 TTS 引擎 — 对齐 demo/web-server.mjs 的 RemoteTtsEngine。

core 不自己发声：把朗读文本经 WebSocket 推给浏览器，
浏览器 speechSynthesis 播完后回执 tts-done，此处按 id 解除阻塞。
播放期间置 speaking 标志，供上层丢弃 ASR 回声。
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any, Awaitable, Callable, Optional

from .core.reader import ReadPosition, ReaderConfig

BroadcastFunc = Callable[[dict[str, Any]], Awaitable[None]]


class RemoteTtsEngine:
    def __init__(self, broadcast: BroadcastFunc) -> None:
        self._broadcast = broadcast
        self._pending: dict[str, Callable[[], None]] = {}
        self._seq = itertools.count(1)
        self._state_cb: Callable[[str], None] | None = None
        self._progress_cb: Callable[[ReadPosition], None] | None = None

    @property
    def speaking(self) -> bool:
        """TTS 播放期间为 True — 此期间应丢弃 ASR 结果，防止回声自触发。"""
        return len(self._pending) > 0

    async def initialize(self, config: ReaderConfig) -> None:
        if self._state_cb:
            self._state_cb("initialized")

    async def speak(self, text: str, position: Optional[ReadPosition] = None) -> None:
        speak_id = f"tts-{next(self._seq)}"
        await self._broadcast({"type": "tts", "action": "speak", "id": speak_id, "text": text})
        if self._state_cb:
            self._state_cb("speaking")

        loop = asyncio.get_event_loop()
        future: asyncio.Future[None] = loop.create_future()
        timeout_handle = loop.call_later(
            min(30.0, 3.0 + len(text) * 0.25), self._finish, speak_id, position, future
        )
        self._pending[speak_id] = lambda: self._finish(speak_id, position, future, timeout_handle)
        await future

    def done(self, speak_id: str) -> None:
        """浏览器回执：某段朗读完成。"""
        finish = self._pending.pop(speak_id, None)
        if finish:
            finish()

    def pause(self) -> None:
        self._stop_all("pause")
        if self._state_cb:
            self._state_cb("paused")

    def resume(self) -> None:
        if self._state_cb:
            self._state_cb("resumed")

    def stop(self) -> None:
        self._stop_all("stop")
        if self._state_cb:
            self._state_cb("stopped")

    def interrupt(self) -> None:
        self._stop_all("stop")
        if self._state_cb:
            self._state_cb("interrupted")

    def is_speaking(self) -> bool:
        return self.speaking

    def get_voices(self) -> list[str]:
        return ["browser"]

    def on_state_change(self, callback: Callable[[str], None]) -> None:
        self._state_cb = callback

    def on_progress(self, callback: Callable[[ReadPosition], None]) -> None:
        self._progress_cb = callback

    # ── 内部 ──────────────────────────────────────────────────────────────

    def _finish(
        self,
        speak_id: str,
        position: Optional[ReadPosition],
        future: asyncio.Future[None],
        timeout_handle: asyncio.TimerHandle | None = None,
    ) -> None:
        self._pending.pop(speak_id, None)
        if timeout_handle:
            timeout_handle.cancel()
        if self._progress_cb:
            self._progress_cb(
                ReadPosition(
                    paragraph_index=position.paragraph_index if position else 0,
                    char_offset=0,
                    paragraph_progress=1.0,
                    overall_progress=position.overall_progress if position else 1.0,
                )
            )
        if self._state_cb:
            self._state_cb("idle")
        if not future.done():
            future.set_result(None)

    def _stop_all(self, action: str) -> None:
        asyncio.get_event_loop().create_task(self._broadcast({"type": "tts", "action": action}))
        for finish in list(self._pending.values()):
            finish()
        self._pending.clear()
