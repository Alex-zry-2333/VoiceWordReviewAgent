"""会后导出 — P5：定稿 docx、留痕 docx、会议纪要 Markdown。

- 会议纪要：从议题/决议/审计流生成，任何模式可用。
- 定稿/留痕 docx：需要 word-agent 在线（真实 Word 执行接受修订与另存）；
  agent 通过 office_export 工具返回 base64 文件内容，core 写入 output/。
"""

from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path
from typing import Any

from .core.models import AuditEntry, Decision, MeetingSession, Topic
from .core.word_adapter import DshOfficeRequest, DshOfficeResponse


def generate_minutes(
    session: MeetingSession,
    topics: list[Topic],
    decisions: list[Decision],
    audit_log: list[AuditEntry],
) -> str:
    """从会议状态生成会议纪要 Markdown。"""
    lines: list[str] = []
    lines.append(f"# 会议纪要：{session.title}")
    lines.append("")
    lines.append(f"- 会议 ID：`{session.id}`")
    lines.append(f"- 文档：`{session.document_path}`")
    lines.append(f"- 开始：{session.started_at}")
    lines.append(f"- 结束：{session.ended_at or '（未结束）'}")
    lines.append(f"- 发言总数：{session.utterance_count}")
    lines.append(f"- 已执行修改：{session.applied_edits_count} 处")
    lines.append("")

    # 发言人
    if session.speakers:
        lines.append("## 参会人员")
        lines.append("")
        lines.append("| 发言人 | 角色 | 发言次数 |")
        lines.append("| --- | --- | --- |")
        for sp in session.speakers.values():
            lines.append(f"| {sp.name} | {sp.role.value} | {sp.utterance_count} |")
        lines.append("")

    # 议题与决议
    lines.append("## 议题与决议")
    lines.append("")
    if not topics:
        lines.append("（本次会议无议题）")
        lines.append("")
    for topic in topics:
        lines.append(f"### {topic.title}")
        lines.append("")
        lines.append(f"- 议题 ID：`{topic.id}`，最终状态：**{topic.status.value}**")
        if topic.objections:
            lines.append(f"- 异议 {len(topic.objections)} 条：")
            for obj in topic.objections:
                mark = "已解决" if obj.resolved else "未解决"
                lines.append(f"  - {obj.raised_by}：{obj.reason}（{mark}）")
        decision = topic.decision
        if decision:
            op = decision.operation
            new_text = op.new_text if op.new_text else "（删除）"
            lines.append(f"- 决议 `{decision.id}`（{decision.execution_status.value}）：")
            lines.append(f"  - 原文：{op.old_text}")
            lines.append(f"  - 改为：{new_text}")
            lines.append(f"  - 确认人：{decision.confirmed_by}，确认时间：{decision.confirmed_at}")
            if decision.executed_at:
                lines.append(f"  - 执行时间：{decision.executed_at}")
            if decision.verified_at:
                lines.append(f"  - 回读验证：通过（{decision.verified_at}）")
            if decision.execution_result and not decision.execution_result.success:
                lines.append(f"  - 执行失败：{decision.execution_result.error}")
        else:
            lines.append("- 未形成决议")
        lines.append("")

    # 时间线（审计流摘要）
    lines.append("## 会议时间线")
    lines.append("")
    interesting = {
        "meeting.started": "会议开始",
        "meeting.ended": "会议结束",
        "proposal.created": "提案创建",
        "proposal.approved": "提案通过",
        "topic.state_changed": "议题状态变更",
        "guard.confirm_requested": "守卫请求确认",
        "edit.executed": "修改已执行",
        "edit.verified": "回读验证通过",
        "edit.failed": "修改失败",
        "read.started": "开始朗读",
        "read.interrupted": "朗读被打断",
    }
    for entry in audit_log:
        label = interesting.get(entry.event_type.value)
        if not label:
            continue
        detail = ""
        if entry.event_type.value == "topic.state_changed":
            detail = f"（{entry.payload.get('title', '')}：{entry.payload.get('from')} → {entry.payload.get('to')}）"
        elif entry.event_type.value == "proposal.created":
            detail = f"（{entry.payload.get('oldText', '')} → {entry.payload.get('newText') or '（删除）'}）"
        elif entry.event_type.value == "edit.failed":
            detail = f"（{entry.payload.get('error', '')}）"
        time_part = entry.timestamp[11:19] if len(entry.timestamp) >= 19 else entry.timestamp
        lines.append(f"- `{time_part}` {label}{detail}")
    lines.append("")
    lines.append("---")
    lines.append(f"*由 VoiceWordReviewAgent 自动生成于 {datetime.now().isoformat(timespec='seconds')}*")
    lines.append("")
    return "\n".join(lines)


async def export_documents(
    agent_call,
    output_dir: str | Path,
    base_name: str,
) -> dict[str, Any]:
    """通过 word-agent 导出定稿与留痕 docx。

    agent_call: async (DshOfficeRequest) -> DshOfficeResponse（通常是 transport.call）
    返回 {"final": path|None, "tracked": path|None, "error": str|None}
    """
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    response: DshOfficeResponse = await agent_call(
        DshOfficeRequest(tool="office_export", params={"baseName": base_name})
    )
    if not response.success or not response.data:
        return {"final": None, "tracked": None, "error": response.error or "export failed"}

    result: dict[str, Any] = {"final": None, "tracked": None, "error": None}
    for kind, filename in (("final", f"{base_name}-定稿.docx"), ("tracked", f"{base_name}-留痕.docx")):
        b64 = response.data.get(kind)
        if b64:
            path = output / filename
            path.write_bytes(base64.b64decode(b64))
            result[kind] = str(path)
    return result
