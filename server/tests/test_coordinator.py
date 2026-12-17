"""会议协调器集成测试 — 由 tests/coordinator.test.ts 翻译。

模拟完整的评审会议场景：
专家提出修改建议 → 讨论 → 共识 → 确认 → 执行 → 朗读 → 打断 → 再次修改
"""

import asyncio

import pytest

from app.core.coordinator import (
    ClassificationContext,
    MeetingCoordinator,
    RuleBasedClassifier,
)
from app.core.models import (
    AuditEventType,
    MeetingConfig,
    SpeakerRole,
    Utterance,
    UtteranceType,
    now_iso,
    now_ms,
)
from app.core.reader import (
    DocumentReader,
    MockTtsEngine,
    ReaderState,
    VadInterruptionDetector,
)
from app.core.word_adapter import MockOfficeTransport, WordAdapter

SAMPLE_DOC = """项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容。
二、系统主要技术指标达到国际领先水平。
三、专家组一致认为项目成果优秀。
四、建议进一步开展系统长期运行稳定性验证。"""

_uid_counter = 0


def make_utterance(
    text: str,
    speaker_id: str,
    type_: UtteranceType = UtteranceType.UNKNOWN,
    confidence: float = 0.95,
) -> Utterance:
    global _uid_counter
    _uid_counter += 1
    return Utterance(
        id=f"U-{now_ms()}-{_uid_counter:04d}",
        timestamp=now_iso(),
        speaker_id=speaker_id,
        speaker_role=SpeakerRole.EXPERT,
        text=text,
        type=type_,
        confidence=confidence,
        is_final=True,
        is_overlapping=False,
    )


class MockDocProvider:
    """对齐 TS 测试中基于 transport 的 mockProvider。"""

    def __init__(self, transport: MockOfficeTransport) -> None:
        self._transport = transport

    async def get_text(self) -> str:
        return self._transport.get_document_text()

    async def get_paragraph(self, index: int) -> str:
        lines = self._transport.get_document_text().split("\n")
        return lines[index] if 0 <= index < len(lines) else ""

    async def get_paragraph_count(self) -> int:
        return len(self._transport.get_document_text().split("\n"))

    async def get_all_paragraphs(self) -> list[str]:
        return self._transport.get_document_text().split("\n")


@pytest.fixture
async def ctx():
    transport = MockOfficeTransport(SAMPLE_DOC)
    word_adapter = WordAdapter(transport)
    provider = MockDocProvider(transport)

    tts_engine = MockTtsEngine()
    reader = DocumentReader(provider)
    reader.set_tts_engine(tts_engine)
    reader.set_interruption_detector(VadInterruptionDetector(0.7))

    coordinator = MeetingCoordinator(
        classifier=RuleBasedClassifier(),
        word_adapter=word_adapter,
        reader=reader,
    )

    await coordinator.start_meeting("测试评审会", "/test/document.docx")

    yield type(
        "Ctx",
        (),
        {
            "coordinator": coordinator,
            "transport": transport,
            "reader": reader,
            "tts_engine": tts_engine,
        },
    )()

    # 清理后台朗读任务，避免跨测试泄漏
    for task in list(coordinator._background_tasks):
        task.cancel()
    if coordinator._background_tasks:
        await asyncio.gather(*coordinator._background_tasks, return_exceptions=True)


