"""议题状态机单元测试 — 由 tests/state-machine.test.ts 翻译。"""

from app.core.models import Objection, TopicStatus, now_iso
from app.core.state_machine import TopicManager, TopicStateMachine


def _make_objection(obj_id: str = "OBJ-1", raised_by: str = "expert_01") -> Objection:
    return Objection(
        id=obj_id,
        raised_by=raised_by,
        reason="不同意",
        raised_at=now_iso(),
        resolved=False,
    )


class TestTopicStateMachine:
    def test_transition_from_proposed_to_discussing(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        assert topic.status == TopicStatus.PROPOSED

        result = tm.transition_topic(topic.id, "discussion_started")
        assert result is True
        assert topic.status == TopicStatus.DISCUSSING

    def test_transition_to_conflicted_when_objection_raised(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tm.transition_topic(topic.id, "discussion_started")

        tm.add_objection(topic.id, _make_objection())
        assert topic.status == TopicStatus.CONFLICTED

    def test_resolve_objection_and_return_to_discussing(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tm.transition_topic(topic.id, "discussion_started")
        tm.add_objection(topic.id, _make_objection())
        assert topic.status == TopicStatus.CONFLICTED

        tm.resolve_objection(topic.id, "OBJ-1", "组长裁决通过")
        assert topic.status == TopicStatus.DISCUSSING
        assert topic.objections[0].resolved is True

    def test_full_lifecycle(self):
        """PROPOSED → DISCUSSING → CONFIRMED → EXECUTING → APPLIED → VERIFIED"""
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tid = topic.id

        tm.transition_topic(tid, "discussion_started")
        assert topic.status == TopicStatus.DISCUSSING

        tm.transition_topic(tid, "chair_verdict")
        assert topic.status == TopicStatus.CONFIRMED

        tm.transition_topic(tid, "execution_started")
        assert topic.status == TopicStatus.EXECUTING

        tm.transition_topic(tid, "edit_success")
        assert topic.status == TopicStatus.APPLIED

        tm.transition_topic(tid, "readback_verified")
        assert topic.status == TopicStatus.VERIFIED

    def test_failed_edit_and_retry(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tid = topic.id

        tm.transition_topic(tid, "discussion_started")
        tm.transition_topic(tid, "chair_verdict")
        tm.transition_topic(tid, "execution_started")
        tm.transition_topic(tid, "edit_failed")
        assert topic.status == TopicStatus.FAILED

        tm.transition_topic(tid, "retry_discussion")
        assert topic.status == TopicStatus.DISCUSSING

    def test_revocation_from_confirmed(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tid = topic.id

        tm.transition_topic(tid, "chair_verdict")
        assert topic.status == TopicStatus.CONFIRMED

        tm.transition_topic(tid, "revoked")
        assert topic.status == TopicStatus.REVOKED

    def test_reject_invalid_transitions(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")

        # PROPOSED 不能直接到 EXECUTING
        result = tm.transition_topic(topic.id, "execution_started")
        assert result is False
        assert topic.status == TopicStatus.PROPOSED

    def test_list_available_transitions(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        available = TopicStateMachine().get_available_transitions(topic)

        assert "discussion_started" in available
        assert "direct_confirm" in available
        assert "objection_raised" in available
        assert "edit_success" not in available


class TestTopicManager:
    def test_create_topic_with_unique_ids(self):
        tm = TopicManager()
        t1 = tm.create_topic("议题一")
        t2 = tm.create_topic("议题二")
        assert t1.id != t2.id

    def test_retrieve_topics_by_status(self):
        tm = TopicManager()
        tm.create_topic("议题一")
        t2 = tm.create_topic("议题二")
        tm.transition_topic(t2.id, "discussion_started")

        proposed = tm.get_topics_by_status(TopicStatus.PROPOSED)
        discussing = tm.get_topics_by_status(TopicStatus.DISCUSSING)

        assert len(proposed) == 1
        assert len(discussing) == 1

    def test_link_proposals_correctly(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tm.link_proposal(topic.id, "P-001")
        assert topic.active_proposal_id == "P-001"

        tm.link_proposal(topic.id, "P-002")
        assert topic.active_proposal_id == "P-002"
        assert "P-001" in topic.proposal_history

    def test_track_utterance_chain(self):
        tm = TopicManager()
        topic = tm.create_topic("测试议题")
        tm.link_utterance(topic.id, "U-001")
        tm.link_utterance(topic.id, "U-002")
        tm.link_utterance(topic.id, "U-001")  # duplicate

        assert topic.utterance_chain == ["U-001", "U-002"]

    def test_count_active_topics(self):
        tm = TopicManager()
        tm.create_topic("一")
        tm.create_topic("二")
        t3 = tm.create_topic("三")
        tm.transition_topic(t3.id, "chair_verdict")
        tm.transition_topic(t3.id, "execution_started")
        tm.transition_topic(t3.id, "edit_success")

        assert tm.get_active_count() == 2
