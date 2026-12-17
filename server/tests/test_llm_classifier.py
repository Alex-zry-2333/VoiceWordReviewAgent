"""小模型语义规范化分类器测试 — 用桩 chat_fn 模拟模型输出。

覆盖：噪声发言结构化、口头禅清洗、JSON 容错解析、失败回退规则、
熔断、以及与协调器的端到端集成（噪声发言 → 正确修改文档）。
"""

import json

from app.core.coordinator import ClassificationContext, MeetingCoordinator
from app.core.llm_classifier import LlmSemanticClassifier
from app.core.models import (
    SpeakerRole,
    Utterance,
    UtteranceType,
    now_iso,
)
from app.core.models import MeetingConfig
from app.core.word_adapter import MockOfficeTransport, WordAdapter

SAMPLE_DOC = """项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容。
二、系统主要技术指标达到国际领先水平。
三、专家组一致认为项目成果优秀。
四、建议进一步开展系统长期运行稳定性验证。"""

_uid = 0


def make_utterance(text: str, speaker: str = "expert_01") -> Utterance:
    global _uid
    _uid += 1
    return Utterance(
        id=f"U-llm-{_uid}",
        timestamp=now_iso(),
        speaker_id=speaker,
        speaker_role=SpeakerRole.EXPERT,
        text=text,
        type=UtteranceType.UNKNOWN,
        confidence=0.95,
        is_final=True,
        is_overlapping=False,
    )


def make_context(doc: str = SAMPLE_DOC) -> ClassificationContext:
    return ClassificationContext(
        current_topics=[], recent_utterances=[], speakers={}, document_content=doc
    )


def llm_response(**kwargs) -> str:
    base = {
        "type": "irrelevant",
        "normalized_text": "",
        "operation": None,
        "old_text": None,
        "new_text": None,
        "target": None,
        "confidence": 0.85,
    }
    base.update(kwargs)
    return json.dumps(base, ensure_ascii=False)


class TestLlmClassifier:
    async def test_noisy_proposal_structured(self):
        """口头禅/停顿噪声 → 结构化修改意图。"""
        async def chat(messages):
            return llm_response(
                type="proposal",
                normalized_text='把"升级改造"改成"提质升级"',
                operation="replace",
                old_text="升级改造",
                new_text="提质升级",
                target="升级改造",
            )

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(
            make_utterance("呃……把那个，升级改造，嗯，改成提质升级吧"), make_context()
        )
        assert result.type == UtteranceType.PROPOSAL
        assert result.normalized_text == '把"升级改造"改成"提质升级"'
        assert result.structured_suggestion["old_text"] == "升级改造"
        assert result.structured_suggestion["new_text"] == "提质升级"
        assert result.engine.startswith("llm")

    async def test_agreement_with_fillers(self):
        async def chat(messages):
            return llm_response(type="agreement", normalized_text="同意", confidence=0.9)

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("嗯我觉得，可以，就这么办吧"), make_context())
        assert result.type == UtteranceType.AGREEMENT

    async def test_json_in_code_fence(self):
        """模型把 JSON 包在 markdown 代码块里也能解析。"""
        async def chat(messages):
            return "好的，分析结果如下：\n```json\n" + llm_response(
                type="interruption", normalized_text="等一下"
            ) + "\n```"

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("等、等一下"), make_context())
        assert result.type == UtteranceType.INTERRUPTION

    async def test_invalid_type_and_operation_sanitized(self):
        """模型输出非法枚举值时被清洗为安全值。"""
        async def chat(messages):
            return llm_response(type="modify", operation="overwrite")

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("把X改了"), make_context())
        assert result.type == UtteranceType.UNKNOWN
        assert result.structured_suggestion is None

    async def test_failure_falls_back_to_rules(self):
        """LLM 异常 → 本条回退规则分类，流程不中断。"""
        async def chat(messages):
            raise ConnectionError("endpoint down")

        clf = LlmSemanticClassifier(chat_fn=chat)
        # 用非快速通道发言（长句、规则低置信），确保走到 LLM 调用
        result = await clf.classify(
            make_utterance("嗯我觉得，可以，就这么办吧，你们觉得呢"), make_context()
        )
        assert result.engine == "rule-fallback"

    async def test_circuit_breaker(self):
        """连续失败 3 次熔断：第 4 次不再调用 LLM。"""
        calls = 0

        async def chat(messages):
            nonlocal calls
            calls += 1
            raise TimeoutError("timeout")

        clf = LlmSemanticClassifier(chat_fn=chat, max_failures=3, cooldown_seconds=60)
        # 用非快速通道发言（超过长度上限），确保每次都尝试 LLM
        text = "这个方案从技术指标和工程实现两个维度来看都还需要再斟酌一下"
        for _ in range(4):
            await clf.classify(make_utterance(text), make_context())
        assert calls == 3  # 第 4 次被熔断拦截
        assert clf.engine_name == "rule"


