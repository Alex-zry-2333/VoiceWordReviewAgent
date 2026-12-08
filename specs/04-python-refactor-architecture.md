# VoiceWordReviewAgent v0.2.0 架构重构设计

> 文档编号: VWR-ARC-004 · 2026-12-08
> 前置文档: VWR-REQ-001（需求）、VWR-FAS-002（可行性）、VWR-FDS-003（功能设计）

## 1. 目标与约束

| 目标 | 说明 |
| --- | --- |
| 后端跨平台 | Python（主选）重写业务核心，脱离 Node.js |
| 容器化部署 | Docker Compose 一键拉起，交付评审现场开箱即用 |
| 状态持久化 | Redis 承载会议全程状态（议题/决议/审计流），会后落盘 |
| 前端复用 | 现有三栏 Web 界面保留，ASR 走 Edge 浏览器 Web Speech API |

**硬约束（决定架构形态）**：

1. **Word COM 只能在装了 Microsoft Word 的 Windows 宿主机上运行**，Linux 容器里没有 Word。因此 Word 操作必须拆成一个跑在宿主机上的轻量代理（Word Agent），通过出站 WebSocket 与容器内核心通信。
2. Edge 的 Web Speech API 在浏览器内完成语音识别，后端只收文本，**本期不需要在服务端部署 ASR 引擎**（FunASR/Whisper 留作离线可选模块）。
3. 浏览器 speechSynthesis 完成 TTS 朗读，后端只发指令。

## 2. 技术选型：Python 而非 Go

| 维度 | Python（推荐） | Go |
| --- | --- | --- |
| 文档生态 | python-docx 成熟，可直接操作 OOXML | docx 库薄弱 |
| ASR 备选 | FunASR/Whisper 均为 Python 原生 | 需外部进程 |
| 与现有代码对应 | TS 类 → Python dataclass 1:1 映射，迁移快 | 重写成本高 |
| 镜像体积 | python:3.12-slim ≈ 130MB（可接受） | 静态二进制 ≈ 20MB |
| 团队调试 | 动态语言 REPL 调试会议状态更方便 | — |

体积差距用 slim 基础镜像 + 多阶段构建压缩，对交付不构成实质影响。**选 Python 3.12 + FastAPI**。

## 3. 总体架构

```
┌─────────────────────────── Docker Compose ───────────────────────────┐
│                                                                      │
│  ┌─────────────┐   WS/REST   ┌──────────────────┐    ┌───────────┐  │
│  │  Web 前端    │ ◄─────────► │  core (FastAPI)   │ ◄─► │  Redis    │  │
│  │ (静态资源,   │             │  会议协调器        │    │ 状态/审计流│  │
│  │  Edge 打开)  │             │  状态机/守卫/分类器 │    └───────────┘  │
│  └─────────────┘             └────────▲─────────┘                    │
│                                       │ WebSocket（出站连入，宿主机主动连）│
└───────────────────────────────────────┼──────────────────────────────┘
                                        │
                              ┌─────────┴─────────┐
                              │  word-agent        │  ← Windows 宿主机
                              │  (Python+pywin32)  │     原生进程/可打包 exe
                              │  Word COM 读写     │
                              └─────────┬─────────┘
                                        │ COM
                                  Microsoft Word
```

三个进程，职责单一：

| 进程 | 运行位置 | 职责 |
| --- | --- | --- |
| core | 容器 | 语义分类、议题状态机、共识/决议、编辑守卫、审计、REST/WS 服务、静态页面托管 |
| redis | 容器 | 会议状态、审计流、会话持久化 |
| word-agent | Windows 宿主机 | 监听 core 下发的编辑指令 → Word COM 执行 → 回读验证 → 上报结果 |

## 4. 核心服务（core）

### 4.1 模块映射（TS → Python）

现有 3500 行 TypeScript 按模块 1:1 迁移，逻辑不变、测试用例同步翻译成 pytest：

| TS 模块 | Python 模块 | 说明 |
| --- | --- | --- |
| `meeting/state-machine.ts` | `core/state_machine.py` | 议题状态机（13 tests） |
| `meeting/decision-manager.ts` | `core/decision.py` | 提案/决议/共识（11 tests） |
| `meeting/coordinator.ts` | `core/coordinator.py` | 协调器 + 规则分类器（含本次"第X条"修复）（13 tests） |
| `guard/edit-guard.ts` | `core/guard.py` | 风险守卫（15 tests） |
| `editor/word-adapter.ts` | `core/word_client.py` | 改为 WS 客户端，不再直接调 COM |
| `reader/document-reader.ts` | `core/reader.py` | 朗读调度，TTS 指令经 WS 发给浏览器 |
| `types/index.ts` | `core/models.py` | pydantic 模型，自动生成 JSON Schema |

### 4.2 接口

**WebSocket `/ws`** —— 浏览器与 core 的主通道（替代现在的 SSE + 多个 POST）：

| 方向 | 消息 type | 载荷 |
| --- | --- | --- |
| C→S | `utterance` | `{speaker, text}` |
| C→S | `execute` / `confirm` / `reset` / `listen` | 决议执行、守卫确认、文档重置 |
| S→C | `feed` / `doc` / `state` / `confirm` / `tts` | 与现有 SSE 事件一一对应 |

**WebSocket `/ws/word-agent`** —— word-agent 出站接入，core 下发编辑指令：

