# -*- coding: utf-8 -*-
"""对运行中的服务做端到端验证：同条款二次修改（议题复用 → reopened）。"""
import asyncio
import json

import websockets


async def main() -> None:
    async with websockets.connect("ws://localhost:7100/ws") as ws:
        # 吃掉快照消息
        snapshot = []
        try:
            while True:
                snapshot.append(json.loads(await asyncio.wait_for(ws.recv(), 2)))
        except TimeoutError:
            pass

        async def say(speaker: str, text: str, wait: float = 6.0) -> list[dict]:
            await ws.send(json.dumps({"type": "utterance", "speaker": speaker, "text": text}))
            events = []
            try:
                while True:
                    e = json.loads(await asyncio.wait_for(ws.recv(), wait))
                    events.append(e)
                    # 守卫高风险确认：自动点"确认"，模拟真实用户在弹窗上的操作
                    item = e.get("item", {})
                    if e.get("type") == "confirm" or item.get("kind") == "confirm":
                        cid = e.get("cid") or item.get("cid") or e.get("id")
                        if cid:
                            await ws.send(json.dumps({"type": "confirm", "cid": cid, "yes": True}))
            except TimeoutError:
                pass
            return events

        def summarize(events: list[dict], label: str) -> None:
            kinds = [e.get("item", {}).get("kind") or e.get("type") for e in events]
            print(f"[{label}] events={kinds}")
            for e in events:
                item = e.get("item", {})
                if item.get("kind") in ("proposal", "decision", "error", "execute", "guard"):
                    print("   ", item.get("kind"), "|", item.get("who"), "|", str(item.get("text"))[:90])

        # 第一轮：同一条款的第一次修改
        ev1 = await say("专家A", '把第二条里的120万元改成150万元')
        summarize(ev1, "第一轮 120万→150万")

        # 第二轮：同一条款再次修改（复用议题，应触发 reopened 并执行）
        ev2 = await say("专家A", '把第二条里的150万元改成180万元')
        summarize(ev2, "第二轮 150万→180万")

    import urllib.request

    state = json.loads(urllib.request.urlopen("http://localhost:7100/api/state").read())
    doc = json.loads(urllib.request.urlopen("http://localhost:7100/api/doc").read())
    print("topics:", [(t["title"], t["status"]) for t in state["topics"]])
    print("decisions:", len(state["decisions"]))
    print("doc 第二条:", [line for line in doc["text"].splitlines() if "第二条" in line])


asyncio.run(main())
