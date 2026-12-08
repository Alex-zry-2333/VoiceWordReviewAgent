"""核心数据类型定义 — 由 src/types/index.ts 1:1 迁移。

字段使用 snake_case，通过 alias 保留 TS 端 camelCase JSON 形态：
序列化时 ``model_dump(by_alias=True)`` 与 TS 版 JSON 完全一致（供 P2 WebSocket 使用）。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


def now_iso() -> str:
    """等价于 TS 的 new Date().toISOString()（毫秒精度，Z 结尾）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ms() -> int:
    """等价于 TS 的 Date.now()。"""
    return int(time.time() * 1000)


# ============================================================================
# 基础枚举
# ============================================================================


class UtteranceType(str, Enum):
    PROPOSAL = "proposal"
    AGREEMENT = "agreement"
    OBJECTION = "objection"
    VERDICT = "verdict"
    REFERENCE = "reference"
    READ_ALOUD = "read_aloud"
    INTERRUPTION = "interruption"
    IRRELEVANT = "irrelevant"
    UNKNOWN = "unknown"


class TopicStatus(str, Enum):
    PROPOSED = "PROPOSED"
    DISCUSSING = "DISCUSSING"
    CONFLICTED = "CONFLICTED"
    CONFIRMED = "CONFIRMED"
    EXECUTING = "EXECUTING"
    APPLIED = "APPLIED"
    VERIFIED = "VERIFIED"
    REVOKED = "REVOKED"
    FAILED = "FAILED"


class EditOperationType(str, Enum):
    REPLACE = "replace"
    DELETE = "delete"
    INSERT = "insert"
    FORMAT = "format"
    INSERT_PARAGRAPH = "insert_paragraph"
    DELETE_PARAGRAPH = "delete_paragraph"


class SpeakerRole(str, Enum):
    CHAIRPERSON = "chairperson"
    EXPERT = "expert"
    SECRETARY = "secretary"
    UNKNOWN = "unknown"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ExecutionStatus(str, Enum):
    PENDING = "pending"
    GUARD_CHECKING = "guard_checking"
    AWAITING_CONFIRM = "awaiting_confirm"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    REVOKED = "revoked"


