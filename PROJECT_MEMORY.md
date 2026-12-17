# VoiceWordReviewAgent 项目长期记忆

> 用途：跨会话接续项目背景、已确认决策、实测结论和后续工作。新会话开始时先阅读本文件。
>
> 最近整理：2026-12-17

## 1. 项目目标

VoiceWordReviewAgent 用于真实 Word 文档评审会：持续采集会议语音并转写，识别议题、修改提案、共识与决议，在安全和可追溯的前提下修改真实 Word 文档，最后导出定稿、留痕文档和会议纪要。

项目来源：`git@github.com:Alex-zry-2333/VoiceWordReviewAgent.git`（用户从 Claw 备份恢复；仓库使用 SHA-256 对象格式）。

本地项目根目录：`C:\Users\CJJ_NUC_XY\Documents\Kimi\Workspaces\V-prog\VoiceWordReviewAgent`（2026-12 起；旧路径 `C:\Users\97852\Documents\ALex的黑曜石\VoiceWordReviewAgent` 已弃用）

## 2. 用户已确认的技术方向

1. 后端改用 **Python**，不采用 Go，不继续沿用旧 Node 服务做新功能开发。
2. 保留现有前端交互思路，主要语音识别能力继续使用 **Edge 浏览器**。
3. 使用 **Docker Compose** 部署；使用 **Redis** 保存会议过程中的发言流、议题、决议、审计和状态，方便恢复与修改，会后落盘到文件。
4. Word COM 无法在 Linux 容器内直接驱动桌面 Word，因此采用 **Windows 宿主机 word-agent**：Python + pywin32，出站连接核心服务，操作真实 Microsoft Word。
5. 界面应简洁、功能导向，不单纯堆美化。重点突出：当前议题、待确认决议、识别文本及置信度、修改前后差异、文档定位和会议状态。
6. 真实 Word 文档可能有 **60 多页**，必须支持大文档，不能沿用当前小文档全文加载方式。
7. 必须专门处理语音识别失真和准确性问题，不能把识别文本直接等同于可执行的修改命令。

## 3. 目标架构

- `core`：Python + FastAPI，负责会议状态机、提案/决议、编辑守卫、审计和 API。
- 前端：保留浏览器交互，实时通道迁移到 WebSocket，支持整场会议持续记录。
- `Redis`：会议热状态、发言事件、议题、决议、审计、恢复所需数据。
- `word-agent`：运行在 Windows 宿主机，Python + pywin32，通过 Word COM 读取、定位、修改、保存和撤销真实文档；出站连接 core。
- `Docker Compose`：编排 core、Redis 等服务；word-agent 不放进 Linux 容器。
- 会后输出：定稿 docx、保留修订/留痕 docx、会议纪要 Markdown 等。

详细方案见 `specs/04-python-refactor-architecture.md`。

## 4. 大文档设计约束

真实文档可能超过 60 页，必须做到：

- 分页或分段加载，避免在界面一次性渲染全文。
- 建立文档结构缓存，保存标题、章节、条款、段落标识和位置映射。
- 按段落或范围检索，支持从“第二条”“第二章节”等语音引用定位目标。
- 编辑只读取必要上下文，不要每条发言都读取整篇文档。
- 修改后做局部回读验证，展示修改前后差异。
- 文档外部发生变化时进行增量刷新，并处理缓存失效。
- 避免大文档全文频繁序列化、传输和复制，降低延迟与误改风险。

## 5. 语音识别准确性要求

- Edge 浏览器识别为主；FunASR / Whisper 离线方案保留为备选。
- 支持专业热词、项目术语表、章节名称和条款编号的识别纠偏。
- 管理发言人及角色，保留“谁说了什么”的会议记录。
- 展示识别置信度；低置信度内容禁止自动执行修改。
- 对关键数字、金额、日期、比例和否定词进行重点复核，必要时逐字确认。
- 对含糊指令提供二次确认，例如目标条款不明确、替换文本不完整或存在多个匹配项。
- 可保留原始音频与识别文本的对应关系，便于追溯和纠错；具体保留策略需考虑隐私与存储。
- TTS 朗读期间隔离回声，避免系统把自己的朗读识别成新指令。
- 整场会议应持续聆听和记录，不能要求用户每说一句就点击一次话筒。

## 6. 当前实现与已验证能力

原项目为 TypeScript v0.1.0，已有议题状态机、提案/决议、编辑守卫、Word 适配器和朗读器。

已增加的演示能力：

