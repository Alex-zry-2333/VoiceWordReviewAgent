"""微调小模型效果验证：vwr-classifier 跑 4 个真实评审案例 + 噪声案例。

用法: .venv/Scripts/python.exe datagen/eval_finetuned.py [模型名]
"""
import asyncio
import sys
import time

sys.path.insert(0, "server")

from app.core.coordinator import ClassificationContext
from app.core.llm_classifier import LlmSemanticClassifier
from app.core.models import SpeakerRole, Utterance

DOC = (
    "第二条 本项目预算为120万元，用于系统升级改造。"
    "经评审，专家组建议通过该方案。"
)

CASES = [
    ("专家A", SpeakerRole.EXPERT, '呃那个，把"升级改造"改成"提质升级"'),
    ("专家B", SpeakerRole.EXPERT, "我同意刚才的意见"),
    ("组长", SpeakerRole.CHAIRPERSON, "这条我来定，就按专家A说的改"),
    ("专家C", SpeakerRole.EXPERT, "把第二条里的120万元改成150万元"),
    # 训练集外的泛化案例
    ("专家D", SpeakerRole.EXPERT, "嗯 这个 就是说 预算那一块儿 能不能 改成两百万"),
    ("专家E", SpeakerRole.EXPERT, "今天中午去哪吃"),
]


def make_utt(i, who, role, text):
    return Utterance(
        id=f"u{i}", timestamp="2026-12-08T12:00:00", speakerId=f"s{i}",
        speakerName=who, speakerRole=role, text=text,
    )


async def main():
    model = sys.argv[1] if len(sys.argv) > 1 else "vwr-classifier"
    clf = LlmSemanticClassifier(
        endpoint="http://10.10.1.183:11434/v1", model=model, timeout=120.0,
    )
    ok = await clf.probe()
    print(f"端点探测: {'可用' if ok else '不可用'} (engine={clf.engine_name})")
    if not ok:
        return 1

    ctx = ClassificationContext(
        current_topics=[], recent_utterances=[], speakers={}, document_content=DOC
    )
    for i, (who, role, text) in enumerate(CASES, 1):
        t0 = time.time()
        r = await clf.classify(make_utt(i, who, role, text), ctx)
        dt = time.time() - t0
        print(f"[{who}] {text}")
        print(f"  -> type={r.type.value} engine={r.engine} score={r.classification_score:.2f} 耗时={dt:.1f}s")
        if r.structured_suggestion:
            print(f"  -> 结构化建议: {r.structured_suggestion}")
        if r.normalized_text:
            print(f"  -> 规范化文本: {r.normalized_text}")
    print("\n=== 验证完成 ===")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
