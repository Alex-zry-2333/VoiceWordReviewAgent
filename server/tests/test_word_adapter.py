"""Word 适配器单元测试 — 由 tests/word-adapter.test.ts 翻译。"""

from app.core.models import EditOperation, EditOperationType, EditTarget
from app.core.word_adapter import MockOfficeTransport, WordAdapter

SAMPLE_DOC = """项目验收专家意见
专家组听取了项目组的工作汇报，审阅了相关技术资料，经质询和讨论，形成如下意见：
一、项目组完成了任务书规定的研究内容。
二、系统主要技术指标达到国际领先水平。
三、专家组一致认为项目成果优秀。
四、建议进一步开展系统长期运行稳定性验证。"""


def _op(
    type_: EditOperationType,
    old: str,
    new: str | None = None,
    target: EditTarget | None = None,
) -> EditOperation:
    return EditOperation(type=type_, target=target or EditTarget(), old_text=old, new_text=new)


class TestWordAdapter:
    def setup_method(self):
        self.transport = MockOfficeTransport(SAMPLE_DOC)
        self.adapter = WordAdapter(self.transport)

    async def test_connect_and_read_document(self):
        await self.adapter.connect()
        text = await self.adapter.get_text()
        assert "项目验收专家意见" in text
        assert "国际领先水平" in text

    async def test_read_document_structure(self):
        await self.adapter.connect()
        structure = await self.adapter.get_structure()
        assert len(structure.paragraphs) > 3
        assert structure.paragraphs[0].text == "项目验收专家意见"

    async def test_execute_replace_edit(self):
        await self.adapter.connect()

        result = await self.adapter.execute_edit(
            _op(
                EditOperationType.REPLACE,
                "国际领先水平",
                "满足任务书要求",
                EditTarget(search_text="国际领先水平"),
            )
        )

        assert result.success is True

        new_text = await self.adapter.get_text()
        assert "满足任务书要求" in new_text
        assert "国际领先水平" not in new_text

    async def test_verify_edit_correctly(self):
        await self.adapter.connect()

        operation = _op(
            EditOperationType.REPLACE,
            "国际领先水平",
            "满足任务书要求",
            EditTarget(search_text="国际领先水平"),
        )

        await self.adapter.execute_edit(operation)
        verified = await self.adapter.verify_edit(operation)
        assert verified is True

    async def test_fail_edit_for_non_existent_text(self):
        await self.adapter.connect()

        result = await self.adapter.execute_edit(
            _op(EditOperationType.REPLACE, "不存在的文字", "替换")
        )

        assert result.success is False
        assert result.error_code == "TARGET_NOT_FOUND"

    async def test_delete_text(self):
        await self.adapter.connect()

        result = await self.adapter.execute_edit(
            _op(
                EditOperationType.DELETE,
                "国际领先水平",
                target=EditTarget(search_text="国际领先水平"),
            )
        )

        assert result.success is True
        text = await self.adapter.get_text()
        assert "国际领先水平" not in text

    async def test_find_text_occurrences(self):
        await self.adapter.connect()

        matches = await self.adapter.find_text("国际领先水平")
        assert len(matches) == 1
        assert matches[0].paragraph > 0

    async def test_paragraph_targeted_edit_with_validation(self):
        await self.adapter.connect()

        # 段落定位 + 起始文本校验
        result = await self.adapter.execute_edit(
            _op(
                EditOperationType.REPLACE,
                "国际领先水平",
                "满足任务书规定的要求",
                EditTarget(
                    paragraph_index=4,
                    paragraph_start_text="二、系统主要技术指标",
                    search_text="国际领先水平",
                ),
            )
        )

        assert result.success is True
        text = await self.adapter.get_text()
        assert "满足任务书规定的要求" in text

    async def test_reject_paragraph_edit_when_content_changed(self):
        await self.adapter.connect()

        # 段落定位但起始文本不匹配
        result = await self.adapter.execute_edit(
            _op(
                EditOperationType.REPLACE,
                "国际领先水平",
                "替换",
                EditTarget(
                    paragraph_index=4,
                    paragraph_start_text="已被修改的内容",
                    search_text="国际领先水平",
                ),
            )
        )

        assert result.success is False
        assert result.error_code == "TARGET_NOT_FOUND"


class TestMockOfficeTransport:
    async def test_track_all_calls(self):
        transport = MockOfficeTransport("测试文本")
        adapter = WordAdapter(transport)
        await adapter.connect()

        await adapter.execute_edit(
            _op(
                EditOperationType.REPLACE,
                "测试",
                "验证",
                EditTarget(search_text="测试"),
            )
        )

        log = transport.get_call_log()
        assert len(log) > 1
        assert log[0].tool == "office_read"

    def test_set_and_get_document(self):
        transport = MockOfficeTransport()
        transport.set_document("第一段\n第二段\n第三段")
        assert transport.get_document_text() == "第一段\n第二段\n第三段"