- `demo/`：交互 CLI、剧本演示、真实文件传输、TTS、Word COM 桥接、Web 服务及前端。
- `demo/word-bridge.ps1`、`demo/word-com-transport.mjs`：常驻 PowerShell + Base64 JSON 行协议，驱动真实 Word，支持读、查、替换、删除、插入、保存、撤销和修订模式。
- `demo/asr-listen.ps1`：单次 Windows zh-CN 语音识别。
- `demo/asr-continuous.ps1`：持续识别实验脚本。
- `demo/web-server.mjs`、`demo/public/index.html`：三栏会议界面，当前为 SSE + REST，不是 WebSocket。
- `启动交互界面.bat`：默认 7100 端口。
- `README.md`：包含使用说明。

已验证：

- 本机 Word 版本 16.0；COM 读、改、保存、撤销均成功。
- 本机有 zh-CN 和 en-US 的 Microsoft Speech Recognizer 8.0；单次识别曾把环境音识别成“行”，只能证明麦克风与识别链路可用，不能证明识别准确率。
- 原 63 个单元测试在分类器修复后全部通过；`npm run build` 成功。
- API 实测：LOW 提案 → 共识 → 执行 → 真实 Word 修改成功；HIGH 金额修改 → 守卫确认 → 执行成功。
- 带修订的 `w:ins` / `w:del` 能保存到 docx。
- 持续聆听启动/停止端点曾成功，但持续识别的真实语音全流程尚未完成验证。

## 7. 已修复的规则分类问题

`src/meeting/coordinator.ts` 中规则分类器已调整：

- “把第二条改成第二章节”同时含条款引用和修改动词，原先被误判为 REFERENCE；现在带明确目标的修改指令优先判为 PROPOSAL。
- 无明确目标但含修改动词时，在关键词循环后再判 PROPOSAL。
- “同意，可以这么改”“不同意这样改”仍走 AGREEMENT / OBJECTION。
- 修复后 63 个测试全部通过。

Web 演示新增了 `directMode`（默认开启）和 `editMode:'auto'`：提案后自动注入组长“同意”以达成共识并执行。HIGH 仍需人工确认，CRITICAL 当前被硬拦截。

注意：这只是临时演示逻辑。Python 版必须把“自动确认”设计为明确、可配置的策略，不能隐式伪装成真人同意。

持续聆听期间通过 `ttsSpeaking` 丢弃 ASR 结果，避免 TTS 回声自触发。

## 8. 已知问题与安全注意事项

- 最后一次 7100 服务任务已被终止，不应假定服务仍在运行。
- 曾残留多个 WINWORD 进程。不要盲杀所有 Word；先枚举文档，只关闭名称含“评审”的测试文档，并避免影响用户其他文档。
- `demo/实测-评审文档.docx` 曾因孤儿 Word / EBUSY 流程被写成 13 个空段落，这是已确认的损坏状态。
- `demo/评审样例.docx` 和 `demo/sample-doc.txt` 完好，可从样例恢复测试文档。
- 已在桥接 `replace_all` 和 Web `/api/reset` 增加“空文本拒绝”保护，但加保护后没有重新做端到端验证。
- README 称 CRITICAL 可“逐字确认”，但现有代码在守卫 `passed:false` 后直接失败，走不到人工确认。Python 迁移时必须明确采用“硬拦截”还是“逐字确认后可执行”；未经用户确认不要擅自改变安全策略。

## 9. Python 迁移顺序

按 `specs/04-python-refactor-architecture.md` 分阶段实施：

1. **P1：核心模块迁移**。用 Python 重建会议核心逻辑，以 pytest 等价覆盖并通过现有 63 个测试。
2. **P2：实时通道**。实现 WebSocket，承载持续识别、发言事件、议题/决议和文档差异更新。
3. **P3：Windows word-agent**。实现真实 Word 操作、大文档定位与离线队列。
4. **P4：Redis 与恢复**。会议过程双写、持久化、崩溃恢复和会后落盘。
5. **P5：部署与交付**。Docker Compose、定稿/留痕 docx 和会议纪要导出。

**P1 已完成（2026-12-08）**：`server/` 下建立 Python 3.12 工程，63 个 pytest 用例全部通过。

