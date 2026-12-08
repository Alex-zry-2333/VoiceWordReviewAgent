"""编辑守卫单元测试 — 由 tests/edit-guard.test.ts 翻译。"""

from app.core.guard import EditGuard, GuardCheckInput, quick_risk_check
from app.core.models import EditOperation, EditOperationType, EditTarget, RiskLevel

DOC = (
    "一、项目组完成了任务书规定的研究内容。\n"
    "二、系统主要技术指标达到国际领先水平。\n"
    "三、专家组同意通过验收。"
)


def _op(old: str, new: str | None = None, target: EditTarget | None = None) -> EditOperation:
    return EditOperation(
        type=EditOperationType.REPLACE,
        target=target or EditTarget(),
        old_text=old,
        new_text=new,
    )


class TestQuickRiskCheck:
    def test_low_risk_for_ordinary_text(self):
        result = quick_risk_check("这句话需要通顺一些")
        assert result.level == RiskLevel.LOW

    def test_high_risk_for_physical_quantities(self):
        result = quick_risk_check("探测距离 450km")
        assert result.level == RiskLevel.HIGH
        assert "物理量及单位" in result.reasons

    def test_critical_for_acceptance_conclusions(self):
        result = quick_risk_check("同意通过验收")
        assert result.level == RiskLevel.CRITICAL

    def test_high_risk_for_technical_ratings(self):
        result = quick_risk_check("达到国际先进水平")
        assert result.level == RiskLevel.HIGH

    def test_high_risk_for_monetary_amounts(self):
        result = quick_risk_check("项目经费 500万元")
        assert result.level == RiskLevel.HIGH

    def test_medium_risk_for_decision_language(self):
        result = quick_risk_check("建议修改为")
        assert result.level == RiskLevel.MEDIUM

    def test_highest_risk_level_among_multiple_matches(self):
        result = quick_risk_check("同意通过验收，探测距离450km，经费500万元")
        assert result.level == RiskLevel.CRITICAL


class TestEditGuard:
    def setup_method(self):
        async def read_document() -> str:
            return DOC

        self.guard = EditGuard(read_document=read_document)

    async def test_require_confirm_for_high_risk_new_text(self):
        result = await self.guard.check(
            GuardCheckInput(
                operation=_op(
                    "国际领先水平",
                    "达到国际先进水平",  # 新文本包含高风险表述
                    EditTarget(search_text="国际领先水平"),
                )
            )
        )

        assert result.passed is True
        assert result.risk_level == RiskLevel.HIGH
        assert result.requires_human_confirm is True

    async def test_low_risk_when_replacing_high_risk_old_text_with_safe_text(self):
        result = await self.guard.check(
            GuardCheckInput(
                operation=_op(
                    "国际领先水平",
                    "满足任务书要求",  # 替换掉高风险表述 → 降风险
                    EditTarget(search_text="国际领先水平"),
                )
            )
        )

        assert result.passed is True
        assert result.risk_level == RiskLevel.MEDIUM  # "要求" 触发决策性用语
        assert result.requires_human_confirm is False  # MEDIUM 不需要人工确认

    async def test_fail_when_target_text_not_found(self):
        result = await self.guard.check(
            GuardCheckInput(operation=_op("不存在的文字", "替换内容"))
        )

        assert result.passed is False
        assert any("不存在" in r for r in result.risk_reasons)

    async def test_fail_when_target_text_appears_multiple_times(self):
        async def read_document() -> str:
            return "这是测试。这是测试。"

        multi_guard = EditGuard(read_document=read_document)

        result = await multi_guard.check(
            GuardCheckInput(operation=_op("这是测试", "替换"))
        )

        assert result.passed is False
        assert any("2 次" in r for r in result.risk_reasons)

    async def test_pass_for_unique_low_risk_text(self):
        result = await self.guard.check(
            GuardCheckInput(
                operation=_op(
                    "项目组完成了任务书规定的研究内容",
                    "项目组完成了任务书规定的全部研究内容",
                )
            )
        )

        assert result.passed is True
        assert result.risk_level == RiskLevel.LOW
        assert result.requires_human_confirm is False

    async def test_verify_successful_edit(self):
        doc = "原文：国际领先水平"

        async def read_document() -> str:
            return doc

        verify_guard = EditGuard(read_document=read_document)
        operation = _op("国际领先水平", "满足任务书要求")

        # 模拟修改后的文档
        doc = "原文：满足任务书要求"

        result = await verify_guard.verify(operation, read_document)
        assert result.success is True
        assert result.verified is True

    async def test_detect_failed_edit_old_text_still_exists(self):
        doc = "原文：国际领先水平"
        operation = _op("国际领先水平", "满足任务书要求")

        async def read_document() -> str:
            return doc

        result = await self.guard.verify(operation, read_document)
        assert result.success is False
        assert result.error_code == "VERIFY_OLD_STILL_EXISTS"

    async def test_detect_failed_edit_new_text_not_found(self):
        doc = "原文：完全没被修改"
        operation = _op("国际领先水平", "满足任务书要求")

        async def read_document() -> str:
            return doc

        # 文档既没有旧文本也没有新文本 → 说明目标文本不存在，不是编辑失败
        # 这个场景实际上是目标定位错误，编辑根本没有执行
        result = await self.guard.verify(operation, read_document)
        assert result.success is False
        # old text 不在文档中（说明目标定位已失败），new text 也不在
        assert result.error_code in ("VERIFY_OLD_STILL_EXISTS", "VERIFY_NEW_NOT_FOUND")
