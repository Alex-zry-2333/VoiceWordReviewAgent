"""文档朗读器 — 由 src/reader/document-reader.ts 1:1 迁移。

核心设计原则：
1. 朗读的是 Word 当前原文，不经过大模型重新生成
2. 支持随时打断、暂停、继续、跳段
3. 朗读位置与 Word 视图同步（滚动+高亮）
4. 声学回声消除，防止 TTS 被麦克风重新采集
"""

from __future__ import annotations

import asyncio
from enum import Enum
from typing import Any, Awaitable, Callable, Optional, Protocol

from pydantic import BaseModel, Field

from .events import EventEmitter

# ============================================================================
# 朗读状态
# ============================================================================


class ReaderState(str, Enum):
    IDLE = "idle"
    INITIALIZING = "initializing"
    READING = "reading"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"
    ERROR = "error"


class ReadPosition(BaseModel):
    paragraph_index: int = 0
    char_offset: int = 0
    paragraph_progress: float = 0.0  # 段落内进度 0-1
    overall_progress: float = 0.0  # 全文进度 0-1


class ReaderConfig(BaseModel):
    engine: str = "system_speech"
    rate: float = -1
    volume: int = 80
    voice: Optional[str] = "Microsoft Huihui Desktop"
    paragraph_pause_ms: int = 500
    sync_word_view: bool = True
    enable_aec: bool = True
    interruption_sensitivity: float = 0.7


DEFAULT_READER_CONFIG = ReaderConfig()


# ============================================================================
# 引擎与内容提供者接口
# ============================================================================


class TtsEngine(Protocol):
    async def initialize(self, config: ReaderConfig) -> None: ...
    async def speak(self, text: str, position: Optional[ReadPosition] = None) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop(self) -> None: ...
    def interrupt(self) -> None: ...
    def is_speaking(self) -> bool: ...
    def get_voices(self) -> list[str]: ...
    def on_state_change(self, callback: Callable[[str], None]) -> None: ...
    def on_progress(self, callback: Callable[[ReadPosition], None]) -> None: ...


class DocumentContentProvider(Protocol):
    async def get_text(self) -> str: ...
    async def get_paragraph(self, index: int) -> str: ...
    async def get_paragraph_count(self) -> int: ...
    async def get_all_paragraphs(self) -> list[str]: ...


# ============================================================================
# 打断检测器
# ============================================================================


class VadInterruptionDetector:
    """基于 VAD 的打断检测器（简化实现）。

    灵敏度越高，阈值越低（越容易触发）。
    实际音频分析在浏览器/采集端完成，此处保留状态与回调结构。
    """

    def __init__(self, sensitivity: float = 0.7) -> None:
        self._audio_level_threshold = 1 - sensitivity
        self._min_duration_ms = 200
        self._active = False
        self._callback: Callable[[], None] | None = None

    def start(self, on_interrupt: Callable[[], None]) -> None:
        self._callback = on_interrupt
        self._active = True

    def stop(self) -> None:
        self._active = False
        self._callback = None

    def is_active(self) -> bool:
        return self._active

    def simulate_interrupt(self) -> None:
        """供外部调用的模拟打断（测试用）。"""
        if self._active and self._callback:
            self._callback()


# ============================================================================
# 声学回声消除（AEC）
# ============================================================================


class AecManager:
    """AEC 管理器 — 防止 TTS 声音被麦克风重新采集。

    software 模式使用 NLMS 自适应滤波；hardware 模式依赖操作系统 AEC；
    pause_asr 模式由上层控制 ASR 暂停。
    """

    def __init__(self, enabled: bool = True, mode: str = "hardware") -> None:
        self._enabled = enabled
        self._mode = mode
        self._reference_signal: list[float] | None = None

    def provide_reference_signal(self, signal: list[float]) -> None:
        if self._mode == "software":
            self._reference_signal = signal

    def process_frame(self, mic_frame: list[float]) -> list[float]:
        if not self._enabled:
            return mic_frame
        if self._mode == "software" and self._reference_signal:
            return self._nlms_cancel(mic_frame, self._reference_signal)
        return mic_frame

    def _nlms_cancel(self, mic: list[float], reference: list[float]) -> list[float]:
        filter_length = 128
        filt = [0.0] * filter_length
        mu = 0.01
        output = [0.0] * len(mic)
        ref_len = len(reference)

        for i in range(len(mic)):
            estimated_echo = 0.0
            for j in range(min(filter_length, i + 1)):
                ref_idx = i - j
                if 0 <= ref_idx < ref_len:
                    estimated_echo += filt[j] * reference[ref_idx]

            output[i] = mic[i] - estimated_echo

            power = 0.0
            for j in range(filter_length):
                ref_idx = i - j
                if 0 <= ref_idx < ref_len:
                    power += reference[ref_idx] * reference[ref_idx]
            norm = power + 1e-10

            for j in range(filter_length):
                ref_idx = i - j
                if 0 <= ref_idx < ref_len:
                    filt[j] += (mu * output[i] * reference[ref_idx]) / norm

        return output


