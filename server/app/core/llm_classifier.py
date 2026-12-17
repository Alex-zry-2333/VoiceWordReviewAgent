"""小模型语义规范化分类器 — 在规则分类之前先理解语义。

解决的问题：ASR 原文带口语噪声（停顿、口头禅、含糊、半句），
规则分类器只能字面匹配，容易失真。本模块把原始发言先交给
OpenAI 兼容端点的小模型（Ollama / LM Studio / vLLM / 云端均可），
输出标准化的意图结构，再走原有议题/守卫/执行管线。

可靠性设计：
- 任何一步失败（超时 / 非 JSON / 端点不可达）都自动回退规则分类器
- 熔断：连续失败 3 次停用 60 秒，避免每条发言都白等超时
- LLM 只负责"理解与标准化"，风险判定与执行仍由守卫硬规则把关
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, Field

from .coordinator import (
    ClassificationContext,
    ClassifiedUtterance,
    RuleBasedClassifier,
    _from_utterance,
)
from .models import Utterance, UtteranceType

logger = logging.getLogger("vwr.llm")

# chat_fn(messages) -> 模型返回的文本内容
ChatFn = Callable[[list[dict[str, str]]], Awaitable[str]]

VALID_TYPES = {t.value for t in UtteranceType}
VALID_OPERATIONS = {"replace", "delete", "insert"}

# R2 高频指令快速通道：同意/反对/朗读/打断/裁决等短指令直接走规则（0ms 跳过模型），
# 只有复杂修改建议才过 LLM。借鉴 Freefall instant.py 的设计。
# 只接受"关键词命中（score≥0.8）且非提案"的规则结果；含修改动词的句子一律放行给模型。
_FAST_TYPES = {
    UtteranceType.AGREEMENT,
    UtteranceType.OBJECTION,
    UtteranceType.INTERRUPTION,
    UtteranceType.READ_ALOUD,
}
_FAST_MAX_CHARS = 20
_EDIT_HINT = re.compile(r"(改|修改|删除|去掉|换成|增加|添加|调整)")

SYSTEM_PROMPT = """你是评审会议的语义标准化引擎。输入是一句语音识别（ASR）转写文本，可能带有停顿、口头禅、重复、含糊指代或同音错字。你的任务：

1. 清洗：去掉"呃、嗯、那个、就是说、然后呢"等口头禅与重复断句，还原为通顺的书面句。
2. 纠偏：结合文档摘录与热词，修正明显的发音错字（尤其是条款编号、金额、百分比、专有名词）。
3. 分类：判定发言类型，只能是以下之一：
   - proposal（修改建议：含改/删/增等修改意图）
   - agreement（同意/附议）、objection（反对）、verdict（组长裁决）
   - read_aloud（要求朗读）、interruption（打断/叫停）
   - reference（仅指位置而不含修改意图）、irrelevant（闲聊）、unknown（无法判断）
4. 若是 proposal，提取结构化修改意图：
   - operation: replace（替换）/ delete（删除）/ insert（在某文本后插入）
   - old_text: 被修改的原文（必须从文档摘录中原样摘取；无法确定时填 null，不要编造）
   - new_text: 修改后的文本（delete 时填 null）
   - target: 修改目标简述（如"第二条"、"升级改造"）
5. confidence：你对本次理解的整体把握（0~1）。含糊、听不清、目标不明时给低分，不要硬猜。

