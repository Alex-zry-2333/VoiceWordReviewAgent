"""FastAPI 服务端 — P2 实时通道 + P5 交付入口。

通道：
- WS /ws              浏览器主通道（发言/执行/确认/重置/导出）
- WS /ws/word-agent   word-agent 出站接入（携带 token 与协议版本）
- GET  /              三栏评审界面（静态页）
- REST                /api/state /api/audit /api/doc /api/meeting/* /api/export

启动：
    python -m app.server [--port 7100] [--mode mock|agent] [--doc path.docx]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .core.llm_classifier import LlmSemanticClassifier
from .persistence import MeetingStore
from .runtime import SAMPLE_DOC, MeetingRuntime
from .word_agent_transport import PROTOCOL_VERSION

logger = logging.getLogger("vwr.server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

STATIC_DIR = Path(__file__).parent.parent / "static"

# ── 全局运行时（startup 时初始化）───────────────────────────────────────────
runtime: MeetingRuntime | None = None
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")


def _load_sample_text() -> str:
    """优先使用 demo 样例文本，保持与旧演示一致。"""
    for candidate in (
        Path(__file__).parent.parent.parent / "demo" / "sample-doc.txt",
        Path("demo/sample-doc.txt"),
    ):
        if candidate.exists():
            text = candidate.read_text(encoding="utf-8").strip()
            if text:
                return text
    return SAMPLE_DOC


@asynccontextmanager
async def lifespan(app: FastAPI):
    global runtime
    settings = app.state.settings
    store = MeetingStore(redis_url=settings.get("redis_url"), fallback_dir=settings["output_dir"])

    # 语义引擎：默认启用小模型规范化，探测失败/连续失败自动回退规则分类
    classifier = None
    if not settings.get("llm_disable"):
        classifier = LlmSemanticClassifier(
            endpoint=settings.get("llm_endpoint", "http://localhost:11434/v1"),
            model=settings.get("llm_model", "qwen2.5:3b"),
            api_key=settings.get("llm_api_key", ""),
        )
        await classifier.probe()

    runtime = MeetingRuntime(
        mode=settings["mode"],
        document_path=settings["doc"],
        meeting_title=settings["title"],
        store=store,
        output_dir=settings["output_dir"],
        direct_mode=settings["direct_mode"],
        edit_mode=settings["edit_mode"],
        sample_text=_load_sample_text(),
        classifier=classifier,
    )
    if runtime.agent_transport:
        runtime.agent_transport.set_queue_hooks(
            store.enqueue_agent_op, store.drain_agent_queue
        )
    await runtime.start()
    logger.info(
        "会议已就绪（mode=%s, store=%s, directMode=%s）",
        settings["mode"], store.mode, settings["direct_mode"],
    )
    yield
    await store.close()


app = FastAPI(title="VoiceWordReviewAgent", version="0.2.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _rt() -> MeetingRuntime:
    assert runtime is not None
    return runtime


# ── 页面与 REST ──────────────────────────────────────────────────────────────


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
async def api_state() -> JSONResponse:
    return JSONResponse(_rt().state_snapshot())


@app.get("/api/doc")
async def api_doc() -> JSONResponse:
    try:
        text = await _rt().adapter.get_text()
        return JSONResponse({"text": text})
    except Exception as error:
        return JSONResponse({"error": str(error)}, status_code=500)


@app.get("/api/audit")
async def api_audit() -> JSONResponse:
    entries = [
        e.model_dump(mode="json", by_alias=True) for e in _rt().coordinator.get_audit_log()
    ]
    return JSONResponse({"entries": entries, "count": len(entries)})


@app.post("/api/meeting/start")
async def api_meeting_start() -> JSONResponse:
    await _rt().start()
    return JSONResponse({"ok": True})


@app.post("/api/meeting/end")
async def api_meeting_end() -> JSONResponse:
    result = await _rt().end_meeting()
    return JSONResponse({"ok": True, "export": result})


@app.get("/api/export")
async def api_export() -> JSONResponse:
    result = await _rt().export_all()
    return JSONResponse(result)


# ── 浏览器 WebSocket ─────────────────────────────────────────────────────────


async def _handle_browser_message(rt: MeetingRuntime, ws: WebSocket, msg: dict[str, Any]) -> None:
    msg_type = msg.get("type")
    try:
        if msg_type == "utterance":
            await rt.process_utterance(str(msg.get("speaker", "专家A")), str(msg.get("text", "")))
        elif msg_type == "execute":
            await rt.execute_decision(str(msg.get("decisionId", "")))
        elif msg_type == "confirm":
            ok = rt.answer_confirm(str(msg.get("cid", "")), bool(msg.get("yes")))
            if not ok:
                await ws.send_json({"type": "feed", "item": {
                    "kind": "error", "who": "系统",
                    "text": "确认已过期或不存在", "time": ""}})
        elif msg_type == "tts-done":
            rt.tts_engine.done(str(msg.get("id", "")))
        elif msg_type == "config":
            if isinstance(msg.get("directMode"), bool):
                rt.direct_mode = msg["directMode"]
            await ws.send_json({"type": "config", "directMode": rt.direct_mode})
        elif msg_type == "reset":
            try:
                await rt.reset_document()
            except Exception as error:
                await rt.feed_item("error", "系统", f"重置失败：{error}")
        elif msg_type == "end":
            await rt.end_meeting()
        elif msg_type == "export":
            await rt.export_all()
        elif msg_type == "ping":
            await ws.send_json({"type": "pong"})
    except Exception as error:
        logger.warning("消息处理失败 %s: %s", msg_type, error)
        await rt.feed_item("error", "系统", f"处理失败：{error}")


@app.websocket("/ws")
async def ws_browser(ws: WebSocket) -> None:
    await ws.accept()
    rt = _rt()
    rt.add_browser(ws)
    try:
        for message in await rt.snapshot_for_new_client():
            await ws.send_json(message)

        tasks: set[asyncio.Task[Any]] = set()
        while True:
            msg: dict[str, Any] = await ws.receive_json()
            # 消息处理放到独立任务：守卫确认等待期间不阻塞接收循环（单连接应答不饿死）
            task = asyncio.create_task(_handle_browser_message(rt, ws, msg))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    except WebSocketDisconnect:
        pass
    except Exception as error:
        logger.warning("浏览器连接异常: %s", error)
    finally:
        rt.remove_browser(ws)


# ── word-agent WebSocket ─────────────────────────────────────────────────────


@app.websocket("/ws/word-agent")
async def ws_word_agent(ws: WebSocket) -> None:
    if AGENT_TOKEN and ws.query_params.get("token") != AGENT_TOKEN:
        await ws.close(code=4401, reason="invalid token")
        return
    version = ws.query_params.get("v", "")
    if version and version != PROTOCOL_VERSION:
        await ws.close(code=4409, reason=f"protocol mismatch: agent={version} core={PROTOCOL_VERSION}")
        return

    rt = _rt()
    if not rt.agent_transport:
        await ws.close(code=4400, reason="server is not in agent mode")
        return

    await ws.accept()
    transport = rt.agent_transport
    await transport.attach(ws)

    async def _post_attach_setup() -> None:
        """agent 接入后的初始化。放到后台任务：connect/get_text 要等 agent 响应，
        而响应只能由下方的接收循环读取，串行 await 会死锁。"""
        await rt.feed_item("decision", "系统", "word-agent 已接入，操作真实 Word 文档")
        await rt.broadcast({"type": "agent", "connected": True})
        await rt.push_state()
        try:
            if rt.document_path:
                await rt.adapter.connect(rt.document_path)
                await rt.adapter.set_track_revisions(True)
            await rt.push_doc()
        except Exception as error:
            await rt.feed_item("error", "系统", f"Word 文档打开失败：{error}")

    setup_task = asyncio.create_task(_post_attach_setup())

    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "heartbeat":
                await ws.send_json({"type": "heartbeat", "ts": msg.get("ts")})
            else:
                transport.handle_response(msg)
    except WebSocketDisconnect:
        pass
    except Exception as error:
        logger.warning("word-agent 连接异常: %s", error)
    finally:
        setup_task.cancel()
        await transport.detach()
        await rt.feed_item("error", "系统", "word-agent 已断开，后续编辑将进入离线队列")
        await rt.broadcast({"type": "agent", "connected": False})
        await rt.push_state()


# ── 入口 ─────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="VoiceWordReviewAgent core server")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "7100")))
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--mode", choices=["mock", "agent"], default=os.environ.get("DOC_MODE", "mock"))
    parser.add_argument("--doc", default=os.environ.get("DOC_PATH", ""))
    parser.add_argument("--title", default=os.environ.get("MEETING_TITLE", "评审会"))
    parser.add_argument("--output", default=os.environ.get("OUTPUT_DIR", "output"))
    parser.add_argument("--edit-mode", default=os.environ.get("EDIT_MODE", "auto"),
                        choices=["manual", "semi_auto", "auto"])
    parser.add_argument("--no-direct-mode", action="store_true")
    parser.add_argument("--redis-url", default=os.environ.get("REDIS_URL", ""))
    parser.add_argument("--llm-endpoint", default=os.environ.get("LLM_ENDPOINT", "http://localhost:11434/v1"),
                        help="OpenAI 兼容端点（Ollama / LM Studio / vLLM / 云端）")
    parser.add_argument("--llm-model", default=os.environ.get("LLM_MODEL", "qwen2.5:3b"))
    parser.add_argument("--llm-api-key", default=os.environ.get("LLM_API_KEY", ""))
    parser.add_argument("--llm-disable", action="store_true",
                        default=os.environ.get("LLM_DISABLE", "").lower() in ("1", "true"),
                        help="禁用小模型语义规范化，只用规则分类")
    args = parser.parse_args()

    app.state.settings = {
        "mode": args.mode,
        "doc": args.doc,
        "title": args.title,
        "output_dir": args.output,
        "direct_mode": not args.no_direct_mode,
        "edit_mode": args.edit_mode,
        "redis_url": args.redis_url,
        "llm_endpoint": args.llm_endpoint,
        "llm_model": args.llm_model,
        "llm_api_key": args.llm_api_key,
        "llm_disable": args.llm_disable,
    }

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