# ============================================================================
# 文档朗读器
# ============================================================================


class DocumentReader(EventEmitter):
    def __init__(
        self,
        doc_provider: DocumentContentProvider,
        config: ReaderConfig | None = None,
    ) -> None:
        super().__init__()
        self._doc_provider = doc_provider
        self._config = config or ReaderConfig()
        self._tts_engine: TtsEngine | None = None
        self._interruption_detector: VadInterruptionDetector | None = None
        self._aec_manager = AecManager(self._config.enable_aec)

        self._state = ReaderState.IDLE
        self._current_position = ReadPosition()
        self._paragraphs: list[str] = []
        self._total_chars = 0
        self._chars_read = 0
        self._start_paragraph = 0

    def set_tts_engine(self, engine: TtsEngine) -> None:
        self._tts_engine = engine
        engine.on_state_change(lambda state: self.emit("ttsState", state))
        engine.on_progress(self._update_position)

    def set_interruption_detector(self, detector: VadInterruptionDetector) -> None:
        self._interruption_detector = detector

    def get_state(self) -> ReaderState:
        return self._state

    def get_position(self) -> ReadPosition:
        return self._current_position.model_copy()

    async def start(self, from_paragraph: int | None = None) -> None:
        """开始朗读。from_paragraph 为 0-based 起始段落，None 从头开始。"""
        if self._state == ReaderState.READING:
            raise RuntimeError("Already reading")
        if not self._tts_engine:
            raise RuntimeError("TTS engine not set")

        self._state = ReaderState.INITIALIZING
        self.emit("stateChanged", self._state)

        try:
            self._paragraphs = await self._doc_provider.get_all_paragraphs()
            self._total_chars = sum(len(p) for p in self._paragraphs)
            self._chars_read = 0
            self._start_paragraph = from_paragraph or 0

            await self._tts_engine.initialize(self._config)

            if self._interruption_detector:
                self._interruption_detector.start(self._handle_interruption)

            self._state = ReaderState.READING
            self.emit("stateChanged", self._state)
            self.emit("started", {"fromParagraph": self._start_paragraph})

            await self._read_from(self._start_paragraph)
        except Exception as error:
            self._state = ReaderState.ERROR
            self.emit("error", error)
            raise

    async def _read_from(self, paragraph_index: int) -> None:
        for i in range(paragraph_index, len(self._paragraphs)):
            if self._state != ReaderState.READING:
                break

            text = self._paragraphs[i]
            if not text.strip():
                continue  # 跳过空段

            self._current_position.paragraph_index = i
            self._current_position.char_offset = 0
            self._current_position.paragraph_progress = 0
            self._current_position.overall_progress = (
                self._chars_read / self._total_chars if self._total_chars > 0 else 0
            )

            # Word 视图同步（可选钩子）
            if self._config.sync_word_view:
                highlight = getattr(self._doc_provider, "highlight_paragraph", None)
                scroll = getattr(self._doc_provider, "scroll_to_paragraph", None)
                if highlight:
                    await highlight(i)
                if scroll:
                    await scroll(i)

            self.emit("paragraphStarted", {"index": i, "text": text})

            await self._tts_engine.speak(text, self._current_position)  # type: ignore[union-attr]

            # 段落间停顿
            if self._config.paragraph_pause_ms > 0 and i < len(self._paragraphs) - 1:
                await asyncio.sleep(self._config.paragraph_pause_ms / 1000)

            self._chars_read += len(text)

        # 朗读完成
        if self._state == ReaderState.READING:
            self._state = ReaderState.STOPPED
            self.emit("completed")
            self.emit("stateChanged", self._state)

    def pause(self) -> None:
        if self._state == ReaderState.READING:
            self._state = ReaderState.PAUSED
            if self._tts_engine:
                self._tts_engine.pause()
            self.emit("paused")
            self.emit("stateChanged", self._state)

    def resume(self) -> None:
        if self._state in (ReaderState.PAUSED, ReaderState.INTERRUPTED):
            self._state = ReaderState.READING
            if self._tts_engine:
                self._tts_engine.resume()
            self.emit("resumed")
            self.emit("stateChanged", self._state)

    async def resume_from(self, paragraph_index: int) -> None:
        self.pause()
        self._start_paragraph = paragraph_index
        self._state = ReaderState.READING
        if self._tts_engine:
            self._tts_engine.stop()
        self.emit("stateChanged", self._state)
        await self._read_from(paragraph_index)

    def stop(self) -> None:
        self._state = ReaderState.STOPPED
        if self._tts_engine:
            self._tts_engine.stop()
        if self._interruption_detector:
            self._interruption_detector.stop()
        clear = getattr(self._doc_provider, "clear_highlight", None)
        if clear:
            result = clear()
            if asyncio.iscoroutine(result):
                result.close()  # fire-and-forget 场景下避免警告
        self.emit("stopped")
        self.emit("stateChanged", self._state)

    def _handle_interruption(self) -> None:
        if self._state == ReaderState.READING:
            self._state = ReaderState.INTERRUPTED
            if self._tts_engine:
                self._tts_engine.interrupt()
            self.emit("interrupted")
            self.emit("stateChanged", self._state)

    def _update_position(self, pos: ReadPosition) -> None:
        merged = self._current_position.model_dump()
        merged.update(pos.model_dump(exclude_unset=True))
        self._current_position = ReadPosition(**merged)
        self.emit("progress", self._current_position)


