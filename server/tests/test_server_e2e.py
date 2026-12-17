"""服务端端到端测试 — P2/P3/P5 验收。

用真实 uvicorn（后台线程）+ websockets 客户端走完整通道：
- mock 模式：提案 → 直接执行 → 文档修改（低风险）
- 高风险金额修改 → 守卫确认 → 确认后执行
- CRITICAL（最终验收结论）→ 硬拦截，文档不变
- agent 模式：假 word-agent 经 WS 完成 read/find/edit/save 全流程
- WordAgentTransport 离线队列：断线入队 → 重连补发
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
import websockets

from app.core.word_adapter import DshOfficeRequest, MockOfficeTransport
from app.server import app
from app.word_agent_transport import WordAgentTransport

SAMPLE = (
    Path(__file__).parent.parent.parent / "demo" / "sample-doc.txt"
).read_text(encoding="utf-8").strip()


# ============================================================================
# 测试基础设施
# ============================================================================


class RunningServer:
    def __init__(self, settings: dict) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()

        app.state.settings = settings
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(200):
            if self._server.started:
                break
            time.sleep(0.05)
        assert self._server.started, "server failed to start"

    @property
    def http(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


def make_settings(tmp_path: Path, mode: str = "mock", doc: str = "") -> dict:
    return {
        "mode": mode,
        "doc": doc,
        "title": "测试评审会",
        "output_dir": str(tmp_path),
        "direct_mode": True,
        "edit_mode": "auto",
        "redis_url": "",
        "llm_disable": True,  # e2e 默认规则分类，LLM 链路单独测
    }


async def recv_until(ws, predicate, timeout: float = 20.0):
    """持续接收直到命中条件，返回 (命中消息, 期间全部消息)。"""
    messages = []

    async def _loop():
        while True:
            msg = json.loads(await ws.recv())
            messages.append(msg)
            if predicate(msg):
                return msg

    hit = await asyncio.wait_for(_loop(), timeout)
    return hit, messages


async def wait_http_ok(url: str, contains: str = "", timeout: float = 10.0) -> dict:
    async with httpx.AsyncClient() as client:
        for _ in range(int(timeout * 10)):
            try:
                resp = await client.get(url, timeout=2)
                data = resp.json()
                if contains and contains not in json.dumps(data, ensure_ascii=False):
                    await asyncio.sleep(0.1)
                    continue
                return data
            except Exception:
                await asyncio.sleep(0.1)
    raise TimeoutError(f"wait_http_ok timeout: {url}")


# ============================================================================
# mock 模式：浏览器全流程
# ============================================================================


async def test_mock_mode_low_risk_full_flow(tmp_path):
    """低风险提案 → 直接执行模式自动共识 → 自动执行 → 文档已修改。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with websockets.connect(f"{server.ws}/ws") as ws:
            # 快照：doc + state
            doc_msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert doc_msg["type"] == "doc"
            assert "升级改造" in doc_msg["text"]
            state_msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert state_msg["type"] == "state"

            await ws.send(json.dumps(
                {"type": "utterance", "speaker": "专家A", "text": '把"升级改造"改成"提质升级"'}
            ))

            hit, _ = await recv_until(
                ws,
                lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok",
            )
            assert "已修改" in hit["item"]["text"]

        data = await wait_http_ok(f"{server.http}/api/doc")
        assert "提质升级" in data["text"]
        assert "升级改造" not in data["text"]

        state = await wait_http_ok(f"{server.http}/api/state")
        assert state["decisions"][0]["status"] == "completed"

        audit = await wait_http_ok(f"{server.http}/api/audit")
        assert audit["count"] > 0
    finally:
        server.stop()


