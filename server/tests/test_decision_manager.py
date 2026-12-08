"""决议管理器单元测试 — 由 tests/decision-manager.test.ts 翻译。"""

import pytest

from app.core.decision import (
    DecisionManager,
    GuardCheckResult,
    ProposalManager,
)
from app.core.models import (
    EditOperationType,
    EditTarget,
    ExecutionResult,
    ExecutionStatus,
    Proposal,
    ProposalStatus,
    RiskLevel,
    Topic,
    TopicStatus,
    now_iso,
)


def _make_proposal(**overrides) -> Proposal:
    base = dict(
        id="P-001",
        topic_id="T-001",
        source_utterance_ids=[],
        operation=EditOperationType.REPLACE,
        target=EditTarget(),
        old_text="原文",
        new_text="新文",
        proposed_by="e01",
        proposed_at=now_iso(),
        status=ProposalStatus.APPROVED,
        supporters=[],
        opposers=[],
        risk_level=RiskLevel.LOW,
    )
    base.update(overrides)
    return Proposal(**base)


def _make_topic() -> Topic:
    now = now_iso()
    return Topic(
        id="T-001",
        title="测试议题",
        proposal_history=[],
        objections=[],
        created_at=now,
        updated_at=now,
        utterance_chain=[],
        status=TopicStatus.CONFIRMED,
    )


class TestProposalManager:
    def setup_method(self):
        self.pm = ProposalManager()

    def test_create_proposal(self):
        p = self.pm.create(
            "T-001",
            EditOperationType.REPLACE,
            EditTarget(search_text="原文"),
            "原文",
            "新文",
            "expert_01",
        )

        assert p.id.startswith("P-")
        assert p.status == ProposalStatus.ACTIVE
        assert "expert_01" in p.supporters

    def test_update_proposal(self):
        p = self.pm.create(
            "T-001",
            EditOperationType.REPLACE,
            EditTarget(search_text="原文"),
            "原文",
            "新文",
            "expert_01",
        )

        updated = self.pm.update(p.id, {"new_text": "更新的文本"})
        assert updated is not None
        assert updated.new_text == "更新的文本"

    def test_track_support_and_opposition(self):
        p = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文", "expert_01"
        )

        self.pm.add_support(p.id, "expert_02")
        self.pm.add_opposition(p.id, "expert_03")

        assert p.supporters == ["expert_01", "expert_02"]
        assert p.opposers == ["expert_03"]

    def test_detect_consensus_with_chairperson(self):
        p = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文", "expert_01"
        )
        self.pm.add_support(p.id, "chair_01")

        roles = {"expert_01": "expert", "chair_01": "chairperson"}

        result = self.pm.check_consensus(p.id, roles)
        assert result.reached is True
        assert result.strong is True

    def test_detect_weak_consensus_with_2plus_supporters(self):
        p = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文", "expert_01"
        )
        self.pm.add_support(p.id, "expert_02")

        roles = {"expert_01": "expert", "expert_02": "expert"}

        result = self.pm.check_consensus(p.id, roles)
        assert result.reached is True
        assert result.strong is False

    def test_no_consensus_with_objections(self):
        p = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文", "expert_01"
        )
        self.pm.add_support(p.id, "expert_02")
        self.pm.add_opposition(p.id, "expert_03")

        roles = {"expert_01": "expert", "expert_02": "expert", "expert_03": "expert"}

        result = self.pm.check_consensus(p.id, roles)
        assert result.reached is False
        assert "objections" in result.reason

    def test_supersede_old_proposal(self):
        old = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文1", "expert_01"
        )
        new_p = self.pm.create(
            "T-001", EditOperationType.REPLACE, EditTarget(), "原文", "新文2", "expert_02"
        )

        self.pm.supersede(old.id, new_p)
        assert self.pm.get(old.id).status == ProposalStatus.SUPERSEDED
        assert self.pm.get(new_p.id).status == ProposalStatus.ACTIVE


class TestDecisionManager:
    def setup_method(self):
        async def guard_ok(decision):
            return GuardCheckResult(
                passed=True,
                risk_level=RiskLevel.LOW,
                requires_human_confirm=False,
            )

        async def execute_ok(decision):
            return ExecutionResult(success=True, verified=True, duration_ms=100)

        self.dm = DecisionManager(on_guard_check=guard_ok, on_execute=execute_ok)

    async def test_create_decision_from_proposal(self):
        proposal = _make_proposal(
            source_utterance_ids=["U-001"],
            target=EditTarget(search_text="原文"),
            proposed_by="expert_01",
            status=ProposalStatus.ACTIVE,
            supporters=["expert_01"],
        )

        decision = await self.dm.create_from_proposal(proposal, _make_topic(), "chair_01")
        assert decision.id.startswith("D-")
        assert decision.execution_status == ExecutionStatus.PENDING
        assert decision.is_high_risk is False

    async def test_execute_decision_guard_execute_verify_flow(self):
        decision = await self.dm.create_from_proposal(
            _make_proposal(), _make_topic(), "chair"
        )
        result = await self.dm.execute(decision.id)

        assert result.success is True
        assert result.verified is True
        assert decision.execution_status == ExecutionStatus.COMPLETED
        assert decision.executed_at is not None
        assert decision.verified_at is not None

    async def test_require_human_confirm_for_high_risk(self):
        confirm_requested = False

        async def guard_high(decision):
            return GuardCheckResult(
                passed=True,
                risk_level=RiskLevel.HIGH,
                requires_human_confirm=True,
                reason="高风险内容",
            )

        async def execute_ok(decision):
            return ExecutionResult(success=True, verified=True)

        async def confirm(decision, reason):
            nonlocal confirm_requested
            confirm_requested = True
            return True

        dm = DecisionManager(
            on_guard_check=guard_high, on_execute=execute_ok, on_confirm_request=confirm
        )

        proposal = _make_proposal(
            old_text="国际领先水平",
            new_text="国内先进水平",
            risk_level=RiskLevel.HIGH,
        )

        decision = await dm.create_from_proposal(proposal, _make_topic(), "chair")
        assert decision.is_high_risk is True

        result = await dm.execute(decision.id)
        assert confirm_requested is True
        assert result.success is True

    async def test_fail_when_human_rejects_high_risk_edit(self):
        async def guard_high(decision):
            return GuardCheckResult(
                passed=True,
                risk_level=RiskLevel.HIGH,
                requires_human_confirm=True,
            )

        async def execute_ok(decision):
            return ExecutionResult(success=True, verified=True)

        async def confirm_deny(decision, reason):
            return False  # 拒绝

        dm = DecisionManager(
            on_guard_check=guard_high,
            on_execute=execute_ok,
            on_confirm_request=confirm_deny,
        )

        proposal = _make_proposal(risk_level=RiskLevel.HIGH)

        decision = await dm.create_from_proposal(proposal, _make_topic(), "chair")
        result = await dm.execute(decision.id)

        assert result.success is False
        assert result.error_code == "HUMAN_REJECTED"
        assert decision.execution_status == ExecutionStatus.REVOKED
