"""真实 Ollama 联调：用本地 qwen3.6 模型跑 LlmSemanticClassifier。

用法: .venv/Scripts/python.exe live_ollama_check.py
"""
import asyncio
import sys

sys.path.insert(0, "server")

from app.core.coordinator import ClassificationContext
from app.core.llm_classifier import LlmSemanticClassifier
from app.core.models import SpeakerRole, Utterance

DOC = (
    "第二条 本项目预算为120万元，用于系统升级改造。"
    "经评审，专家组建议通过该方案。"
)


def make_utt(i, who, role, text):
    return Utterance(
        id=f"u{i}",
        timestamp="2026-12-08T12:00:00",
        speakerId=f"s{i}",
        speakerName=who,
        speakerRole=role,
        text=text,
    )


async def main():
    clf = LlmSemanticClassifier(
        endpoint="http://localhost:11434/v1",
        model="qwen3.6:latest",
        timeout=120.0,
    )
    ok = await clf.probe()
    print(f"端点探测: {'可用' if ok else '不可用'} (engine={clf.engine_name})")
    if not ok:
        print("Ollama 端点不可达，退出")
        return 1

    ctx = ClassificationContext(
        current_topics=[], recent_utterances=[], speakers={}, document_content=DOC
    )
    cases = [
        ("专家A", SpeakerRole.EXPERT, '呃那个，把"升级改造"改成"提质升级"'),
        ("专家B", SpeakerRole.EXPERT, "我同意刚才的意见"),
        ("组长", SpeakerRole.CHAIRPERSON, "这条我来定，就按专家A说的改"),
        ("专家C", SpeakerRole.EXPERT, "把第二条里的120万元改成150万元"),
    ]
    for i, (who, role, text) in enumerate(cases, 1):
        r = await clf.classify(make_utt(i, who, role, text), ctx)
        print(f"[{who}] {text}")
        print(
            f"  -> type={r.type.value} engine={r.engine} score={r.classification_score:.2f}"
        )
        if r.structured_suggestion:
            print(f"  -> 结构化建议: {r.structured_suggestion}")
        if r.normalized_text:
            print(f"  -> 规范化文本: {r.normalized_text}")
    print("\n=== Ollama 联调成功 ===")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