class ProposalStatus(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"
    APPROVED = "approved"
    REJECTED = "rejected"


class AuditEventType(str, Enum):
    MEETING_STARTED = "meeting.started"
    MEETING_ENDED = "meeting.ended"
    UTTERANCE_RECEIVED = "utterance.received"
    UTTERANCE_CLASSIFIED = "utterance.classified"
    PROPOSAL_CREATED = "proposal.created"
    PROPOSAL_UPDATED = "proposal.updated"
    PROPOSAL_APPROVED = "proposal.approved"
    PROPOSAL_REJECTED = "proposal.rejected"
    TOPIC_STATE_CHANGED = "topic.state_changed"
    GUARD_CHECK_PASSED = "guard.passed"
    GUARD_CHECK_FAILED = "guard.failed"
    GUARD_CONFIRM_REQUESTED = "guard.confirm_requested"
    EDIT_EXECUTED = "edit.executed"
    EDIT_VERIFIED = "edit.verified"
    EDIT_FAILED = "edit.failed"
    READ_STARTED = "read.started"
    READ_PAUSED = "read.paused"
    READ_RESUMED = "read.resumed"
    READ_STOPPED = "read.stopped"
    READ_INTERRUPTED = "read.interrupted"
    CONFIG_CHANGED = "config.changed"
    ERROR_OCCURRED = "error.occurred"


class MeetingStatus(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    READING = "reading"
    PAUSED = "paused"
    ENDED = "ended"
    ERROR = "error"


RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}


# ============================================================================
# 核心数据结构
# ============================================================================


class CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class UtteranceMetadata(CamelModel):
    target_reference: Optional[str] = Field(default=None, alias="targetReference")
    quoted_text: Optional[str] = Field(default=None, alias="quotedText")
    suggested_text: Optional[str] = Field(default=None, alias="suggestedText")
    sentiment: Optional[Literal["positive", "negative", "neutral"]] = None
    urgency: Optional[float] = None


class Utterance(CamelModel):
    id: str
    timestamp: str
    speaker_id: str = Field(alias="speakerId")
    speaker_name: Optional[str] = Field(default=None, alias="speakerName")
    speaker_role: SpeakerRole = Field(default=SpeakerRole.UNKNOWN, alias="speakerRole")
    text: str
    type: UtteranceType = UtteranceType.UNKNOWN
    confidence: float = 1.0
    is_final: bool = Field(default=True, alias="isFinal")
    is_overlapping: bool = Field(default=False, alias="isOverlapping")
    related_topic_id: Optional[str] = Field(default=None, alias="relatedTopicId")
    related_proposal_id: Optional[str] = Field(default=None, alias="relatedProposalId")
    metadata: Optional[UtteranceMetadata] = None


class Speaker(CamelModel):
    id: str
    name: str
    role: SpeakerRole = SpeakerRole.UNKNOWN
    voiceprint: Optional[list[float]] = None
    utterance_count: int = Field(default=0, alias="utteranceCount")
    first_seen: str = Field(alias="firstSeen")
    last_seen: str = Field(alias="lastSeen")


class EditTarget(CamelModel):
    paragraph_index: Optional[int] = Field(default=None, alias="paragraphIndex")
    paragraph_start_text: Optional[str] = Field(default=None, alias="paragraphStartText")
    paragraph_hash: Optional[str] = Field(default=None, alias="paragraphHash")
    char_offset: Optional[int] = Field(default=None, alias="charOffset")
    search_text: Optional[str] = Field(default=None, alias="searchText")
    search_scope: Optional[list[int]] = Field(default=None, alias="searchScope")


class Proposal(CamelModel):
    id: str
    topic_id: str = Field(alias="topicId")
    source_utterance_ids: list[str] = Field(default_factory=list, alias="sourceUtteranceIds")
    operation: EditOperationType
    target: EditTarget
    old_text: str = Field(alias="oldText")
    new_text: Optional[str] = Field(default=None, alias="newText")
    proposed_by: str = Field(alias="proposedBy")
    proposed_at: str = Field(alias="proposedAt")
    status: ProposalStatus = ProposalStatus.ACTIVE
    supporters: list[str] = Field(default_factory=list)
    opposers: list[str] = Field(default_factory=list)
    risk_level: RiskLevel = Field(default=RiskLevel.LOW, alias="riskLevel")


class Objection(CamelModel):
    id: str
    raised_by: str = Field(alias="raisedBy")
    reason: str
    raised_at: str = Field(alias="raisedAt")
    resolved: bool = False
    resolution: Optional[str] = None


class FormatInstruction(CamelModel):
    font: Optional[str] = None
    font_size: Optional[float] = Field(default=None, alias="fontSize")
    bold: Optional[bool] = None
    italic: Optional[bool] = None
    underline: Optional[bool] = None
    color: Optional[str] = None
    alignment: Optional[Literal["left", "center", "right", "justify"]] = None


class EditOperation(CamelModel):
    type: EditOperationType
    target: EditTarget = Field(default_factory=EditTarget)
    old_text: str = Field(alias="oldText")
    new_text: Optional[str] = Field(default=None, alias="newText")
    format: Optional[FormatInstruction] = None
    force_save: Optional[bool] = Field(default=None, alias="forceSave")


class ExecutionResult(CamelModel):
    success: bool
    verified: bool
    actual_old_text: Optional[str] = Field(default=None, alias="actualOldText")
    actual_new_text: Optional[str] = Field(default=None, alias="actualNewText")
    error: Optional[str] = None
    error_code: Optional[str] = Field(default=None, alias="errorCode")
    duration_ms: Optional[float] = Field(default=None, alias="durationMs")


class Decision(CamelModel):
    id: str
    topic_id: str = Field(alias="topicId")
    proposal_id: str = Field(alias="proposalId")
    operation: EditOperation
    confirmed_by: str = Field(alias="confirmedBy")
    confirmed_at: str = Field(alias="confirmedAt")
    execution_status: ExecutionStatus = Field(default=ExecutionStatus.PENDING, alias="executionStatus")
    execution_result: Optional[ExecutionResult] = Field(default=None, alias="executionResult")
    executed_at: Optional[str] = Field(default=None, alias="executedAt")
    verified_at: Optional[str] = Field(default=None, alias="verifiedAt")
    is_high_risk: bool = Field(default=False, alias="isHighRisk")


class Topic(CamelModel):
    id: str
    title: str
    target_paragraph: Optional[EditTarget] = Field(default=None, alias="targetParagraph")
    status: TopicStatus = TopicStatus.PROPOSED
    active_proposal_id: Optional[str] = Field(default=None, alias="activeProposalId")
    proposal_history: list[str] = Field(default_factory=list, alias="proposalHistory")
    objections: list[Objection] = Field(default_factory=list)
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")
    decision: Optional[Decision] = None
    utterance_chain: list[str] = Field(default_factory=list, alias="utteranceChain")


class AuditEntry(CamelModel):
    seq: int = 0
    timestamp: str = ""
    event_type: AuditEventType = Field(alias="eventType")
    related_id: Optional[str] = Field(default=None, alias="relatedId")
    payload: dict[str, Any] = Field(default_factory=dict)
    actor: Literal["ai", "human", "system"] = "system"


class AuditEvent(CamelModel):
    """待写入审计日志的事件（seq/timestamp 由协调器补齐）。"""

    event_type: AuditEventType = Field(alias="eventType")
    related_id: Optional[str] = Field(default=None, alias="relatedId")
    payload: dict[str, Any] = Field(default_factory=dict)
    actor: Literal["ai", "human", "system"] = "system"


class MeetingConfig(CamelModel):
    auto_execute_low_risk: bool = Field(default=False, alias="autoExecuteLowRisk")
    high_risk_requires_chair: bool = Field(default=True, alias="highRiskRequiresChair")
    confirm_before_read: bool = Field(default=False, alias="confirmBeforeRead")
    enable_aec: bool = Field(default=True, alias="enableAEC")
    enable_interruption: bool = Field(default=True, alias="enableInterruption")
    asr_language: str = Field(default="zh-CN", alias="asrLanguage")
    hotwords: list[str] = Field(default_factory=list)
    tts_engine: Literal["system_speech", "edge_tts", "cosyvoice"] = Field(
        default="system_speech", alias="ttsEngine"
    )
    tts_rate: float = Field(default=-1, alias="ttsRate")
    confidence_threshold: float = Field(default=0.7, alias="confidenceThreshold")
    edit_mode: Literal["manual", "semi_auto", "auto"] = Field(default="manual", alias="editMode")
    track_revisions: bool = Field(default=True, alias="trackRevisions")
    offline_mode: bool = Field(default=False, alias="offlineMode")


DEFAULT_CONFIG = MeetingConfig()


class MeetingSession(CamelModel):
    id: str
    title: str
    started_at: str = Field(alias="startedAt")
    ended_at: Optional[str] = Field(default=None, alias="endedAt")
    document_path: str = Field(alias="documentPath")
    speakers: dict[str, Speaker] = Field(default_factory=dict)
    topics: dict[str, Topic] = Field(default_factory=dict)
    utterance_count: int = Field(default=0, alias="utteranceCount")
    applied_edits_count: int = Field(default=0, alias="appliedEditsCount")
    status: MeetingStatus = MeetingStatus.IDLE
    config: MeetingConfig = Field(default_factory=MeetingConfig)
