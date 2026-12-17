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
import base64
import logging
import os
import re
import shutil
import subprocess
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

# ── 全局运行时（startup 时初始化，运行时可经 /api/mode 热切换）─────────────
runtime: MeetingRuntime | None = None
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
PROJECT_ROOT = Path(__file__).parent.parent.parent
_word_agent_proc: subprocess.Popen | None = None
_mode_lock = asyncio.Lock()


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


async def _create_runtime(settings: dict, mode: str, doc: str, auto_start: bool = True) -> MeetingRuntime:
    """按模式构建并启动一套运行时（含存储与语义分类器）。"""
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

    rt = MeetingRuntime(
        mode=mode,
        document_path=doc,
        meeting_title=settings["title"],
        store=store,
        output_dir=settings["output_dir"],
        direct_mode=settings["direct_mode"],
        edit_mode=settings["edit_mode"],
        sample_text=_load_sample_text(),
        classifier=classifier,
    )
    if rt.agent_transport:
        rt.agent_transport.set_queue_hooks(
            store.enqueue_agent_op, store.drain_agent_queue
        )
    if auto_start:
        await rt.start()
    return rt


def _default_agent_doc() -> str:
    """真实 Word 模式的默认工作文档，不存在时从样例恢复。"""
    doc = PROJECT_ROOT / "demo" / "实测-评审文档.docx"
    if not doc.exists():
        sample = PROJECT_ROOT / "demo" / "评审样例.docx"
        if sample.exists():
            shutil.copyfile(sample, doc)
    return str(doc)


