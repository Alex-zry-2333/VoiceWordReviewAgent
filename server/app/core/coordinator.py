"""会议协调器 — 由 src/meeting/coordinator.ts 1:1 迁移。

职责：
1. 接收 ASR 转写文本，驱动语义分类
2. 协调议题管理、决议管理、编辑守卫
3. 管理朗读模块的启停和打断
4. 维护会议会话状态
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Optional

from pydantic import Field

from .decision import DecisionManager, GuardCheckResult, ProposalManager
from .events import EventEmitter
from .guard import EditGuard, GuardCheckInput, GuardCheckOutput
from .models import (
    DEFAULT_CONFIG,
    AuditEntry,
    AuditEvent,
    AuditEventType,
    Decision,
    EditOperationType,
    EditTarget,
    ExecutionResult,
    MeetingConfig,
    MeetingSession,
    MeetingStatus,
    Objection,
    ProposalStatus,
    RiskLevel,
    Speaker,
    Topic,
    TopicStatus,
    Utterance,
    UtteranceType,
    now_iso,
    now_ms,
)
from .reader import DocumentReader, ReaderState
from .state_machine import TopicManager
from .word_adapter import WordAdapter

# ============================================================================
# ASR 输出 → 语义分类
# ============================================================================


class ClassificationContext:
    def __init__(
        self,
        current_topics: list[Topic],
        recent_utterances: list[Utterance],
        speakers: dict[str, Speaker],
        document_content: str,
    ) -> None:
        self.current_topics = current_topics
        self.recent_utterances = recent_utterances
        self.speakers = speakers
        self.document_content = document_content


class ClassifiedUtterance(Utterance):
    extracted_target: Optional[str] = Field(default=None, alias="extractedTarget")
    extracted_suggestion: Optional[str] = Field(default=None, alias="extractedSuggestion")
    referenced_paragraph: Optional[int] = Field(default=None, alias="referencedParagraph")
    classification_score: float = Field(default=0.0, alias="classificationScore")
    # 小模型语义规范化输出（规则分类器不填）
    normalized_text: Optional[str] = Field(default=None, alias="normalizedText")
    structured_suggestion: Optional[dict[str, Any]] = Field(default=None, alias="structuredSuggestion")
    engine: Optional[str] = None  # 分类引擎标识：llm:<model> / rule / rule-fallback


def _from_utterance(u: Utterance, **extra: Any) -> ClassifiedUtterance:
    data = u.model_dump()
    data.update(extra)
    return ClassifiedUtterance(**data)


class RuleBasedClassifier:
    """基于规则的快速分类器（不依赖 LLM）。"""

    def __init__(self) -> None:
        # dict 保持插入顺序，对齐 TS Map 的匹配优先级
        self._keywords: dict[UtteranceType, list[re.Pattern[str]]] = {
            UtteranceType.AGREEMENT: [
                re.compile(r"^(好的?|可以|同意|就这么[定办]|行|没问题|赞成|支持)"),
                re.compile(r"我(觉得|认为|看)(可以|行|没问题)"),
                re.compile(r"就这样(吧|定)"),
            ],
            UtteranceType.OBJECTION: [
                re.compile(r"^(不行|不同意|反对|不能这样|不妥|我不同意)"),
                re.compile(r"我(觉得|认为)(不|不能|应该)"),
                re.compile(r"这样(不妥|不合适|不行)"),
            ],
            UtteranceType.VERDICT: [
                re.compile(r"^( majority|少数服从多数|就按|以.*为准)"),
                re.compile(r"(组长|主任|主席)(说|认为|决定|意见)"),
                re.compile(r"(最后|最终)(决定|意见|按)"),
            ],
            UtteranceType.INTERRUPTION: [
                re.compile(r"^(等一下|停|等等|稍等|打住|暂停)"),
                re.compile(r"(先|别)(说|念|改)"),
            ],
            UtteranceType.READ_ALOUD: [
                re.compile(r"(念|读)(一遍|一下|出来)"),
                re.compile(r"(从头|重新|再)(念|读)"),
                re.compile(r"(朗读|宣读)"),
                re.compile(r"从(第|这)(一|二|三|四|五|这条|段)(开始|念|读)"),
            ],
            UtteranceType.REFERENCE: [
                re.compile(r"(第[一二三四五六七八九十\d]+条)"),
                re.compile(r"(刚才|之前|上面|下面)(那句|那个|这条|这段)"),
            ],
        }

    async def classify(
        self, utterance: Utterance, context: ClassificationContext
    ) -> ClassifiedUtterance:
        text = utterance.text.strip()

        # 修改建议优先于 REFERENCE，但必须有明确修改目标 —
        # "把第二条改成X" 是提案；"同意，可以这么改" 只是含"改"字的附议
        has_edit_keywords = bool(
            re.search(r"(改|修改|删除|去掉|换成|增加|添加|调整为|改为)", text)
        )
        has_target = bool(
            re.search(r"(第[一二三四五六七八九十\d]+条|这段|这句|这个|那条)", text)
        )

        if has_edit_keywords and has_target:
            return _from_utterance(
                utterance,
                type=UtteranceType.PROPOSAL,
                classification_score=0.85,
                extracted_target=self._extract_target(text),
                extracted_suggestion=self._extract_suggestion(text),
            )

        # 按优先级匹配关键词
        for type_, patterns in self._keywords.items():
            for pattern in patterns:
                if pattern.search(text):
                    return _from_utterance(
                        utterance, type=type_, classification_score=0.8
                    )

        # 无明确目标但含修改动词 → 仍是提案（如 "把升级改造改成提质升级"）
        if has_edit_keywords:
            return _from_utterance(
                utterance,
                type=UtteranceType.PROPOSAL,
                classification_score=0.7,
                extracted_suggestion=self._extract_suggestion(text),
            )

        # 低置信度 → 未分类
        return _from_utterance(
            utterance,
            type=(
                UtteranceType.IRRELEVANT
                if utterance.type == UtteranceType.UNKNOWN
                else utterance.type
            ),
            classification_score=0.3,
        )

    def _extract_target(self, text: str) -> str | None:
        match = re.search(r"第[一二三四五六七八九十\d]+条", text)
        return match.group(0) if match else None

    def _extract_suggestion(self, text: str) -> str | None:
        # 提取 "把 X 改成 Y" 中的 X 和 Y
        match = re.search(r"把?[「\"'](.+?)[」\"']\s*(改成|改为|换成|替换成)\s*[「\"'](.+?)[」\"']", text)
        if match:
            return json.dumps(
                {"old": match.group(1), "new": match.group(3)},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return None


# ============================================================================
# 会议协调器
# ============================================================================


class MeetingCoordinator(EventEmitter):
    def __init__(
        self,
        meeting_config: MeetingConfig | None = None,
        classifier: RuleBasedClassifier | None = None,
        word_adapter: WordAdapter | None = None,
        reader: DocumentReader | None = None,
        audit_sink: Any = None,
    ) -> None:
        super().__init__()
        self._config = meeting_config or MeetingConfig(**DEFAULT_CONFIG.model_dump())
        self._classifier = classifier or RuleBasedClassifier()
        self._word_adapter = word_adapter
        self._reader = reader

        # 核心状态
        self._session: MeetingSession | None = None
        self._status = MeetingStatus.IDLE

        # 上下文
        self._utterance_history: list[Utterance] = []
        self._speakers: dict[str, Speaker] = {}
        self._audit_log: list[AuditEntry] = []
        self._audit_seq = 0
        # 审计外发钩子（P4 双写 Redis / 文件），同步签名，异常不影响主流程
        self._audit_sink = audit_sink
        self._background_tasks: set[asyncio.Task[Any]] = set()
        # 外部自动执行闸门（由 runtime 注入）：返回 False 时本轮决议转人工执行
        self.auto_execute_gate: Callable[[], bool] | None = None

        # 初始化模块
        self._topic_manager = TopicManager(on_audit=self._add_audit)
        self._proposal_manager = ProposalManager(on_audit=self._add_audit)
        self._decision_manager = DecisionManager(
            on_audit=self._add_audit,
            on_guard_check=self._run_guard_check,
            on_execute=self._execute_edit,
            on_confirm_request=self._request_human_confirm,
        )

        async def _read_document() -> str:
            if self._word_adapter:
                return await self._word_adapter.get_text()
            return ""

        def _guard_audit(event: str, payload: dict[str, Any]) -> None:
            self._add_audit(
                AuditEvent(
                    event_type=AuditEventType.GUARD_CHECK_PASSED,
                    payload=payload,
                    actor="system",
                )
            )

        self._edit_guard = EditGuard(read_document=_read_document, on_audit=_guard_audit)

    # ========================================================================
    # 会议生命周期
    # ========================================================================

    async def start_meeting(self, title: str, document_path: str) -> MeetingSession:
        if self._status not in (MeetingStatus.IDLE, MeetingStatus.ENDED):
            raise RuntimeError(f"Cannot start meeting in status: {self._status}")

        session_id = f"M-{now_ms()}"
        now = now_iso()

        self._session = MeetingSession(
            id=session_id,
            title=title,
            started_at=now,
            document_path=document_path,
            status=MeetingStatus.LISTENING,
            config=MeetingConfig(**self._config.model_dump()),
        )

        self._status = MeetingStatus.LISTENING
        self._utterance_history = []
        self._speakers.clear()
        self._audit_log = []

        # 连接 Word
        if self._word_adapter:
            await self._word_adapter.connect(document_path)
            await self._word_adapter.set_track_revisions(self._config.track_revisions)

        self._add_audit(
            AuditEvent(
                event_type=AuditEventType.MEETING_STARTED,
                payload={"title": title, "documentPath": document_path},
                actor="human",
            )
        )

        self.emit("meetingStarted", self._session)
        return self._session

    async def end_meeting(self) -> MeetingSession:
        if not self._session:
            raise RuntimeError("No active meeting")

        # 停止朗读
        if self._reader:
            self._reader.stop()

        self._status = MeetingStatus.ENDED
        self._session.status = MeetingStatus.ENDED
        self._session.ended_at = now_iso()

        self._add_audit(
            AuditEvent(
                event_type=AuditEventType.MEETING_ENDED,
                payload={
                    "duration": self._session.ended_at,
                    "utteranceCount": self._session.utterance_count,
                    "appliedEdits": self._session.applied_edits_count,
                    "topicsCount": len(self._topic_manager.get_all_topics()),
                },
                actor="human",
            )
        )

        self.emit("meetingEnded", self._session)
        return self._session

    # ========================================================================
    # 核心处理流程：接收发言
    # ========================================================================

    async def process_utterance(self, utterance: Utterance) -> None:
        """处理新发言（ASR 转写结果入口）。"""
        if not self._session:
            raise RuntimeError("No active meeting")

        self._utterance_history.append(utterance)
        self._session.utterance_count += 1

        self._add_audit(
            AuditEvent(
                event_type=AuditEventType.UTTERANCE_RECEIVED,
                related_id=utterance.id,
                payload={
                    "speakerId": utterance.speaker_id,
                    "text": utterance.text,
                    "confidence": utterance.confidence,
                },
                actor="system",
            )
        )

        # 低置信度发言不处理
        if utterance.confidence < self._config.confidence_threshold:
            return

        # 注册/更新说话人
        if utterance.speaker_id not in self._speakers:
            self._speakers[utterance.speaker_id] = Speaker(
                id=utterance.speaker_id,
                name=utterance.speaker_id,
                role=utterance.speaker_role,
                utterance_count=1,
                first_seen=utterance.timestamp,
                last_seen=utterance.timestamp,
            )
        else:
            sp = self._speakers[utterance.speaker_id]
            sp.last_seen = utterance.timestamp
            sp.utterance_count += 1

        # 语义分类
        document_content = ""
        if self._word_adapter:
            document_content = await self._word_adapter.get_text()

        classified = await self._classifier.classify(
            utterance,
            ClassificationContext(
                current_topics=self._topic_manager.get_all_topics(),
                recent_utterances=self._utterance_history[-10:],
                speakers=self._speakers,
                document_content=document_content,
            ),
        )

        self._add_audit(
            AuditEvent(
                event_type=AuditEventType.UTTERANCE_CLASSIFIED,
                related_id=utterance.id,
                payload={
                    "originalType": utterance.type,
                    "classifiedType": classified.type,
                    "score": classified.classification_score,
                    "extractedTarget": classified.extracted_target,
                    "extractedSuggestion": classified.extracted_suggestion,
                    "normalizedText": classified.normalized_text,
                    "engine": classified.engine or getattr(self._classifier, "engine_name", "rule"),
                },
                actor="ai",
            )
        )

        # 路由处理
        await self._route_utterance(classified)

    async def _route_utterance(self, utterance: ClassifiedUtterance) -> None:
        if utterance.type == UtteranceType.PROPOSAL:
            await self._handle_proposal(utterance)
        elif utterance.type == UtteranceType.AGREEMENT:
            await self._handle_agreement(utterance)
        elif utterance.type == UtteranceType.OBJECTION:
            await self._handle_objection(utterance)
        elif utterance.type == UtteranceType.VERDICT:
            await self._handle_verdict(utterance)
        elif utterance.type == UtteranceType.READ_ALOUD:
            await self._handle_read_aloud(utterance)
        elif utterance.type == UtteranceType.INTERRUPTION:
            await self._handle_interruption(utterance)
        # IRRELEVANT / 其他：闲聊/无关发言，仅记录

    # ========================================================================
    # 发言处理器
    # ========================================================================

    async def _handle_proposal(self, u: ClassifiedUtterance) -> None:
        suggestion = self._parse_suggestion(u)
        if not suggestion:
            return

        # 查找或创建议题
        topic = self._find_related_topic(u, suggestion)
        if not topic:
            topic = self._topic_manager.create_topic(
                suggestion.get("target") or u.extracted_target or u.text[:30],
                None,
                u,
            )
            self._topic_manager.transition_topic(topic.id, "discussion_started")
        elif topic.status not in (
            TopicStatus.PROPOSED,
            TopicStatus.DISCUSSING,
            TopicStatus.CONFLICTED,
        ):
            # 议题已闭环/停滞（含 CONFIRMED 滞留 quirk）但同条款又来新修改
            # → 重新进入讨论，否则后续同意/裁决都不会生效
            self._topic_manager.transition_topic(topic.id, "reopened")

        # 创建或更新提案
        existing_proposal = (
            self._proposal_manager.get(topic.active_proposal_id)
            if topic.active_proposal_id
            else None
        )

        if existing_proposal and existing_proposal.status == ProposalStatus.ACTIVE:
            # 更新现有提案
            self._proposal_manager.update(
                existing_proposal.id,
                {"new_text": suggestion.get("new_text") or existing_proposal.new_text},
            )
            self._proposal_manager.add_support(existing_proposal.id, u.speaker_id)
        else:
            # 创建新提案
            target = EditTarget(search_text=suggestion["old_text"])
            proposal = self._proposal_manager.create(
                topic.id,
                suggestion["operation"],
                target,
                suggestion["old_text"],
                suggestion.get("new_text"),
                u.speaker_id,
                [u.id],
            )
            self._topic_manager.link_proposal(topic.id, proposal.id)

        self._topic_manager.link_utterance(topic.id, u.id)

        self.emit("proposalReceived", {"topic": topic, "utterance": u, "suggestion": suggestion})

    async def _handle_agreement(self, u: ClassifiedUtterance) -> None:
        # 找到最近的活跃议题
        active_topics = self._topic_manager.get_topics_by_status(TopicStatus.DISCUSSING)
        if not active_topics:
            return

        topic = sorted(active_topics, key=lambda t: t.updated_at, reverse=True)[0]

        if topic.active_proposal_id:
            self._proposal_manager.add_support(topic.active_proposal_id, u.speaker_id)
            self._topic_manager.link_utterance(topic.id, u.id)

            # 检查共识
            speaker_roles = {k: v.role.value for k, v in self._speakers.items()}
            consensus = self._proposal_manager.check_consensus(
                topic.active_proposal_id, speaker_roles
            )

            if consensus.reached:
                await self._confirm_topic(topic, u.speaker_id)

    async def _handle_objection(self, u: ClassifiedUtterance) -> None:
        active_topics = self._topic_manager.get_topics_by_status(TopicStatus.DISCUSSING)
        if not active_topics:
            return

        topic = sorted(active_topics, key=lambda t: t.updated_at, reverse=True)[0]

        self._topic_manager.add_objection(
            topic.id,
            Objection(
                id=f"OBJ-{now_ms()}",
                raised_by=u.speaker_id,
                reason=u.text,
                raised_at=u.timestamp,
                resolved=False,
            ),
        )

        self._topic_manager.link_utterance(topic.id, u.id)

        self.emit("objectionRaised", {"topic": topic, "utterance": u})

    async def _handle_verdict(self, u: ClassifiedUtterance) -> None:
        # 找到冲突中的议题
        conflicted = self._topic_manager.get_topics_by_status(TopicStatus.CONFLICTED)
        if not conflicted:
            return

        topic = sorted(conflicted, key=lambda t: t.updated_at, reverse=True)[0]

        # 组长的裁决即共识
        if topic.active_proposal_id:
            self._proposal_manager.add_support(topic.active_proposal_id, u.speaker_id)
            await self._confirm_topic(topic, u.speaker_id)

        self._topic_manager.link_utterance(topic.id, u.id)

    async def _handle_read_aloud(self, u: ClassifiedUtterance) -> None:
        if not self._reader:
            return

        reader_state = self._reader.get_state()

        if reader_state == ReaderState.READING:
            # 已在朗读 → 可能是"重新念"或"从头念"
            if re.search(r"从头|重新|开始", u.text):
                self._reader.stop()
                self._schedule(self._reader.start(0))
            return

        if reader_state in (ReaderState.PAUSED, ReaderState.INTERRUPTED):
            self._reader.resume()
            return

        # 检查是否指定了起始段落
        from_paragraph = 0
        paragraph_match = re.search(r"从第([一二三四五六七八九十\d]+)(条|段)", u.text)
        if paragraph_match:
            from_paragraph = _chinese_number_to_int(paragraph_match.group(1)) - 1

        # 不阻塞 — 朗读在后台进行，打断/后续发言异步处理
        task = self._schedule(self._reader.start(from_paragraph))

        def _on_done(t: asyncio.Task[Any]) -> None:
            if not t.cancelled() and t.exception():
                self._add_audit(
                    AuditEvent(
                        event_type=AuditEventType.ERROR_OCCURRED,
                        payload={"error": f"Reader failed: {t.exception()}"},
                        actor="system",
                    )
                )

        task.add_done_callback(_on_done)
        # 让朗读任务推进到 READING 状态（对齐 TS 微任务语义）
        await asyncio.sleep(0)

        self._status = MeetingStatus.READING

        self._add_audit(
            AuditEvent(
                event_type=AuditEventType.READ_STARTED,
                payload={"fromParagraph": from_paragraph, "utterance": u.text},
                actor="human",
            )
        )

    async def _handle_interruption(self, u: ClassifiedUtterance) -> None:
        if self._reader and self._reader.get_state() == ReaderState.READING:
            # 打断朗读
            self._reader.pause()
            self._status = MeetingStatus.LISTENING

            self._add_audit(
                AuditEvent(
                    event_type=AuditEventType.READ_INTERRUPTED,
                    payload={"by": u.speaker_id, "text": u.text},
                    actor="human",
                )
            )
            # 打断后可能跟着新的修改建议，已在后续发言中处理

    # ========================================================================
    # 决议确认与执行
    # ========================================================================

    async def _confirm_topic(self, topic: Topic, confirmed_by: str) -> None:
        if not topic.active_proposal_id:
            return

        # 状态转换：→ CONFIRMED
        self._topic_manager.transition_topic(topic.id, "chair_verdict")

        # 提案通过
        self._proposal_manager.approve(topic.active_proposal_id)

        # 创建决议
        proposal = self._proposal_manager.get(topic.active_proposal_id)
        if not proposal:
            return
        decision = await self._decision_manager.create_from_proposal(
            proposal, topic, confirmed_by
        )

        self._topic_manager.bind_decision(topic.id, decision)

        self.emit("decisionConfirmed", {"topic": topic, "decision": decision})

        # 根据配置决定是否自动执行（外部闸门：如检测到文档被手动修改时暂停自动执行）
        should_auto_execute = self._config.edit_mode == "auto" or (
            self._config.edit_mode == "semi_auto"
            and proposal.risk_level == RiskLevel.LOW
            and self._config.auto_execute_low_risk
        )
        if (
            should_auto_execute
            and self.auto_execute_gate is not None
            and not self.auto_execute_gate()
        ):
            should_auto_execute = False

        if should_auto_execute:
            await self.execute_decision(decision.id)
        else:
            # 等待人工触发执行
            self.emit("awaitingExecution", {"topic": topic, "decision": decision})

    async def execute_decision(self, decision_id: str) -> ExecutionResult:
        """执行决议（由人工触发或自动）。"""
        result = await self._decision_manager.execute(decision_id)

        decision = self._decision_manager.get_decision(decision_id)
        if decision:
            if result.success:
                self._topic_manager.transition_topic(decision.topic_id, "edit_success")
                if result.verified:
                    self._topic_manager.transition_topic(decision.topic_id, "readback_verified")
                if self._session:
                    self._session.applied_edits_count += 1
            else:
                self._topic_manager.transition_topic(decision.topic_id, "edit_failed")

        self.emit("editExecuted", {"decisionId": decision_id, "result": result})
        return result

    # ========================================================================
    # 回调实现
    # ========================================================================

    async def _run_guard_check(self, decision: Decision) -> GuardCheckResult:
        output = await self._edit_guard.check(
            GuardCheckInput(operation=decision.operation, decision=decision)
        )
        return GuardCheckResult(
            passed=output.passed,
            risk_level=output.risk_level,
            requires_human_confirm=output.requires_human_confirm,
            reason="; ".join(output.risk_reasons) if output.risk_reasons else None,
        )

    async def _execute_edit(self, decision: Decision) -> ExecutionResult:
        if not self._word_adapter:
            return ExecutionResult(
                success=False,
                verified=False,
                error="Word adapter not connected",
                error_code="NO_ADAPTER",
            )

        result = await self._word_adapter.execute_edit(decision.operation)

        if result.success:
            result.verified = await self._word_adapter.verify_edit(decision.operation)

        return result

    async def _request_human_confirm(self, decision: Decision, reason: str) -> bool:
        loop = asyncio.get_event_loop()
        future: asyncio.Future[bool] = loop.create_future()

        def resolve(value: bool) -> None:
            if not future.done():
                future.set_result(value)

        self.emit(
            "confirmRequested",
            {"decision": decision, "reason": reason, "resolve": resolve},
        )
        # 如果 30 秒内无人响应，默认拒绝
        timeout_handle = loop.call_later(30, resolve, False)
        try:
            return await future
        finally:
            timeout_handle.cancel()

    # ========================================================================
    # 工具方法
    # ========================================================================

    def _parse_suggestion(self, u: ClassifiedUtterance) -> dict[str, Any] | None:
        # 小模型已给出结构化意图时直接使用（仍需 old_text 才能定位）
        if u.structured_suggestion and u.structured_suggestion.get("old_text"):
            s = u.structured_suggestion
            return {
                "operation": EditOperationType(s.get("operation", "replace")),
                "old_text": s["old_text"],
                "new_text": s.get("new_text"),
                "target": s.get("target") or s["old_text"],
            }

        # 小模型标准化文本优先于 ASR 原文（已去口头禅、纠同音错字）
        text = u.normalized_text or u.text
        # 支持中文弯引号 “”、直角引号「」、直引号"'
        q = "[\u201c\u201d\u300c\u300d\"']"

        # 模式 1: 把 X 改成 Y（支持 "X"改成"Y"、「X」改成「Y」等变体）
        match = re.search(rf"把?{q}(.+?){q}\s*(?:改成|改为|换成|替换成)\s*{q}(.+?){q}", text)
        if match:
            return {
                "operation": EditOperationType.REPLACE,
                "old_text": match.group(1),
                "new_text": match.group(2),
                "target": match.group(1),
            }

        # 模式 2: 把 X 去掉/删掉
        match = re.search(rf"把?{q}(.+?){q}\s*(?:去掉|删掉|删除)", text)
        if match:
            return {
                "operation": EditOperationType.DELETE,
                "old_text": match.group(1),
                "target": match.group(1),
            }

        # 模式 3: 在 X 后面增加 Y
        match = re.search(rf"在{q}(.+?){q}\s*后面?\s*(?:增加|添加|插入)\s*{q}(.+?){q}", text)
        if match:
            return {
                "operation": EditOperationType.INSERT,
                "old_text": match.group(1),
                "new_text": match.group(2),
                "target": match.group(1),
            }

        # 模式 4: 不用引号的口语变体 — "把X改成Y"（无引号）
        match = re.search(r"把(.+?)(?:改成|改为|换成)(.+?)(?:$|，|。)", text)
        if match and len(match.group(1)) >= 2 and len(match.group(2)) >= 2:
            return {
                "operation": EditOperationType.REPLACE,
                "old_text": match.group(1).strip(),
                "new_text": match.group(2).strip(),
                "target": match.group(1).strip(),
            }

        # 模式 5: 使用提取的 suggestion JSON
        if u.extracted_suggestion:
            try:
                parsed = json.loads(u.extracted_suggestion)
                return {
                    "operation": EditOperationType.REPLACE,
                    "old_text": parsed["old"],
                    "new_text": parsed["new"],
                    "target": parsed["old"],
                }
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

        return None

    def _find_related_topic(
        self, u: ClassifiedUtterance, suggestion: dict[str, Any] | None = None
    ) -> Topic | None:
        """查找关联议题 — 仅在修改目标与已有议题匹配时复用。"""
        topics = self._topic_manager.get_all_topics()
        target = (suggestion or {}).get("target") or u.extracted_target

        if target:
            # 双向包含匹配：模型给的 target 可能比议题标题更具体（"第二条预算金额" vs "第二条"）
            match = next(
                (t for t in topics if target in t.title or t.title in target),
                None,
            )
            if match:
                return match
            # 目标明确但不匹配已有议题 → 创建新议题（不复用无关议题）
            return None

        # 无明确目标时，返回最近的活跃议题
        active = self._topic_manager.get_topics_by_status(TopicStatus.DISCUSSING)
        if active:
            return sorted(active, key=lambda t: t.updated_at, reverse=True)[0]

        return None

    def _add_audit(self, entry: AuditEvent) -> None:
        self._audit_seq += 1
        audit_entry = AuditEntry(
            seq=self._audit_seq,
            timestamp=now_iso(),
            event_type=entry.event_type,
            related_id=entry.related_id,
            payload=entry.payload,
            actor=entry.actor,
        )
        self._audit_log.append(audit_entry)
        if self._audit_sink:
            try:
                self._audit_sink(audit_entry)
            except Exception:  # noqa: BLE001 — 持久化失败不能阻断会议流程
                pass

    def _schedule(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # ========================================================================
    # 公开访问器
    # ========================================================================

    def get_status(self) -> MeetingStatus:
        return self._status

    def get_session(self) -> MeetingSession | None:
        return self._session

    def get_topics(self) -> list[Topic]:
        return self._topic_manager.get_all_topics()

    def get_decisions(self) -> list[Decision]:
        return self._decision_manager.get_all_decisions()

    def get_audit_log(self) -> list[AuditEntry]:
        return list(self._audit_log)

    @property
    def utterance_count(self) -> int:
        return len(self._utterance_history)

    def get_topic_manager(self) -> TopicManager:
        return self._topic_manager

    def get_proposal_manager(self) -> ProposalManager:
        return self._proposal_manager

    def get_decision_manager(self) -> DecisionManager:
        return self._decision_manager


# ============================================================================
# 中文数字转换
# ============================================================================


def _chinese_number_to_int(s: str) -> int:
    digit_map = {
        "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
        "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    }
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + digit_map.get(s[1], 0)
    if s.endswith("十"):
        return digit_map.get(s[0], 1) * 10
    if "十" in s:
        tens, _, ones = s.partition("十")
        return digit_map.get(tens, 1) * 10 + digit_map.get(ones, 0)
    return digit_map.get(s, 1)