class TestMeetingCoordinatorIntegration:
    async def test_full_meeting_flow_proposal_agreement_confirm_execute(self, ctx):
        coordinator, transport = ctx.coordinator, ctx.transport

        # 1. 专家提出修改建议
        await coordinator.process_utterance(
            make_utterance('把"国际领先水平"改成"满足任务书要求"', "expert_01")
        )

        topics = coordinator.get_topics()
        assert len(topics) == 1
        assert "国际领先水平" in topics[0].title

        # 2. 另一位专家同意
        await coordinator.process_utterance(
            make_utterance("同意，可以这么改", "expert_02")
        )

        # 3. 组长确认
        await coordinator.process_utterance(
            make_utterance("就按这个意见修改", "chair_01")
        )

        # 检查决议是否创建
        decisions = coordinator.get_decisions()
        assert len(decisions) == 1

        # 4. 手动执行（editMode 默认 manual）
        result = await coordinator.execute_decision(decisions[0].id)
        assert result.success is True

        # 验证文档已修改
        new_text = transport.get_document_text()
        assert "满足任务书要求" in new_text
        assert "国际领先水平" not in new_text

    async def test_objection_and_chair_verdict(self, ctx):
        coordinator, transport = ctx.coordinator, ctx.transport

        # 自动确认高风险编辑（"良好" 可能触发质量评价高风险模式）
        coordinator.on("confirmRequested", lambda data: data["resolve"](True))

        # 1. 提出建议
        await coordinator.process_utterance(
            make_utterance('把"优秀"改成"良好"', "expert_01")
        )

        # 2. 另一位专家反对
        await coordinator.process_utterance(
            make_utterance('我不同意，应该保留"优秀"', "expert_02")
        )

        topics = coordinator.get_topics()
        assert topics[0].status == "CONFLICTED"
        assert len(topics[0].objections) == 1

        # 3. 组长裁决
        await coordinator.process_utterance(
            make_utterance("少数服从多数，改成良好", "chair_01")
        )

        topics = coordinator.get_topics()
        assert topics[0].status == "CONFIRMED"

        # 执行修改
        decisions = coordinator.get_decisions()
        result = await coordinator.execute_decision(decisions[0].id)
        assert result.success is True

        text = transport.get_document_text()
        assert "良好" in text

    async def test_read_aloud_instruction(self, ctx):
        coordinator, reader, tts_engine = ctx.coordinator, ctx.reader, ctx.tts_engine

        state_changes: list[str] = []
        reader.on("stateChanged", lambda state: state_changes.append(state.value))

        await coordinator.process_utterance(
            make_utterance("把现在的意见念一遍", "chair_01")
        )

        # reader.start() 是异步的，等待朗读启动
        await asyncio.sleep(0.2)

        assert len(tts_engine.get_speak_log()) > 0
        assert "reading" in state_changes

    async def test_interruption_during_reading(self, ctx):
        coordinator, reader = ctx.coordinator, ctx.reader

        # 开始朗读
        await coordinator.process_utterance(make_utterance("念一遍", "chair_01"))

        assert reader.get_state() == ReaderState.READING

        # 打断
        await coordinator.process_utterance(make_utterance("等一下", "expert_01"))

        assert reader.get_state() == ReaderState.PAUSED

    async def test_generate_audit_log(self, ctx):
        coordinator = ctx.coordinator

        await coordinator.process_utterance(
            make_utterance('把"国际领先"改成"国内先进"', "expert_01")
        )

        audit_log = coordinator.get_audit_log()
        assert len(audit_log) > 0

        event_types = [e.event_type for e in audit_log]
        assert AuditEventType.MEETING_STARTED in event_types
        assert AuditEventType.UTTERANCE_RECEIVED in event_types
        assert AuditEventType.UTTERANCE_CLASSIFIED in event_types

    async def test_skip_low_confidence_utterances(self, ctx):
        coordinator = ctx.coordinator

        await coordinator.process_utterance(
            make_utterance('把"优秀"改成"良好"', "expert_01", UtteranceType.UNKNOWN, 0.3)
        )

        assert len(coordinator.get_topics()) == 0

    async def test_handle_delete_suggestion(self, ctx):
        coordinator, transport = ctx.coordinator, ctx.transport

        coordinator.on("confirmRequested", lambda data: data["resolve"](True))

        await coordinator.process_utterance(
            make_utterance('把"国际领先水平"去掉', "expert_01")
        )

        await coordinator.process_utterance(make_utterance("同意", "expert_02"))

        await coordinator.process_utterance(make_utterance("可以，删了", "chair_01"))

        decisions = coordinator.get_decisions()
        assert len(decisions) == 1

        result = await coordinator.execute_decision(decisions[0].id)
        assert result.success is True

        text = transport.get_document_text()
        assert "国际领先水平" not in text

    async def test_track_multiple_topics_independently(self, ctx):
        coordinator = ctx.coordinator

        # 议题 1
        await coordinator.process_utterance(
            make_utterance('把"国际领先水平"改成"满足任务书要求"', "expert_01")
        )

        # 议题 2
        await coordinator.process_utterance(
            make_utterance('在"稳定性验证"后面增加"及业务适用性测试"', "expert_02")
        )

        topics = coordinator.get_topics()
        assert len(topics) == 2

    async def test_reproposal_on_applied_topic_reopens_discussion(self, ctx):
        """回归：议题已闭环（已应用）后，同一条款再次提出修改应重新进入讨论，
        否则关联议题的同意/裁决都不会生效（用户反馈：关联议题后不能再次修改）。

        生产环境中小模型会给出条款级 target（如"第二条"），议题标题即条款名，
        后续同条款修改因 target ⊆ 标题而复用议题。此处用包装分类器模拟该路径。"""
        coordinator, transport = ctx.coordinator, ctx.transport

        # 包装规则分类器：为提案附加条款级 target（模拟 vwr-classifier 的结构化输出）
        base_classifier = coordinator._classifier

        class ClauseClassifier:
            async def classify(self, utterance, context):
                result = await base_classifier.classify(utterance, context)
                if result.type == UtteranceType.PROPOSAL:
                    import re
                    parsed = re.search(r'把"(.+?)"改成"(.+?)"', utterance.text)
                    if parsed:
                        # 模拟小模型返回的结构化建议（含条款级 target）
                        result.structured_suggestion = {
                            "operation": "replace",
                            "old_text": parsed.group(1),
                            "new_text": parsed.group(2),
                            "target": "第二条",
                        }
                return result

        coordinator._classifier = ClauseClassifier()

        # 第一轮：提案 → 同意 → 组长确认 → 执行
        await coordinator.process_utterance(
            make_utterance('把"国际领先水平"改成"满足任务书要求"', "expert_01")
        )
        await coordinator.process_utterance(make_utterance("同意", "expert_02"))
        await coordinator.process_utterance(make_utterance("就按这个意见修改", "chair_01"))

        decisions = coordinator.get_decisions()
        assert len(decisions) == 1
        result = await coordinator.execute_decision(decisions[0].id)
        assert result.success is True
        assert "满足任务书要求" in transport.get_document_text()

        topic = coordinator.get_topics()[0]
        assert topic.title == "第二条"
        # 已知 quirk（TS 版继承）：执行成功后议题停留在 CONFIRMED 而非 APPLIED
        assert topic.status in ("CONFIRMED", "APPLIED", "VERIFIED")

        # 第二轮：同一条款（target"第二条" ⊆ 标题）再次提出修改 → 应重建议题讨论
        await coordinator.process_utterance(
            make_utterance('把"满足任务书要求"改成"达到任务书指标"', "expert_02")
        )

        topics = coordinator.get_topics()
        assert len(topics) == 1  # 复用原议题
        assert topics[0].status == "DISCUSSING"

        # 同意 → 组长确认 → 应产生第二个决议并执行成功
        await coordinator.process_utterance(make_utterance("同意", "expert_01"))
        await coordinator.process_utterance(make_utterance("就按这个意见修改", "chair_01"))

        decisions = coordinator.get_decisions()
        assert len(decisions) == 2

        result = await coordinator.execute_decision(decisions[1].id)
        assert result.success is True
        assert "达到任务书指标" in transport.get_document_text()

    async def test_auto_execute_gate_blocks_then_manual_execute(self, ctx):
        """外部闸门（如 Word 被手动修改）阻断 auto 模式的自动执行，转人工。"""
        transport = ctx.transport
        coordinator2 = MeetingCoordinator(
            meeting_config=MeetingConfig(edit_mode="auto"),
            classifier=RuleBasedClassifier(),
            word_adapter=ctx.coordinator._word_adapter,
            reader=ctx.reader,
        )
        await coordinator2.start_meeting("闸门测试会", "/test/document.docx")

        # 闸门关闭：检测到外部改动，暂停自动执行
        coordinator2.auto_execute_gate = lambda: False

        awaiting: list[dict] = []
        coordinator2.on("awaitingExecution", lambda data: awaiting.append(data))

        await coordinator2.process_utterance(
            make_utterance('把"国际领先水平"改成"满足任务书要求"', "expert_01")
        )
        await coordinator2.process_utterance(make_utterance("同意", "expert_02"))
        await coordinator2.process_utterance(
            make_utterance("就按这个意见修改", "chair_01")
        )

        decisions = coordinator2.get_decisions()
        assert len(decisions) == 1
        # 闸门阻断：未自动执行，走了 awaitingExecution 人工分支
        assert len(awaiting) == 1
        assert "国际领先水平" in transport.get_document_text()

        # 闸门恢复后人工执行成功
        coordinator2.auto_execute_gate = lambda: True
        result = await coordinator2.execute_decision(decisions[0].id)
        assert result.success is True
        assert "满足任务书要求" in transport.get_document_text()


class TestRuleBasedClassifier:
    classifier = RuleBasedClassifier()

    def _context(self) -> ClassificationContext:
        return ClassificationContext(
            current_topics=[],
            recent_utterances=[],
            speakers={},
            document_content="",
        )

    async def test_classify_agreement(self):
        result = await self.classifier.classify(make_utterance("同意", "e01"), self._context())
        assert result.type == UtteranceType.AGREEMENT

    async def test_classify_read_aloud(self):
        result = await self.classifier.classify(make_utterance("念一遍", "e01"), self._context())
        assert result.type == UtteranceType.READ_ALOUD

    async def test_classify_interruption(self):
        result = await self.classifier.classify(make_utterance("等一下", "e01"), self._context())
        assert result.type == UtteranceType.INTERRUPTION

    async def test_classify_proposal_with_target(self):
        result = await self.classifier.classify(
            make_utterance('把"国际领先水平"改成"满足任务书要求"', "e01"),
            self._context(),
        )
        assert result.type == UtteranceType.PROPOSAL
        assert result.classification_score > 0.5

    async def test_classify_objection(self):
        result = await self.classifier.classify(
            make_utterance("不同意这样改", "e01"), self._context()
        )
        assert result.type == UtteranceType.OBJECTION
