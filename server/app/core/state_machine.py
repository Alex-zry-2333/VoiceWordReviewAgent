"""议题状态机 — 由 src/meeting/state-machine.ts 1:1 迁移。

状态转换规则：

  PROPOSED ──讨论──→ DISCUSSING ──反对──→ CONFLICTED ──裁决──→ CONFIRMED
     │                   │                    │                  │
     │                   │←──澄清/撤回────────┘                  │
     │←────撤回──────────────────────────────────────────────────┤
     └──────────────────直接同意─────────────────────────────→    │
                                                                 ▼
                                              EXECUTING ──成功──→ APPLIED ──验证──→ VERIFIED
                                                 │                  │
                                                 ├──失败──→ FAILED  │
                                                 └──撤销────────────→ REVOKED
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from .models import (
    AuditEvent,
    AuditEventType,
    Decision,
    Objection,
    Topic,
    TopicStatus,
    Utterance,
    now_iso,
    now_ms,
)


@dataclass
class Transition:
    from_: list[TopicStatus]
    to: TopicStatus
    trigger: str
    guard: Optional[Callable[[Topic, Any], bool]] = None


TRANSITIONS: list[Transition] = [
    # 提案创建 → 讨论中
    Transition([TopicStatus.PROPOSED], TopicStatus.DISCUSSING, "discussion_started"),
    # 提案创建 → 直接确认（无异议时）
    Transition(
        [TopicStatus.PROPOSED],
        TopicStatus.CONFIRMED,
        "direct_confirm",
        guard=lambda topic, _ctx: not topic.objections,
    ),
    # 讨论中 → 冲突（出现反对）
    Transition([TopicStatus.DISCUSSING, TopicStatus.PROPOSED], TopicStatus.CONFLICTED, "objection_raised"),
    # 冲突 → 讨论中（反对被澄清/撤回）
    Transition([TopicStatus.CONFLICTED], TopicStatus.DISCUSSING, "objection_resolved"),
    # 冲突 → 确认（组长裁决）
    Transition(
        [TopicStatus.CONFLICTED, TopicStatus.DISCUSSING, TopicStatus.PROPOSED],
        TopicStatus.CONFIRMED,
        "chair_verdict",
    ),
    # 确认 → 执行中
    Transition([TopicStatus.CONFIRMED], TopicStatus.EXECUTING, "execution_started"),
    # 执行中 → 已应用
    Transition([TopicStatus.EXECUTING], TopicStatus.APPLIED, "edit_success"),
    # 执行中 → 失败
    Transition([TopicStatus.EXECUTING], TopicStatus.FAILED, "edit_failed"),
    # 已应用 → 已验证
    Transition([TopicStatus.APPLIED], TopicStatus.VERIFIED, "readback_verified"),
    # 已应用/已验证/已确认 → 已撤销
    Transition(
        [TopicStatus.APPLIED, TopicStatus.VERIFIED, TopicStatus.CONFIRMED],
        TopicStatus.REVOKED,
        "revoked",
    ),
    # 失败 → 讨论中（重新讨论）
    Transition([TopicStatus.FAILED], TopicStatus.DISCUSSING, "retry_discussion"),
    # 已闭环/停滞（已确认/执行中/已应用/已验证/已撤销/失败）→ 讨论中
    # （同条款再次提出修改时重建议题；CONFIRMED 滞留是 TS 版继承的已知 quirk）
    Transition(
        [
            TopicStatus.CONFIRMED,
            TopicStatus.EXECUTING,
            TopicStatus.APPLIED,
            TopicStatus.VERIFIED,
            TopicStatus.REVOKED,
            TopicStatus.FAILED,
        ],
        TopicStatus.DISCUSSING,
        "reopened",
    ),
]


OnTransition = Callable[[Topic, TopicStatus, TopicStatus, str], None]
OnAudit = Callable[[AuditEvent], None]


class TopicStateMachine:
    def __init__(
        self,
        on_transition: OnTransition | None = None,
        on_audit: OnAudit | None = None,
    ) -> None:
        self._on_transition = on_transition
        self._on_audit = on_audit

    def transition(self, topic: Topic, trigger: str, context: Any = None) -> bool:
        rule = next(
            (t for t in TRANSITIONS if t.trigger == trigger and topic.status in t.from_),
            None,
        )

        if rule is None:
            self._audit(
                AuditEvent(
                    event_type=AuditEventType.ERROR_OCCURRED,
                    related_id=topic.id,
                    payload={
                        "error": f"Invalid transition: {topic.status} --[{trigger}]--> ?",
                        "currentStatus": topic.status,
                        "trigger": trigger,
                    },
                    actor="system",
                )
            )
            return False

        if rule.guard is not None and not rule.guard(topic, context):
            self._audit(
                AuditEvent(
                    event_type=AuditEventType.ERROR_OCCURRED,
                    related_id=topic.id,
                    payload={
                        "error": f"Guard rejected transition: {topic.status} --[{trigger}]--> {rule.to}",
                    },
                    actor="system",
                )
            )
            return False

        from_status = topic.status
        topic.status = rule.to
        topic.updated_at = now_iso()

        if self._on_transition:
            self._on_transition(topic, from_status, rule.to, trigger)
        self._audit(
            AuditEvent(
                event_type=AuditEventType.TOPIC_STATE_CHANGED,
                related_id=topic.id,
                payload={
                    "from": from_status,
                    "to": rule.to,
                    "trigger": trigger,
                    "title": topic.title,
                },
                actor="system",
            )
        )
        return True

    def get_available_transitions(self, topic: Topic) -> list[str]:
        return [t.trigger for t in TRANSITIONS if topic.status in t.from_]

    def can_transition(self, topic: Topic, trigger: str) -> bool:
        return any(t.trigger == trigger and topic.status in t.from_ for t in TRANSITIONS)

    def _audit(self, entry: AuditEvent) -> None:
        if self._on_audit:
            self._on_audit(entry)


# ============================================================================
# 议题管理器
# ============================================================================


class TopicManager:
    def __init__(self, on_audit: OnAudit | None = None) -> None:
        self._topics: dict[str, Topic] = {}
        self._state_machine = TopicStateMachine(on_audit=on_audit)
        self._seq_counter = 0

    def create_topic(
        self,
        title: str,
        target_paragraph: Any = None,
        source_utterance: Utterance | None = None,
    ) -> Topic:
        self._seq_counter += 1
        topic_id = f"T-{self._seq_counter}-{now_ms()}"
        now = now_iso()

        topic = Topic(
            id=topic_id,
            title=title,
            target_paragraph=target_paragraph,
            status=TopicStatus.PROPOSED,
            proposal_history=[],
            objections=[],
            created_at=now,
            updated_at=now,
            utterance_chain=[source_utterance.id] if source_utterance else [],
        )

        self._topics[topic_id] = topic
        return topic

    def get_topic(self, topic_id: str) -> Topic | None:
        return self._topics.get(topic_id)

    def get_all_topics(self) -> list[Topic]:
        return list(self._topics.values())

    def get_topics_by_status(self, status: TopicStatus) -> list[Topic]:
        return [t for t in self.get_all_topics() if t.status == status]

    def transition_topic(self, topic_id: str, trigger: str, context: Any = None) -> bool:
        topic = self._topics.get(topic_id)
        if not topic:
            return False
        return self._state_machine.transition(topic, trigger, context)

    def add_objection(self, topic_id: str, objection: Objection) -> bool:
        topic = self._topics.get(topic_id)
        if not topic:
            return False

        topic.objections.append(objection)
        topic.updated_at = now_iso()

        # 有反对意见时，自动转换到 CONFLICTED
        if topic.status in (TopicStatus.DISCUSSING, TopicStatus.PROPOSED):
            self._state_machine.transition(topic, "objection_raised")

        return True

    def resolve_objection(self, topic_id: str, objection_id: str, resolution: str) -> bool:
        topic = self._topics.get(topic_id)
        if not topic:
            return False

        obj = next((o for o in topic.objections if o.id == objection_id), None)
        if not obj:
            return False

        obj.resolved = True
        obj.resolution = resolution
        topic.updated_at = now_iso()

        # 所有反对都解决后，回到 DISCUSSING
        if all(o.resolved for o in topic.objections) and topic.status == TopicStatus.CONFLICTED:
            self._state_machine.transition(topic, "objection_resolved")

        return True

    def link_utterance(self, topic_id: str, utterance_id: str) -> None:
        topic = self._topics.get(topic_id)
        if topic and utterance_id not in topic.utterance_chain:
            topic.utterance_chain.append(utterance_id)

    def link_proposal(self, topic_id: str, proposal_id: str) -> None:
        topic = self._topics.get(topic_id)
        if topic:
            if topic.active_proposal_id:
                topic.proposal_history.append(topic.active_proposal_id)
            topic.active_proposal_id = proposal_id
            topic.updated_at = now_iso()

    def bind_decision(self, topic_id: str, decision: Decision) -> bool:
        topic = self._topics.get(topic_id)
        if not topic:
            return False
        topic.decision = decision
        topic.updated_at = now_iso()
        return True

    def get_active_count(self) -> int:
        return sum(
            1
            for t in self.get_all_topics()
            if t.status in (TopicStatus.PROPOSED, TopicStatus.DISCUSSING, TopicStatus.CONFLICTED)
        )

    def export(self) -> list[Topic]:
        return self.get_all_topics()
