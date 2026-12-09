"""蒸馏数据生成管线：qwen3.5:9b 造语料 → 程序化噪声注入 → qwen3.6 打标。

产出 LLaMA-Factory / Unsloth 通用的 messages 格式 JSONL，
system/user 消息与 server/app/core/llm_classifier.py 运行时完全一致，
保证训练分布 = 推理分布。

用法（项目根目录，.venv 环境）：
    python datagen/pipeline.py --smoke          # 小样验证（每类 1 条）
    python datagen/pipeline.py --per-type 6     # 正式跑批（每文档×每类型 6 条）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

from app.core.llm_classifier import SYSTEM_PROMPT  # noqa: E402
from app.core.models import SpeakerRole  # noqa: E402

# 注意：本机 WSL2 里还有一个损坏的 Ollama 抢占了 localhost:11434，
# 完整模型在 Windows 版 Ollama（0.40.16），走以太网 IP 访问。
ENDPOINT = "http://10.10.1.183:11434/v1"
BASE_URL = "http://10.10.1.183:11434"  # 原生 API（OpenAI 兼容端点不支持 think 参数）
GEN_MODEL = "qwen3.5:9b-4k"   # 造语料：快（4k 上下文派生模型，避免 16GB 缓存）
DEFAULT_LABEL_MODEL = "qwen3.5:9b-4k"  # 打标默认 9B；可用 --label-model qwen3.6:4k 换高质量
OUT_DIR = Path(__file__).parent / "data"

# ── 领域文档（源自公开评审文书范式，已脱敏虚构） ──────────────────────────

DOCS = {
    "气象雷达采购": (
        "第一条 本项目为X波段双偏振天气雷达采购项目，预算为860万元。"
        "第二条 雷达灵敏度应优于-110dBm，径向分辨率不低于75米。"
        "第三条 供货方应在合同签订后180日内完成交付与安装调试。"
        "第四条 整机质保期为验收合格后36个月，质保期内响应时间不超过4小时。"
        "第五条 项目验收标准参照《新一代天气雷达系统技术规范》执行。"
    ),
    "气候可行性论证": (
        "第二条 参证气象站选取为距厂址12公里的国家基准气候站，资料系列长度为30年。"
        "第三条 观测数据经质量控制、插补与均一化订正后满足技术标准规范要求。"
        "第四条 关键工程气象参数采用极值I型分布进行推算，重现期取50年。"
        "第六条 论证结论适用于本项目厂区范围，区域代表性分析见附录B。"
    ),
    "软件系统验收": (
        "第一条 本项目预算为120万元，用于系统升级改造。"
        "第二条 系统应支持并发用户数不少于500个，平均响应时间不超过2秒。"
        "第三条 乙方应在2026年3月底前完成全部功能开发与部署。"
        "第四条 数据迁移须保证零丢失，迁移完成后双轨运行30天。"
        "经评审，专家组建议通过该方案。"
    ),
}

HOTWORDS = ["双偏振", "参证气象站", "均一化订正", "重现期", "双轨运行"]

# 类型分布（权重）
TYPES = [
    ("proposal_replace", 26, "修改建议（替换某段文字）"),
    ("proposal_delete", 8, "修改建议（删除某段文字）"),
    ("proposal_insert", 8, "修改建议（在某处之后插入内容）"),
    ("agreement", 14, "同意/附议他人意见"),
    ("objection", 10, "明确表达反对/不同意（必须含'反对''不行''我不同意''过不了''有异议'等词），不提具体修改方案"),
    ("verdict", 10, "组长裁决拍板：或对条款定稿（'就按X为准''这条定了'），或采纳他人建议（'就按专家A说的改''我拍板，按刚才专家B的意见执行''这条我来定，采纳刚才的建议'）"),
    ("read_aloud", 6, "要求把某条/某段朗读出来（必须含'念''读''朗读'等词）"),
    ("interruption", 5, "打断/叫停他人发言（必须含'等一下''停''先别说''打住'等词，或明显的半句截断）"),
    ("reference", 7, "只指向文档位置，不含修改意图"),
    ("irrelevant", 6, "与评审完全无关的闲聊（吃饭、天气、交通、私人话题等，不得涉及文档条款内容）"),
]

GEN_PROMPT = """你是评审会议语料生成器。基于给定文档，生成 {n} 条{desc}的中文口语发言。