def _ensure_word_agent(doc: str, port: int) -> None:
    """后台静默拉起 word-agent（无控制台窗口，日志写入 logs/）。"""
    global _word_agent_proc
    if _word_agent_proc is not None and _word_agent_proc.poll() is None:
        return
    pythonw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    agent = PROJECT_ROOT / "word-agent" / "agent.py"
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = open(log_dir / "word-agent.log", "ab")  # noqa: SIM115
    _word_agent_proc = subprocess.Popen(
        [str(pythonw), str(agent),
         "--server", f"ws://127.0.0.1:{port}/ws/word-agent", "--doc", doc],
        cwd=str(PROJECT_ROOT / "word-agent"),
        stdout=log_file, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    logger.info("word-agent 已后台启动（pid=%s）", _word_agent_proc.pid)


def _stop_word_agent() -> None:
    global _word_agent_proc
    if _word_agent_proc is not None and _word_agent_proc.poll() is None:
        _word_agent_proc.terminate()
        logger.info("word-agent 已停止（pid=%s）", _word_agent_proc.pid)
    _word_agent_proc = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global runtime
    settings = app.state.settings
    runtime = await _create_runtime(
        settings, settings["mode"], settings["doc"], auto_start=settings.get("auto_start", True)
    )
    logger.info(
        "会议已就绪（mode=%s, store=%s, directMode=%s）",
        settings["mode"], runtime.store.mode, settings["direct_mode"],
    )
    yield
    _stop_word_agent()
    await runtime.stop()
    await runtime.store.close()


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


# ── 打开 / 新建文档（支持 .docx / .md / .txt）─────────────────────────────────


def _read_docx_text(path: Path) -> str:
    """提取 docx 纯文本（mock 模式预览用）。"""
    import docx

    document = docx.Document(str(path))
    return "\n".join(p.text for p in document.paragraphs if p.text.strip())


def _markdown_to_docx(md_text: str, out_path: Path) -> None:
    """把 Markdown/纯文本转成简易 docx（真实 Word 模式打开 .md 时用）。"""
    import docx

    document = docx.Document()
    for line in md_text.splitlines():
        stripped = line.rstrip()
        if not stripped.strip():
            continue
        if stripped.startswith("### "):
            document.add_heading(stripped[4:].strip(), level=3)
        elif stripped.startswith("## "):
            document.add_heading(stripped[3:].strip(), level=2)
        elif stripped.startswith("# "):
            document.add_heading(stripped[2:].strip(), level=1)
        elif stripped.startswith(("- ", "* ")):
            document.add_paragraph(stripped[2:].strip(), style="List Bullet")
        else:
            document.add_paragraph(stripped)
    document.save(str(out_path))


@app.post("/api/doc/open")
async def api_doc_open(payload: dict[str, Any]) -> JSONResponse:
    """打开或新建工作文档。

    payload（两种用法）：
    - 上传内容：{"filename": "xx.docx|xx.md|xx.txt", "content": "...", "encoding": "base64"?}
    - 本地路径：{"path": "D:\\docs\\评审.docx"}
    真实 Word 模式下 .md/.txt 会先转成 .docx 再打开。
    """
    rt = _rt()
    filename = str(payload.get("filename", ""))
    path = str(payload.get("path", ""))
    content = payload.get("content")
    uploads = Path(app.state.settings["output_dir"]) / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(r'[\\/:*?"<>|]', "_", filename)
    fmt = Path(safe_name or path).suffix.lower()
    if fmt not in (".docx", ".md", ".txt"):
        return JSONResponse({"error": "仅支持 .docx / .md / .txt"}, status_code=400)

    try:
        if content is not None:
            if not safe_name:
                return JSONResponse({"error": "缺少文件名"}, status_code=400)
            if payload.get("encoding") == "base64":
                raw = base64.b64decode(content)
            else:
                raw = str(content).encode("utf-8")
            target = uploads / safe_name
            target.write_bytes(raw)
            path = str(target)
        elif not path:
            return JSONResponse({"error": "缺少文档内容"}, status_code=400)
        if not Path(path).exists():
            return JSONResponse({"error": f"文件不存在: {path}"}, status_code=404)

        title = Path(path).stem
        if rt.mode == "agent":
            if fmt in (".md", ".txt"):
                text = Path(path).read_text(encoding="utf-8")
                docx_path = uploads / f"{title}.docx"
                _markdown_to_docx(text, docx_path)
                path = str(docx_path)
            result = await rt.open_document(path=path, title=title)
        else:
            if fmt == ".docx":
                text = _read_docx_text(Path(path))
            else:
                text = Path(path).read_text(encoding="utf-8")
            result = await rt.open_document(text=text, path=path, title=title)

        # 记住当前文档：模式热切换后仍使用这份
        app.state.settings["doc"] = path
        return JSONResponse(result)
    except Exception as error:  # noqa: BLE001
        logger.exception("打开文档失败")
        return JSONResponse({"error": f"打开文档失败: {error}"}, status_code=500)


# ── 模式热切换（浏览器端操作，无需重启服务）─────────────────────────────────


@app.get("/api/mode")
async def api_mode() -> JSONResponse:
    agent_alive = _word_agent_proc is not None and _word_agent_proc.poll() is None
    return JSONResponse({"mode": _rt().mode, "agentAlive": agent_alive})


@app.post("/api/mode")
async def api_switch_mode(payload: dict[str, Any]) -> JSONResponse:
    global runtime
    mode = str(payload.get("mode", ""))
    if mode not in ("mock", "agent"):
        return JSONResponse({"error": "mode 只能是 mock 或 agent"}, status_code=400)

    async with _mode_lock:
        if mode == _rt().mode:
            return JSONResponse({"ok": True, "mode": mode, "changed": False})
        settings = app.state.settings
        doc = settings.get("doc") or _default_agent_doc()
        try:
            new_runtime = await _create_runtime(settings, mode, doc)
        except Exception as error:  # noqa: BLE001
            logger.exception("模式切换失败")
            return JSONResponse({"error": f"模式切换失败: {error}"}, status_code=500)

        old_runtime = runtime
        runtime = new_runtime
        if mode == "agent":
            _ensure_word_agent(doc, settings.get("port", 7100))
        else:
            _stop_word_agent()
        try:
            await old_runtime.stop()
            await old_runtime.store.close()
        except Exception:  # noqa: BLE001
            pass
        logger.info("模式已切换: %s → %s", old_runtime.mode, mode)
        return JSONResponse({"ok": True, "mode": mode, "changed": True})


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


# ── 会议状态 / 暂停监听（设计稿：顶栏 暂停监听 / 会前准备衔接）───────────────


@app.get("/api/meeting")
async def api_meeting_info() -> JSONResponse:
    return JSONResponse(_rt().meeting_info())


@app.post("/api/meeting/pause")
async def api_meeting_pause() -> JSONResponse:
    await _rt().pause_listening()
    return JSONResponse({"ok": True, "paused": True})


@app.post("/api/meeting/resume")
async def api_meeting_resume() -> JSONResponse:
    await _rt().resume_listening()
    return JSONResponse({"ok": True, "paused": False})


# ── 环境检查与 AI 重连（设计稿：会前准备 · 环境检查 / 异常状态页）─────────────


@app.get("/api/env-check")
async def api_env_check() -> JSONResponse:
    return JSONResponse(await _rt().env_check())


@app.post("/api/llm/reprobe")
async def api_llm_reprobe() -> JSONResponse:
    return JSONResponse(await _rt().reprobe_llm())


# ── 参会人（设计稿：会前准备 · 参会人与角色）─────────────────────────────────


@app.get("/api/speakers")
async def api_speakers_list() -> JSONResponse:
    return JSONResponse({"speakers": _rt().list_speakers()})


@app.post("/api/speakers")
async def api_speakers_add(payload: dict[str, Any]) -> JSONResponse:
    try:
        speakers = await _rt().add_speaker(
            str(payload.get("name", "")), str(payload.get("role", "expert"))
        )
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    return JSONResponse({"ok": True, "speakers": speakers})


# ── 声纹注册（设计稿：会前准备 · 参会人「声纹已注册」徽标）───────────────────


@app.post("/api/speakers/{name}/voiceprint")
async def api_voiceprint_enroll(name: str, payload: dict[str, Any]) -> JSONResponse:
    try:
        speakers = await _rt().enroll_voiceprint(name, float(payload.get("durationSec", 0)))
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse({"ok": True, "speakers": speakers})


@app.delete("/api/speakers/{name}/voiceprint")
async def api_voiceprint_revoke(name: str) -> JSONResponse:
    try:
        speakers = await _rt().revoke_voiceprint(name)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=404)
    return JSONResponse({"ok": True, "speakers": speakers})