- 结构：`server/app/core/`（models / state_machine / decision / guard / word_adapter / reader / coordinator / events），`server/tests/`（5 个测试文件，与 TS 一一对应）。
- 虚拟环境在 `server/.venv/`（已 gitignore），运行测试：`cd server && ./.venv/Scripts/python.exe -m pytest -q`。
- 数据模型用 pydantic v2，字段 snake_case + camelCase alias，`model_dump(by_alias=True)` 与 TS 版 JSON 完全一致（供 P2 WebSocket 使用）。
- 安全策略保持不变：CRITICAL 仍为硬拦截（EditGuard `passed=false`），未改成"逐字确认后可执行"；分歧仍待用户决定。
- 移植时的有意适配（语义等价，非逐行）：
  - MockOfficeTransport 用 `str.replace(old, new, 1)` 对齐 JS `String.replace` 只替换首个匹配。
  - 守卫频率限制用 60 秒时间戳列表替代 TS 的 setTimeout 衰减。
  - 朗读后台任务用 `asyncio.create_task` + `await asyncio.sleep(0)` 对齐 TS 微任务推进语义（保证打断测试在 `process_utterance` 返回后即看到 READING 状态）。
  - `request_human_confirm` 用 Future + `loop.call_later(30)`，监听者通过事件载荷里的 `resolve(bool)` 应答，无人响应 30 秒默认拒绝。
- 已保留 TS 原有行为（包括 quirks）：协调器守卫审计始终记 `guard.passed`；决议执行成功时议题转换 `edit_success` 因缺少 `execution_started` 前置会静默失败（议题停留 CONFIRMED）——TS 同样如此，未"修复"。

**P2–P5 已完成（2026-12-08），冒烟全绿**：

- **P2 通道**：`server/app/server.py`（FastAPI，WS `/ws` 浏览器通道 + WS `/ws/word-agent` agent 通道 + REST `/api/state|audit|doc|meeting/*|export`）；`server/app/runtime.py`（装配/广播/发言人表/直接执行模式/导出）；`server/static/index.html`（WS 版三栏界面，Edge Web Speech 持续聆听 + speechSynthesis TTS + 确认弹窗 + 断线重连）；`server/app/remote_tts.py`、`server/app/word_agent_transport.py`。
- **P3 word-agent**：`word-agent/agent.py`（pywin32，出站 WS + 10s 心跳 + 指数退避重连；实现 read/find/edit/delete/insert/save/undo/set_revisions/replace_all/office_export；COM 调用走 `asyncio.to_thread` 避免堵心跳）。
- **P4 持久化**：`server/app/persistence.py`（Redis Hash/Stream/List 双写 + 崩溃恢复入口 + agent 离线队列；未设 REDIS_URL 自动降级 JSON 文件到 output/）。协调器新增 `audit_sink` 钩子外发审计。
- **P5 交付**：`server/Dockerfile`、`docker-compose.yml`（core+redis，AOF，healthcheck）、`server/app/export.py`（会议纪要 md + 经 agent 导出定稿/留痕 docx base64）。
- **关键坑（已修）**：WS 单连接上任何"等响应"的操作都不能串行 await——浏览器消息一律 `create_task`（否则守卫确认等不到同连接的应答）；agent attach 补发和接入后初始化也必须放后台任务，因为响应只能由接收循环读取。
- **测试**：`server/tests/test_server_e2e.py` 7 个端到端用例（真实 uvicorn + WS 客户端 + 假 agent），总计 **70 个测试全绿**。
- **真实冒烟已验证**（7100 端口 + word-agent + 真实 Word）：低风险直接执行、高风险金额确认后执行、CRITICAL 硬拦截、回读验证、定稿 docx（无修订痕迹）/留痕 docx（w:ins=2 w:del=2）/会议纪要 md 三份导出全部正确。冒烟脚本 `server/smoke_test.py` 可复用。
- **启动方式（2026-12-09 起）**：根目录 **`启动评审服务.vbs` 为唯一入口**——无黑框后台拉起全部服务（core + word-agent 静默随行）并自动打开浏览器；`停止评审服务.vbs` 一键停止；`scripts/run-server-hidden.bat` 是底层隐藏窗口脚本。界面头部按钮热切换演示/真实 Word（`POST /api/mode`，无需重启）。旧 `启动Python评审服务-*.bat` 保留但已被取代。
- **VBS 编码坑（2026-12-17 已踩）**：WSH 只认 ANSI(GBK) 或 UTF-16 BOM，**绝不认 UTF-8 BOM**（报 800A0408 第 1 行第 1 字符无效字符）——VBS 必须保存为 GBK 无 BOM，GitHub 网页显示乱码属正常、不要为显示效果改编码。
- **端口占用坑（2026-12-17 已踩）**：run-server-hidden.bat 有"7100 已监听则跳过"逻辑，若旧服务残留（曾发现 12-08 的 mock+qwen2.5:3b 进程残留 9 天），双击启动会静默接上旧实例。排障先看 `/api/state` 的 classifier/mode 与进程创建时间，不对就用停止脚本清干净再启。
- **遗留**：持续语音真实会议全流程未验证（浏览器 Web Speech 链路已就绪）；大文档（60+ 页）分段加载未实现（当前仍全文推送 doc 面板）；Redis 实际部署未测（降级文件模式已测）；CRITICAL 硬拦截 vs 逐字确认的策略分歧仍待用户决定。

