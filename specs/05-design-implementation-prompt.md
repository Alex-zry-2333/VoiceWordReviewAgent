# 设计稿功能补全实施提示词

> 任务：按照 Kimi Design 设计稿（`.kimi-design/1a255ca8-d392-86cb-8000-0eb24d398261_voice-word-review.kui`，10 个画框）完善 VoiceWordReviewAgent 的功能，补齐前端缺失的页面/状态与 B 端（FastAPI 后端）之间的交互逻辑和接口。
> 设计 Token、布局、文案一律以 KUI 为准；业务行为以现有 `server/app/` 代码为准；不引入新的前端框架，保持「FastAPI + 单页静态 HTML」架构。

## 一、现状盘点（已确认）

**后端已有能力**（`server/app/`）
- 通道：WS `/ws`（浏览器）、WS `/ws/word-agent`；REST `/api/state` `/api/doc` `/api/mode` `/api/audit` `/api/meeting/start|end` `/api/export`
- `MeetingCoordinator`：提案/同意/异议/裁决/朗读指令/打断的全状态机；审计事件流（24 种 eventType）
- `DocumentReader`：朗读状态机（idle/reading/paused/interrupted/stopped）+ ReadPosition（段落/进度/断点）
- `RemoteTtsEngine`：经 WS 推文本给浏览器发声，`tts-done` 回执
- 数据模型：Topic（utteranceChain）、Decision（executionStatus/executionResult）、Speaker、MeetingConfig（confidenceThreshold 等）
- 导出：会议纪要 md（任何模式）、定稿/留痕 docx（agent 在线时）

**前端已有能力**（`server/static/index.html`，已按 screen.main + screen.confirm 实现）
- 主工作台三栏、实时发言流、议题/决议卡片、高风险确认弹窗、设置/审计弹窗、朗读栏（纯客户端）

**缺失（本次要补）**
1. 会前准备页（screen.setup）与会议生命周期衔接
2. 议题详情抽屉（screen.topic）与执行失败处理（screen.failed）
3. 朗读状态与服务端 DocumentReader 打通（screen.reading：断点恢复/放弃）
4. 暂停/恢复监听
5. 审计页（screen.audit：类型/议题/说话人筛选、导出 JSON）
6. 结束会议导出页（screen.export：统计、未解决事项、文件清单）
7. 设置页完整项（语速/音量/打断灵敏度/置信度阈值）持久化到后端
8. 异常状态视图（screen.states：5 类异常 + 恢复操作）
9. 发言卡片增强：关联议题跳转、低置信度未识别样式
10. 会议计时对齐服务端 startedAt；参会人注册 API

## 二、后端接口设计（新增/修改）

### 2.1 会议生命周期与环境

| 接口 | 说明 |
|---|---|
| `GET /api/meeting` | `{status, title, startedAt, mode, docPath, paused}` — 前端计时、暂停态、setup 页判断 |
| `POST /api/meeting/pause` | 暂停监听：`runtime.paused=True`，期间发言丢弃并 feed 提示；广播 state |
| `POST /api/meeting/resume` | 恢复监听 |
| `GET /api/env-check` | `{mic:"client", asr:"client", tts:"client", ai:{engine,ok}, agent:{mode,connected}, doc:{ok,error?}}` — AI 用 classifier.probe 结果；doc 试读 `adapter.get_text()` |
| `POST /api/llm/reprobe` | 重试连接 AI 服务（`classifier.probe()`），返回最新引擎状态；无 classifier 时返回 rule |

启动参数新增 `--setup`：启用时 lifespan 不自动 `rt.start()`，前端先展示会前准备页，点「开始会议」走已有 `POST /api/meeting/start`；默认保持自动开始（兼容旧启动脚本）。

### 2.2 参会人

| 接口 | 说明 |
|---|---|
| `GET /api/speakers` | 参会人列表 `[{id,name,role,utteranceCount}]`（runtime.SPEAKERS 改为实例属性，预填 4 人） |
| `POST /api/speakers` | 注册 `{name, role}` → 加入发言人表；返回完整列表 |

### 2.3 议题详情与失败处理

