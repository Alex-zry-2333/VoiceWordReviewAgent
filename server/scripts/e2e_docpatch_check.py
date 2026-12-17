"""R1 现场验证：两轮小修改（含确认应答与手动执行），观察推送类型。"""
import asyncio
import json

import websockets


async def collect(ws, seconds, bag):
    end = asyncio.get_event_loop().time() + seconds
    while asyncio.get_event_loop().time() < end:
        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - asyncio.get_event_loop().time()))
        except asyncio.TimeoutError:
            break
        bag.append(json.loads(msg))


async def edit_flow(ws, old, new, label):
    bag: list[dict] = []
    await ws.send(json.dumps({"type": "utterance", "speaker": "专家A", "text": f'把"{old}"改成"{new}"'}))
    await collect(ws, 2.0, bag)
    await ws.send(json.dumps({"type": "utterance", "speaker": "专家B", "text": "同意"}))
    await collect(ws, 1.5, bag)
    await ws.send(json.dumps({"type": "utterance", "speaker": "组长", "text": "就按这个意见修改"}))
    await collect(ws, 2.5, bag)

    # 应答高风险确认
    for m in list(bag):
        if m.get("type") == "confirm":
            await ws.send(json.dumps({"type": "confirm", "cid": m.get("cid"), "yes": True}))
            await collect(ws, 2.0, bag)

    # 找待执行决议并执行
    decisions = []
    for m in bag:
        if m.get("type") == "state":
            decisions = m.get("decisions") or decisions
    for d in decisions:
        if d.get("status") in ("PENDING", "CONFIRMED", "pending", "confirmed"):
            await ws.send(json.dumps({"type": "execute", "decisionId": d["id"]}))
            await collect(ws, 2.5, bag)
            break

    types = [m.get("type") for m in bag]
    feeds = [f"{m.get('who')}: {m.get('text', '')[:40]}" for m in bag if m.get("type") == "feed"]
    print(f"[{label}] 消息类型: {types}")
    print(f"[{label}] feed: {feeds}")
    doc_types = [t for t in types if t in ("doc", "docPatch")]
    print(f"[{label}] 文档推送: {doc_types}\n")
    return doc_types


async def main():
    async with websockets.connect("ws://localhost:7100/ws") as ws:
        bag: list[dict] = []
        await collect(ws, 2.5, bag)
        print("[snapshot] 消息类型:", [m.get("type") for m in bag], "\n")

        r1 = await edit_flow(ws, "国际领先水平", "满足任务书要求", "第1轮")
        r2 = await edit_flow(ws, "优秀", "良好", "第2轮")

    ok = "docPatch" in r1 and "docPatch" in r2
    print("结果:", "PASS — 两轮均为增量推送 docPatch" if ok else f"需检查 — r1={r1} r2={r2}")


asyncio.run(main())
