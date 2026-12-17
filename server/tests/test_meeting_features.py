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


class FakeBrowser:
    """收集 broadcast 消息的假浏览器连接。"""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_json(self, msg: dict) -> None:
        self.messages.append(msg)


# ── R1：文档增量推送（change-gating + 段落补丁）─────────────────────────────


def test_push_doc_incremental_patch(tmp_path):
    rt = make_runtime(tmp_path)
    browser = FakeBrowser()

    async def scenario():
        rt.add_browser(browser)
        await rt.push_doc()  # 首次全量
        assert browser.messages[-1]["type"] == "doc"

        # 同段落数、只改一段 → 增量补丁
        rt.mock_transport.set_document('第一条 项目名称为"XX系统升级改造项目"。\n第二条 项目总预算为180万元。')
        await rt.push_doc()
        patch = browser.messages[-1]
        assert patch["type"] == "docPatch"
        assert patch["ops"] == [{"index": 1, "text": "第二条 项目总预算为180万元。"}]

        # 无变化 → 不再推送
        count = len(browser.messages)
        await rt.push_doc()
        assert len(browser.messages) == count

        # 段落数变化 → 回退全量
        rt.mock_transport.set_document("第一条。\n第二条。\n第三条新增。")
        await rt.push_doc()
        assert browser.messages[-1]["type"] == "doc"

    asyncio.run(scenario())


# ── R1：外部改动检测（人工手动修改优先，自动执行让路）────────────────────────


def test_external_change_detection_and_resume(tmp_path):
    rt = make_runtime(tmp_path)
    browser = FakeBrowser()

    async def scenario():
        rt.add_browser(browser)
        assert await rt.check_external_change(SAMPLE) is False  # 建立基准
        assert await rt.check_external_change(SAMPLE) is False  # 无变化

        changed = SAMPLE.replace("120万元", "180万元")
        assert await rt.check_external_change(changed) is True
        assert rt.external_hold is True
        assert rt.coordinator.auto_execute_gate() is False
        # 全量重推 + 告警 feed
        assert any(m.get("type") == "doc" for m in browser.messages)
        assert any(
            m.get("type") == "feed" and "手动修改" in m["item"]["text"]
            for m in browser.messages
        )

        await rt.resume_auto_execute()
        assert rt.external_hold is False
        assert rt.coordinator.auto_execute_gate() is True

    asyncio.run(scenario())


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