| 接口 | 说明 |
|---|---|
| `GET /api/topics/{id}` | 议题详情：`{topic, decision?, proposals[], consensus[], progress[]}`。`consensus` 从 utteranceChain + 审计流还原相关发言（谁、角色、类型、时间、内容摘要）；`progress` 按「前置校验→人工确认→Word 执行→回读验证」从审计事件（guard.passed/failed、guard.confirm_requested、edit.executed、edit.verified、edit.failed）推导各步状态与时间 |
| `POST /api/topics/{id}/reopen` | 退回讨论：topic → DISCUSSING，挂起决议 → revoked；写审计、push_state |
| `POST /api/decisions/{id}/retry` | 以当前文档内容重新定位并执行：清掉旧 executionResult，重走 `execute_decision`（guard 仍生效） |
| `POST /api/decisions/{id}/mark-done` | 「已在 Word 中手动修改」：status → completed，写审计（actor=human） |

### 2.4 朗读控制（接通 DocumentReader）

| 接口 | 说明 |
|---|---|
| `GET /api/reader` | `{state, position, paragraphCount, currentParagraph}` |
| `POST /api/reader/start` | `{fromParagraph?: number}` — 从头或指定段开始 |
| `POST /api/reader/pause` / `resume` / `stop` | 暂停 / 从断点恢复（`resume_from(断点段)`）/ 放弃 |

`DocumentReader` 的 `stateChanged` / `progress` 事件在 runtime 中接线，广播 WS：
```json
{"type":"read","state":"reading|paused|interrupted|stopped|idle",
 "position":{"paragraphIndex":0,"overallProgress":0.0},"paragraphCount":12}
```
打断时（coordinator 的 `read.interrupted` 审计事件已存在）feed 提示「朗读已被语音打断，已记住断点：第 N 段」。

### 2.5 设置持久化

| 接口 | 说明 |
|---|---|
| `GET /api/settings` | `{directMode, ttsRate(0.5|1.0|1.5), ttsVolume(0-100), interruptSensitivity(low|mid|high), confidenceThreshold(0.3|0.5|0.7), mode}` |
| `POST /api/settings` | 部分更新；写入 runtime / coordinator.meeting_config / reader._config；广播 `{"type":"settings", ...}` 同步所有客户端 |

### 2.6 导出与审计

| 接口 | 说明 |
|---|---|
| `GET /api/export/summary` | `{stats:{utterances,topics,applied,revoked,failed}, pending:[{id,title,reason}], files:{minutes,final,tracked}, title, startedAt, endedAt}` — pending 来自 FAILED/CONFLICTED 议题 |
| `GET /api/audit/download` | 审计 JSON 文件下载（`Content-Disposition: attachment`），含 seq/timestamp/eventType/relatedId/payload/actor |

### 2.7 WS 协议增量

- 新消息类型：`read`（朗读状态）、`settings`（设置同步）
- feed item 增加可选字段：`topicId`（提案/决议类）、`confidence`（发言）
- state 快照增加：`title`、`startedAt`、`paused`、`reader`、`settings`
- confirm 消息增加 `decisionId`、`topicId`

## 三、前端页面与交互（index.html 单页多视图）

hash 路由：`#/setup` `#/main` `#/export`；审计、设置、异常为覆盖层。

