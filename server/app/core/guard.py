"""编辑守卫 — 由 src/guard/edit-guard.ts 1:1 迁移。

职责：
1. 检查编辑目标是否命中高风险模式
2. 校验目标文本在文档中存在且唯一
3. 修改后回读验证
4. 执行频率限制和重复检测
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, Field

from .models import (
    RISK_ORDER,
    Decision,
    EditOperation,
    EditOperationType,
    ExecutionResult,
    RiskLevel,
)

# ============================================================================
# 高风险模式定义
# ============================================================================


@dataclass
class RiskPattern:
    pattern: re.Pattern[str]
    level: RiskLevel
    description: str


HIGH_RISK_PATTERNS: list[RiskPattern] = [
    RiskPattern(
        re.compile(r"\d+(\.\d+)?\s*(ms|s|min|h|km|m|mm|cm|GHz|MHz|dB|dBZ|m/s|km/h|°|℃|°C|kW|MW)", re.IGNORECASE),
        RiskLevel.HIGH,
        "物理量及单位",
    ),
    RiskPattern(re.compile(r"第[一二三四五六七八九十百\d]+条"), RiskLevel.MEDIUM, "条款编号引用"),
    RiskPattern(
        re.compile(r"(通过|不通过|合格|不合格|优秀|良好|达标|未达标)"),
        RiskLevel.HIGH,
        "验收结论性用语",
    ),
    RiskPattern(
        re.compile(r"[0-9]+(\.[0-9]+)?\s*(万元|亿元|万|亿|元)"),
        RiskLevel.HIGH,
        "经费金额",
    ),
    RiskPattern(
        re.compile(r"(国际领先|国内领先|国际先进|国内先进|世界领先|国际一流)"),
        RiskLevel.HIGH,
        "技术水平评级",
    ),
    RiskPattern(
        re.compile(r"(同意|不同意|建议|要求|决定|批准|驳回)"),
        RiskLevel.MEDIUM,
        "决策性用语",
    ),
    RiskPattern(re.compile(r"\d+(\.\d+)?%"), RiskLevel.MEDIUM, "百分比数据"),
]

CRITICAL_PATTERNS: list[RiskPattern] = [
    RiskPattern(
        re.compile(r"(同意通过验收|不同意通过验收|建议通过|不建议通过)"),
        RiskLevel.CRITICAL,
        "最终验收结论",
    ),
    RiskPattern(re.compile(r"(签字|签名|盖章|公章)"), RiskLevel.CRITICAL, "签署相关"),
]


# ============================================================================
# 守卫接口
# ============================================================================

ReadDocument = Callable[[], Awaitable[str]]
ReadParagraph = Callable[[int], Awaitable[str]]
OnGuardAudit = Callable[[str, dict[str, Any]], None]


class GuardCheckInput(BaseModel):
    operation: EditOperation
    decision: Optional[Decision] = None


class GuardCheckOutput(BaseModel):
    passed: bool
    risk_level: RiskLevel = Field(default=RiskLevel.LOW)
    requires_human_confirm: bool = False
    risk_reasons: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


# ============================================================================
# 编辑守卫实现
# ============================================================================


class EditGuard:
    def __init__(
        self,
        read_document: ReadDocument | None = None,
        read_paragraph: ReadParagraph | None = None,
        on_audit: OnGuardAudit | None = None,
        max_edits_per_minute: int = 10,
    ) -> None:
        self._read_document = read_document
        self._read_paragraph = read_paragraph
        self._on_audit = on_audit
        self._max_edits_per_minute = max_edits_per_minute
        # 重复检测：editKey → 最近一分钟内的检查时间戳列表
        self._recent_edits: dict[str, list[float]] = {}

    async def check(self, input_: GuardCheckInput) -> GuardCheckOutput:
        operation = input_.operation
        risk_reasons: list[str] = []
        suggestions: list[str] = []
        max_risk_level = RiskLevel.LOW

        # ── 检查 1: 风险模式匹配（仅评估新文本 — 替换掉高风险旧文本是降风险操作） ──
        risk_text = operation.new_text or ""
        for rp in [*CRITICAL_PATTERNS, *HIGH_RISK_PATTERNS]:
            if rp.pattern.search(risk_text):
                risk_reasons.append(f"{rp.description} ({rp.level.value})")
                if RISK_ORDER[rp.level] > RISK_ORDER[max_risk_level]:
                    max_risk_level = rp.level

        # ── 检查 2: 目标文本存在性 ──
        if self._read_document:
            doc_content = await self._read_document()
            occurrences = _count_occurrences(doc_content, operation.old_text)

            if occurrences == 0:
                return GuardCheckOutput(
                    passed=False,
                    risk_level=max_risk_level,
                    requires_human_confirm=False,
                    risk_reasons=[
                        *risk_reasons,
                        f'目标文本不存在于文档中: "{operation.old_text[:50]}..."',
                    ],
                    suggestions=["请重新确认目标文本", "文档可能已被手动修改"],
                )

            if occurrences > 1:
                return GuardCheckOutput(
                    passed=False,
                    risk_level=max_risk_level,
                    requires_human_confirm=False,
                    risk_reasons=[
                        *risk_reasons,
                        f"目标文本在文档中出现 {occurrences} 次，无法唯一定位",
                    ],
                    suggestions=["请提供更多上下文", "建议指定段落范围"],
                )

        # ── 检查 3: 目标段落校验（如果有段落定位信息） ──
        if operation.target.paragraph_index is not None and self._read_paragraph:
            paragraph_content = await self._read_paragraph(operation.target.paragraph_index)
            if operation.target.paragraph_start_text:
                expected = operation.target.paragraph_start_text[:20]
                actual = paragraph_content[:20]
                if expected not in actual and actual not in expected:
                    return GuardCheckOutput(
                        passed=False,
                        risk_level=max_risk_level,
                        requires_human_confirm=False,
                        risk_reasons=[
                            *risk_reasons,
                            f"段落校验失败: P{operation.target.paragraph_index} 内容已变化",
                        ],
                        suggestions=["段落可能已被手动编辑", "请重新读取文档"],
                    )

        # ── 检查 4: 频率限制 ──
        now = time.monotonic()
        edit_key = f"{operation.type.value}:{operation.old_text[:30]}"
        recent = [t for t in self._recent_edits.get(edit_key, []) if now - t < 60.0]
        self._recent_edits[edit_key] = recent

        if len(recent) >= self._max_edits_per_minute:
            return GuardCheckOutput(
                passed=False,
                risk_level=max_risk_level,
                requires_human_confirm=False,
                risk_reasons=[*risk_reasons, "编辑频率过高，可能存在循环"],
                suggestions=["请人工检查最近的修改记录"],
            )

        # ── 汇总 ──
        requires_human_confirm = max_risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL)

        if max_risk_level == RiskLevel.CRITICAL:
            suggestions.append("⚠️ 涉及最终结论或签署，强烈建议逐字确认")

        result = GuardCheckOutput(
            passed=len(risk_reasons) == 0 or max_risk_level != RiskLevel.CRITICAL,
            risk_level=max_risk_level,
            requires_human_confirm=requires_human_confirm,
            risk_reasons=risk_reasons,
            suggestions=suggestions,
        )

        # 记录本次检查（一分钟后自动过期，等价于 TS 的 setTimeout 衰减）
        recent.append(now)

        if self._on_audit:
            self._on_audit(
                "guard.passed" if result.passed else "guard.failed",
                {
                    "operationType": operation.type,
                    "riskLevel": max_risk_level,
                    "riskReasons": risk_reasons,
                },
            )

        return result

    async def verify(
        self,
        operation: EditOperation,
        read_document: ReadDocument,
    ) -> ExecutionResult:
        """回读验证 — 修改后确认结果一致。"""
        start_time = time.perf_counter()

        def elapsed_ms() -> float:
            return (time.perf_counter() - start_time) * 1000

        try:
            content = await read_document()

            old_still_exists = operation.old_text in content
            new_exists = (operation.new_text in content) if operation.new_text else True

            if old_still_exists:
                return ExecutionResult(
                    success=False,
                    verified=False,
                    error=f'修改后原文本仍存在: "{operation.old_text[:50]}..."',
                    error_code="VERIFY_OLD_STILL_EXISTS",
                    duration_ms=elapsed_ms(),
                )

            if not new_exists:
                return ExecutionResult(
                    success=False,
                    verified=False,
                    error=f'修改后新文本未找到: "{(operation.new_text or "")[:50]}..."',
                    error_code="VERIFY_NEW_NOT_FOUND",
                    duration_ms=elapsed_ms(),
                )

            return ExecutionResult(
                success=True,
                verified=True,
                actual_old_text=operation.old_text,
                actual_new_text=operation.new_text,
                duration_ms=elapsed_ms(),
            )
        except Exception as error:  # noqa: BLE001 — 与 TS catch 对齐
            return ExecutionResult(
                success=False,
                verified=False,
                error=f"Verification error: {error}",
                error_code="VERIFY_ERROR",
                duration_ms=elapsed_ms(),
            )


def _count_occurrences(haystack: str, needle: str) -> int:
    if not needle:
        return 0
    return haystack.count(needle)


# ============================================================================
# 便捷函数
# ============================================================================


class QuickRiskResult(BaseModel):
    level: RiskLevel
    reasons: list[str] = Field(default_factory=list)


def quick_risk_check(text: str) -> QuickRiskResult:
    """快速风险检测（不读取文档）。"""
    level = RiskLevel.LOW
    reasons: list[str] = []

    for rp in [*CRITICAL_PATTERNS, *HIGH_RISK_PATTERNS]:
        if rp.pattern.search(text):
            reasons.append(rp.description)
            if RISK_ORDER[rp.level] > RISK_ORDER[level]:
                level = rp.level

    return QuickRiskResult(level=level, reasons=reasons)