# ============================================================================
# Mock TTS 引擎（用于测试）
# ============================================================================


class MockTtsEngine:
    def __init__(self) -> None:
        self._state_callback: Callable[[str], None] | None = None
        self._progress_callback: Callable[[ReadPosition], None] | None = None
        self._speaking = False
        self._speak_log: list[str] = []

    async def initialize(self, config: ReaderConfig) -> None:
        if self._state_callback:
            self._state_callback("initialized")

    async def speak(self, text: str, position: Optional[ReadPosition] = None) -> None:
        self._speaking = True
        self._speak_log.append(text)
        if self._state_callback:
            self._state_callback("speaking")

        # 模拟朗读耗时（每字 1ms，上限 100ms，测试加速）
        duration_ms = min(len(text) * 1, 100)
        steps = 5
        for i in range(steps + 1):
            if not self._speaking:
                break  # 被打断
            await asyncio.sleep(duration_ms / steps / 1000)
            if self._progress_callback:
                self._progress_callback(
                    ReadPosition(
                        paragraph_index=position.paragraph_index if position else 0,
                        char_offset=(len(text) * i) // steps,
                        paragraph_progress=i / steps,
                        overall_progress=position.overall_progress if position else 0,
                    )
                )

        self._speaking = False
        if self._state_callback:
            self._state_callback("idle")

    def pause(self) -> None:
        if self._state_callback:
            self._state_callback("paused")

    def resume(self) -> None:
        if self._state_callback:
            self._state_callback("resumed")

    def stop(self) -> None:
        self._speaking = False
        if self._state_callback:
            self._state_callback("stopped")

    def interrupt(self) -> None:
        self._speaking = False
        if self._state_callback:
            self._state_callback("interrupted")

    def is_speaking(self) -> bool:
        return self._speaking

    def get_voices(self) -> list[str]:
        return ["Microsoft Huihui Desktop", "Microsoft Yaoyao Desktop"]

    def on_state_change(self, callback: Callable[[str], None]) -> None:
        self._state_callback = callback

    def on_progress(self, callback: Callable[[ReadPosition], None]) -> None:
        self._progress_callback = callback

    def get_speak_log(self) -> list[str]:
        return self._speak_log

    def clear_log(self) -> None:
        self._speak_log = []