**小模型语义规范化层（2026-12-08，用户反馈驱动）**：

- 背景：用户实测发现语音输入有停顿/口头禅/含糊，规则分类器字面匹配失真。新增 `server/app/core/llm_classifier.py`：ASR 原文 → 小模型（OpenAI 兼容端点）→ 标准化意图结构（type/normalized_text/operation/old_text/new_text/target/confidence）→ 原有议题/守卫/执行管线。
- 设计要点：LLM 只做理解与标准化，风险判定仍由守卫硬规则把关；失败/超时/非法 JSON 自动回退规则分类；连续失败 3 次熔断 60 秒；`old_text` 必须从文档摘录原样摘取（防编造），模型没把握给 null 时回退引号模式解析标准化文本。
- 接线：`ClassifiedUtterance` 新增 normalized_text/structured_suggestion/engine；coordinator `_parse_suggestion` 优先用结构化意图；审计与分类 feed 带引擎标签与标准化文本；前端标题栏显示当前语义引擎（🧠 小模型 / 📏 规则）。
- 配置：`--llm-endpoint`（默认 `http://localhost:11434/v1`）/`--llm-model`（默认 `qwen2.5:3b`）/`--llm-api-key`/`--llm-disable`，对应环境变量 LLM_ENDPOINT 等。可用任意 OpenAI 兼容端点（Ollama/LM Studio/vLLM/云端）。
- 本机 Ollama 已安装（2026-12-09 起），**生产模型为自微调 `vwr-classifier`**（见下节"微调小模型"）。`安装本地语义模型.bat` 的 qwen2.5:3b 方案已被取代。未安装/模型缺失时服务自动回退规则分类，不影响使用。
- 测试：新增 9 个用例（噪声结构化、口头禅清洗、JSON 容错、回退、熔断、协调器集成、假 HTTP 端点全链路），总计 **79 个测试全绿**。真实 Ollama 模型上的识别质量尚未实测。

**微调小模型 vwr-classifier（2026-12-09 完成，生产在用）**：

- **Ollama 环境（关键坑）**：本机有两个 Ollama 实例——WSL2 里一个**损坏的 0.30.8** 抢占 `localhost:11434`（缺 llama-server，除 qwen3.6 外全部 500）；**必须用 Windows 版 0.40.16：`http://10.10.1.183:11434`**，CLI 用 `OLLAMA_HOST=10.10.1.183:11434` + Windows 版 ollama.exe。
- **上下文坑**：qwen3.5 默认 262144 上下文会让 Ollama 分配 16GB 缓存、慢 10 倍，已派生 4096 版 `qwen3.5:9b-4k` / `qwen3.6:4k`（Modelfile 在 `training/ollama/`）。qwen3.5 是思考模型，OpenAI 兼容端点不认 `think:false` 会烧光上下文返回空，**必须走原生 `/api/chat` + `"think": false`**（datagen/pipeline.py 的 chat() 已实现）。
- **数据（`datagen/`）**：qwen3.5:9b-4k 生成 + 自动打标 + 质量校验（JSON 合法、proposal 必有 operation、old_text 必须是文档子串）；`--only/--append` 可定向补少数类。v3 数据集 437 train / 46 val：proposal 220、agreement 62、objection 35、irrelevant 33、verdict 31、read_aloud 27、reference 23、**interruption 仅 6（最弱，出问题先补它）**。
- **训练（WSL2 + RTX 3060 12GB）**：uv venv `~/train-venv`（torch 2.7.1+cu126 / unsloth / trl 1.15.0 / gguf），基座 `~/models/Qwen3-1.7B`，脚本 `training/train_unsloth.py`（TRL 1.15.0 签名：SFTConfig 用 max_length/warmup_steps，SFTTrainer 用 processing_class）。437×3 epochs ≈ 7 分钟。
- **导出坑**：Unsloth 转完 Q4_K_M 后会清理 BF16 中间产物，需要 BF16 时用 `~/llama.cpp/convert_hf_to_gguf.py ~/vwr-out/gguf --outtype bf16` 手动补转。
- **核心结论**：**Q4_K_M 量化会稳定误判边界样本**（"中午去哪吃"→reference），同权重 BF16 全部正确——**生产用 BF16**（4.1GB，0.7–1.4s/条，首条冷启动约 3s）。
- **版本史**：v1（126 条 F16）verdict 错 → v2（363 条 Q4）verdict 仍错、irrelevant 回退 → **v3（437 条 BF16）6 案例全对 = 生产**。评估：`python datagen/eval_finetuned.py vwr-classifier`。
- 部署：GGUF 在本地 `models/`（已 gitignore，4GB/1.2GB 不入库）；`training/ollama/Modelfile.vwr` FROM 指向 v3-bf16，`ollama create vwr-classifier` 即可重建。启动器 bat 参数：`--llm-endpoint http://10.10.1.183:11434/v1 --llm-model vwr-classifier`。