# ── 文档定位（设计稿：「在 Word 中定位」/ 失败重定位）────────────────────────


@app.post("/api/doc/locate")
async def api_doc_locate(payload: dict[str, Any]) -> JSONResponse:
    result = await _rt().locate_text(str(payload.get("text", "")))
    return JSONResponse(result)


# ── 议题详情与失败处理（设计稿：议题详情抽屉 / 执行失败）─────────────────────


@app.get("/api/topics/{topic_id}")
async def api_topic_detail(topic_id: str) -> JSONResponse:
    detail = _rt().topic_detail(topic_id)
    if detail is None:
        return JSONResponse({"error": "议题不存在"}, status_code=404)
    return JSONResponse(detail)


@app.post("/api/topics/{topic_id}/reopen")
async def api_topic_reopen(topic_id: str) -> JSONResponse:
    ok = await _rt().reopen_topic(topic_id)
    if not ok:
        return JSONResponse({"error": "议题不存在"}, status_code=404)
    return JSONResponse({"ok": True})


@app.post("/api/decisions/{decision_id}/retry")
async def api_decision_retry(decision_id: str) -> JSONResponse:
    result = await _rt().retry_decision(decision_id)
    if result.get("error") == "决议不存在":
        return JSONResponse(result, status_code=404)
    return JSONResponse(result)


@app.post("/api/decisions/{decision_id}/mark-done")
async def api_decision_mark_done(decision_id: str) -> JSONResponse:
    ok = await _rt().mark_decision_done(decision_id)
    if not ok:
        return JSONResponse({"error": "决议不存在"}, status_code=404)
    return JSONResponse({"ok": True})


# ── 朗读控制（设计稿：朗读栏 / 朗读被打断 · 断点恢复）────────────────────────


@app.get("/api/reader")
async def api_reader_info() -> JSONResponse:
    return JSONResponse(_rt().reader_info())


@app.post("/api/reader/start")
async def api_reader_start(payload: dict[str, Any] | None = None) -> JSONResponse:
    from_paragraph = None
    if payload and isinstance(payload.get("fromParagraph"), int):
        from_paragraph = max(0, int(payload["fromParagraph"]))
    await _rt().start_reading(from_paragraph)
    return JSONResponse({"ok": True})


@app.post("/api/reader/pause")
async def api_reader_pause() -> JSONResponse:
    await _rt().pause_reading()
    return JSONResponse({"ok": True})


@app.post("/api/reader/resume")
async def api_reader_resume() -> JSONResponse:
    await _rt().resume_reading()
    return JSONResponse({"ok": True})


@app.post("/api/reader/stop")
async def api_reader_stop() -> JSONResponse:
    await _rt().stop_reading()
    return JSONResponse({"ok": True})


# ── 会中设置（设计稿：设置页）─────────────────────────────────────────────────


@app.get("/api/settings")
async def api_settings_get() -> JSONResponse:
    return JSONResponse(_rt().settings_snapshot())


@app.post("/api/settings")
async def api_settings_post(payload: dict[str, Any]) -> JSONResponse:
    snapshot = await _rt().apply_settings(payload)
    return JSONResponse({"ok": True, "settings": snapshot})


# ── 导出页数据与审计下载（设计稿：结束会议与导出 / 审计与修改回放）────────────


@app.get("/api/export/summary")
async def api_export_summary() -> JSONResponse:
    return JSONResponse(_rt().export_summary())


@app.get("/api/audit/download")
async def api_audit_download() -> JSONResponse:
    entries = _rt().audit_entries()
    return JSONResponse(
        {"entries": entries, "count": len(entries)},
        headers={"Content-Disposition": 'attachment; filename="audit-log.json"'},
    )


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
        elif msg_type == "resume-auto":
            await rt.resume_auto_execute()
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
    parser.add_argument("--setup", action="store_true",
                        default=os.environ.get("SETUP", "").lower() in ("1", "true"),
                        help="先进入会前准备页，点击「开始会议」后才启动会议")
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
        "auto_start": not args.setup,
        "port": args.port,
    }

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