async def test_doc_open_markdown_and_create(tmp_path):
    """打开/新建文档：上传 markdown 内容后成为工作文档，重置恢复为该文档。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{server.http}/api/doc/open",
                json={
                    "filename": "雷达系统评审.md",
                    "content": "# 雷达系统评审意见书\n\n第一条 项目名称为雷达软件系统\n第二条 建设周期八个月",
                },
                timeout=10,
            )
            data = resp.json()
            assert data.get("ok") is True, data

            doc = (await client.get(f"{server.http}/api/doc", timeout=10)).json()
            assert "雷达软件系统" in doc["text"]
            assert "升级改造" not in doc["text"]  # 不再是默认样例

        # 重置文档应恢复为这份新打开的文档（open_document 已更新基准文本）
        async with websockets.connect(f"{server.ws}/ws") as ws:
            await recv_until(ws, lambda m: m.get("type") == "state")
            await ws.send(json.dumps({"type": "reset"}))
            hit, _ = await recv_until(
                ws, lambda m: m.get("type") == "doc" and "雷达软件系统" in m.get("text", "")
            )
            assert "第二条 建设周期八个月" in hit["text"]
    finally:
        server.stop()


async def test_doc_open_docx_extracts_text(tmp_path):
    """上传 .docx（base64）：mock 模式提取纯文本作为工作文档。"""
    import base64

    import docx

    src = tmp_path / "来源文档.docx"
    document = docx.Document()
    document.add_heading("气象雷达验收意见", level=1)
    document.add_paragraph("第一条 系统探测距离不低于 200 公里")
    document.save(str(src))

    server = RunningServer(make_settings(tmp_path))
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{server.http}/api/doc/open",
                json={
                    "filename": "气象雷达验收意见.docx",
                    "content": base64.b64encode(src.read_bytes()).decode(),
                    "encoding": "base64",
                },
                timeout=10,
            )
            assert resp.json().get("ok") is True

            doc = (await client.get(f"{server.http}/api/doc", timeout=10)).json()
            assert "气象雷达验收意见" in doc["text"]
            assert "探测距离" in doc["text"]
    finally:
        server.stop()


async def test_doc_open_rejects_bad_input(tmp_path):
    """不支持的格式 / 空内容应返回错误而不是崩溃。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with httpx.AsyncClient() as client:
            bad_fmt = await client.post(
                f"{server.http}/api/doc/open",
                json={"filename": "x.exe", "content": "binary"},
                timeout=10,
            )
            assert bad_fmt.status_code == 400

            empty = await client.post(
                f"{server.http}/api/doc/open",
                json={"filename": "空.md", "content": "   "},
                timeout=10,
            )
            assert empty.status_code == 500 or "error" in empty.json()
    finally:
        server.stop()


async def test_high_risk_requires_confirm(tmp_path):
    """高风险金额修改 → 守卫弹确认 → 确认后执行成功。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with websockets.connect(f"{server.ws}/ws") as ws:
            await ws.recv()  # doc
            await ws.recv()  # state

            await ws.send(json.dumps(
                {"type": "utterance", "speaker": "专家A", "text": '把"120万元"改成"150万元"'}
            ))

            confirm, _ = await recv_until(ws, lambda m: m.get("type") == "confirm")
            assert confirm["oldText"] == "120万元"
            assert confirm["newText"] == "150万元"

            await ws.send(json.dumps({"type": "confirm", "cid": confirm["cid"], "yes": True}))
            hit, _ = await recv_until(
                ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok"
            )
            assert "已修改" in hit["item"]["text"]

        data = await wait_http_ok(f"{server.http}/api/doc")
        assert "150万元" in data["text"]
    finally:
        server.stop()


async def test_critical_hard_blocked(tmp_path):
    """CRITICAL（最终验收结论）→ 硬拦截，文档保持不变。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with websockets.connect(f"{server.ws}/ws") as ws:
            await ws.recv()
            await ws.recv()

            await ws.send(json.dumps(
                {"type": "utterance", "speaker": "专家A", "text": '把"建议通过"改成"不建议通过"'}
            ))

            hit, _ = await recv_until(
                ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "error"
            )
            assert "失败" in hit["item"]["text"]

        data = await wait_http_ok(f"{server.http}/api/doc")
        assert "建议通过" in data["text"]
        assert "不建议通过" not in data["text"]
    finally:
        server.stop()