只输出一个 JSON 对象，不要输出任何其他内容：
{"type":"...","normalized_text":"...","operation":"replace|delete|insert|null","old_text":"...|null","new_text":"...|null","target":"...|null","confidence":0.0}"""


class SemanticOutput(BaseModel):
    type: str = "unknown"
    normalized_text: str = ""
    operation: Optional[str] = None
    old_text: Optional[str] = None
    new_text: Optional[str] = None
    target: Optional[str] = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class LlmSemanticClassifier:
    """小模型语义分类器（带规则回退与熔断）。接口与 RuleBasedClassifier 对齐。"""

    def __init__(
        self,
        endpoint: str = "http://localhost:11434/v1",
        model: str = "qwen2.5:3b",
        api_key: str = "",
        timeout: float = 8.0,
        chat_fn: ChatFn | None = None,
        hotwords: list[str] | None = None,
        doc_excerpt_chars: int = 1500,
        max_failures: int = 3,
        cooldown_seconds: float = 60.0,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._timeout = timeout
        self._chat_fn = chat_fn  # None → 用 httpx 走 OpenAI 兼容接口
        self._hotwords = hotwords or []
        self._doc_excerpt_chars = doc_excerpt_chars
        self._max_failures = max_failures
        self._cooldown = cooldown_seconds

        self._fallback = RuleBasedClassifier()
        self._consecutive_failures = 0
        self._disabled_until = 0.0
        self._probed: bool | None = None  # None 未探测 / True 可用 / False 不可用

    # ── 状态 ───────────────────────────────────────────────────────────────

    @property
    def engine_name(self) -> str:
        return f"llm:{self._model}" if self._llm_active else "rule"

    @property
    def _llm_active(self) -> bool:
        if self._probed is False:
            return False
        return time.monotonic() >= self._disabled_until

    async def probe(self) -> bool:
        """启动时探测端点可用性（不影响后续运行时回退）。"""
        if self._chat_fn is not None:
            self._probed = True
            return True
        try:
            import httpx

            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"{self._endpoint}/models")
            self._probed = resp.status_code == 200
        except Exception:
            self._probed = False
        logger.info(
            "LLM 端点探测: %s → %s", self._endpoint, "可用" if self._probed else "不可用（回退规则分类）"
        )
        return self._probed

    # ── 分类 ───────────────────────────────────────────────────────────────

    async def classify(
        self, utterance: Utterance, context: ClassificationContext
    ) -> ClassifiedUtterance:
        # R2 快速通道：高频短指令直接规则命中，跳过 LLM 调用
        fast = await self._fast_path(utterance, context)
        if fast is not None:
            return fast

        if self._llm_active:
            try:
                output = await self._call_llm(utterance, context)
                self._consecutive_failures = 0
                return self._to_classified(utterance, output)
            except Exception as error:  # noqa: BLE001 — 任何失败都回退规则
                self._consecutive_failures += 1
                if self._consecutive_failures >= self._max_failures:
                    self._disabled_until = time.monotonic() + self._cooldown
                    logger.warning(
                        "LLM 连续失败 %d 次，熔断 %.0f 秒: %s",
                        self._consecutive_failures, self._cooldown, error,
                    )
                else:
                    logger.info("LLM 分类失败（第 %d 次），本条回退规则: %s",
                                self._consecutive_failures, error)

        result = await self._fallback.classify(utterance, context)
        return _from_utterance(result, engine="rule-fallback")

    # ── 内部 ───────────────────────────────────────────────────────────────

    async def _fast_path(
        self, utterance: Utterance, context: ClassificationContext
    ) -> ClassifiedUtterance | None:
        """高频短指令快速通道：命中则跳过 LLM，未命中返回 None 走正常流程。"""
        text = utterance.text.strip()
        if not text or len(text) > _FAST_MAX_CHARS:
            return None

        # 组长裁决锚定模式（复用 RuleBasedClassifier 的 VERDICT 关键词，match 锚定更严格）。
        # 规则分类器里"编辑词+目标"预检会把"就按这个意见修改"吞成 proposal，这里先行拦截。
        for pattern in self._fallback._keywords[UtteranceType.VERDICT]:
            if pattern.match(text):
                return _from_utterance(
                    utterance,
                    type=UtteranceType.VERDICT,
                    classification_score=0.9,
                    engine="rule-fast",
                )

        # 含修改动词的句子必须走模型（避免把提案或混合句快进成短指令）
        if _EDIT_HINT.search(text):
            return None

        # 委托规则分类器，但只接受关键词命中的高频非提案类型
        result = await self._fallback.classify(utterance, context)
        if result.type in _FAST_TYPES and result.classification_score >= 0.8:
            return _from_utterance(result, engine="rule-fast", classification_score=0.9)
        return None

    async def _call_llm(self, utterance: Utterance, context: ClassificationContext) -> SemanticOutput:
        topics = [{"id": t.id, "title": t.title, "status": t.status.value} for t in context.current_topics[:10]]
        user_payload = {
            "text": utterance.text,
            "speaker_role": utterance.speaker_role.value,
            "hotwords": self._hotwords,
            "current_topics": topics,
            "doc_excerpt": context.document_content[: self._doc_excerpt_chars],
        }
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]

        if self._chat_fn:
            raw = await self._chat_fn(messages)
        else:
            raw = await self._chat_via_http(messages)

        return self._parse_output(raw)

    async def _chat_via_http(self, messages: list[dict[str, str]]) -> str:
        import httpx

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = {
            "model": self._model,
            "messages": messages,
            "temperature": 0.1,
            "stream": False,
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{self._endpoint}/chat/completions", headers=headers, json=body
            )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    def _parse_output(self, raw: str) -> SemanticOutput:
        """容错解析：允许模型把 JSON 包在代码块或多余文本里。"""
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ValueError(f"LLM 输出不含 JSON: {raw[:100]}")
        output = SemanticOutput.model_validate(json.loads(match.group(0)))

        if output.type not in VALID_TYPES:
            output.type = "unknown"
        if output.operation not in VALID_OPERATIONS:
            output.operation = None
        if output.type != "proposal":
            output.operation = None
            output.old_text = None
            output.new_text = None
        if output.operation == "delete":
            output.new_text = None
        if not output.new_text:
            output.new_text = None
        if not output.old_text:
            output.old_text = None
        return output

    def _to_classified(self, utterance: Utterance, output: SemanticOutput) -> ClassifiedUtterance:
        structured = None
        if output.type == "proposal" and output.operation:
            structured = {
                "operation": output.operation,
                "old_text": output.old_text,
                "new_text": output.new_text,
                "target": output.target or output.old_text,
            }

        return _from_utterance(
            utterance,
            type=UtteranceType(output.type),
            classification_score=output.confidence,
            normalized_text=output.normalized_text or None,
            structured_suggestion=structured,
            engine=self.engine_name,
        )
