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

    def state_snapshot(self) -> dict[str, Any]:
        return {
            "type": "state",
            "mode": self.mode,
            "classifier": getattr(self.coordinator._classifier, "engine_name", "rule"),
            "agentConnected": self.agent_transport.connected if self.agent_transport else None,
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
        await self.broadcast({"type": "doc", "text": text})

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
        await self.feed_item("decision", "系统", "文档已重置为初始样例")
        await self.push_doc()

    # ========================================================================
    # 发言处理
    # ========================================================================

    def make_utterance(self, speaker_name: str, text: str) -> Utterance:
        sp = SPEAKERS.get(speaker_name, {"id": f"sp-{speaker_name}", "role": SpeakerRole.EXPERT})
        return Utterance(
            id=f"U-{next(self._utterance_seq)}",
            timestamp=now_iso(),
            speaker_id=sp["id"],
            speaker_name=speaker_name,
            speaker_role=sp["role"],
            text=text,
            type=UtteranceType.UNKNOWN,
            confidence=0.95,
            is_final=True,
            is_overlapping=False,
        )

    async def process_utterance(self, speaker: str, text: str, synthetic: bool = False) -> None:
        text = text.strip()
        if not text:
            return
        # TTS 播放期间丢弃 ASR 结果，防止回声自触发（合成发言不受限）
        if not synthetic and self.tts_engine.speaking:
            await self.feed_item("classify", "系统", "TTS 播放中，发言已丢弃（防回声）")
            return

        if not synthetic:
            await self.feed_item("utterance", speaker, text)
        utterance = self.make_utterance(speaker, text)
        await self.store.append_utterance(utterance)
        await self.coordinator.process_utterance(utterance)

        # 分类结果反馈
        log = self.coordinator.get_audit_log()
        last = next(
            (e for e in reversed(log) if e.event_type.value == "utterance.classified"), None
        )
        if last and not synthetic:
            score = last.payload.get("score")
            engine = last.payload.get("engine") or "rule"
            engine_label = "小模型" if str(engine).startswith("llm") else "规则"
            text_out = f"{engine_label}分类: {last.payload.get('classifiedType')}（置信度 {score}）"
            normalized = last.payload.get("normalizedText")
            if normalized and normalized != text:
                text_out += f" · 标准化: {normalized}"
            await self.feed_item("classify", "语义分类", text_out)

        # 直接执行模式（显式开关）：提案自动由组长确认共识 → editMode 决定是否自动执行
        if (
            self.direct_mode
            and not synthetic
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
                )
            )
            self._save_decision_later(decision.id)

        def on_awaiting(data: dict[str, Any]) -> None:
            decision = data["decision"]
            asyncio.get_event_loop().create_task(
                self.feed_item("awaiting", "系统", f"决议 {decision.id} 待执行，请在右侧面板点击「执行」")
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
                    }
                )
            )

        def on_edit(data: dict[str, Any]) -> None:
            async def _after_edit() -> None:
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