要求：
- 每条 5~40 字，口语化，像真实现场发言
- 涉及文档中具体条款、数字、术语；修改目标必须从文档原文中来
- 发言之间要有差异（措辞、句式、针对的条款都不同）
- 只输出 JSON 数组，例如 ["发言1","发言2"]，不要任何其他内容

文档：
{doc}"""

# ── 噪声注入（模拟 ASR 口语失真，模式参考 AliMeeting/AISHELL-4 真实会议特征） ──

FILLERS = ["呃", "嗯", "那个", "就是说", "然后呢", "这个"]
HOMOPHONES = {"升级": "声级", "预算": "予算", "雷达": "蕾达", "订正": "正定",
              "参证": "参政", "偏振": "偏震", "重现期": "重现其", "质保": "质宝"}


def inject_noise(text: str, utype: str, rng: random.Random) -> str:
    s = text
    if rng.random() < 0.35 and len(s) > 4:  # 句首口头禅
        s = rng.choice(FILLERS) + "，" + s
    if rng.random() < 0.25:  # 句中口头禅
        pos = rng.randint(2, max(3, len(s) - 3))
        s = s[:pos] + "，" + rng.choice(FILLERS) + "，" + s[pos:]
    if rng.random() < 0.15 and len(s) >= 6:  # 字词重复
        pos = rng.randint(1, len(s) - 3)
        frag = s[pos:pos + 2]
        s = s[:pos] + frag + frag + s[pos + 2:]
    if rng.random() < 0.12:  # 同音错字
        for k, v in HOMOPHONES.items():
            if k in s:
                s = s.replace(k, v, 1)
                break
    if rng.random() < 0.5:  # 去标点
        s = s.replace("。", "").replace("，", " ")
    if utype == "interruption" and rng.random() < 0.6 and len(s) > 8:  # 半句截断
        s = s[: rng.randint(max(4, len(s) // 2), int(len(s) * 0.8))] + "——"
    return s.strip()


# ── LLM 调用 ──────────────────────────────────────────────────────────────

async def chat(client: httpx.AsyncClient, model: str, messages: list[dict],
               temperature: float, timeout: float = 180.0, retries: int = 2) -> str:
    """走 Ollama 原生 /api/chat：think=False 关闭思考模式（qwen3.5 会把 4k 上下文全烧在推理上）。"""
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.post(
                f"{BASE_URL}/api/chat",
                json={"model": model, "messages": messages, "think": False,
                      "stream": False,
                      "options": {"temperature": temperature, "num_ctx": 4096}},
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"  [retry {attempt + 1}/{retries}] {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(5)
    raise last_err  # type: ignore[misc]


async def gen_clean(client: httpx.AsyncClient, doc: str, desc: str, n: int) -> list[str]:
    import re
    for _ in range(3):  # 生成不稳定时重试
        raw = await chat(client, GEN_MODEL,
                         [{"role": "user", "content": GEN_PROMPT.format(n=n, desc=desc, doc=doc)}],
                         temperature=0.9)
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if not match:
            continue
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        out = []
        for t in items:
            if isinstance(t, str):
                out.append(t.strip())
            elif isinstance(t, dict):  # 模型有时返回对象，取第一个字符串值
                out.extend(str(v).strip() for v in t.values() if isinstance(v, str))
        out = [t for t in out if len(t) >= 4]
        if out:
            return out
    return []


def build_user_payload(text: str, role: SpeakerRole, doc: str) -> str:
    """与 LlmSemanticClassifier._call_llm 完全一致的用户消息。"""
    return json.dumps({
        "text": text,
        "speaker_role": role.value,
        "hotwords": HOTWORDS,
        "current_topics": [],
        "doc_excerpt": doc[:1500],
    }, ensure_ascii=False)


async def label(client: httpx.AsyncClient, text: str, role: SpeakerRole, doc: str,
                model: str) -> dict | None:
    import re
    raw = await chat(client, model, [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_payload(text, role, doc)},
    ], temperature=0.1)
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        out = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    # 基础校验
    valid_types = {"proposal", "agreement", "objection", "verdict", "read_aloud",
                   "interruption", "reference", "irrelevant", "unknown"}
    if out.get("type") not in valid_types:
        return None
    if out["type"] == "proposal" and out.get("operation") not in ("replace", "delete", "insert"):
        return None
    # 复制一致性：replace/delete 的 old_text 必须能在文档中找到
    if out.get("operation") in ("replace", "delete") and out.get("old_text"):
        if out["old_text"] not in doc:
            return None
    return out


# ── 主流程 ────────────────────────────────────────────────────────────────

async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-type", type=int, default=4, help="每文档×每类型生成的条数")
    ap.add_argument("--label-model", default=DEFAULT_LABEL_MODEL, help="打标模型")
    ap.add_argument("--smoke", action="store_true", help="小样验证模式（每类 1 条）")
    ap.add_argument("--only", default="", help="只生成这些类型（逗号分隔），用于补充少数类")
    ap.add_argument("--append", action="store_true", help="增量模式：合并到已有 train/val 而非覆盖")
    args = ap.parse_args()
    per_type = 1 if args.smoke else args.per_type
    rng = random.Random(42)

    type_filter = set(args.only.split(",")) if args.only else None
    active_types = [t for t in TYPES if type_filter is None or t[0] in type_filter]
    if not active_types:
        print(f"--only 没有匹配任何类型，可选: {[t[0] for t in TYPES]}")
        return 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    samples, dropped = [], 0
    t0 = time.time()

    async with httpx.AsyncClient() as client:
        for doc_name, doc in DOCS.items():
            for utype, weight, desc in active_types:
                target_type = "proposal" if utype.startswith("proposal") else utype
                n = max(1, round(per_type * weight / 10))
                role = SpeakerRole.CHAIRPERSON if utype == "verdict" else SpeakerRole.EXPERT

                utterances = await gen_clean(client, doc, desc, n + 2)
                print(f"  [{doc_name}/{utype}] 生成 {len(utterances)} 条，目标 {n} 条", flush=True)
                kept = 0
                for utt in utterances:
                    if kept >= n:
                        break
                    noisy = inject_noise(utt, utype, rng)
                    out = await label(client, noisy, role, doc, args.label_model)
                    if out is None:
                        dropped += 1
                        print(f"  [丢弃:校验失败] {noisy[:36]}", flush=True)
                        continue
                    if out["type"] != target_type and target_type != "unknown":
                        # 类型与意图不符：仍按打标类型保留（有效样本），但不占目标配额
                        print(f"  [保留:按打标 {out['type']}≠{target_type}] {noisy[:36]}", flush=True)
                    else:
                        kept += 1
                    user_msg = build_user_payload(noisy, role, doc)
                    samples.append({"messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_msg},
                        {"role": "assistant", "content":
                         json.dumps(out, ensure_ascii=False)},
                    ], "meta": {"doc": doc_name, "gen_type": utype,
                                "label_type": out["type"]}})
                    print(f"[{len(samples):4d}] {doc_name}/{utype}: {noisy[:40]}", flush=True)

    rng.shuffle(samples)
    n_val = max(5, int(len(samples) * 0.1))
    val, train = samples[:n_val], samples[n_val:]
    if args.append and (OUT_DIR / "train.jsonl").exists():
        old_train = [json.loads(l) for l in
                     (OUT_DIR / "train.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        old_val = [json.loads(l) for l in
                   (OUT_DIR / "val.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        train, val = old_train + train, old_val + val
        print(f"增量合并: 旧 train={len(old_train)} val={len(old_val)}")
    (OUT_DIR / "train.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in train), encoding="utf-8")
    (OUT_DIR / "val.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in val), encoding="utf-8")

    print(f"\n=== 完成: train={len(train)} val={len(val)} 打标丢弃={dropped} "
          f"耗时={time.time() - t0:.0f}s ===")
    print(f"输出: {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
