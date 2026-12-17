"""会议运行时装配 — 把 core 模块接到 WebSocket 通道上。

职责：
- 装配 coordinator / word_adapter / reader / RemoteTtsEngine / MeetingStore
- 管理浏览器 WS 连接与广播（feed / doc / state / confirm / tts / agent）
- 发言人表、直接执行模式（显式开关，与旧演示行为一致但不再隐式伪装）
- 守卫确认挂起/应答
- 会后导出（会议纪要 + 定稿/留痕 docx）
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
from pathlib import Path
from typing import Any

from .core.coordinator import MeetingCoordinator, RuleBasedClassifier
from .core.models import (
    AuditEntry,
    MeetingConfig,
    SpeakerRole,
    Utterance,
    UtteranceType,
    now_iso,
)
from .core.reader import DocumentReader, ReaderConfig
from .core.word_adapter import DshOfficeRequest, MockOfficeTransport, WordAdapter
from .export import export_documents, generate_minutes
from .persistence import MeetingStore
from .remote_tts import RemoteTtsEngine
from .word_agent_transport import WordAgentTransport

logger = logging.getLogger("vwr.runtime")

SPEAKERS: dict[str, dict[str, Any]] = {
    "组长": {"id": "chair", "role": SpeakerRole.CHAIRPERSON},
    "专家A": {"id": "expert-a", "role": SpeakerRole.EXPERT},
    "专家B": {"id": "expert-b", "role": SpeakerRole.EXPERT},
    "秘书": {"id": "secretary", "role": SpeakerRole.SECRETARY},
}

SAMPLE_DOC = """项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容，技术指标达到国际领先水平，探测距离 450km。
二、项目经费 500万元，执行率 99.9%，资料齐全、规范。
三、专家组一致认为项目成果优秀，建议进一步开展系统长期运行稳定性验证。"""


class BrowserDocProvider:
    """文档内容提供者 — 朗读模块通过它读当前 Word 内容。"""

    def __init__(self, adapter: WordAdapter) -> None:
        self._adapter = adapter

    async def get_text(self) -> str:
        return await self._adapter.get_text()

    async def get_paragraph(self, index: int) -> str:
        structure = await self._adapter.get_structure()
        return structure.paragraphs[index].text if 0 <= index < len(structure.paragraphs) else ""

    async def get_paragraph_count(self) -> int:
        return (await self._adapter.get_structure()).total_count

    async def get_all_paragraphs(self) -> list[str]:
        return [p.text for p in (await self._adapter.get_structure()).paragraphs]


class MeetingRuntime:
    def __init__(
        self,
        mode: str = "mock",  # mock（内置样例文档）/ agent（经 word-agent 操作真实 Word）
        document_path: str = "",
        meeting_title: str = "评审会",
        store: MeetingStore | None = None,
        output_dir: str = "output",
        direct_mode: bool = True,
        edit_mode: str = "auto",
        sample_text: str = SAMPLE_DOC,
        classifier: Any = None,
    ) -> None:
        self.mode = mode
        self.document_path = document_path
        self.meeting_title = meeting_title
        self.output_dir = Path(output_dir)
        self.direct_mode = direct_mode

        # 底层 transport：mock 或 word-agent WS
        self.agent_transport: WordAgentTransport | None = None
        self.mock_transport: MockOfficeTransport | None = None
        if mode == "agent":
            self.agent_transport = WordAgentTransport()
            self.adapter = WordAdapter(self.agent_transport)
        else:
            self.mock_transport = MockOfficeTransport(sample_text)
            self.adapter = WordAdapter(self.mock_transport)
        self._sample_text = sample_text

        self.store = store or MeetingStore(fallback_dir=str(self.output_dir))
        self.store._fallback_dir = self.output_dir  # 输出目录统一

        # 朗读：文本经 WS 推给浏览器发声
        provider = BrowserDocProvider(self.adapter)
        self.reader = DocumentReader(provider, ReaderConfig(paragraph_pause_ms=400, sync_word_view=False))
        self.tts_engine = RemoteTtsEngine(self.broadcast)
        self.reader.set_tts_engine(self.tts_engine)
        self.reader.on("stateChanged", lambda _state: self._schedule_broadcast(self._read_message()))
        self.reader.on("progress", lambda _pos: self._schedule_broadcast(self._read_message()))

        # 发言人表（实例属性，可经 /api/speakers 注册）与会中设置
        self.speakers: dict[str, dict[str, Any]] = {k: dict(v) for k, v in SPEAKERS.items()}
        for sp in self.speakers.values():
            sp.setdefault("voiceprint", None)
        self.paused = False
        # 多人重叠发言检测：上一条非合成发言的（说话人, 单调时钟）
        self._last_utterance_mark: tuple[str, float] | None = None
        self.settings: dict[str, Any] = {
            "ttsRate": 1.0,
            "ttsVolume": 80,
            "interruptSensitivity": "mid",
            "confidenceThreshold": 0.7,
        }
        self._last_export: dict[str, Any] | None = None

        config = MeetingConfig(edit_mode=edit_mode)  # type: ignore[arg-type]

        self.coordinator = MeetingCoordinator(
            meeting_config=config,
            classifier=classifier or RuleBasedClassifier(),
            word_adapter=self.adapter,
            reader=self.reader,
            audit_sink=self._on_audit_entry,
        )

        # 浏览器连接与确认挂起
        self._browsers: set[Any] = set()
        self._pending_confirms: dict[str, Any] = {}
        self._confirm_seq = itertools.count(1)
        self._utterance_seq = itertools.count(1)
        self._started = False

        # 文档增量推送基准与外部改动检测（R1：借鉴 Freefall change-gating + 人工接管优先）
        self._last_doc_paragraphs: list[str] | None = None
        self.external_hold = False  # 检测到 Word 手动修改时置位：暂停自动执行
        self._external_watch_task: asyncio.Task[Any] | None = None
        self._last_internal_edit_at = 0.0  # 最近一次系统内部修改的单调时钟
        self.coordinator.auto_execute_gate = lambda: not self.external_hold

        self._wire_events()

    # ========================================================================
    # 广播与快照
    # ========================================================================

    async def broadcast(self, message: dict[str, Any]) -> None:
        dead = []
        for ws in list(self._browsers):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._browsers.discard(ws)

    def add_browser(self, ws: Any) -> None:
        self._browsers.add(ws)

    def remove_browser(self, ws: Any) -> None:
        self._browsers.discard(ws)

    async def feed_item(self, kind: str, who: str, text: str, extra: dict[str, Any] | None = None) -> None:
        await self.broadcast(
            {
                "type": "feed",
                "item": {
                    "kind": kind,
                    "who": who,
                    "text": text,
                    "time": now_iso()[11:19],
                    **(extra or {}),
                },
            }
        )

    def _schedule_broadcast(self, message: dict[str, Any]) -> None:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self.broadcast(message))
        except RuntimeError:
            pass

    def _read_message(self) -> dict[str, Any]:
        pos = self.reader.get_position()
        return {
            "type": "read",
            "state": self.reader.get_state().value,
            "paragraphIndex": pos.paragraph_index,
            "overallProgress": round(pos.overall_progress, 4),
            "paragraphCount": len(self.reader._paragraphs),
        }

    def _session_started_at(self) -> str | None:
        session = self.coordinator.get_session()
        return session.started_at if session else None

    def state_snapshot(self) -> dict[str, Any]:
        return {
            "type": "state",
            "mode": self.mode,
            "title": self.meeting_title,
            "startedAt": self._session_started_at(),
            "paused": self.paused,
            "externalHold": self.external_hold,
            "classifier": getattr(self.coordinator._classifier, "engine_name", "rule"),
            "agentConnected": self.agent_transport.connected if self.agent_transport else None,
            "reader": {
                "state": self.reader.get_state().value,
                "paragraphIndex": self.reader.get_position().paragraph_index,
                "paragraphCount": len(self.reader._paragraphs),
            },
            "settings": self.settings_snapshot(),
            "topics": [
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status.value,
                    "objections": len(t.objections),
                }
                for t in self.coordinator.get_topics()
            ],
            "decisions": [
                {
                    "id": d.id,
                    "status": d.execution_status.value,
                    "isHighRisk": d.is_high_risk,
                    "oldText": d.operation.old_text,
                    "newText": d.operation.new_text or "(删除)",
                }
                for d in self.coordinator.get_decisions()
            ],
            "utteranceCount": self.coordinator.utterance_count,
        }

    async def push_state(self) -> None:
        await self.broadcast(self.state_snapshot())

    async def push_doc(self) -> None:
        try:
            text = await self.adapter.get_text()
        except Exception:
            return
        text = re.sub(r"[\r\v\x07\x0b\x0c]+", "\n", text)
        text = re.sub(r"\n{2,}", "\n", text)
        paragraphs = text.split("\n")
        prev = self._last_doc_paragraphs
        self._last_doc_paragraphs = paragraphs
        # 首次或段落数变化 → 全量推送；少量段落变化 → 增量补丁；无变化不推（change-gating）
        if prev is None or len(prev) != len(paragraphs):
            await self.broadcast({"type": "doc", "text": text})
            return
        ops = [
            {"index": i, "text": current}
            for i, (old, current) in enumerate(zip(prev, paragraphs, strict=True))
            if old != current
        ]
        if not ops:
            return
        if len(ops) > max(4, len(paragraphs) // 3):
            await self.broadcast({"type": "doc", "text": text})
        else:
            await self.broadcast({"type": "docPatch", "ops": ops})

    async def snapshot_for_new_client(self) -> list[dict[str, Any]]:
        """新浏览器接入时推送的初始消息序列。"""
        messages: list[dict[str, Any]] = []
        try:
            text = await self.adapter.get_text()
            text = re.sub(r"[\r\v\x07\x0b\x0c]+", "\n", text)
            messages.append({"type": "doc", "text": re.sub(r"\n{2,}", "\n", text)})
        except Exception as error:
            messages.append({"type": "doc", "text": f"（文档不可用：{error}）"})
        messages.append(self.state_snapshot())
        return messages

    # ========================================================================
    # 会议生命周期
    # ========================================================================

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        await self.store.connect()
        session = await self.coordinator.start_meeting(self.meeting_title, self.document_path or "(mock)")
        await self.store.start_meeting(
            session.id,
            session.title,
            session.document_path,
            session.config.model_dump(mode="json", by_alias=True),
        )
        if self.mode == "agent":
            await self.feed_item("decision", "系统", "等待 word-agent 接入后操作真实 Word 文档…")
        self._start_external_watch()

    async def end_meeting(self) -> dict[str, Any]:
        session = await self.coordinator.end_meeting()
        await self.store.end_meeting(session.ended_at or now_iso())
        await self.feed_item(
            "decision",
            "系统",
            f"会议结束：发言 {session.utterance_count}，议题 {len(self.coordinator.get_topics())}，"
            f"修改 {session.applied_edits_count} 处",
        )
        return await self.export_all()

    async def export_all(self) -> dict[str, Any]:
        """会后导出三份文件：定稿 docx、留痕 docx、会议纪要 md。"""
        session = self.coordinator.get_session()
        if not session:
            return {"error": "no session"}
        self.output_dir.mkdir(parents=True, exist_ok=True)
        base_name = f"评审会-{session.id}"

        minutes = generate_minutes(
            session,
            self.coordinator.get_topics(),
            self.coordinator.get_decisions(),
            self.coordinator.get_audit_log(),
        )
        minutes_path = self.output_dir / f"{base_name}-会议纪要.md"
        minutes_path.write_text(minutes, encoding="utf-8")

        result: dict[str, Any] = {"minutes": str(minutes_path), "final": None, "tracked": None}
        if self.mode == "agent" and self.agent_transport and self.agent_transport.connected:
            docs = await export_documents(self.agent_transport.call, self.output_dir, base_name)
            result.update(docs)
            if docs.get("error"):
                await self.feed_item("error", "系统", f"docx 导出失败：{docs['error']}")
        else:
            result["docxNote"] = "word-agent 未在线，仅导出会议纪要"
        await self.feed_item("ok", "系统", f"会议纪要已导出：{minutes_path}")
        self._last_export = result
        return result

    async def reset_document(self) -> None:
        if not self._sample_text.strip():
            raise RuntimeError("样例文本为空，拒绝重置")
        if self.mode == "agent":
            if not self.agent_transport:
                raise RuntimeError("agent mode 未初始化 transport")
            # 对齐旧桥接的 replace_all 语义：全文替换（空文本由 agent 侧拒绝）
            response = await self.agent_transport.call(
                DshOfficeRequest(tool="replace_all", params={"text": self._sample_text})
            )
            if not response.success:
                raise RuntimeError(response.error or "replace_all failed")
        else:
            assert self.mock_transport is not None
            self.mock_transport.set_document(self._sample_text)
        self.adapter._cache_dirty = True
        self._last_doc_paragraphs = None  # 强制下一次全量推送
        await self.feed_item("decision", "系统", "文档已重置为初始样例")
        await self.push_doc()

    async def open_document(
        self, *, path: str = "", text: str = "", title: str = ""
    ) -> dict[str, Any]:
        """热切换工作文档（浏览器端「打开/新建文档」）。

        - mock 模式：直接替换内置文档文本（重置将恢复为这份新文档）
        - agent 模式：让 word-agent 打开指定 .docx 并开启修订
        """
        if self.mode == "agent":
            if not path:
                raise ValueError("真实 Word 模式需要文档路径")
            if not self.agent_transport or not self.agent_transport.connected:
                raise RuntimeError("word-agent 未连接，无法打开文档")
            self.document_path = path
            await self.adapter.connect(path)
            await self.adapter.set_track_revisions(True)
        else:
            if not text.strip():
                raise ValueError("文档内容为空")
            assert self.mock_transport is not None
            self.mock_transport.set_document(text)
            self._sample_text = text
            self.document_path = path
        self.adapter._cache_dirty = True
        self._last_doc_paragraphs = None  # 强制全量推送新文档
        self.external_hold = False  # 换文档后恢复自动执行
        await self.feed_item("decision", "系统", f"已打开文档：{title or path}")
        await self.push_doc()
        await self.push_state()
        return {"ok": True, "title": title or path, "mode": self.mode}

    async def stop(self) -> None:
        """停止后台任务（模式热切换/服务关闭时调用，防止观察者泄漏）。"""
        if self._external_watch_task is not None:
            self._external_watch_task.cancel()
            self._external_watch_task = None

    # ========================================================================
    # 外部改动检测（人工在 Word 中修改优先，自动执行让路）
    # ========================================================================

    EXTERNAL_WATCH_INTERVAL = 3.0
    _INTERNAL_EDIT_GRACE = 5.0  # 内部修改后的宽限窗口（秒），避免误判为外部改动

    def _start_external_watch(self) -> None:
        if self.mode != "agent" or self._external_watch_task is not None:
            return
        self._external_watch_task = asyncio.create_task(self._external_watch_loop())

    async def _external_watch_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.EXTERNAL_WATCH_INTERVAL)
                if not (self.agent_transport and self.agent_transport.connected):
                    continue
                if time.monotonic() - self._last_internal_edit_at < self._INTERNAL_EDIT_GRACE:
                    continue
                try:
                    text = await self.adapter.get_text()
                except Exception:  # noqa: BLE001 — 读取失败跳过本轮
                    continue
                text = re.sub(r"[\r\v\x07\x0b\x0c]+", "\n", text)
                text = re.sub(r"\n{2,}", "\n", text)
                await self.check_external_change(text)
        except asyncio.CancelledError:
            pass

    async def check_external_change(self, text: str) -> bool:
        """对比推送基准检测外部改动。返回是否有外部改动（可独立测试）。

        系统内部修改会即时 push_doc 刷新基准，能走到"不一致"分支的都是外部改动。
        """
        last = self._last_doc_paragraphs
        if last is None:
            self._last_doc_paragraphs = text.split("\n")
            return False
        current = text.split("\n")
        if current == last:
            return False
        self._last_doc_paragraphs = current
        self.external_hold = True
        await self.broadcast({"type": "doc", "text": text})
        await self.feed_item(
            "error",
            "系统",
            "检测到 Word 文档被手动修改，已同步预览；自动执行已暂停，点「恢复自动执行」继续",
        )
        await self.push_state()
        return True

    async def resume_auto_execute(self) -> None:
        """人工确认后恢复自动执行。"""
        self.external_hold = False
        await self.feed_item("ok", "系统", "已恢复自动执行")
        await self.push_state()

    # ========================================================================
    # 发言处理
    # ========================================================================

    def make_utterance(self, speaker_name: str, text: str, overlap: bool = False) -> Utterance:
        sp = self.speakers.get(
            speaker_name, {"id": f"sp-{speaker_name}", "role": SpeakerRole.EXPERT}
        )
        return Utterance(
            id=f"U-{next(self._utterance_seq)}",
            timestamp=now_iso(),
            speaker_id=sp["id"],
            speaker_name=speaker_name,
            speaker_role=sp["role"],
            text=text,
            type=UtteranceType.UNKNOWN,
            confidence=0.42 if overlap else 0.95,
            is_final=True,
            is_overlapping=overlap,
        )

    def _detect_overlap(self, speaker: str) -> bool:
        """多人重叠发言检测（设计稿：「多人重叠发言 · 未触发自动处理」）。

        单麦克风 + Web Speech API 无法做真正的声学重叠检测，这里采用
        会议场景的时间窗启发式：上一条发言结束不到 OVERLAP_WINDOW_SEC，
        又收到**另一位**说话人的发言，即判定为重叠抢话。
        """
        mark = self._last_utterance_mark
        self._last_utterance_mark = (speaker, time.monotonic())
        if not mark:
            return False
        last_speaker, last_ts = mark
        return last_speaker != speaker and (time.monotonic() - last_ts) < self.OVERLAP_WINDOW_SEC

    OVERLAP_WINDOW_SEC = 1.5

    async def process_utterance(self, speaker: str, text: str, synthetic: bool = False) -> None:
        text = text.strip()
        if not text:
            return
        # 暂停监听期间发言不进入处理流程（设计稿：暂停监听状态）
        if self.paused and not synthetic:
            await self.feed_item("classify", "系统", "监听已暂停，发言未处理")
            return
        # TTS 播放期间的处理（合成发言不受限）
        if not synthetic and self.tts_engine.speaking:
            if self.reader.get_state().value == "reading":
                # 设计稿：朗读被语音打断 —— 暂停朗读并记住断点，发言照常进入处理流程
                self.reader.pause()
                await self._safe_push_read()
                pos = self.reader.get_position()
                await self.feed_item(
                    "decision", "系统",
                    f"朗读被发言打断，断点：第 {pos.paragraph_index + 1} 段（可恢复）",
                )
            else:
                # 非朗读场景的 TTS 播放期间丢弃 ASR 结果，防止回声自触发
                await self.feed_item("classify", "系统", "TTS 播放中，发言已丢弃（防回声）")
                return

        overlap = False if synthetic else self._detect_overlap(speaker)
        utterance = self.make_utterance(speaker, text, overlap=overlap)
        if not synthetic:
            await self.feed_item(
                "utterance", speaker, text,
                {"confidence": utterance.confidence, "overlap": overlap},
            )
            if overlap:
                await self.feed_item(
                    "classify", "系统",
                    f"多人重叠发言 · 置信度 {utterance.confidence:.2f} · 未触发自动处理",
                )
        await self.store.append_utterance(utterance)
        await self.coordinator.process_utterance(utterance)

        # 分类结果反馈（重叠发言置信度 0.42 低于处理阈值，协调器不会分类，跳过反馈）
        log = self.coordinator.get_audit_log()
        last = next(
            (e for e in reversed(log) if e.event_type.value == "utterance.classified"), None
        )
        if last and not synthetic and not overlap:
            score = last.payload.get("score")
            engine = last.payload.get("engine") or "rule"
            if str(engine).startswith("llm"):
                engine_label = "小模型"
            elif engine == "rule-fast":
                engine_label = "快速规则"
            else:
                engine_label = "规则"
            text_out = f"{engine_label}分类: {last.payload.get('classifiedType')}（置信度 {score}）"
            normalized = last.payload.get("normalizedText")
            if normalized and normalized != text:
                text_out += f" · 标准化: {normalized}"
            await self.feed_item("classify", "语义分类", text_out)

        # 直接执行模式（显式开关）：提案自动由组长确认共识 → editMode 决定是否自动执行
        # 设计稿：多人重叠发言不触发自动处理，仅记录并提示
        if (
            self.direct_mode
            and not synthetic
            and not overlap
            and last
            and last.payload.get("classifiedType") == "proposal"
        ):
            await self.feed_item("classify", "直接执行模式", "自动确认共识，执行修改…")
            await self.process_utterance("组长", "同意", synthetic=True)

        await self.push_state()

    async def execute_decision(self, decision_id: str) -> None:
        await self.coordinator.execute_decision(decision_id)

    def answer_confirm(self, cid: str, yes: bool) -> bool:
        resolve = self._pending_confirms.pop(cid, None)
        if not resolve:
            return False
        resolve(bool(yes))
        return True

    # ========================================================================
    # 会议状态 / 暂停监听（设计稿：顶栏 暂停监听）
    # ========================================================================

    def meeting_info(self) -> dict[str, Any]:
        session = self.coordinator.get_session()
        return {
            "status": self.coordinator.get_status().value,
            "title": self.meeting_title,
            "startedAt": session.started_at if session else None,
            "mode": self.mode,
            "docPath": self.document_path or "(mock)",
            "paused": self.paused,
        }

    async def pause_listening(self) -> None:
        if not self.paused:
            self.paused = True
            await self.feed_item("decision", "系统", "监听已暂停，恢复前发言不会被处理")
            await self.push_state()

    async def resume_listening(self) -> None:
        if self.paused:
            self.paused = False
            await self.feed_item("decision", "系统", "监听已恢复")
            await self.push_state()

    # ========================================================================
    # 环境检查（设计稿：会前准备 · 环境检查 / 异常状态页）
    # ========================================================================

    async def env_check(self) -> dict[str, Any]:
        classifier = self.coordinator._classifier
        engine = str(getattr(classifier, "engine_name", "rule"))
        doc_ok, doc_err = True, None
        try:
            await self.adapter.get_text()
        except Exception as error:  # noqa: BLE001
            doc_ok, doc_err = False, str(error)
        return {
            "mic": "client",   # 麦克风/ASR/TTS 能力由浏览器自测
            "asr": "client",
            "tts": "client",
            "ai": {"engine": engine, "ok": True, "degraded": not engine.startswith("llm")},
            "agent": {
                "mode": self.mode,
                "connected": self.agent_transport.connected if self.agent_transport else None,
            },
            "doc": {"ok": doc_ok, "error": doc_err},
        }

    async def reprobe_llm(self) -> dict[str, Any]:
        """重试连接 AI 服务（设计稿：异常状态 · 重试连接 AI 服务）。"""
        classifier = self.coordinator._classifier
        probe = getattr(classifier, "probe", None)
        if probe:
            try:
                await probe()
            except Exception as error:  # noqa: BLE001
                logger.warning("AI 服务重连失败: %s", error)
        engine = str(getattr(classifier, "engine_name", "rule"))
        await self.push_state()
        return {"engine": engine, "degraded": not engine.startswith("llm")}

    # ========================================================================
    # 参会人注册（设计稿：会前准备 · 参会人与角色）
    # ========================================================================

    def list_speakers(self) -> list[dict[str, Any]]:
        session = self.coordinator.get_session()
        counts: dict[str, int] = {}
        if session:
            counts = {sid: sp.utterance_count for sid, sp in session.speakers.items()}
        return [
            {
                "id": sp["id"],
                "name": name,
                "role": sp["role"].value,
                "utteranceCount": counts.get(sp["id"], 0),
                "voiceprint": bool(sp.get("voiceprint")),
                "voiceprintMeta": sp.get("voiceprint"),
            }
            for name, sp in self.speakers.items()
        ]

    async def add_speaker(self, name: str, role: str) -> list[dict[str, Any]]:
        name = name.strip()
        if not name:
            raise ValueError("name 不能为空")
        try:
            speaker_role = SpeakerRole(role)
        except ValueError:
            speaker_role = SpeakerRole.EXPERT
        if name not in self.speakers:
            self.speakers[name] = {"id": f"sp-{name}", "role": speaker_role, "voiceprint": None}
        else:
            self.speakers[name]["role"] = speaker_role
        await self.push_state()
        return self.list_speakers()

    # ── 声纹注册（设计稿：会前准备 · 参会人「声纹已注册」徽标）────────────────
    # 说明：浏览器 Web Speech API 不具备声纹识别能力，此处登记的是「该参会人
    # 已完成声纹采样」的状态与采样元信息，供会前检查与发言归属提示使用。

    async def enroll_voiceprint(self, name: str, duration_sec: float) -> list[dict[str, Any]]:
        sp = self.speakers.get(name)
        if not sp:
            raise ValueError(f"参会人不存在：{name}")
        sp["voiceprint"] = {
            "enrolledAt": now_iso(),
            "durationSec": max(0.0, round(float(duration_sec), 1)),
        }
        await self.feed_item("decision", "系统", f"{name} 声纹已注册（采样 {sp['voiceprint']['durationSec']}s）")
        await self.push_state()
        return self.list_speakers()

    async def revoke_voiceprint(self, name: str) -> list[dict[str, Any]]:
        sp = self.speakers.get(name)
        if not sp:
            raise ValueError(f"参会人不存在：{name}")
        sp["voiceprint"] = None
        await self.feed_item("decision", "系统", f"{name} 声纹注册已撤销")
        await self.push_state()
        return self.list_speakers()

    # ========================================================================
    # 文档定位（设计稿：「在 Word 中定位」/「以当前文档内容重新定位目标」）
    # ========================================================================

    async def locate_text(self, text: str) -> dict[str, Any]:
        """在文档中定位文本：mock 走内存文档，真实 Word 走 word-agent FIND。

        结果广播给所有浏览器（type=doc_locate），前端据此在同步预览中高亮；
        真实 Word 模式下 word-agent 已同步完成选择/高亮。
        """
        text = text.strip()
        if not text:
            return {"found": False, "count": 0, "matches": [], "text": text}
        try:
            matches = await self.adapter.find_text(text)
        except Exception as error:  # noqa: BLE001
            logger.warning("文档定位失败: %s", error)
            matches = []
        result = {
            "found": bool(matches),
            "count": len(matches),
            "matches": [{"paragraph": m.paragraph, "offset": m.offset} for m in matches],
            "text": text,
            "mode": self.mode,
        }
        await self.broadcast({"type": "doc_locate", **result})
        await self.feed_item(
            "decision", "系统",
            f"在文档中定位「{text[:20]}」：" + (f"命中 {len(matches)} 处" if matches else "未找到，可能已被手动修改"),
        )
        return result

    # ========================================================================
    # 议题详情与失败处理（设计稿：议题详情抽屉 / 执行失败）
    # ========================================================================

    def topic_detail(self, topic_id: str) -> dict[str, Any] | None:
        tm = self.coordinator.get_topic_manager()
        topic = tm.get_topic(topic_id)
        if not topic:
            return None
        pm = self.coordinator.get_proposal_manager()
        proposals = []
        for pid in [*topic.proposal_history, topic.active_proposal_id]:
            if not pid:
                continue
            proposal = pm.get(pid)
            if proposal and all(p.id != proposal.id for p in proposals):
                proposals.append(proposal)

        # 共识依据：议题发言链 + 分类结果
        history = {u.id: u for u in self.coordinator._utterance_history}
        classified: dict[str, Any] = {}
        audit_log = self.coordinator.get_audit_log()
        for e in audit_log:
            if e.event_type.value == "utterance.classified" and e.related_id:
                classified[e.related_id] = e.payload.get("classifiedType")
        consensus = []
        for uid in topic.utterance_chain:
            u = history.get(uid)
            if not u:
                continue
            consensus.append({
                "speaker": u.speaker_name or u.speaker_id,
                "role": u.speaker_role.value,
                "type": classified.get(uid) or u.type.value,
                "time": u.timestamp[11:19] if len(u.timestamp) >= 19 else u.timestamp,
                "text": u.text,
            })

        decision = topic.decision
        detail: dict[str, Any] = {
            "topic": {
                "id": topic.id,
                "title": topic.title,
                "status": topic.status.value,
                "objections": [
                    {"raisedBy": o.raised_by, "reason": o.reason, "resolved": o.resolved}
                    for o in topic.objections
                ],
                "createdAt": topic.created_at,
            },
            "proposals": [
                {
                    "id": p.id,
                    "operation": p.operation.value,
                    "oldText": p.old_text,
                    "newText": p.new_text,
                    "proposedBy": p.proposed_by,
                    "status": p.status.value,
                    "riskLevel": p.risk_level.value,
                    "supporters": p.supporters,
                }
                for p in proposals
            ],
            "consensus": consensus,
            "decision": None,
            "progress": [],
        }
        if decision:
            result = decision.execution_result
            detail["decision"] = {
                "id": decision.id,
                "status": decision.execution_status.value,
                "isHighRisk": decision.is_high_risk,
                "oldText": decision.operation.old_text,
                "newText": decision.operation.new_text or "(删除)",
                "confirmedBy": decision.confirmed_by,
                "confirmedAt": decision.confirmed_at,
                "executedAt": decision.executed_at,
                "verifiedAt": decision.verified_at,
                "error": result.error if result else None,
                "actualOldText": result.actual_old_text if result else None,
                "actualNewText": result.actual_new_text if result else None,
            }
            detail["progress"] = self._decision_progress(decision, audit_log)
        return detail

    @staticmethod
    def _decision_progress(decision: Any, audit_log: list[Any]) -> list[dict[str, Any]]:
        """按「前置校验 → 人工确认 → Word 执行 → 回读验证」推导执行进度。"""
        events = [e for e in audit_log if e.related_id == decision.id]
        times = {}
        for e in events:
            times.setdefault(e.event_type.value, e.timestamp)

        status = decision.execution_status.value
        steps: list[dict[str, Any]] = []

        guard_failed = "guard.failed" in times
        guard_state = (
            "failed" if guard_failed
            else "done" if status not in ("pending", "guard_checking")
            else "current" if status == "guard_checking"
            else "pending"
        )
        steps.append({
            "key": "guard", "label": "前置校验：目标文本存在且唯一",
            "status": guard_state, "time": times.get("guard.failed") or times.get("guard.confirm_requested"),
        })

        needs_confirm = decision.is_high_risk or "guard.confirm_requested" in times
        confirm_state = (
            "done" if status in ("executing", "verifying", "completed") or decision.executed_at
            else "current" if status == "awaiting_confirm"
            else "failed" if status == "revoked"
            else "pending"
        )
        if not needs_confirm and confirm_state == "pending":
            confirm_state = "done"  # 无需人工确认
        steps.append({
            "key": "confirm", "label": "人工确认" if needs_confirm else "人工确认（低风险，免确认）",
            "status": confirm_state, "time": times.get("guard.confirm_requested"),
        })

        exec_state = (
            "done" if status in ("verifying", "completed") or decision.executed_at
            else "failed" if status == "failed"
            else "current" if status == "executing"
            else "pending"
        )
        steps.append({
            "key": "execute", "label": "Word 执行：写入并保留格式",
            "status": exec_state, "time": decision.executed_at or times.get("edit.failed"),
        })

        verify_state = (
            "done" if decision.verified_at
            else "failed" if status == "failed"
            else "current" if status == "verifying"
            else "pending"
        )
        steps.append({
            "key": "verify", "label": "回读验证：比对执行后内容与预期",
            "status": verify_state, "time": decision.verified_at,
        })
        return steps

    async def reopen_topic(self, topic_id: str) -> bool:
        """退回讨论（设计稿：失败处理 · 退回讨论，等待重新决议）。"""
        from .core.models import AuditEvent, AuditEventType, ExecutionStatus, TopicStatus

        tm = self.coordinator.get_topic_manager()
        topic = tm.get_topic(topic_id)
        if not topic:
            return False
        old_status = topic.status.value
        topic.status = TopicStatus.DISCUSSING
        topic.updated_at = now_iso()
        if topic.decision and topic.decision.execution_status not in (
            ExecutionStatus.COMPLETED, ExecutionStatus.REVOKED,
        ):
            topic.decision.execution_status = ExecutionStatus.REVOKED
            self._save_decision_later(topic.decision.id)
        self.coordinator._add_audit(AuditEvent(
            event_type=AuditEventType.TOPIC_STATE_CHANGED,
            related_id=topic.id,
            payload={"from": old_status, "to": "DISCUSSING",
                     "title": topic.title, "trigger": "reopen_by_human"},
            actor="human",
        ))
        await self.feed_item("decision", "系统", f"议题「{topic.title}」已退回讨论，等待重新决议")
        self._save_topic_later(topic.id)
        await self.push_state()
        return True

    async def retry_decision(self, decision_id: str) -> dict[str, Any]:
        """以当前文档内容重新定位并执行（设计稿：失败处理 · 重新定位目标）。"""
        from .core.models import ExecutionStatus

        dm = self.coordinator.get_decision_manager()
        decision = dm.get_decision(decision_id)
        if not decision:
            return {"ok": False, "error": "决议不存在"}
        decision.execution_status = ExecutionStatus.PENDING
        decision.execution_result = None
        await self.feed_item("decision", "系统", f"决议 {decision_id} 以当前文档内容重新定位，重新执行…")
        result = await self.coordinator.execute_decision(decision_id)
        await self.push_state()
        return {"ok": result.success, "verified": result.verified, "error": result.error}

    async def mark_decision_done(self, decision_id: str) -> bool:
        """已在 Word 中手动修改，标记为完成（设计稿：失败处理 · 标记完成）。"""
        from .core.models import AuditEvent, AuditEventType, ExecutionStatus, TopicStatus

        dm = self.coordinator.get_decision_manager()
        decision = dm.get_decision(decision_id)
        if not decision:
            return False
        decision.execution_status = ExecutionStatus.COMPLETED
        decision.executed_at = now_iso()
        decision.verified_at = None
        self.coordinator._add_audit(AuditEvent(
            event_type=AuditEventType.EDIT_EXECUTED,
            related_id=decision.id,
            payload={"manualCompleted": True, "note": "用户声明已在 Word 中手动修改"},
            actor="human",
        ))
        tm = self.coordinator.get_topic_manager()
        topic = tm.get_topic(decision.topic_id)
        if topic:
            topic.status = TopicStatus.APPLIED
            topic.updated_at = now_iso()
            self._save_topic_later(topic.id)
        self._save_decision_later(decision.id)
        await self.feed_item("ok", "系统", f"决议 {decision_id} 已标记为手动完成")
        await self.push_doc()
        await self.push_state()
        return True

    # ========================================================================
    # 朗读控制（设计稿：朗读栏 / 朗读被语音打断 · 断点恢复）
    # ========================================================================

    def reader_info(self) -> dict[str, Any]:
        return self._read_message() | {"paragraphs": len(self.reader._paragraphs)}

    def _run_reader_task(self, coro: Any, label: str) -> None:
        async def _run() -> None:
            try:
                await coro
            except Exception as error:  # noqa: BLE001
                await self.feed_item("error", "系统", f"{label}失败：{error}")
                await self._safe_push_read()

        asyncio.get_event_loop().create_task(_run())

    async def _safe_push_read(self) -> None:
        await self.broadcast(self._read_message())

    async def start_reading(self, from_paragraph: int | None = None) -> None:
        state = self.reader.get_state().value
        if state == "reading":
            self.reader.stop()
        self._run_reader_task(self.reader.start(from_paragraph), "开始朗读")
        await self.feed_item("decision", "系统", "开始朗读文档" + ("" if not from_paragraph else f"（从第 {from_paragraph + 1} 段）"))

    async def pause_reading(self) -> None:
        self.reader.pause()
        await self._safe_push_read()

    async def resume_reading(self) -> None:
        """从断点恢复朗读（设计稿：已记住断点位置，从断点恢复）。"""
        pos = self.reader.get_position()
        if self.reader.get_state().value in ("paused", "interrupted", "stopped"):
            self._run_reader_task(self.reader.resume_from(pos.paragraph_index), "恢复朗读")
            await self.feed_item("decision", "系统", f"从断点恢复朗读（第 {pos.paragraph_index + 1} 段）")
        else:
            await self.start_reading(None)

    async def stop_reading(self) -> None:
        """放弃朗读。"""
        self.reader.stop()
        await self.feed_item("decision", "系统", "已放弃朗读")
        await self._safe_push_read()

    # ========================================================================
    # 会中设置（设计稿：设置页）
    # ========================================================================

    def settings_snapshot(self) -> dict[str, Any]:
        return {
            "title": self.meeting_title,
            "directMode": self.direct_mode,
            "mode": self.mode,
            **self.settings,
        }

    async def apply_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "title" in patch and str(patch["title"]).strip():
            self.meeting_title = str(patch["title"]).strip()
        if isinstance(patch.get("directMode"), bool):
            self.direct_mode = patch["directMode"]
        if isinstance(patch.get("ttsRate"), (int, float)):
            self.settings["ttsRate"] = max(0.5, min(2.0, float(patch["ttsRate"])))
        if isinstance(patch.get("ttsVolume"), (int, float)):
            self.settings["ttsVolume"] = max(0, min(100, int(patch["ttsVolume"])))
        if patch.get("interruptSensitivity") in ("low", "mid", "high"):
            self.settings["interruptSensitivity"] = patch["interruptSensitivity"]
            self.reader._config.interruption_sensitivity = {
                "low": 0.3, "mid": 0.55, "high": 0.8,
            }[patch["interruptSensitivity"]]
        if isinstance(patch.get("confidenceThreshold"), (int, float)):
            threshold = max(0.0, min(1.0, float(patch["confidenceThreshold"])))
            self.settings["confidenceThreshold"] = threshold
            self.coordinator._config.confidence_threshold = threshold
        snapshot = self.settings_snapshot()
        await self.broadcast({"type": "settings", "settings": snapshot})
        await self.push_state()
        return snapshot

    # ========================================================================
    # 导出页数据（设计稿：结束会议与导出）
    # ========================================================================

    def export_summary(self) -> dict[str, Any]:
        session = self.coordinator.get_session()
        topics = self.coordinator.get_topics()
        decisions = self.coordinator.get_decisions()
        pending = []
        for t in topics:
            if t.status.value == "FAILED":
                error = t.decision.execution_result.error if t.decision and t.decision.execution_result else "执行失败"
                pending.append({"id": t.id, "title": t.title, "reason": f"执行失败：{error}"})
            elif t.status.value == "CONFLICTED":
                pending.append({"id": t.id, "title": t.title, "reason": "存在分歧，等待组长裁决"})
        return {
            "title": self.meeting_title,
            "startedAt": session.started_at if session else None,
            "endedAt": session.ended_at if session else None,
            "stats": {
                "utterances": self.coordinator.utterance_count,
                "topics": len(topics),
                "applied": session.applied_edits_count if session else 0,
                "revoked": len([d for d in decisions if d.execution_status.value == "revoked"]),
                "failed": len([d for d in decisions if d.execution_status.value == "failed"]),
            },
            "pending": pending,
            "files": self._last_export,
        }

    def audit_entries(self) -> list[dict[str, Any]]:
        return [
            e.model_dump(mode="json", by_alias=True)
            for e in self.coordinator.get_audit_log()
        ]

    # ========================================================================
    # 事件接线
    # ========================================================================

    def _wire_events(self) -> None:
        c = self.coordinator

        def on_proposal(data: dict[str, Any]) -> None:
            topic, suggestion = data["topic"], data["suggestion"]
            asyncio.get_event_loop().create_task(
                self.feed_item(
                    "proposal",
                    "系统",
                    f"新议题「{topic.title}」：{suggestion['old_text']} → {suggestion.get('new_text') or '(删除)'}",
                    {"topicId": topic.id},
                )
            )
            self._save_topic_later(topic.id)

        def on_decision(data: dict[str, Any]) -> None:
            decision = data["decision"]
            asyncio.get_event_loop().create_task(
                self.feed_item(
                    "decision",
                    "系统",
                    f"决议达成 {decision.id}（高风险:{'是' if decision.is_high_risk else '否'}）",
                    {"topicId": decision.topic_id, "decisionId": decision.id},
                )
            )
            self._save_decision_later(decision.id)

        def on_awaiting(data: dict[str, Any]) -> None:
            decision = data["decision"]
            asyncio.get_event_loop().create_task(
                self.feed_item(
                    "awaiting",
                    "系统",
                    f"决议 {decision.id} 待执行，请在右侧面板点击「执行」",
                    {"topicId": decision.topic_id, "decisionId": decision.id},
                )
            )

        def on_confirm(data: dict[str, Any]) -> None:
            decision, reason, resolve = data["decision"], data["reason"], data["resolve"]
            cid = f"c-{next(self._confirm_seq)}"
            self._pending_confirms[cid] = resolve
            asyncio.get_event_loop().create_task(
                self.broadcast(
                    {
                        "type": "confirm",
                        "cid": cid,
                        "reason": reason,
                        "oldText": decision.operation.old_text,
                        "newText": decision.operation.new_text or "(删除)",
                        "decisionId": decision.id,
                        "topicId": decision.topic_id,
                    }
                )
            )

        def on_edit(data: dict[str, Any]) -> None:
            async def _after_edit() -> None:
                self._last_internal_edit_at = time.monotonic()  # 宽限窗口内不算外部改动
                result = data["result"]
                if result.success:
                    await self.adapter.save()  # 立即写盘，防止 Word 异常关闭丢失修改
                await self.feed_item(
                    "ok" if result.success else "error",
                    "系统",
                    f"文档已修改并保存{'（回读验证通过）' if result.verified else ''}"
                    if result.success
                    else f"修改失败: {result.error}",
                )
                await self.push_doc()
                await self.push_state()
                decision_id = data.get("decisionId")
                if decision_id:
                    self._save_decision_later(decision_id)

            asyncio.get_event_loop().create_task(_after_edit())

        def on_objection(data: dict[str, Any]) -> None:
            topic = data["topic"]
            asyncio.get_event_loop().create_task(
                self.feed_item("objection", "系统", f"议题「{topic.title}」进入冲突状态")
            )
            self._save_topic_later(topic.id)

        c.on("proposalReceived", on_proposal)
        c.on("decisionConfirmed", on_decision)
        c.on("awaitingExecution", on_awaiting)
        c.on("confirmRequested", on_confirm)
        c.on("editExecuted", on_edit)
        c.on("objectionRaised", on_objection)

    def _save_topic_later(self, topic_id: str) -> None:
        topic = self.coordinator.get_topic_manager().get_topic(topic_id)
        if topic:
            asyncio.get_event_loop().create_task(self.store.save_topic(topic))

    def _save_decision_later(self, decision_id: str) -> None:
        decision = self.coordinator.get_decision_manager().get_decision(decision_id)
        if decision:
            asyncio.get_event_loop().create_task(self.store.save_decision(decision))

    def _on_audit_entry(self, entry: AuditEntry) -> None:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self.store.append_audit(entry))
        except RuntimeError:
            pass
