"""决议管理器 — 由 src/meeting/decision-manager.ts 1:1 迁移。

职责：
1. 将已确认的提案转为正式决议
2. 管理决议的执行状态流转
3. 协调守卫检查和人工确认
4. 跟踪执行结果和验证状态
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel

from .models import (
    AuditEvent,
    AuditEventType,
    Decision,
    EditOperation,
    EditOperationType,
    EditTarget,
    ExecutionResult,
    ExecutionStatus,
    Proposal,
    ProposalStatus,
    RiskLevel,
    Topic,
    now_iso,
    now_ms,
)


class GuardCheckResult(BaseModel):
    passed: bool
    risk_level: RiskLevel
    requires_human_confirm: bool
    reason: Optional[str] = None


class ConsensusResult(BaseModel):
    reached: bool
    strong: Optional[bool] = None
    reason: str


OnAudit = Callable[[AuditEvent], None]
OnGuardCheck = Callable[[Decision], Awaitable[GuardCheckResult]]
OnExecute = Callable[[Decision], Awaitable[ExecutionResult]]
OnConfirmRequest = Callable[[Decision, str], Awaitable[bool]]


class DecisionManager:
    def __init__(
        self,
        on_audit: OnAudit | None = None,
        on_guard_check: OnGuardCheck | None = None,
        on_execute: OnExecute | None = None,
        on_confirm_request: OnConfirmRequest | None = None,
    ) -> None:
        self._decisions: dict[str, Decision] = {}
        self._seq_counter = 0
        self._on_audit = on_audit
        self._on_guard_check = on_guard_check
        self._on_execute = on_execute
        self._on_confirm_request = on_confirm_request

    async def create_from_proposal(
        self, proposal: Proposal, topic: Topic, confirmed_by: str
    ) -> Decision:
        self._seq_counter += 1
        decision_id = f"D-{self._seq_counter}-{now_ms()}"
        now = now_iso()

        operation = EditOperation(
            type=proposal.operation,
            target=proposal.target,
            old_text=proposal.old_text,
            new_text=proposal.new_text,
        )

        decision = Decision(
            id=decision_id,
            topic_id=topic.id,
            proposal_id=proposal.id,
            operation=operation,
            confirmed_by=confirmed_by,
            confirmed_at=now,
            execution_status=ExecutionStatus.PENDING,
            is_high_risk=proposal.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL),
        )

        self._decisions[decision_id] = decision

        self._audit(
            AuditEvent(
                event_type=AuditEventType.PROPOSAL_APPROVED,
                related_id=proposal.id,
                payload={
                    "decisionId": decision_id,
                    "topicId": topic.id,
                    "operation": proposal.operation,
                    "oldText": proposal.old_text,
                    "newText": proposal.new_text,
                    "confirmedBy": confirmed_by,
                    "riskLevel": proposal.risk_level,
                },
                actor="human",
            )
        )

        return decision

    async def execute(self, decision_id: str) -> ExecutionResult:
        decision = self._decisions.get(decision_id)
        if not decision:
            return ExecutionResult(
                success=False, verified=False, error="Decision not found", error_code="NOT_FOUND"
            )

        # Step 1: 守卫检查
        decision.execution_status = ExecutionStatus.GUARD_CHECKING
        guard_result = await self._on_guard_check(decision) if self._on_guard_check else None

        if guard_result and not guard_result.passed:
            decision.execution_status = ExecutionStatus.FAILED
            result = ExecutionResult(
                success=False,
                verified=False,
                error=f"Guard check failed: {guard_result.reason}",
                error_code="GUARD_REJECTED",
            )
            decision.execution_result = result

            self._audit(
                AuditEvent(
                    event_type=AuditEventType.GUARD_CHECK_FAILED,
                    related_id=decision_id,
                    payload={"reason": guard_result.reason},
                    actor="system",
                )
            )
            return result

        # Step 2: 人工确认（高风险或守卫要求）
        if (guard_result and guard_result.requires_human_confirm) or decision.is_high_risk:
            decision.execution_status = ExecutionStatus.AWAITING_CONFIRM
            reason = (
                "高风险修改需要确认"
                if decision.is_high_risk
                else (guard_result.reason if guard_result and guard_result.reason else "守卫要求确认")
            )
            confirmed = await self._on_confirm_request(decision, reason) if self._on_confirm_request else False

            if not confirmed:
                decision.execution_status = ExecutionStatus.REVOKED
                result = ExecutionResult(
                    success=False,
                    verified=False,
                    error="Human confirmation denied",
                    error_code="HUMAN_REJECTED",
                )
                decision.execution_result = result

                self._audit(
                    AuditEvent(
                        event_type=AuditEventType.GUARD_CHECK_FAILED,
                        related_id=decision_id,
                        payload={"reason": "Human rejected"},
                        actor="human",
                    )
                )
                return result

        # Step 3: 执行编辑
        decision.execution_status = ExecutionStatus.EXECUTING
        if self._on_execute:
            result = await self._on_execute(decision)
        else:
            result = ExecutionResult(
                success=False,
                verified=False,
                error="No executor configured",
                error_code="NO_EXECUTOR",
            )

        decision.execution_result = result

        if result.success:
            decision.execution_status = ExecutionStatus.COMPLETED
            decision.executed_at = now_iso()

            if result.verified:
                decision.verified_at = now_iso()

            self._audit(
                AuditEvent(
                    event_type=(
                        AuditEventType.EDIT_VERIFIED if result.verified else AuditEventType.EDIT_EXECUTED
                    ),
                    related_id=decision_id,
                    payload={
                        "success": result.success,
                        "verified": result.verified,
                        "durationMs": result.duration_ms,
                        "actualOldText": result.actual_old_text,
                        "actualNewText": result.actual_new_text,
                    },
                    actor="ai",
                )
            )
        else:
            decision.execution_status = ExecutionStatus.FAILED

            self._audit(
                AuditEvent(
                    event_type=AuditEventType.EDIT_FAILED,
                    related_id=decision_id,
                    payload={"error": result.error, "errorCode": result.error_code},
                    actor="system",
                )
            )

        return result

    def get_decision(self, decision_id: str) -> Decision | None:
        return self._decisions.get(decision_id)

    def get_all_decisions(self) -> list[Decision]:
        return list(self._decisions.values())

    def get_decisions_by_status(self, status: ExecutionStatus) -> list[Decision]:
        return [d for d in self.get_all_decisions() if d.execution_status == status]

    def get_pending_confirmations(self) -> list[Decision]:
        return self.get_decisions_by_status(ExecutionStatus.AWAITING_CONFIRM)

    def export(self) -> list[Decision]:
        return self.get_all_decisions()

    def _audit(self, entry: AuditEvent) -> None:
        if self._on_audit:
            self._on_audit(entry)


# ============================================================================
# 提案管理器
# ============================================================================


class ProposalManager:
    def __init__(self, on_audit: OnAudit | None = None) -> None:
        self._proposals: dict[str, Proposal] = {}
        self._seq_counter = 0
        self._on_audit = on_audit

    def create(
        self,
        topic_id: str,
        operation: EditOperationType,
        target: EditTarget,
        old_text: str,
        new_text: str | None,
        proposed_by: str,
        source_utterance_ids: list[str] | None = None,
        risk_level: RiskLevel = RiskLevel.LOW,
    ) -> Proposal:
        self._seq_counter += 1
        proposal_id = f"P-{self._seq_counter}-{now_ms()}"

        proposal = Proposal(
            id=proposal_id,
            topic_id=topic_id,
            source_utterance_ids=source_utterance_ids or [],
            operation=operation,
            target=target,
            old_text=old_text,
            new_text=new_text,
            proposed_by=proposed_by,
            proposed_at=now_iso(),
            status=ProposalStatus.ACTIVE,
            supporters=[proposed_by],
            opposers=[],
            risk_level=risk_level,
        )

        self._proposals[proposal_id] = proposal

        self._audit(
            AuditEvent(
                event_type=AuditEventType.PROPOSAL_CREATED,
                related_id=proposal_id,
                payload={
                    "topicId": topic_id,
                    "operation": operation,
                    "oldText": old_text,
                    "newText": new_text,
                    "proposedBy": proposed_by,
                    "riskLevel": risk_level,
                },
                actor="ai",
            )
        )

        return proposal

    def update(self, proposal_id: str, updates: dict[str, Any]) -> Proposal | None:
        """更新提案内容（仅允许 newText/oldText/operation/target）。"""
        proposal = self._proposals.get(proposal_id)
        if not proposal or proposal.status != ProposalStatus.ACTIVE:
            return None

        allowed = {"new_text", "old_text", "operation", "target"}
        for key, value in updates.items():
            if key in allowed and value is not None:
                setattr(proposal, key, value)

        self._audit(
            AuditEvent(
                event_type=AuditEventType.PROPOSAL_UPDATED,
                related_id=proposal_id,
                payload={"updates": updates},
                actor="ai",
            )
        )

        return proposal

    def add_support(self, proposal_id: str, supporter_id: str) -> bool:
        proposal = self._proposals.get(proposal_id)
        if not proposal:
            return False
        if supporter_id not in proposal.supporters:
            proposal.supporters.append(supporter_id)
        return True

    def add_opposition(self, proposal_id: str, opposer_id: str) -> bool:
        proposal = self._proposals.get(proposal_id)
        if not proposal:
            return False
        if opposer_id not in proposal.opposers:
            proposal.opposers.append(opposer_id)
        return True

    def check_consensus(self, proposal_id: str, speaker_roles: dict[str, str]) -> ConsensusResult:
        """检查共识。

        规则：
        - 组长（chairperson）明确同意 → 直接共识（强）
        - ≥2 位专家同意且无反对 → 弱共识
        - 有反对 → 无共识
        """
        proposal = self._proposals.get(proposal_id)
        if not proposal:
            return ConsensusResult(reached=False, reason="Proposal not found")

        if proposal.status != ProposalStatus.ACTIVE:
            return ConsensusResult(reached=False, reason=f"Proposal status: {proposal.status}")

        if proposal.opposers:
            return ConsensusResult(reached=False, reason=f"{len(proposal.opposers)} objections")

        chair_supported = any(
            speaker_roles.get(s) == "chairperson" for s in proposal.supporters
        )
        if chair_supported:
            return ConsensusResult(reached=True, strong=True, reason="Chairperson approved")

        if len(proposal.supporters) >= 2:
            return ConsensusResult(
                reached=True, strong=False, reason=f"{len(proposal.supporters)} supporters"
            )

        return ConsensusResult(reached=False, reason="Insufficient supporters")

    def approve(self, proposal_id: str) -> bool:
        proposal = self._proposals.get(proposal_id)
        if not proposal:
            return False
        proposal.status = ProposalStatus.APPROVED
        return True

    def reject(self, proposal_id: str) -> bool:
        proposal = self._proposals.get(proposal_id)
        if not proposal:
            return False
        proposal.status = ProposalStatus.REJECTED
        return True

    def supersede(self, old_id: str, new_proposal: Proposal) -> bool:
        old = self._proposals.get(old_id)
        if not old:
            return False
        old.status = ProposalStatus.SUPERSEDED
        return True

    def get(self, proposal_id: str) -> Proposal | None:
        return self._proposals.get(proposal_id)

    def get_by_topic_id(self, topic_id: str) -> list[Proposal]:
        return [p for p in self._proposals.values() if p.topic_id == topic_id]

    def _audit(self, entry: AuditEvent) -> None:
        if self._on_audit:
            self._on_audit(entry)