1. **会前准备页**（screen.setup，1440×1024 布局 → 880px 居中列）：文档连接卡（状态 chip + 文件名 + 重新选择→切模式）、环境检查 4 行（麦克风=`navigator.mediaDevices` 探测、语音识别=Web Speech、朗读 TTS=speechSynthesis、AI 服务=`/api/env-check`，实时显示 正常/异常）、会议名称输入（写入 `/api/settings.title`）、参会人列表（`/api/speakers` 角色 chip + 添加参会人）、底部「全部检查通过，可以开始会议」+ 开始会议按钮。仅当 `GET /api/meeting` 返回 `status==="idle"`（--setup 模式）时首屏显示。
2. **议题详情抽屉**（screen.topic）：点议题/决议卡片右滑出 480px 抽屉 — 标题、状态 chip、目标位置、修改前/修改后对比卡、风险框、共识依据（按时间列发言）、执行进度四步条、按钮：确认执行（走 `/api/decisions/{id}/retry` 或 WS execute）、拒绝执行（reopen）、返回继续讨论（关闭）。失败议题（screen.failed）：错误说明卡、预期 vs 文档实际内容对比（executionResult.actualOldText）、三个处理按钮（重新定位执行 `/retry`、已在 Word 中手动修改 `/mark-done`、退回讨论 `/reopen`）。
3. **朗读状态条**（screen.reading）：readbar 接 WS `read` 消息 — 朗读中显示「第 x/n 段」进度；interrupted 显示「已打断 · 已记住断点：第 N 段」+「从断点恢复朗读」「放弃朗读」两按钮（调 `/api/reader/resume|stop`）；「从头朗读」改调 `/api/reader/start`（走服务端 DocumentReader，保留客户端语速/音量参数应用到最后一段 speak）。
4. **暂停/恢复监听**：顶栏按钮调 `/api/meeting/pause|resume`；暂停时 phase pill 变灰「已暂停」，发言输入禁用并提示。
5. **审计页**（screen.audit 覆盖层）：标题栏「哈希链校验通过」说明、导出 JSON 按钮（`/api/audit/download`）、事件类型筛选 chips（发言记录/议题状态变更/决议确认/人工确认/编辑执行/朗读控制，映射 eventType 前缀）、按议题下拉（从 state.topics）、按说话人下拉、时间线列表（时间 + 人性化描述 + payload 详情折叠）。
6. **导出页**（screen.export，`#/export`）：结束会议后自动跳转 — 会议标题与时长、未解决事项警示卡（pending 列表）、六格统计（发言/议题/已应用/已撤销/失败/导出状态）、导出文件卡（定稿 DOCX、含修订痕迹 DOCX、会议纪要 MD、审计 JSON，各自路径与状态）、「返回会议」「完成并关闭会议」按钮。
7. **设置弹窗补全**（screen.settings）：运行模式、低风险修改自动执行（directMode）、朗读语速（0.5/1.0/1.5× 三档滑杆）、朗读音量（0-100）、语音打断灵敏度（低/中/高三档）、识别置信度阈值（0.3/0.5/0.7 三档）、重置文档。全部读写 `/api/settings` 并监听 WS `settings` 同步。
8. **异常状态视图**（screen.states 覆盖层）：聚合 `/api/env-check` + 前端自测为 5 张异常卡 — 麦克风无权限（打开系统设置授权/重新检测）、语音识别服务中断（立即重试/重启识别服务=重建 recognition）、AI 服务不可用·已降级规则（重试连接 AI 服务=`/api/llm/reprobe`）、Word 文档未连接（重新连接=切 agent 模式/刷新）、页面断线重连说明。每张卡：发生了什么/影响/可执行操作。
9. **发言卡片增强**：feed item 带 `topicId` 时显示「关联议题 T-xxx」链接（点击开抽屉）；`confidence < 当前阈值` 的发言渲染为警示卡（?头像、未识别 chip、说明行）。
10. **计时对齐**：顶栏计时器用 state.startedAt 而非页面加载时间。

## 四、约束

- 不改 `src/`（TS 版）与 `word-agent/`；后端改动集中在 `server/app/server.py`、`server/app/runtime.py`，必要时小改 `coordinator.py`/`reader.py`（只加方法不改语义）
- 所有新接口返回 JSON、带错误处理；WS 新消息向后兼容（旧前端忽略未知 type）
- 前端保持单文件、无新依赖；图标沿用现有内联 SVG 集合
- 完成后跑 `server/tests` 全部测试 + 手工浏览器验证三个核心流程：setup→开始会议、发言→议题→抽屉→确认执行、朗读→打断→断点恢复
- 提交信息中文、conventional commits；推送到 origin（gh-proxy 已配置）

## 五、验收清单

- [ ] `GET /api/meeting|env-check|speakers|settings|reader|export/summary` 均可用
- [ ] 议题详情抽屉数据与审计流一致；失败三操作全部生效
- [ ] 朗读 start/pause/resume/stop 与浏览器 TTS 同步，打断后断点正确
- [ ] 暂停监听后发言被丢弃且有提示；恢复后正常
- [ ] 设置在多客户端间同步；置信度阈值影响分类反馈展示
- [ ] 审计页筛选与导出 JSON 可用
- [ ] 导出页统计与文件清单正确；未解决事项列出
- [ ] pytest 全绿；浏览器 1440 视口无布局破损