async def test_meeting_end_exports_minutes(tmp_path):
    """结束会议 → 导出会议纪要 Markdown。"""
    server = RunningServer(make_settings(tmp_path))
    try:
        async with websockets.connect(f"{server.ws}/ws") as ws:
            await ws.recv()
            await ws.recv()
            await ws.send(json.dumps(
                {"type": "utterance", "speaker": "专家A", "text": '把"升级改造"改成"提质升级"'}
            ))
            await recv_until(ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok")

        async with httpx.AsyncClient() as client:
            resp = await client.post(f"{server.http}/api/meeting/end", timeout=15)
        result = resp.json()["export"]
        minutes_path = Path(result["minutes"])
        assert minutes_path.exists()
        content = minutes_path.read_text(encoding="utf-8")
        assert "会议纪要" in content
        assert "提质升级" in content
        assert "议题与决议" in content
    finally:
        server.stop()


# ============================================================================
# agent 模式：假 word-agent 走 WS 全流程
# ============================================================================


async def test_agent_mode_full_edit_flow(tmp_path):
    """word-agent 经 WS 接入 → core 下发 read/find/edit/save → 真实编辑链路。"""
    server = RunningServer(make_settings(tmp_path, mode="agent", doc="C:\\fake.docx"))
    mock = MockOfficeTransport(SAMPLE)
    received_tools: list[str] = []

    async def agent_responder(ws) -> None:
        """假 word-agent：用 MockOfficeTransport 应答 core 下发的全部工具调用。"""
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "heartbeat":
                    continue
                received_tools.append(msg["tool"])
                response = await mock.call(
                    DshOfficeRequest(tool=msg["tool"], params=msg.get("params", {}))
                )
                await ws.send(json.dumps(
                    {"id": msg["id"], "success": response.success,
                     "data": response.data, "error": response.error}
                ))
        except websockets.ConnectionClosed:
            pass

    try:
        async with websockets.connect(f"{server.ws}/ws/word-agent") as agent_ws:
            responder = asyncio.create_task(agent_responder(agent_ws))

            # 等 core 通过 agent 读到文档（connect + push_doc 完成）
            await wait_http_ok(f"{server.http}/api/doc", contains="升级改造", timeout=15)

            async with websockets.connect(f"{server.ws}/ws") as browser_ws:
                doc_msg = json.loads(await asyncio.wait_for(browser_ws.recv(), 5))
                assert doc_msg["type"] == "doc"
                assert "升级改造" in doc_msg["text"]

                await browser_ws.send(json.dumps(
                    {"type": "utterance", "speaker": "专家A", "text": '把"升级改造"改成"提质升级"'}
                ))
                hit, _ = await recv_until(
                    browser_ws,
                    lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok",
                )
                assert "已修改" in hit["item"]["text"]

            # 编辑链路确实经过了 word-agent
            assert "office_find" in received_tools
            assert "office_edit" in received_tools
            assert "office_save" in received_tools
            assert "提质升级" in mock.get_document_text()

            responder.cancel()
    finally:
        server.stop()


# ============================================================================
# WordAgentTransport：离线队列
# ============================================================================


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)

    async def close(self) -> None:
        pass


# ============================================================================
# 小模型语义规范化：假 OpenAI 端点全链路
# ============================================================================


