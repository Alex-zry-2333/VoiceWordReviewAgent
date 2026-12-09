# 功能实施清单（设计稿 voice-word-review.kui 落地总结）

> 设计来源：https://www.kimi.com/design/project/1a255ca8-d392-86cb-8000-0eb24d398261?canvasId=voice-word-review.kui
> 设计产物：`.kimi-design/1a255ca8-d392-86cb-8000-0eb24d398261_voice-word-review.kui/`（10 个画框）
> 实施依据：`specs/05-design-implementation-prompt.md`
> 提交：`52f8ffc`（第一轮）、`510d649`（第二轮）· 测试：pytest 88 项全绿

## 一、设计画框 → 实现对照

| 画框 | 实现 | 入口 |
|---|---|---|
| setup · 会前准备 | 文档连接卡、环境检查四项（麦克风/语音识别/TTS/AI 服务）、会议名称、参会人与角色、声纹注册 | `#/setup`，会议未开始时自动进入 |
| main · 主工作台 | 顶栏（会议名/引擎/状态/计时/暂停监听/结束会议）、实时发言流（全部/按议题/按说话人筛选）、文档同步预览、议题与待办面板 | `#/main` |
| reading · 朗读 | 从头朗读 / 断点恢复 / 放弃；朗读中被发言打断自动暂停并记住断点；语速音量滑杆实时作用于浏览器 TTS | 主工作台朗读栏 |
| topic · 议题详情 | 480px 抽屉：状态 chip、修改前后对比、风险框、共识依据、执行进度四步条、异议记录、在 Word 中定位 | 点议题/决议卡片 |
| confirm · 确认弹窗 | 中高风险修改必须人工确认；低风险直连模式免确认自动执行 | WS confirm 推送 |
| failed · 执行失败 | 错误说明、预期 vs 文档实际内容对比、三操作（重新定位执行 / 标记完成 / 退回讨论） | 议题抽屉 FAILED 状态 |
| states · 异常状态 | 四张健康卡（状态/影响/恢复操作）、AI 重连、文档重置 | 设置弹窗 → 打开检查 |
| audit · 审计回放 | 全量事件链（不可改不可删）、类型/议题/说话人筛选、JSON 导出 | 顶栏审计按钮 |
| export · 会议导出 | 统计五项、未解决事项清单、导出文件清单（会议纪要/定稿/修订稿状态） | 结束会议 → `#/export` |
| settings · 设置 | 运行模式、低风险自动执行开关、语速/音量、打断灵敏度、置信度阈值，多客户端 WS 同步 | 顶栏设置按钮 |

## 二、后端接口清单（新增）

| 类别 | 接口 |
|---|---|
| 会议控制 | `GET /api/meeting` · `POST /api/meeting/start\|end\|pause\|resume` |
| 环境检查 | `GET /api/env-check` · `POST /api/llm/reprobe` |
| 参会人 | `GET\|POST /api/speakers` · `POST\|DELETE /api/speakers/{name}/voiceprint` |
| 议题与决议 | `GET /api/topics/{id}` · `POST /api/topics/{id}/reopen` · `POST /api/decisions/{id}/retry\|mark-done` |
| 朗读 | `GET /api/reader` · `POST /api/reader/start\|pause\|resume\|stop` |
| 文档定位 | `POST /api/doc/locate`（mock 内存文档 / word-agent FIND 同一路径） |
| 设置与导出 | `GET\|POST /api/settings` · `GET /api/export/summary` · `GET /api/audit/download` |
| 启动参数 | `--setup`（会前准备流程，会议不自动开始） |

WS 新增消息：`read`（朗读状态）、`doc_locate`（定位结果）、`settings`（设置同步）；发言 feed 携带 `confidence` 与 `overlap`。

## 三、关键交互逻辑

1. **发言 → 修改闭环**：发言 → 规则/小模型分类 → 提案生成议题 → 组长共识确认（直连模式自动）→ 风险分级（低自动执行 / 中高人工确认）→ Word 写入 → 回读验证 → 审计记录。
2. **朗读打断**：朗读期间收到发言 → 自动暂停朗读并广播断点（第 N 段）→ 发言照常进入处理流程 → 朗读栏出现「从断点恢复朗读」（`reader.resume_from`）。
3. **多人重叠发言**：1.5s 时间窗内不同说话人相继发言 → 重叠标记（置信度 0.42，低于 0.7 处理阈值）→ 仅记录不触发自动处理，发言卡片渲染警示行。
4. **声纹注册**：会前页 3 秒麦克风采样 → 登记状态与元信息 → 「声纹已注册」徽标（可撤销）。说明：Web Speech API 无真正声纹识别能力，登记的是采样完成状态，采样数据不出浏览器。
5. **文档定位**：定位目标优先级 = 预览区选中文本 > 当前议题目标；命中预览高亮滚动（真实 Word 由 word-agent 同步高亮）；未命中提供「以当前文档内容重新定位目标」（改用 newText 重试）。

## 四、验证记录

- pytest 88 项全绿（含新增 `test_meeting_features.py` 9 项：声纹/定位/重叠）
- 浏览器端到端实测：setup→开始会议、发言→议题→确认→文档更新、朗读→打断→断点恢复、暂停/恢复监听、审计筛选与导出、设置同步、导出页、定位命中与未命中重试、重叠抑制

## 五、边界与已知限制

- 声纹仅为注册状态登记，不做发言自动归属（浏览器无此能力）
- 重叠检测为时间窗启发式，非声学检测（单麦克风限制）
- 演示模式（mock）使用内置样例文档；真实 Word 模式依赖 word-agent 在线
- 议题状态机在 CONFIRMED 后不接受 edit_success/readback_verified 迁移（审计有告警记录，不影响执行结果）
