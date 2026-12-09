"""设计稿补充功能测试：声纹注册 / 文档定位 / 多人重叠发言检测。"""

import asyncio

import pytest

from app.runtime import MeetingRuntime

SAMPLE = '第一条 项目名称为"XX系统升级改造项目"。\n第二条 项目总预算为120万元。'


def make_runtime(tmp_path) -> MeetingRuntime:
    return MeetingRuntime(
        mode="mock",
        store=None,
        output_dir=str(tmp_path),
        direct_mode=True,
        sample_text=SAMPLE,
    )


# ── 声纹注册 ─────────────────────────────────────────────────────────────


def test_voiceprint_enroll_and_revoke(tmp_path):
    rt = make_runtime(tmp_path)

    async def scenario():
        speakers = await rt.enroll_voiceprint("专家A", 3.2)
        expert_a = next(s for s in speakers if s["name"] == "专家A")
        assert expert_a["voiceprint"] is True
        assert expert_a["voiceprintMeta"]["durationSec"] == 3.2
        assert expert_a["voiceprintMeta"]["enrolledAt"]

        speakers = await rt.revoke_voiceprint("专家A")
        expert_a = next(s for s in speakers if s["name"] == "专家A")
        assert expert_a["voiceprint"] is False
        assert expert_a["voiceprintMeta"] is None

    asyncio.run(scenario())


def test_voiceprint_unknown_speaker_raises(tmp_path):
    rt = make_runtime(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(rt.enroll_voiceprint("不存在的人", 3.0))


# ── 文档定位 ─────────────────────────────────────────────────────────────


def test_locate_text_found(tmp_path):
    rt = make_runtime(tmp_path)

    async def scenario():
        await rt.start()
        result = await rt.locate_text("升级改造")
        assert result["found"] is True
        assert result["count"] == 1
        assert result["matches"][0]["paragraph"] == 1  # 段落索引 1 基（与 Word 一致）
        assert result["matches"][0]["offset"] >= 0

    asyncio.run(scenario())


def test_locate_text_not_found(tmp_path):
    rt = make_runtime(tmp_path)

    async def scenario():
        await rt.start()
        result = await rt.locate_text("文档里不存在的话")
        assert result["found"] is False
        result_empty = await rt.locate_text("   ")
        assert result_empty["found"] is False

    asyncio.run(scenario())


# ── 多人重叠发言检测 ──────────────────────────────────────────────────────


def test_overlap_marks_utterance(tmp_path):
    rt = make_runtime(tmp_path)
    rt._detect_overlap("组长")  # 第一条发言，登记时间戳
    assert rt._detect_overlap("专家B") is True  # 时间窗内换人 → 重叠
    utterance = rt.make_utterance("专家B", "抢话的第二句", overlap=True)
    assert utterance.is_overlapping is True
    assert utterance.confidence == pytest.approx(0.42)


def test_same_speaker_not_overlap(tmp_path):
    rt = make_runtime(tmp_path)
    rt._detect_overlap("组长")
    assert rt._detect_overlap("组长") is False  # 同一说话人连续发言不算重叠


def test_beyond_window_not_overlap(tmp_path):
    rt = make_runtime(tmp_path)
    rt.OVERLAP_WINDOW_SEC = 0.0
    rt._detect_overlap("组长")
    assert rt._detect_overlap("专家A") is False


def test_overlap_suppresses_auto_processing(tmp_path):
    rt = make_runtime(tmp_path)

    async def scenario():
        await rt.start()
        # 两位不同说话人在时间窗内相继发言 → 第二条判为重叠，不触发自动处理
        await rt.process_utterance("组长", "我觉得预算问题不大")
        await rt.process_utterance("专家A", '把"升级改造"改成"提质升级"')
        assert rt.coordinator.get_topics() == []

    asyncio.run(scenario())


def test_no_overlap_auto_processing_works(tmp_path):
    rt = make_runtime(tmp_path)

    async def scenario():
        await rt.start()
        await rt.process_utterance("组长", '把"升级改造"改成"提质升级"')
        # 无重叠：直连模式下正常生成议题并自动确认
        assert len(rt.coordinator.get_topics()) == 1

    asyncio.run(scenario())