class _FakeLlmHandler:
    """最小 OpenAI 兼容端点：probe 返回模型列表，chat 按发言内容返回结构化 JSON。"""

    def make_server(self) -> "HTTPServer":
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # /v1/models 探测
                self._json({"data": [{"id": "fake-qwen"}]})

            def do_POST(self):  # /v1/chat/completions
                length = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(length))
                text = json.loads(body["messages"][-1]["content"])["text"]
                if "升级改造" in text:
                    out = {
                        "type": "proposal",
                        "normalized_text": '把"升级改造"改成"提质升级"',
                        "operation": "replace",
                        "old_text": "升级改造",
                        "new_text": "提质升级",
                        "target": "升级改造",
                        "confidence": 0.9,
                    }
                else:
                    out = {
                        "type": "agreement", "normalized_text": "同意",
                        "operation": None, "old_text": None, "new_text": None,
                        "target": None, "confidence": 0.9,
                    }
                self._json({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

            def _json(self, obj):
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


async def test_llm_normalization_full_flow(tmp_path):
    """噪声发言 → 小模型 HTTP 端点标准化 → 文档正确修改，前端可见标准化结果。"""
    llm_server = _FakeLlmHandler().make_server()
    llm_port = llm_server.server_address[1]

    settings = make_settings(tmp_path)
    settings["llm_disable"] = False
    settings["llm_endpoint"] = f"http://127.0.0.1:{llm_port}/v1"
    settings["llm_model"] = "fake-qwen"

    server = RunningServer(settings)
    try:
        async with websockets.connect(f"{server.ws}/ws") as ws:
            await ws.recv()  # doc
            state = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert state["classifier"].startswith("llm"), state

            await ws.send(json.dumps({
                "type": "utterance", "speaker": "专家A",
                "text": "呃……把那个，升级改造，嗯，改成提质升级吧",
            }))

            hit, messages = await recv_until(
                ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok"
            )
            assert "已修改" in hit["item"]["text"]

            # 分类反馈中应看到小模型标签与标准化文本
            classify_feeds = [
                m["item"]["text"] for m in messages
                if m.get("type") == "feed" and m["item"]["kind"] == "classify"
            ]
            assert any("小模型分类" in t for t in classify_feeds), classify_feeds
            assert any("标准化" in t for t in classify_feeds), classify_feeds

        data = await wait_http_ok(f"{server.http}/api/doc")
        assert "提质升级" in data["text"]
        assert "升级改造" not in data["text"]
    finally:
        server.stop()
        llm_server.shutdown()


async def test_transport_offline_queue_and_replay():
    """断线时编辑入队 → agent 重连后按序补发（评审现场断网不丢决议）。"""
    transport = WordAgentTransport(timeout=1.0)

    # 离线：编辑类指令入队，读类指令直接失败
    resp = await transport.call(DshOfficeRequest(tool="office_edit", params={"oldText": "a", "newText": "b"}))
    assert resp.success is False
    assert "queued" in (resp.error or "")

    resp = await transport.call(DshOfficeRequest(tool="office_read", params={}))
    assert resp.success is False
    assert "offline" in (resp.error or "")

    # 重连：队列补发（attach 不 await 响应，补发在后台任务中完成）
    fake_ws = _FakeWs()
    await transport.attach(fake_ws)
    await asyncio.sleep(0.05)
    assert len(fake_ws.sent) == 1
    assert fake_ws.sent[0]["tool"] == "office_edit"

    transport.handle_response({"id": fake_ws.sent[0]["id"], "success": True})


async def test_transport_roundtrip():
    """在线时请求-响应正常配对。"""
    transport = WordAgentTransport(timeout=1.0)
    fake_ws = _FakeWs()
    await transport.attach(fake_ws)

    call_task = asyncio.create_task(
        transport.call(DshOfficeRequest(tool="office_read", params={"format": "plain"}))
    )
    await asyncio.sleep(0.05)
    assert fake_ws.sent[0]["tool"] == "office_read"
    transport.handle_response({"id": fake_ws.sent[0]["id"], "success": True, "data": {"text": "hello"}})
    resp = await asyncio.wait_for(call_task, 2)
    assert resp.success is True
    assert resp.data == {"text": "hello"}