```json
// S→Agent  {"id":"op-12","tool":"office_edit","params":{"oldText":"…","newText":"…"}}
// Agent→S  {"id":"op-12","success":true}
```

Agent 掉线时 core 将编辑指令入 Redis 队列，重连后补发——评审现场断网不丢决议。

**REST（少量）**：`GET /api/state`、`GET /api/audit`、`POST /api/meeting/start|end`、`GET /api/export`（导出会议纪要）。

## 5. Redis 数据设计

| Key | 类型 | 内容 | TTL |
| --- | --- | --- | --- |
| `vwr:meeting:{id}` | Hash | 会话元数据（标题/状态/发言人表） | 会后 7 天 |
| `vwr:meeting:{id}:topics` | Hash | topicId → JSON（议题状态机快照） | 同上 |
| `vwr:meeting:{id}:decisions` | Hash | decisionId → JSON（决议+执行状态） | 同上 |
| `vwr:meeting:{id}:audit` | Stream | 审计事件流（XADD，天然有序、可回放） | 同上 |
| `vwr:meeting:{id}:utterances` | Stream | 原始发言流（时间序，用于追溯"谁什么时候说了什么"） | 同上 |
| `vwr:agent:queue` | List | word-agent 离线指令队列 | 消费即删 |

设计要点：

1. **每条状态变更双写**：内存对象 + Redis，崩溃重启后从 Redis 恢复整场会议状态（评审中断电恢复场景）。
2. **审计流即回放带**：`XRANGE` 可完整复盘会议，`XREAD` 支撑前端断线重连补数据。
3. **落盘时机**：`/api/meeting/end` 触发 → 从 Redis 汇总 → 生成三份文件：
   - 定稿 `.docx`（接受全部修订后的干净版）
   - 修订留痕 `.docx`（保留 track changes）
   - 会议纪要 `.md`（议题/决议/发言人/时间线，从 audit Stream 生成）
   输出到 Docker volume 映射目录 `./output/`。

## 6. Word Agent（Windows 宿主机）

- Python + pywin32，约 300 行；`pyinstaller --onefile` 打包成单个 exe，评审现场双击即用
- 出站 WebSocket 连 core（`ws://<部署机>:8000/ws/word-agent?token=…`），无需在宿主机开端口、无需配置防火墙入站
- 收到指令 → Word COM 执行 → 回读验证 → 回传结果；心跳 10s，断线指数退避重连
- 沿用现有 `word-bridge.ps1` 验证过的全部 COM 操作（read/find/replace/delete/insert/save/track revisions/replace_all）

**备选路线（不推荐本期做）**：放弃 COM，core 内用 python-docx 直接改文件。跨平台纯净，但失去 Word 实时可视编辑和原生修订痕迹——评审现场"看着 Word 被改"是重要信任来源，保留 COM 方案。

## 7. Docker 部署

```yaml
# docker-compose.yml
services:
  core:
    build: ./server          # python:3.12-slim 多阶段构建
    ports: ["8000:8000"]
    environment:
      - REDIS_URL=redis://redis:6379/0
      - AGENT_TOKEN=${AGENT_TOKEN}      # word-agent 接入令牌
      - EDIT_MODE=auto                  # auto / semi_auto / manual
    volumes:
      - ./output:/app/output            # 会议纪要落盘目录
    depends_on: [redis]
  redis:
    image: redis:7-alpine
    volumes:
      - redis-data:/data
    command: redis-server --appendonly yes   # AOF 持久化
volumes:
  redis-data:
```

评审现场使用流程：部署机 `docker compose up -d` → 装了 Word 的记录员电脑运行 `word-agent.exe` → 与会者 Edge 打开 `http://<部署机>:8000`。

**降级模式**：不设 `REDIS_URL` 时 core 自动退回内存 + JSON 文件持久化，单容器也能跑（开发/演示用）。

## 8. 迁移计划

| 阶段 | 内容 | 验收标准 |
| --- | --- | --- |
| P1 核心迁移 | models/state-machine/decision/guard/coordinator 翻成 Python，pytest 全绿 | 63 个测试用例等价通过 |
| P2 通道重构 | FastAPI WS 服务；现有前端 fetch/SSE 改 WebSocket（前端改动 <100 行） | 现有 Web 演示场景全部复现 |
| P3 Word Agent | pywin32 代理 + 离线队列 | 杀代理→改决议→重启代理→补执行成功 |
| P4 Redis 接入 | 状态双写 + 审计流 + 崩溃恢复 | 杀 core→重启→会议状态完整恢复 |
| P5 容器化 | Dockerfile + compose + 落盘导出 | `docker compose up` 一键起，会后产出三份文件 |

预计工作量：P1 是大头（约 2/5），P2–P5 各约半天到一天。

## 9. 风险与对策

| 风险 | 对策 |
| --- | --- |
| Web Speech API 依赖联网（Edge 识别走微软服务） | 离线场景切 FunASR 服务端识别（core 预留 `/ws/audio` 通道） |
| Windows 系统语音识别准确率一般 | 已在 P2 后仅作兜底；主用 Edge 识别 |
| word-agent 与 core 版本漂移 | WS 握手交换协议版本号，不兼容拒绝服务 |
| Redis 增加运维复杂度 | 降级模式保底；compose 一键抹平差异 |
