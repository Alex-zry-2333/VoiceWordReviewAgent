"""会议持久化 — P4：Redis 双写 + 降级模式。

对应架构文档 §5：
- 每条状态变更双写内存对象 + Redis，崩溃后可恢复整场会议
- 审计流与发言流用 Stream（XADD 有序可回放）
- 未配置 REDIS_URL 时自动降级为内存 + JSON 文件（单容器/开发模式）
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from .core.models import AuditEntry, Decision, Topic, Utterance
from .core.word_adapter import DshOfficeRequest

logger = logging.getLogger("vwr.persistence")

TTL_SECONDS = 7 * 24 * 3600  # 会后 7 天


class MeetingStore:
    """会议热状态存储。优先 Redis；不可用时降级 JSON 文件。"""

    def __init__(self, redis_url: str | None = None, fallback_dir: str = "output") -> None:
        self._redis_url = redis_url or os.environ.get("REDIS_URL", "")
        self._fallback_dir = Path(fallback_dir)
        self._redis: Any = None  # redis.asyncio.Redis
        self._meeting_id: str | None = None

    @property
    def mode(self) -> str:
        return "redis" if self._redis else "fallback"

    @property
    def meeting_id(self) -> str | None:
        return self._meeting_id

    async def connect(self) -> None:
        if not self._redis_url:
            logger.info("未配置 REDIS_URL，使用降级模式（内存 + JSON 文件）")
            return
        try:
            import redis.asyncio as aioredis

            self._redis = aioredis.from_url(self._redis_url, decode_responses=True)
            await self._redis.ping()
            logger.info("已连接 Redis: %s", self._redis_url)
        except Exception as error:  # noqa: BLE001
            logger.warning("Redis 连接失败，降级为文件模式: %s", error)
            self._redis = None

    async def close(self) -> None:
        if self._redis:
            await self._redis.aclose()
            self._redis = None

    # ── 会议生命周期 ───────────────────────────────────────────────────────

    async def start_meeting(self, meeting_id: str, title: str, document_path: str, config: dict[str, Any]) -> None:
        self._meeting_id = meeting_id
        if not self._redis:
            return
        key = self._key("")
        await self._redis.hset(
            key,
            mapping={
                "id": meeting_id,
                "title": title,
                "documentPath": document_path,
                "status": "listening",
                "config": json.dumps(config, ensure_ascii=False),
            },
        )
        await self._redis.expire(key, TTL_SECONDS)

    async def end_meeting(self, ended_at: str) -> None:
        if self._redis and self._meeting_id:
            await self._redis.hset(self._key(""), mapping={"status": "ended", "endedAt": ended_at})

    # ── 双写：议题 / 决议 / 审计 / 发言 ────────────────────────────────────

    async def save_topic(self, topic: Topic) -> None:
        if self._redis and self._meeting_id:
            await self._redis.hset(
                self._key("topics"),
                topic.id,
                topic.model_dump_json(by_alias=True),
            )
            await self._redis.expire(self._key("topics"), TTL_SECONDS)
        self._fallback_append("topics", topic.id, topic.model_dump(mode="json", by_alias=True))

    async def save_decision(self, decision: Decision) -> None:
        if self._redis and self._meeting_id:
            await self._redis.hset(
                self._key("decisions"),
                decision.id,
                decision.model_dump_json(by_alias=True),
            )
            await self._redis.expire(self._key("decisions"), TTL_SECONDS)
        self._fallback_append("decisions", decision.id, decision.model_dump(mode="json", by_alias=True))

    async def append_audit(self, entry: AuditEntry) -> None:
        fields = {
            "seq": str(entry.seq),
            "timestamp": entry.timestamp,
            "eventType": entry.event_type.value,
            "relatedId": entry.related_id or "",
            "actor": entry.actor,
            "payload": json.dumps(entry.payload, ensure_ascii=False, default=str),
        }
        if self._redis and self._meeting_id:
            await self._redis.xadd(self._key("audit"), fields)
            await self._redis.expire(self._key("audit"), TTL_SECONDS)
        self._fallback_stream("audit", fields)

    async def append_utterance(self, utterance: Utterance) -> None:
        fields = {
            "id": utterance.id,
            "timestamp": utterance.timestamp,
            "speakerId": utterance.speaker_id,
            "text": utterance.text,
            "confidence": str(utterance.confidence),
            "type": utterance.type.value,
        }
        if self._redis and self._meeting_id:
            await self._redis.xadd(self._key("utterances"), fields)
            await self._redis.expire(self._key("utterances"), TTL_SECONDS)
        self._fallback_stream("utterances", fields)

    # ── word-agent 离线队列 ────────────────────────────────────────────────

    async def enqueue_agent_op(self, request: DshOfficeRequest) -> None:
        payload = request.model_dump_json()
        if self._redis:
            await self._redis.rpush("vwr:agent:queue", payload)
        else:
            self._fallback_stream("agent_queue", {"payload": payload})

    async def drain_agent_queue(self) -> list[DshOfficeRequest]:
        if self._redis:
            items: list[DshOfficeRequest] = []
            while True:
                raw = await self._redis.lpop("vwr:agent:queue")
                if raw is None:
                    break
                items.append(DshOfficeRequest.model_validate_json(raw))
            return items
        # 降级模式：读取并清空文件队列
        path = self._fallback_dir / "agent_queue.jsonl"
        if not path.exists():
            return []
        items = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                items.append(DshOfficeRequest.model_validate_json(json.loads(line)["payload"]))
        path.unlink()
        return items

    # ── 崩溃恢复 ───────────────────────────────────────────────────────────

    async def find_recoverable_meeting(self) -> str | None:
        """查找最近一个未正常结束的会议（Redis 模式）。"""
        if not self._redis:
            return None
        async for key in self._redis.scan_iter("vwr:meeting:*"):
            if key.count(":") == 2:  # vwr:meeting:{id} 本体
                status = await self._redis.hget(key, "status")
                if status == "listening":
                    return key.rsplit(":", 1)[-1]
        return None

    async def load_topics(self, meeting_id: str) -> list[Topic]:
        if not self._redis:
            return []
        raw = await self._redis.hgetall(f"vwr:meeting:{meeting_id}:topics")
        return [Topic.model_validate_json(v) for v in raw.values()]

    async def load_decisions(self, meeting_id: str) -> list[Decision]:
        if not self._redis:
            return []
        raw = await self._redis.hgetall(f"vwr:meeting:{meeting_id}:decisions")
        return [Decision.model_validate_json(v) for v in raw.values()]

    async def load_audit(self, meeting_id: str) -> list[dict[str, Any]]:
        if not self._redis:
            return []
        rows = await self._redis.xrange(f"vwr:meeting:{meeting_id}:audit")
        return [dict(fields) for _id, fields in rows]

    # ── 降级模式：JSON 文件 ────────────────────────────────────────────────

    def _fallback_append(self, kind: str, key: str, value: dict[str, Any]) -> None:
        if self._redis or not self._meeting_id:
            return
        path = self._fallback_dir / f"{self._meeting_id}.{kind}.json"
        data: dict[str, Any] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
        data[key] = value
        self._fallback_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def _fallback_stream(self, name: str, fields: dict[str, Any]) -> None:
        if self._redis:
            return
        self._fallback_dir.mkdir(parents=True, exist_ok=True)
        path = self._fallback_dir / f"{self._meeting_id or 'noid'}.{name}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(fields, ensure_ascii=False, default=str) + "\n")

    # ── 工具 ───────────────────────────────────────────────────────────────

    def _key(self, suffix: str) -> str:
        base = f"vwr:meeting:{self._meeting_id}"
        return f"{base}:{suffix}" if suffix else base