class TestFastPath:
    """R2 高频指令快速通道：短指令跳过 LLM，复杂发言仍走模型。"""

    async def test_agreement_skips_llm(self):
        calls = 0

        async def chat(messages):
            nonlocal calls
            calls += 1
            return llm_response(type="agreement")

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("同意"), make_context())
        assert result.type == UtteranceType.AGREEMENT
        assert result.engine == "rule-fast"
        assert calls == 0  # 未调用 LLM

    async def test_interruption_and_read_aloud_skip_llm(self):
        async def chat(messages):
            raise AssertionError("不应调用 LLM")

        clf = LlmSemanticClassifier(chat_fn=chat)
        r1 = await clf.classify(make_utterance("等一下"), make_context())
        assert r1.type == UtteranceType.INTERRUPTION
        assert r1.engine == "rule-fast"
        r2 = await clf.classify(make_utterance("念一遍"), make_context())
        assert r2.type == UtteranceType.READ_ALOUD
        assert r2.engine == "rule-fast"

    async def test_chair_verdict_fast_path(self):
        """规则分类器会把"就按这个意见修改"吞成 proposal，快速通道先拦截为裁决。"""
        async def chat(messages):
            raise AssertionError("不应调用 LLM")

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("就按这个意见修改"), make_context())
        assert result.type == UtteranceType.VERDICT
        assert result.engine == "rule-fast"

    async def test_proposal_not_fast_pathed(self):
        """含修改动词的提案必须走模型。"""
        calls = 0

        async def chat(messages):
            nonlocal calls
            calls += 1
            return llm_response(
                type="proposal",
                operation="replace",
                old_text="优秀",
                new_text="良好",
            )

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance('把"优秀"改成"良好"'), make_context())
        assert result.type == UtteranceType.PROPOSAL
        assert result.engine.startswith("llm")
        assert calls == 1

    async def test_edit_hint_sentence_not_fast_pathed(self):
        """短但含修改动词的句子（如"同意这么改"）走模型而非快速通道。"""
        calls = 0

        async def chat(messages):
            nonlocal calls
            calls += 1
            return llm_response(type="agreement", normalized_text="同意这么改")

        clf = LlmSemanticClassifier(chat_fn=chat)
        result = await clf.classify(make_utterance("同意这么改"), make_context())
        assert result.type == UtteranceType.AGREEMENT
        assert calls == 1

    async def test_long_utterance_not_fast_pathed(self):
        """超过长度上限的发言即使像短指令也走模型。"""
        calls = 0

        async def chat(messages):
            nonlocal calls
            calls += 1
            return llm_response(type="agreement")

        clf = LlmSemanticClassifier(chat_fn=chat)
        long_text = "同意这个方案，我觉得整体思路和技术路线都没有问题"
        result = await clf.classify(make_utterance(long_text), make_context())
        assert calls == 1
        assert result.engine.startswith("llm")

    async def test_fallback_still_works_after_fast_path(self):
        """快速通道不影响失败回退语义：LLM 故障时非快速命中仍回退规则。"""
        async def chat(messages):
            raise ConnectionError("endpoint down")

        clf = LlmSemanticClassifier(chat_fn=chat)
        # 含修改动词 → 跳过快速通道 → LLM 失败 → 规则回退
        result = await clf.classify(make_utterance('把"优秀"改成"良好"'), make_context())
        assert result.type == UtteranceType.PROPOSAL
        assert result.engine == "rule-fallback"


class TestLlmCoordinatorIntegration:
    async def test_noisy_utterance_edits_document(self):
        """噪声发言经小模型标准化后正确修改文档（全链路）。"""
        async def chat(messages):
            payload = json.loads(messages[-1]["content"])
            text = payload["text"]
            if "升级改造" in text:
                return llm_response(
                    type="proposal",
                    normalized_text='把"升级改造"改成"提质升级"',
                    operation="replace",
                    old_text="升级改造",
                    new_text="提质升级",
                    target="升级改造",
                )
            return llm_response(type="agreement", normalized_text="同意")

        transport = MockOfficeTransport(SAMPLE_DOC.replace("国际领先水平", "升级改造"))
        adapter = WordAdapter(transport)
        classifier = LlmSemanticClassifier(chat_fn=chat)
        coordinator = MeetingCoordinator(
            meeting_config=MeetingConfig(edit_mode="auto"),
            classifier=classifier,
            word_adapter=adapter,
        )
        await coordinator.start_meeting("LLM 集成测试", "/test.docx")

        await coordinator.process_utterance(
            make_utterance("呃……把那个，升级改造，嗯，改成提质升级吧")
        )
        # 规则分类器只能判出 proposal 但提取不出引号目标，这里靠小模型标准化拿到 old/new
        await coordinator.process_utterance(make_utterance("同意", "expert_02"))

        doc = transport.get_document_text()
        assert "提质升级" in doc
        assert "升级改造" not in doc

    async def test_llm_without_old_text_uses_normalized_pattern(self):
        """模型没给 old_text 时，从标准化文本用原有引号模式兜底解析。"""
        async def chat(messages):
            payload = json.loads(messages[-1]["content"])
            if "优秀" in payload["text"]:
                return llm_response(
                    type="proposal",
                    normalized_text='把"优秀"改成"良好"',
                    operation="replace",
                    old_text=None,  # 模型没把握，不给原文
                    new_text=None,
                )
            return llm_response(type="agreement", normalized_text="同意")

        transport = MockOfficeTransport(SAMPLE_DOC)
        adapter = WordAdapter(transport)
        classifier = LlmSemanticClassifier(chat_fn=chat)
        coordinator = MeetingCoordinator(classifier=classifier, word_adapter=adapter)
        await coordinator.start_meeting("LLM 兜底测试", "/test.docx")

        await coordinator.process_utterance(make_utterance("那个优秀，改成良好"))
        topics = coordinator.get_topics()
        assert len(topics) == 1
        proposal = coordinator.get_proposal_manager().get(topics[0].active_proposal_id)
        assert proposal.old_text == "优秀"
        assert proposal.new_text == "良好"
