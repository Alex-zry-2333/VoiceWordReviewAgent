"""真实环境冒烟脚本：连本地 7100 服务，走完整评审流程并验证导出。

前置：core 已以 agent 模式启动、word-agent 已接入真实 Word 文档。
用法：python smoke_test.py
"""

import asyncio
import json
import sys

import httpx
import websockets


async def recv_until(ws, predicate, timeout=30):
    async def _loop():
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("type") == "feed":
                item = msg["item"]
                print(f"  [feed:{item['kind']}] {item['who']}: {item['text'][:80]}")
            elif msg.get("type") == "confirm":
                print(f"  [confirm] {msg['reason']} | {msg['oldText']} → {msg['newText']}")
            if predicate(msg):
                return msg

    return await asyncio.wait_for(_loop(), timeout)


async def main() -> int:
    async with websockets.connect("ws://127.0.0.1:7100/ws") as ws:
        snapshot = json.loads(await asyncio.wait_for(ws.recv(), 10))
        assert snapshot["type"] == "doc", snapshot
        assert "升级改造" in snapshot["text"], snapshot["text"][:200]
        print("✓ 快照文档正常（真实 Word 内容）")

        # 1. 低风险：直接执行模式自动共识 + 自动执行
        print("→ 低风险修改：升级改造 → 提质升级")
        await ws.send(json.dumps(
            {"type": "utterance", "speaker": "专家A", "text": '把"升级改造"改成"提质升级"'}
        ))
        await recv_until(ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok")
        print("✓ 低风险修改已执行并保存")

        # 2. 高风险：守卫确认后执行
        print("→ 高风险修改：120万元 → 150万元")
        await ws.send(json.dumps(
            {"type": "utterance", "speaker": "专家A", "text": '把"120万元"改成"150万元"'}
        ))
        confirm = await recv_until(ws, lambda m: m.get("type") == "confirm")
        await ws.send(json.dumps({"type": "confirm", "cid": confirm["cid"], "yes": True}))
        await recv_until(ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "ok")
        print("✓ 高风险修改确认后已执行")

        # 3. CRITICAL：硬拦截
        print("→ CRITICAL 修改：建议通过 → 不建议通过（应被拦截）")
        await ws.send(json.dumps(
            {"type": "utterance", "speaker": "专家A", "text": '把"建议通过"改成"不建议通过"'}
        ))
        await recv_until(ws, lambda m: m.get("type") == "feed" and m["item"]["kind"] == "error")
        print("✓ CRITICAL 已被硬拦截")

    # 4. 验证真实 Word 文档内容
    async with httpx.AsyncClient() as client:
        doc = (await client.get("http://127.0.0.1:7100/api/doc", timeout=10)).json()
    assert "提质升级" in doc["text"] and "150万元" in doc["text"], doc["text"][:300]
    assert "升级改造" not in doc["text"] and "不建议通过" not in doc["text"]
    print("✓ 真实 Word 文档内容正确（经 word-agent 回读）")

    # 5. 结束会议 → 导出三份文件
    async with httpx.AsyncClient() as client:
        result = (await client.post("http://127.0.0.1:7100/api/meeting/end", timeout=30)).json()
    export = result["export"]
    print("  导出:", json.dumps(export, ensure_ascii=False, indent=2))
    assert export.get("minutes"), export
    assert export.get("final"), export
    assert export.get("tracked"), export
    print("✓ 定稿 / 留痕 / 会议纪要 三份文件已导出")

    print("\n=== 冒烟测试全部通过 ===")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