**GitHub 推送（2026-12-17）**：

- 提交 `d77769e`（datagen/training/docs/VBS 启动器/README 更新，18 文件）已推送，本地与远端同步。
- **网络反转**：GitHub HTTPS/API 直连已通（2s 内），但 **SSH（22 与 ssh.github.com:443）被拦**——此前记录的"SSH 推送正常"已不适用，当前只能走 HTTPS；gh-proxy.com 仍可用于 fetch。
- 认证：无存储凭证、GCM 弹窗在非交互环境挂起；本次用一次性 fine-grained PAT 推送（未持久化），下次推送需用户重新提供或手动推。

**议题二次修改修复 + 文档选择功能（2026-12-17）**：

- **"关联议题后不能再次修改"根因**：议题闭环（含 CONFIRMED 滞留 quirk）后无回到 DISCUSSING 的转换，复用议题时同意/裁决全部落空。修复：`state_machine.py` 新增 `reopened` 转换（CONFIRMED/EXECUTING/APPLIED/VERIFIED/REVOKED/FAILED → DISCUSSING），`_handle_proposal` 复用非活跃议题时触发；`_find_related_topic` 改双向包含匹配（模型 target "第二条预算金额" 能命中标题"第二条"）。回归测试 `test_reproposal_on_applied_topic_reopens_discussion`。
- **文档选择/创建**：`POST /api/doc/open`（filename+content[base64?] 或 path），支持 .docx（python-docx 提取）/.md/.txt；agent 模式下 md/txt 自动转 .docx（`_markdown_to_docx`）再让 word-agent 打开；`MeetingRuntime.open_document` 会更新 `_sample_text`（重置恢复为新文档）并写入 `settings["doc"]`（模式热切换保留）。前端文档面板加「打开文档/新建文档」按钮与 Markdown 新建弹窗。
- **环境**：.venv 已装 pywin32（word-agent 真实 Word 模式修复）与 python-docx；server/requirements.txt 已加 python-docx。
- **借鉴 Freefall（Skydive 开源平替）的迭代路线**：仓库克隆在 `../references/freefall`（项目外，MIT）。R1 push_doc 段落级增量推送 + Word 外部改动检测让路；R2 高频指令（同意/朗读/打断）规则先行跳过模型；R3 评审服务 MCP 化；R4（v4 模型）行式命令输出 + 增量解析。可移植模块：`brain/stream_guard.py`（流式去重）、`commands.py`（解析容错）、`safety/gate.py`（离线兜底）。
- **R1 已完成（2026-12-17，95 测试全绿 + 现场验证 docPatch）**：`runtime.push_doc` 段落 diff——首/段落数变→全量 `doc`，少量变化（≤max(4, 段落数//3)）→`docPatch {ops:[{index,text}]}`，无变化不推；`_last_doc_paragraphs` 为基线（reset/open_document 置 None）。外部改动检测：agent 模式 3s 轮询（`_start_external_watch`），检测到与基线不一致→置 `external_hold=True`、全量重推、feed 告警，`coordinator.auto_execute_gate`（返回 False 时本轮决议转 awaitingExecution 人工分支）；内部修改 5s 宽限（`_last_internal_edit_at`）。前端 WS 加 `docPatch` 分支（按行替换），文档面板加红边「恢复自动执行」按钮（`resume-auto` WS 消息→`resume_auto_execute`）。`state_snapshot` 加 `externalHold`。模式切换/lifespan 关闭时调 `runtime.stop()` 取消 watch task。验证脚本 `server/scripts/e2e_docpatch_check.py`。
- **R2 已完成（2026-12-17，102 测试全绿 + 现场实测 0.00s vs 3.98s）**：`LlmSemanticClassifier._fast_path` 高频短指令快速通道（借鉴 Freefall instant.py）——`classify()` 入口先走规则：≤20 字、组长裁决锚定模式（复用 RuleBasedClassifier 的 VERDICT 关键词用 `.match` 锚定，**顺带修复了规则分类器把"就按这个意见修改"吞成 proposal 的 quirk**）、其余委托规则分类器但只接受 `_FAST_TYPES`（AGREEMENT/OBJECTION/INTERRUPTION/READ_ALOUD）且 score≥0.8 的结果；**含修改动词（`_EDIT_HINT`）的句子一律放行给模型**，提案绝不快进。命中返回 `engine="rule-fast"`、score 0.9；runtime feed 标签显示"快速规则分类"。注意：test_failure_falls_back_to_rules / test_circuit_breaker 已改用非快速通道发言（长句），否则 LLM 桩不会被调用。

## 10. 新会话首要任务

1. 阅读本文件和 `specs/04-python-refactor-architecture.md`。
2. 检查项目当前文件与 Git 状态，确认是否有用户新改动。
3. P1–P5 已全部完成（70 测试全绿 + 真实 Word 冒烟通过）；微调小模型 v3 BF16 已上线（6 案例全对）。后续优先级：
   - 收集用户对 Python 版 + `vwr-classifier` 的实测反馈（真实会议场景判错的句子记录下来，用 `datagen/pipeline.py --only 类型 --append` 定向补数据再训）。
   - interruption 类仅 6 条样本，实测若暴露问题优先补它。
   - 大文档支持：文档结构缓存、分段加载、语音条款引用定位（第 4 节约束尚未实现）。
   - 持续语音整场会议实测（Edge Web Speech 链路已就绪未实测）。
   - Redis 实际部署与崩溃恢复演练。
   - CRITICAL 策略分歧（硬拦截 vs 逐字确认）待用户决定后再动。
4. 保持现有安全策略，遇到 CRITICAL 行为分歧时先说明并让用户决定。

**GitHub 推送与 CI（2026-12-08）**：

- 已推送到 `git@github.com:Alex-zry-2333/VoiceWordReviewAgent.git`（SSH，仓库为 SHA-256 格式）。提交：`9e73b41`（v0.2.0 重构+语义层）、`4455ae4`（CI）。
- 认证坑：GitHub 添加公钥报"格式不对"多半是从聊天窗口复制混入了不可见字符——本机有 `~/.ssh/id_rsa`（RSA 3072）和 `~/.ssh/id_ed25519` 两把钥匙，后者短、不易复制错，已绑定账号，SSH 连接自动优先使用。排障时用 `tr -d '\r\n' < pub文件 | clip` 直接进剪贴板最稳。
- CI 坑：SHA-256 仓库不能用 `actions/checkout@v4`（init 固定按 SHA-1 初始化，两个 job 都会在 checkout 步直接失败），必须用 v6.0.3+（actions/checkout#2439 修复）或在 job 环境设 `GIT_DEFAULT_HASH: sha256`。
- CI 坑2：pip 的注释只能用 `#` 开头，`;` 会被当作环境标记分隔符直接报 `Invalid requirement`（requirements.txt 里注释 pywin32 的两行曾因此让 CI 安装依赖失败）。
- CI 首次全绿：2026-12-08，run 47958913100，Python 79 个 pytest + TS 63 个 vitest 均通过。
- CI：`.github/workflows/ci.yml`，push/PR 到 main 触发，两个 job：ubuntu + Python 3.12 跑 `cd server && pytest -q`（79 个）；ubuntu + Node 20 跑 `npm ci && npm run build && npm run test`（63 个）。server 代码不 import pywin32，Linux runner 可跑全部 pytest；不跑 word-agent 和真实 Word 测试。
- 无 gh CLI；查 Actions 状态用匿名 API：`curl https://api.github.com/repos/Alex-zry-2333/VoiceWordReviewAgent/actions/runs`。
- **2026-12-17 更新**：网络环境反转——GitHub HTTPS/API 直连已通、SSH 两端口被拦；推送改走 HTTPS + 一次性 PAT，最新提交 `d77769e`。详见上文"GitHub 推送（2026-12-17）"。
