# 功能设计说明书 — AI 语音修改 Word 助手

> **文档编号**: VWR-DES-003  
> **版本**: v1.0  
> **日期**: 2026-12-06  
> **状态**: 草稿（待评审）  
> **前置文档**: [VWR-REQ-001](01-requirements.md) · [VWR-FAS-002](02-feasibility.md)

---

## 目录

- [1. 模块划分与职责](#1-模块划分与职责)
- [2. 核心数据结构定义（TypeScript）](#2-核心数据结构定义typescript)
- [3. 接口设计](#3-接口设计)
- [4. 关键算法/流程设计](#4-关键算法流程设计)
- [5. 错误处理策略](#5-错误处理策略)
- [6. 配置管理](#6-配置管理)

---

## 1. 模块划分与职责

系统按职责划分为 **8 个核心模块**，通过 Cordis 插件框架（`@cordisjs/core`）组装，模块间通过 TypeScript 接口解耦。

### 1.1 模块总览

```
┌──────────────────────────────────────────────────────────────────┐
│                        dsh-meeting (插件入口)                      │
│                     MeetingPlugin (Cordis Plugin)                  │
│                                                                  │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────────────┐  │
│  │AudioService│→│Transcript │→│MeetingState │→│ AgentDispatcher  │  │
│  │  (M1)     │  │Service(M2)│  │Machine (M3)│  │     (M4)         │  │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └────────┬─────────┘  │
│       │             │              │                  │            │
│       │             │              ▼                  ▼            │
│       │             │         ┌──────────────────────────────┐    │
│       │             │         │      EditGuard (M5)           │    │
│       │             │         │  编辑守卫 + 前后校验 + 回读     │    │
│       │             │         └──────────────┬───────────────┘    │
│       │             │                        │                    │
│       │             │         ┌──────────────▼───────────────┐    │
│       │             │         │   DocumentReader (M6)        │    │
│       │             │         │  原文读取 + TTS + 打断处理    │    │
│       │             │         └──────────────┬───────────────┘    │
│       │             │                        │                    │
│       └─────────────┴────────────────────────┤                    │
│                                              ▼                    │
│                               ┌──────────────────────────────┐    │
│                               │      AuditLogger (M7)         │    │
│                               │  审计日志（追加式写入）          │    │
│                               └──────────────────────────────┘    │
│                                                                  │
│  ┌────────────────────────────────────────────────────────────┐  │
│  │                  SpeakerManager (M8)                       │  │
│  │             说话人区分 + 角色标注                             │  │
│  └────────────────────────────────────────────────────────────┘  │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌────────────────────────┐  │
│  │  dsh-office   │  │  FunASR       │  │  System.Speech          │  │
│  │  (外部插件)    │  │  (外部服务)    │  │  (.NET TTS)            │  │
│  └──────────────┘  └──────────────┘  └────────────────────────┘  │
└──────────────────────────────────────────────────────────────────┘
```

### 1.2 模块明细

#### M1 — AudioService（音频采集服务）

| 项目 | 内容 |
|------|------|
| **职责** | 从麦克风持续采集 PCM 音频流，执行 VAD（语音活动检测）和声学回声消除（AEC），检测人类打断信号 |
| **输入** | 麦克风原始音频流（16kHz / 16bit / 单声道） |
| **输出** | `AudioFrame[]` → 送往 FunASR；`InterruptSignal` → 送往 DocumentReader |
| **依赖** | WebRTC AEC 模块（回声消除）；VAD 引擎（Silero VAD 或 WebRTC VAD） |
| **外部交互** | 音频设备 API（WASAPI / DirectSound） |
| **关键约束** | AEC 参考信号必须来自 TTS 输出（防止 TTS 声音被重新采集）；打断检测延迟 ≤ 300ms |

#### M2 — TranscriptService（转写服务）

| 项目 | 内容 |
|------|------|
| **职责** | 将音频帧送入 FunASR 流式识别，产出结构化 `Utterance`；关联说话人标签；计算置信度 |
| **输入** | `AudioFrame[]`（来自 M1） |
| **输出** | `Utterance`（带 `speaker_id`、`is_final`、`confidence`） |
| **依赖** | FunASR 流式推理引擎；M8（SpeakerManager，获取说话人标签） |
| **外部交互** | FunASR Python 服务（通过 WebSocket 或 gRPC） |
| **关键约束** | 端到端延迟 ≤ 3s（说话结束到文本输出）；重叠发言段标记低置信度 |

#### M3 — MeetingStateMachine（会议状态机）

| 项目 | 内容 |
|------|------|
| **职责** | 维护会议五层记忆模型（L1~L5）；管理议题生命周期（9 种状态转换）；驱动决议共识判断 |
| **输入** | `Utterance`（来自 M2）、`ClassificationResult`（来自 M4 的分类器） |
| **输出** | `Topic[]`（议题列表快照）、`Decision[]`（已确认决议）、状态变更事件 |
| **依赖** | M4（语义分类器，决定输入发言的类型）；M7（AuditLogger，记录状态变更） |
| **关键约束** | 状态转换必须原子化（单事件循环内完成）；所有状态变更写入审计日志 |

#### M4 — AgentDispatcher（任务调度器）

| 项目 | 内容 |
|------|------|
| **职责** | 对每条 `Utterance` 执行规则+LLM 混合分类；按分类结果分发到对应处理器；管理 LLM 调用节流与降级 |
| **输入** | `Utterance`（来自 M3） |
| **输出** | `ClassificationResult`（分类结果）；触发 M3（议题更新）、M5（编辑执行）、M6（朗读控制） |
| **依赖** | LLM 服务（DeepSeek API 或本地 Ollama）；规则引擎（正则 + 关键词） |
| **关键约束** | 闲聊/低置信度发言不触发 LLM（节省成本与延迟）；LLM 不可用时降级为纯规则模式 |

#### M5 — EditGuard（编辑守卫）

| 项目 | 内容 |
|------|------|
| **职责** | 执行编辑前的目标校验（文本存在性、定位准确性）；高风险模式匹配与人工确认门禁；通过 dsh-office 执行 Word 编辑；执行后回读验证 |
| **输入** | `Decision`（已确认的决议，来自 M3）、`EditApproval`（人工确认结果） |
| **输出** | `EditOperation`（编辑操作记录，含执行结果）、`EditResult`（成功/失败/需确认） |
| **依赖** | dsh-office 插件（Word COM 自动化）；M7（AuditLogger）；M3（回写执行状态） |
| **外部交互** | dsh-office → Microsoft Word COM 接口 |
| **关键约束** | 高风险编辑未获组长角色确认前禁止执行；回读不一致必须报警并标记 FAILED |

#### M6 — DocumentReader（文档朗读器）

| 项目 | 内容 |
|------|------|
| **职责** | 从 Word 读取当前原文（不经过 LLM 重生成）；通过 TTS 分段朗读；支持开始/暂停/继续/停止/跳段；朗读位置同步（Word 滚动+高亮）；处理人类打断 |
| **输入** | `ReadCommand`（朗读指令，来自 M4）、`InterruptSignal`（打断信号，来自 M1） |
| **输出** | `ReadProgress`（朗读进度事件：当前段落、偏移量）、TTS 音频流 |
| **依赖** | dsh-office（读取文档内容、控制 Word 滚动）；System.Speech（TTS 合成）；M1（AEC 参考信号反馈） |
| **关键约束** | 朗读启动延迟 ≤ 500ms；打断响应 ≤ 300ms；原文必须实时从 Word 读取，禁用 LLM 改写 |

#### M7 — AuditLogger（审计日志）

| 项目 | 内容 |
|------|------|
| **职责** | 追加式记录所有关键事件：发言、分类、状态变更、决议、编辑操作、朗读指令；支持 JSON 导出和修改回放 |
| **输入** | 全模块的事件流（通过事件总线订阅） |
| **输出** | `AuditEntry[]`（可查询、可导出）、回放时间轴 |
| **依赖** | 本地加密存储（AES-256-GCM） |
| **关键约束** | 追加式写入，**不支持删除和修改**；每条记录带 SHA-256 链式哈希保证不可篡改 |

#### M8 — SpeakerManager（说话人管理器）

| 项目 | 内容 |
|------|------|
| **职责** | 维护说话人注册表（声纹 ID → 角色映射）；区分不同专家发言；支持角色标注（组长/秘书/专家/项目负责人） |
| **输入** | FunASR diarization 输出的声纹段 |
| **输出** | `Speaker`（含角色信息）、声纹相似度匹配结果 |
| **依赖** | FunASR diarization 或 pyannote.audio |
| **关键约束** | 未注册的说话人自动标记为 `UNKNOWN`，需秘书手动标注；组长角色的声纹必须会前注册 |

---

### 1.3 模块依赖关系矩阵

| 依赖方 ↓ / 被依赖方 → | M1 | M2 | M3 | M4 | M5 | M6 | M7 | M8 |
|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **M1** AudioService | — | ● | | | | ○ | | |
| **M2** TranscriptService | ● | — | | | | | | ● |
| **M3** MeetingStateMachine | | ● | — | ○ | ○ | | ● | |
| **M4** AgentDispatcher | | ○ | ● | — | ○ | ○ | | |
| **M5** EditGuard | | | ● | | — | | ● | |
| **M6** DocumentReader | ○ | | | | | — | ● | |
| **M7** AuditLogger | | | | | | | — | |
| **M8** SpeakerManager | | ● | | | | | | — |

> ● = 强依赖（同步调用，模块启动必需）  
> ○ = 弱依赖（事件/回调，解耦异步）

**事件总线**：M3~M6 之间的状态同步通过 Cordis 事件总线（`ctx.emit` / `ctx.on`）实现异步解耦，避免循环引用。

---

## 2. 核心数据结构定义（TypeScript）

所有数据结构的字段注释包含语义说明、取值约束和使用场景。

### 2.1 领域基础类型

```typescript
/** 唯一标识符（ULID 格式：时间有序，便于排序和回放） */
type Id = string;

/** 毫秒时间戳（Unix epoch） */
type Timestamp = number;

/** 置信度分数，范围 [0.0, 1.0] */
type Confidence = number;

/** 发言分类类型（§4.1 分类算法的输出标签） */
enum UtteranceType {
  /** 修改建议："第二条的国际领先水平改成满足任务书要求" */
  PROPOSAL = 'PROPOSAL',
  /** 同意/附议："可以""同意这样改" */
  AGREEMENT = 'AGREEMENT',
  /** 反对意见："我不同意，应该保留原表述" */
  OBJECTION = 'OBJECTION',
  /** 组长裁决："majority 意见为准，改成 XX" */
  ARBITRATION = 'ARBITRATION',
  /** 定位引用："刚才那个词""第三条" */
  REFERENCE = 'REFERENCE',
  /** 朗读指令："念一遍""从第二条开始读" */
  READ_COMMAND = 'READ_COMMAND',
  /** 打断信号："等一下""停" */
  INTERRUPTION = 'INTERRUPTION',
  /** 闲聊/无关内容："今天会议室好冷" */
  CHITCHAT = 'CHITCHAT',
  /** 未分类（置信度过低，需要人工介入） */
  UNCLEAR = 'UNCLEAR',
}

/** 议题状态（9 种，对应需求文档 §6.1 状态机） */
enum TopicStatus {
  /** 刚识别到修改建议，尚未充分讨论 */
  PROPOSED = 'PROPOSED',
  /** 正在讨论中，已有多个发言关联 */
  DISCUSSING = 'DISCUSSING',
  /** 出现反对意见，等待组长裁决 */
  CONFLICTED = 'CONFLICTED',
  /** 已达成共识，等待守卫检查 */
  CONFIRMED = 'CONFIRMED',
  /** 守卫检查通过，正在执行 Word 编辑 */
  EXECUTING = 'EXECUTING',
  /** 编辑已应用到 Word 文档 */
  APPLIED = 'APPLIED',
  /** 回读验证通过，与预期一致 */
  VERIFIED = 'VERIFIED',
  /** 已应用但被撤销（Undo） */
  REVOKED = 'REVOKED',
  /** 执行失败（目标不存在 / 回读不一致 / COM 错误） */
  FAILED = 'FAILED',
}

/** 说话人角色 */
enum SpeakerRole {
  /** 专家组组长——拥有裁决权和高风险确认权 */
  LEADER = 'LEADER',
  /** 会议秘书——软件操作员，拥有执行确认权 */
  SECRETARY = 'SECRETARY',
  /** 普通专家 */
  EXPERT = 'EXPERT',
  /** 项目负责人（被评审方） */
  PROJECT_OWNER = 'PROJECT_OWNER',
  /** 未注册/未识别 */
  UNKNOWN = 'UNKNOWN',
}

/** 高风险编辑类别（用于守卫分级） */
enum RiskLevel {
  /** 普通文本修改——秘书确认即可 */
  LOW = 'LOW',
  /** 条款引用、段落结构调整——秘书确认 + 守卫提示 */
  MEDIUM = 'MEDIUM',
  /** 数字/指标/结论/经费/评级——必须组长角色确认 */
  HIGH = 'HIGH',
}

/** Word 编辑操作类型 */
enum EditKind {
  /** 替换：find → replace */
  REPLACE = 'REPLACE',
  /** 删除：移除目标文本 */
  DELETE = 'DELETE',
  /** 插入：在锚点处插入文本 */
  INSERT = 'INSERT',
  /** 格式调整：字体、字号、加粗等（Phase 2） */
  FORMAT = 'FORMAT',
}

/** 文档内容单元（段落级，Word 中的定位粒度） */
interface DocumentSegment {
  /** 段落索引（0-based） */
  paragraphIndex: number;
  /** 段落哈希（SHA-256 前 16 位），用于变更检测 */
  paragraphHash: string;
  /** 段落纯文本内容 */
  text: string;
  /** 在文档中的起始字符偏移量 */
  charOffset: number;
}
```

### 2.2 Utterance（发言）

```typescript
/**
 * 发言 — 一条已转写完成（或部分完成）的语音段。
 * 由 TranscriptService 产出，经 MeetingStateMachine 进入记忆模型 L2 层。
 */
interface Utterance {
  /** 唯一发言 ID（ULID） */
  id: Id;

  /** 所属会议会话 ID（外键 → MeetingSession） */
  sessionId: Id;

  /** 说话人 ID（外键 → Speaker；未识别时为临时声纹 ID） */
  speakerId: Id;

  /** 语音起始时间戳（毫秒） */
  startTime: Timestamp;

  /** 语音结束时间戳（毫秒） */
  endTime: Timestamp;

  /** 转写文本内容（部分识别时为当前最优猜测） */
  text: string;

  /**
   * 是否为最终识别结果。
   * false = 流式中间结果（可能后续修正），true = 该段语音已结束，不再变更。
   * 只有 is_final = true 的发言才参与语义分类和议题推进。
   */
  isFinal: boolean;

  /** ASR 置信度 [0,1]；< 0.5 时不触发自动修改，仅记录 */
  confidence: Confidence;

  /**
   * 该发言与其他发言的时间重叠程度 [0,1]。
   * > 0.3 视为重叠发言，整体置信度需打折。
   */
  overlapRatio: number;

  /** 发言分类结果（由 AgentDispatcher 填充；未分类时为 null） */
  classification: UtteranceClassification | null;
}

/** 发言分类结果（AgentDispatcher 产出） */
interface UtteranceClassification {
  /** 分类标签 */
  type: UtteranceType;

  /** 分类置信度（规则匹配时为 1.0，LLM 分类时为模型置信度） */
  confidence: Confidence;

  /**
   * 分类方法：
   * - "rule"：纯规则匹配（正则/关键词），零 LLM 开销
   * - "llm"：大模型语义分类
   * - "rule+llm"：规则初筛 + LLM 复核
   */
  method: 'rule' | 'llm' | 'rule+llm';

  /**
   * 提取的结构化实体（分类为 PROPOSAL 时必填）。
   * 例如："第二条的国际领先水平改成满足任务书要求"
   * → target: "第二条", original: "国际领先水平", replacement: "满足任务书要求"
   */
  entities: ProposalEntities | null;
}

/** 修改建议中提取的实体 */
interface ProposalEntities {
  /** 目标位置描述（原文引用或段落定位词） */
  target: string;
  /** 原文中将被替换/删除的文本（null = 纯插入） */
  original: string | null;
  /** 替换后的新文本（null = 纯删除） */
  replacement: string | null;
  /** 定位锚点的段落哈希（如果已知） */
  anchorHash?: string;
}
```

### 2.3 Speaker（说话人）

```typescript
/**
 * 说话人 — 会议室中的一个可辨识人声。
 * 由 SpeakerManager 维护，关联 FunASR diarization 声纹 ID。
 */
interface Speaker {
  /** 说话人 ID（ULID；会前注册时为预分配 ID） */
  id: Id;

  /** 显示名称（如 "张工"、"李主任"；未命名时为 "发言人-1"） */
  displayName: string;

  /** 会议角色，决定权限边界（§4.3 守卫决策树） */
  role: SpeakerRole;

  /**
   * 声纹特征向量引用。
   * 存储在本地加密库中，此处仅保存引用键（不落盘原始声纹数据）。
   * 格式："vault://speakers/{id}/embedding"
   */
  voiceprintRef: string;

  /**
   * ASR diarization 使用的声纹标签（FunASR 输出的原始标签，如 "SPK_0"）。
   * 用于将识别结果映射到本 Speaker 记录。
   */
  diarizationLabel: string;

  /** 该说话人在本场会议中的发言次数 */
  utteranceCount: number;

  /**
   * 首次发言时间戳（毫秒）。
   * 用于"会中注册"场景：自动聚类后由秘书补充身份。
   */
  firstSeenAt: Timestamp;

  /** 角色标注确认状态：false = 系统自动猜测，需秘书确认 */
  roleConfirmed: boolean;
}
```

### 2.4 Topic（议题）

```typescript
/**
 * 议题 — 一条评审意见从提出到落地的完整生命周期。
 * 对应需求文档 §6.1 状态机中的节点。
 */
interface Topic {
  /** 议题 ID（ULID，会议面板中显示为短号，如 "T-012"） */
  id: Id;

  /** 所属会议会话 ID */
  sessionId: Id;

  /** 议题标题（从首个提案的 target + 操作摘要生成，供面板展示） */
  title: string;

  /** 当前状态（状态机驱动） */
  status: TopicStatus;

  /**
   * 状态变更历史（每次变更追加一条，不可修改）。
   * 用于审计追溯和回放。
   */
  statusHistory: StatusTransition[];

  /** 议题目标段落（定位引用解析后的结果） */
  target: TopicTarget;

  /**
   * 候选修改提案列表（按时间序）。
   * 讨论过程中提案内容可能多次更新（后续发言修正前文）。
   */
  proposals: Proposal[];

  /** 当前活跃提案（讨论中最新的一份；无提案时为 null） */
  activeProposal: Proposal | null;

  /** 已生成的决议（达到 CONFIRMED 后创建；未达成为 null） */
  decision: Decision | null;

  /** 关联的所有发言 ID（时间序，构成讨论链） */
  utteranceIds: Id[];

  /** 议题创建时间 */
  createdAt: Timestamp;

  /** 最后更新时间（任何字段变更时刷新） */
  updatedAt: Timestamp;
}

/** 议题的目标定位信息 */
interface TopicTarget {
  /** 目标段落索引（0-based） */
  paragraphIndex: number;

  /** 目标段落哈希（执行编辑前校验用：如果哈希不一致 → 文档已被外部修改） */
  paragraphHash: string;

  /** 在段落内的起始字符偏移 */
  startOffset: number;

  /** 在段落内的结束字符偏移 */
  endOffset: number;

  /** 原始文本引用（执行编辑前的目标文本快照） */
  originalText: string;
}

/** 状态转换记录 */
interface StatusTransition {
  /** 变更前状态 */
  from: TopicStatus;
  /** 变更后状态 */
  to: TopicStatus;
  /** 触发变更的发言 ID（null = 系统触发，如守卫检查通过） */
  triggeredBy: Id | null;
  /** 变更时间 */
  at: Timestamp;
  /** 备注（如"组长裁决通过"、"守卫检查：高风险 → 弹出确认"） */
  note: string;
}
```

### 2.5 Proposal（修改提案）

```typescript
/**
 * 修改提案 — 从一条或多条发言中提取的结构化修改意图。
 * 一个议题可包含多个提案（讨论中不断修正），以最后一个为准。
 */
interface Proposal {
  /** 提案 ID（ULID） */
  id: Id;

  /** 所属议题 ID */
  topicId: Id;

  /** 提出该提案的发言 ID */
  sourceUtteranceId: Id;

  /** 提案人 ID */
  proposerId: Id;

  /** 编辑操作类型 */
  kind: EditKind;

  /** 具体编辑内容 */
  edit: {
    /** 原文中被替换/删除的文本（INSERT 时为 null） */
    find: string | null;
    /** 替换后的文本（DELETE 时为 null） */
    replace: string | null;
    /** 插入位置锚点文本（INSERT 时使用） */
    insertAnchor: string | null;
    /** 锚点位置：before = 插在锚点前，after = 插在锚点后 */
    insertPosition: 'before' | 'after' | null;
  };

  /** 修改意图的自然语言描述（从发言原文中提取，供秘书确认时阅读） */
  description: string;

  /** 提案创建时间 */
  createdAt: Timestamp;

  /**
   * 是否为对同议题前序提案的修正。
   * true = 该提案替代同议题中此前的提案内容（而不是新增并列选项）。
   */
  isAmendment: boolean;
}
```

### 2.6 Decision（决议）

```typescript
/**
 * 决议 — 已达成共识、待执行或已执行的修改决定。
 * 从 Topic 推进到 CONFIRMED 状态时生成。
 */
interface Decision {
  /** 决议 ID（ULID） */
  id: Id;

  /** 来源议题 ID */
  topicId: Id;

  /** 所属会议会话 ID */
  sessionId: Id;

  /** 最终采纳的编辑内容（通常来自活跃提案） */
  finalEdit: {
    kind: EditKind;
    find: string | null;
    replace: string | null;
    insertAnchor: string | null;
    insertPosition: 'before' | 'after' | null;
  };

  /** 共识类型（§4.4 共识判断逻辑的输出） */
  consensusType: ConsensusType;

  /** 确认人（发言触发确认时的说话人；系统触发时为 null） */
  confirmedBy: Id | null;

  /** 确认人角色（用于守卫判断：组长确认 vs 秘书确认） */
  confirmerRole: SpeakerRole;

  /** 共识达成时间 */
  confirmedAt: Timestamp;

  /**
   * 参与共识判断的发言 ID 列表。
   * 记录"哪些人说了同意/反对"，用于审计和回放。
   */
  consensusUtteranceIds: Id[];

  /** 编辑守卫评估结果（进入 EXECUTING 前必填） */
  guardResult: GuardResult | null;

  /** 执行状态跟踪 */
  execution: DecisionExecution | null;
}

/** 共识类型 */
enum ConsensusType {
  /** 无异议一致通过（无反对发言） */
  UNANIMOUS = 'UNANIMOUS',
  /** 多数同意（有 >= 2 人明确同意，无反对） */
  MAJORITY = 'MAJORITY',
  /** 组长裁决（存在反对意见，组长拍板） */
  ARBITRATED = 'ARBITRATED',
  /** 秘书手动确认（讨论不充分时由秘书代确认） */
  MANUAL = 'MANUAL',
}

/** 编辑守卫评估结果 */
interface GuardResult {
  /** 风险等级 */
  riskLevel: RiskLevel;
  /** 匹配到的高风险规则 ID 列表（空数组 = 低风险） */
  matchedRules: string[];
  /** 是否需要人工确认 */
  requiresConfirmation: boolean;
  /** 指定的确认人角色 */
  requiredConfirmerRole: SpeakerRole;
  /** 守卫评估时间 */
  evaluatedAt: Timestamp;
}

/** 决议执行状态 */
interface DecisionExecution {
  /** 执行开始时间 */
  startedAt: Timestamp;
  /** 执行完成时间（null = 执行中） */
  completedAt: Timestamp | null;
  /** 编辑操作记录 ID（外键 → EditOperation） */
  operationId: Id | null;
  /** 执行结果状态 */
  outcome: 'pending' | 'success' | 'failed' | 'revoked';
  /** 失败原因（outcome = failed 时必填） */
  failureReason: string | null;
}
```

### 2.7 EditOperation（编辑操作）

```typescript
/**
 * 编辑操作 — 一次对 Word 文档的实际修改的完整记录。
 * 包含执行前后的文档状态快照，用于回读验证和审计回放。
 */
interface EditOperation {
  /** 操作 ID（ULID） */
  id: Id;

  /** 来源决议 ID */
  decisionId: Id;

  /** 所属会议会话 ID */
  sessionId: Id;

  /** 操作类型 */
  kind: EditKind;

  /** 编辑前目标段落的哈希（执行前快照，用于变更检测） */
  beforeHash: string;

  /** 编辑前目标段落的完整文本 */
  beforeText: string;

  /** 编辑后目标段落的哈希（执行后快照，用于回读验证） */
  afterHash: string;

  /** 编辑后目标段落的完整文本 */
  afterText: string;

  /** 编辑参数（与 Decision.finalEdit 结构一致，冗余存储以便独立审计） */
  edit: {
    find: string | null;
    replace: string | null;
    insertAnchor: string | null;
    insertPosition: 'before' | 'after' | null;
  };

  /** 执行结果 */
  result: EditResult;

  /**
   * 自定义撤销组 ID。
   * 同一批编辑共享同一撤销组，Word 中一次 Ctrl+Z 可整组撤销。
   */
  undoGroupId: string;

  /** 操作发起时间 */
  executedAt: Timestamp;

  /** 执行耗时（毫秒） */
  durationMs: number;
}

/** 编辑执行结果 */
enum EditResult {
  /** 成功执行且回读验证一致 */
  SUCCESS = 'SUCCESS',
  /** 目标文本在文档中未找到（可能已被手动修改） */
  TARGET_NOT_FOUND = 'TARGET_NOT_FOUND',
  /** 执行后回读与预期不一致 */
  READBACK_MISMATCH = 'READBACK_MISMATCH',
  /** Word COM 通信错误 */
  COM_ERROR = 'COM_ERROR',
  /** Word 文档已关闭 */
  DOC_UNAVAILABLE = 'DOC_UNAVAILABLE',
  /** 执行前校验失败（段落哈希不匹配） */
  VALIDATION_FAILED = 'VALIDATION_FAILED',
}

/** 朗读指令 */
interface ReadCommand {
  /** 指令 ID */
  id: Id;
  /** 触发指令的发言 ID */
  sourceUtteranceId: Id;
  /** 指令类型 */
  action: 'start' | 'pause' | 'resume' | 'stop' | 'seek';
  /** 跳转目标（action = seek 时必填）：段落索引 */
  seekToParagraph?: number;
  /** 指令接收时间 */
  receivedAt: Timestamp;
}
```

### 2.8 AuditEntry（审计条目）

```typescript
/**
 * 审计条目 — 系统关键事件的不可篡改记录。
 * 追加式写入，每条包含前一条的哈希，形成链式结构。
 */
interface AuditEntry {
  /** 条目序号（单调递增，从 1 开始） */
  seq: number;

  /** 当前条目的 SHA-256 哈希（计算自 entryContent + prevHash） */
  entryHash: string;

  /** 前一条目的哈希（首条为 64 个 "0"） */
  prevHash: string;

  /** 会议会话 ID */
  sessionId: Id;

  /** 事件类型 */
  eventType: AuditEventType;

  /** 事件载荷（结构化数据，按 eventType 解析） */
  payload: AuditPayload;

  /** 事件发生时间 */
  timestamp: Timestamp;

  /** 产生该事件的模块名（如 "EditGuard"、"MeetingStateMachine"） */
  sourceModule: string;
}

/** 审计事件类型 */
enum AuditEventType {
  /** 会议开始/结束 */
  SESSION_START = 'SESSION_START',
  SESSION_END = 'SESSION_END',
  /** 发言记录 */
  UTTERANCE = 'UTTERANCE',
  /** 发言分类结果 */
  CLASSIFICATION = 'CLASSIFICATION',
  /** 议题创建 */
  TOPIC_CREATED = 'TOPIC_CREATED',
  /** 议题状态变更 */
  TOPIC_STATUS_CHANGED = 'TOPIC_STATUS_CHANGED',
  /** 决议确认 */
  DECISION_CONFIRMED = 'DECISION_CONFIRMED',
  /** 守卫评估 */
  GUARD_EVALUATED = 'GUARD_EVALUATED',
  /** 人工确认（秘书/组长点击） */
  HUMAN_APPROVAL = 'HUMAN_APPROVAL',
  /** 编辑执行 */
  EDIT_EXECUTED = 'EDIT_EXECUTED',
  /** 朗读控制 */
  READ_ACTION = 'READ_ACTION',
  /** 系统错误 */
  ERROR = 'ERROR',
}

/** 审计事件载荷（按 eventType 区分具体类型） */
type AuditPayload =
  | SessionStartPayload
  | UtterancePayload
  | TopicStatusPayload
  | DecisionPayload
  | EditPayload
  | ReadActionPayload
  | ErrorPayload;

interface SessionStartPayload {
  documentName: string;
  documentPath: string;
  speakerCount: number;
}

interface UtterancePayload {
  utteranceId: Id;
  speakerId: Id;
  text: string;
  type: UtteranceType;
  confidence: Confidence;
}

interface TopicStatusPayload {
  topicId: Id;
  from: TopicStatus;
  to: TopicStatus;
  triggeredBy: Id | null;
}

interface DecisionPayload {
  decisionId: Id;
  topicId: Id;
  consensusType: ConsensusType;
  confirmedBy: Id | null;
}

interface EditPayload {
  operationId: Id;
  decisionId: Id;
  kind: EditKind;
  result: EditResult;
  beforeHash: string;
  afterHash: string;
  beforeText: string;
  afterText: string;
}

interface ReadActionPayload {
  action: ReadCommand['action'];
  seekToParagraph?: number;
  interruptedBy: Id | null;
}

interface ErrorPayload {
  errorCode: string;
  message: string;
  module: string;
  recoverable: boolean;
}
```

### 2.9 MeetingSession（会议会话）

```typescript
/**
 * 会议会话 — 一次完整评审会议的运行时容器。
 * 对应五层记忆模型中的 L5（全局上下文）。
 */
interface MeetingSession {
  /** 会话 ID（ULID） */
  id: Id;

  /** 会议名称（默认取文档名，如 "XX项目评审意见修改"） */
  name: string;

  /** 当前阶段 */
  phase: SessionPhase;

  /** 被编辑的 Word 文档信息 */
  document: DocumentInfo;

  /** 参会说话人列表（动态增长：会中可能新增未注册说话人） */
  speakers: Speaker[];

  /** 当前所有活跃议题（已关闭的议题保留但标记 closed） */
  topics: Topic[];

  /** 议题 ID 计数器（用于生成短号 T-001, T-002, ...） */
  topicSeqCounter: number;

  /** 五层记忆模型快照（L1~L5，见 §4 可行性文档 §3.3） */
  memory: MemorySnapshot;

  /** 会话配置（用户可实时调整的部分参数） */
  config: SessionConfig;

  /** 会话开始时间 */
  startedAt: Timestamp;

  /** 会话结束时间（null = 进行中） */
  endedAt: Timestamp | null;

  /**
   * 会话级摘要（由 LLM 定期生成，用于压缩长会议上下文）。
   * 当发言数超过阈值时触发，防止 LLM 遗漏早期信息。
   */
  rollingSummary: RollingSummary | null;
}

/** 会话阶段 */
enum SessionPhase {
  /** 初始化中（连接 Word、注册说话人） */
  INITIALIZING = 'INITIALIZING',
  /** 监听中（ASR 持续运行） */
  LISTENING = 'LISTENING',
  /** 朗读中（TTS 播放中，ASR 保持打断检测） */
  READING = 'READING',
  /** 暂停（秘书手动暂停） */
  PAUSED = 'PAUSED',
  /** 已结束 */
  ENDED = 'ENDED',
}

/** 文档信息 */
interface DocumentInfo {
  /** 文档文件名 */
  fileName: string;
  /** 文档绝对路径 */
  filePath: string;
  /** 打开时的文档总哈希（会话开始时快照） */
  initialHash: string;
  /** 文档段落总数 */
  paragraphCount: number;
  /** Word 进程是否可用（被关闭时置 false，触发暂停） */
  isWordAvailable: boolean;
}

/** 五层记忆快照 */
interface MemorySnapshot {
  /** L5: 全局上下文 */
  L5: {
    sessionId: Id;
    documentInfo: DocumentInfo;
    speakerCount: number;
  };
  /** L4: 议题状态（活跃议题的 ID 列表，详情从 topics 查询） */
  L4: {
    activeTopicIds: Id[];
    /** 各状态议题计数 */
    statusCounts: Record<TopicStatus, number>;
  };
  /** L3: 决议记录（已确认决议的 ID 列表） */
  L3: {
    confirmedDecisionIds: Id[];
    executedDecisionIds: Id[];
  };
  /** L2: 发言历史（环形缓冲，保留最近 N=200 条发言 ID） */
  L2: {
    recentUtteranceIds: Id[];
    totalUtteranceCount: number;
  };
  /** L1: 实时缓冲（当前处理中的部分识别结果） */
  L1: {
    /** 当前未完结的发言段数 */
    pendingSegments: number;
    /** VAD 状态 */
    vadActive: boolean;
    /** 是否检测到打断信号 */
    interruptPending: boolean;
  };
}

/** 滚动摘要（长会议上下文压缩） */
interface RollingSummary {
  /** 摘要覆盖的发言范围（从第几条到第几条） */
  coveredUtteranceRange: [number, number];
  /** 摘要文本 */
  summary: string;
  /** 摘要生成时间 */
  generatedAt: Timestamp;
}

/** 会话级实时配置（会议中可通过面板调整） */
interface SessionConfig {
  /** 是否自动执行低风险修改（false = 全部手动确认） */
  autoExecuteLowRisk: boolean;
  /** 朗读语速（0.5 ~ 2.0，1.0 = 正常） */
  speechRate: number;
  /** TTS 音量（0 ~ 100） */
  volume: number;
  /** 打断检测灵敏度（"low" | "normal" | "high"） */
  interruptSensitivity: 'low' | 'normal' | 'high';
  /** ASR 置信度阈值：低于此值的发言不参与自动修改 */
  confidenceThreshold: number;
}
```

---

## 3. 接口设计

### 3.1 内部模块间接口（TypeScript 函数签名）

```typescript
// ============================================================
// M1 — AudioService
// ============================================================

interface IAudioService {
  /**
   * 启动音频采集管道。
   * 初始化麦克风、VAD、AEC（传入 TTS 音频作为参考信号）。
   * @throws AudioInitError 麦克风不可用或权限不足
   */
  start(): Promise<void>;

  /** 停止采集并释放音频资源 */
  stop(): Promise<void>;

  /**
   * 订阅 VAD 检测到的人类语音开始事件。
   * 用于打断检测：朗读中检测到人类语音 → 触发打断。
   */
  onVoiceActivityDetected(handler: (evt: VoiceActivityEvent) => void): void;

  /**
   * 向 AEC 提供 TTS 参考信号。
   * 每次 TTS 播放音频时调用，供回声消除器学习。
   */
  pushReferenceSignal(pcmFrame: Float32Array): void;
}

interface VoiceActivityEvent {
  /** 语音起始时间戳 */
  startTime: Timestamp;
  /** 是否处于朗读状态（用于区分"打断"与"正常发言"） */
  ttsPlaying: boolean;
}

// ============================================================
// M2 — TranscriptService
// ============================================================

interface ITranscriptService {
  /**
   * 启动 FunASR 流式识别会话。
   * @param speakers 已注册说话人列表（用于声纹匹配）
   */
  start(speakers: Speaker[]): Promise<void>;

  /** 停止识别会话 */
  stop(): Promise<void>;

  /**
   * 将音频帧推入识别管道。
   * 异步消费，内部维护缓冲队列。
   */
  pushAudio(frame: AudioFrame): void;

  /**
   * 订阅结构化发言事件。
   * 每次 ASR 输出一个语音段（is_final=true）时触发。
   */
  onUtterance(handler: (utterance: Utterance) => void): void;
}

interface AudioFrame {
  /** PCM 采样数据（16kHz, 16bit, 单声道） */
  pcm: Int16Array;
  /** 帧起始时间戳（毫秒） */
  timestamp: Timestamp;
}

// ============================================================
// M3 — MeetingStateMachine
// ============================================================

interface IMeetingStateMachine {
  /**
   * 创建或获取当前会议会话。
   * 若已有活跃会话则直接返回。
   */
  createSession(config: Partial<SessionConfig>, doc: DocumentInfo): MeetingSession;

  /** 获取当前活跃会话（null = 无活跃会话） */
  getCurrentSession(): MeetingSession | null;

  /**
   * 处理一条新发言：更新 L2 记忆，根据分类结果驱动状态机。
   * 这是状态机的核心入口，单线程事件循环内串行调用。
   */
  processUtterance(utterance: Utterance): StateMachineOutput;

  /**
   * 推进指定议题到目标状态。
   * 校验转换合法性（见 §4.2 状态转换表），非法转换抛异常。
   */
  transitionTopic(topicId: Id, target: TopicStatus, trigger: StateTransitionTrigger): Topic;

  /**
   * 关闭当前会话：生成最终摘要，标记 ENDED，触发导出流程。
   */
  closeSession(): Promise<MeetingExport>;
}

/** 会议导出结果（会话结束时生成） */
interface MeetingExport {
  /** 导出文件目录路径 */
  exportDir: string;
  /** 会议纪要文件路径（Markdown） */
  minutesPath: string;
  /** 审计日志文件路径（JSON） */
  auditPath: string;
  /** 最终文档副本路径 */
  finalDocPath: string;
  /** 导出完成时间 */
  exportedAt: Timestamp;
}

/** 状态转换触发源 */
type StateTransitionTrigger =
  | { type: 'utterance'; utteranceId: Id; speakerRole: SpeakerRole }
  | { type: 'guard_passed'; guardResult: GuardResult }
  | { type: 'edit_result'; operationId: Id; result: EditResult }
  | { type: 'manual'; operatorId: Id; note: string };

/** 状态机处理输出（供 AgentDispatcher 决定下一步动作） */
interface StateMachineOutput {
  /** 本次发言影响的议题列表 */
  affectedTopics: Topic[];
  /** 是否有议题状态变更 */
  hasStateChange: boolean;
  /** 是否有新决议生成（进入 CONFIRMED） */
  newDecisions: Decision[];
  /** 是否需要触发编辑（议题进入 EXECUTING） */
  pendingExecutions: Decision[];
}

// ============================================================
// M4 — AgentDispatcher
// ============================================================

interface IAgentDispatcher {
  /**
   * 分类一条发言（§4.1 混合分类算法）。
   * 规则引擎先行，必要时调用 LLM 复核。
   */
  classify(utterance: Utterance): Promise<UtteranceClassification>;

  /**
   * 注册分类后的处理器。
   * 每种 UtteranceType 对应一个处理器（可组合）。
   */
  registerHandler(type: UtteranceType, handler: UtteranceHandler): void;

  /**
   * 处理一条发言的完整流程：
   * classify → 查找 handler → 调用 handler → 返回处理结果
   */
  dispatch(utterance: Utterance): Promise<DispatchResult>;
}

/** 处理器返回结果 */
interface HandlerResult {
  /** 处理是否产生新议题 */
  topicCreated: Topic | null;
  /** 处理是否更新了议题状态 */
  topicUpdated: Topic | null;
  /** 处理是否触发了编辑请求 */
  editRequested: Decision | null;
  /** 处理是否触发了朗读指令 */
  readCommand: ReadCommand | null;
  /** 附加消息（供面板展示） */
  message: string | null;
}

/** 发言处理器 */
type UtteranceHandler = (
  utterance: Utterance,
  classification: UtteranceClassification,
  ctx: DispatchContext
) => Promise<HandlerResult>;

interface DispatchContext {
  /** 当前会议会话 */
  session: MeetingSession;
  /** 状态机操作接口 */
  stateMachine: IMeetingStateMachine;
  /** 编辑守卫接口（PROPOSAL 类型的发言可能需要立即守卫评估） */
  editGuard: IEditGuard;
  /** 朗读控制接口（READ_COMMAND 类型使用） */
  documentReader: IDocumentReader;
}

interface DispatchResult {
  /** 处理是否成功 */
  success: boolean;
  /** 处理器返回的结果 */
  result: HandlerResult | null;
  /** 处理错误（success = false 时） */
  error: string | null;
  /** 处理耗时（毫秒） */
  durationMs: number;
}

// ============================================================
// M5 — EditGuard
// ============================================================

interface IEditGuard {
  /**
   * 评估一条决议的编辑风险等级（§4.3 守卫决策树）。
   * 纯同步计算，不调用外部服务。
   */
  evaluate(decision: Decision, session: MeetingSession): GuardResult;

  /**
   * 执行编辑（含前置校验 → 执行 → 回读验证）。
   * 完整流程见 §4.3。
   * @returns 编辑操作记录（含执行结果）
   * @throws EditGuardError 前置校验失败（调用方应转为友好提示）
   */
  execute(decision: Decision, approval: EditApproval): Promise<EditOperation>;

  /**
   * 校验目标文本在当前文档中的存在性和唯一性。
   * 若目标文本出现多次，返回歧义警告。
   */
  validateTarget(decision: Decision): Promise<TargetValidation>;
}

/** 人工确认结果 */
interface EditApproval {
  /** 确认人 ID */
  approverId: Id;
  /** 确认人角色 */
  approverRole: SpeakerRole;
  /** 确认时间 */
  approvedAt: Timestamp;
  /** 是否批准执行 */
  approved: boolean;
  /** 备注（拒绝时必填原因） */
  note: string | null;
}

/** 目标校验结果 */
interface TargetValidation {
  /** 是否通过校验 */
  valid: boolean;
  /** 目标文本在文档中出现的次数（0 = 未找到） */
  occurrenceCount: number;
  /** 出现位置列表（occurrenceCount > 1 时提供，供人工选择） */
  occurrences: DocumentSegment[];
  /** 段落哈希是否匹配（false = 文档已被外部修改） */
  hashMatches: boolean;
}

// ============================================================
// M6 — DocumentReader
// ============================================================

interface IDocumentReader {
  /**
   * 执行朗读指令。
   * 根据 action 分发到内部子流程。
   */
  executeCommand(cmd: ReadCommand): Promise<ReadResult>;

  /**
   * 注册朗读进度回调。
   * 每读完一个段落触发一次，用于 Word 滚动高亮同步。
   */
  onProgress(handler: (progress: ReadProgress) => void): void;

  /** 当前是否正在朗读 */
  isReading(): boolean;

  /** 获取当前朗读位置 */
  getCurrentPosition(): ReadPosition | null;
}

interface ReadResult {
  success: boolean;
  /** 执行的动作 */
  action: ReadCommand['action'];
  /** 失败原因（success = false 时） */
  error: string | null;
}

interface ReadProgress {
  /** 当前朗读的段落索引 */
  paragraphIndex: number;
  /** 段内字符偏移 */
  charOffset: number;
  /** 段落总字符数 */
  paragraphTotalChars: number;
  /** 已朗读段落数 / 总段落数 */
  completedCount: number;
  totalCount: number;
}

interface ReadPosition {
  paragraphIndex: number;
  charOffset: number;
}

// ============================================================
// M7 — AuditLogger
// ============================================================

interface IAuditLogger {
  /**
   * 追加一条审计记录。
   * 自动计算链式哈希，写入加密存储。
   * 同步返回，内部队列异步刷盘。
   */
  log(entry: Omit<AuditEntry, 'seq' | 'entryHash' | 'prevHash'>): void;

  /**
   * 查询会话的全部审计记录（按 seq 升序）。
   */
  query(sessionId: Id): Promise<AuditEntry[]>;

  /**
   * 导出审计日志为 JSON 文件。
   * 包含完整性验证（链式哈希校验）。
   */
  export(sessionId: Id, filePath: string): Promise<ExportResult>;

  /**
   * 按时间轴回放修改过程。
   * 返回按时间排序的编辑操作序列，用于回放界面。
   */
  getReplayTimeline(sessionId: Id): Promise<ReplayEvent[]>;
}

interface ExportResult {
  success: boolean;
  filePath: string;
  /** 总条目数 */
  entryCount: number;
  /** 哈希链完整性校验结果 */
  integrityCheck: boolean;
  error: string | null;
}

interface ReplayEvent {
  timestamp: Timestamp;
  type: 'edit' | 'decision' | 'utterance';
  payload: EditPayload | DecisionPayload | UtterancePayload;
}

// ============================================================
// M8 — SpeakerManager
// ============================================================

interface ISpeakerManager {
  /**
   * 会前注册说话人。
   * 录入声纹、设置角色。
   */
  registerSpeaker(input: RegisterSpeakerInput): Promise<Speaker>;

  /**
   * 将 ASR diarization 标签映射到已注册说话人。
   * 未匹配到任何已注册声纹时，自动创建 UNKNOWN 说话人。
   */
  resolveSpeaker(diarizationLabel: string, embedding: Float32Array): Speaker;

  /**
   * 秘书手动标注未识别说话人的身份和角色。
   */
  assignRole(speakerId: Id, role: SpeakerRole, displayName: string): Promise<Speaker>;

  /** 获取当前会话的所有说话人 */
  getSpeakers(sessionId: Id): Speaker[];
}

interface RegisterSpeakerInput {
  displayName: string;
  role: SpeakerRole;
  /** 声纹样本音频文件路径（至少 5 秒清晰语音的 WAV 文件） */
  voiceSamplePath: string;
}
```

### 3.2 与 dsh-office 的交互接口

dsh-office 是外部开源插件，本项目通过其公开的 **Tool 调用接口** 进行交互。所有调用均通过 DSH Agent Loop 的 `tool call` 机制发起。

```typescript
// ============================================================
// dsh-office 交互接口
// ============================================================

/**
 * dsh-office 提供的 Word 操作工具集。
 * 通过 DSH Agent Loop 的 ctx.invoke('office_xxx', args) 调用。
 */
interface IDshOfficeClient {
  /**
   * 读取文档全部段落文本。
   * dsh-office tool: "office_read"
   * 
   * 用途：§4.5 回读验证、DocumentReader 朗读原文获取。
   * 大文档自动分页，聚合后返回。
   */
  officeRead(docPath?: string): Promise<OfficeReadResult>;

  /**
   * 在文档中查找目标文本。
   * dsh-office tool: "office_find"
   * 
   * 用途：编辑前置校验——确认目标文本存在且唯一。
   * 返回所有出现位置，支持正则和纯文本两种模式。
   */
  officeFind(args: {
    pattern: string;
    isRegex: boolean;
    /** 限定搜索范围的起始段落（可选） */
    fromParagraph?: number;
  }): Promise<OfficeFindResult>;

  /**
   * 执行文本替换。
   * dsh-office tool: "office_replace"
   * 
   * 用途：EditGuard 执行 REPLACE / DELETE 类型编辑。
   * 替换时保留目标文本的原有格式（字体、字号等）。
   */
  officeReplace(args: {
    find: string;
    replace: string;
    /** 若 find 出现多次，指定替换第几个（0-based；省略 = 替换全部） */
    occurrence?: number;
  }): Promise<OfficeEditResult>;

  /**
   * 在锚点位置插入文本。
   * dsh-office tool: "office_insert"
   * 
   * 用途：EditGuard 执行 INSERT 类型编辑。
   */
  officeInsert(args: {
    anchor: string;
    text: string;
    position: 'before' | 'after';
    /** 若锚点出现多次，指定第几个（0-based；省略 = 使用第一个） */
    occurrence?: number;
  }): Promise<OfficeEditResult>;

  /**
   * 获取指定段落的当前文本（含格式信息）。
   * dsh-office tool: "office_read_paragraph"
   * 
   * 用途：编辑后回读验证——获取执行后文本，与预期比对。
   */
  officeReadParagraph(paragraphIndex: number): Promise<OfficeParagraphResult>;

  /**
   * 开启/关闭 Word 修订痕迹（TrackRevisions）。
   * dsh-office tool: "office_set_track_revisions"
   * 
   * 用途：会议开始时开启修订痕迹，使所有编辑在 Word 中留痕。
   * 开启后，每次编辑自动生成修订记录（修订人 = Word 登录用户）。
   */
  officeSetTrackRevisions(enabled: boolean): Promise<OfficeBasicResult>;

  /**
   * 开始一个自定义撤销组。
   * dsh-office tool: "office_begin_undo_group"
   * 
   * 用途：FR-P1-05——将一批编辑组织为一个撤销单元。
   * 返回组 ID，后续编辑自动归入该组。
   */
  officeBeginUndoGroup(label: string): Promise<OfficeBasicResult & { groupId: string }>;

  /**
   * 结束自定义撤销组。
   * dsh-office tool: "office_end_undo_group"
   */
  officeEndUndoGroup(groupId: string): Promise<OfficeBasicResult>;

  /**
   * 滚动 Word 视图到指定段落并高亮。
   * dsh-office tool: "office_scroll_to_paragraph"
   * 
   * 用途：FR-P1-06 文档定位同步——朗读到哪段，Word 滚动并高亮。
   */
  officeScrollToParagraph(args: {
    paragraphIndex: number;
    highlight: boolean;
    /** 高亮颜色（RGB hex，默认 "FFFF00" = 黄色） */
    highlightColor?: string;
  }): Promise<OfficeBasicResult>;

  /**
   * 获取 Word 文档的 COM 连接状态。
   * dsh-office tool: "office_health_check"
   * 
   * 用途：心跳检测——Word 被意外关闭时及时感知。
   */
  officeHealthCheck(): Promise<OfficeBasicResult & { wordAvailable: boolean }>;
}

// ---- dsh-office 返回类型 ----

interface OfficeReadResult {
  success: boolean;
  /** 全文文本（按段落分隔） */
  paragraphs: string[];
  /** 总段落数 */
  paragraphCount: number;
  /** 全文哈希（SHA-256） */
  documentHash: string;
  error: string | null;
}

interface OfficeFindResult {
  success: boolean;
  /** 匹配次数 */
  matchCount: number;
  /** 每次匹配的位置详情 */
  matches: DocumentSegment[];
  error: string | null;
}

interface OfficeEditResult {
  success: boolean;
  /** 编辑后的段落索引 */
  paragraphIndex: number;
  /** 编辑后的段落文本 */
  paragraphText: string;
  /** 编辑后段落哈希 */
  paragraphHash: string;
  error: string | null;
}

interface OfficeParagraphResult {
  success: boolean;
  paragraphIndex: number;
  text: string;
  hash: string;
  error: string | null;
}

interface OfficeBasicResult {
  success: boolean;
  error: string | null;
}
```

### 3.3 与 ASR 服务的接口

FunASR 以独立 Python 服务运行，Node.js 端通过 **WebSocket** 进行流式通信。

```typescript
// ============================================================
// FunASR 流式识别服务接口
// ============================================================

/**
 * FunASR WebSocket 客户端。
 * 生命周期：connect → sendAudio(*) → recvPartial/recvFinal → close
 */
interface IFunAsrClient {
  /**
   * 建立 WebSocket 连接并初始化识别会话。
   * 发送配置参数（采样率、热词表、VAD 参数）。
   */
  connect(config: AsrSessionConfig): Promise<void>;

  /**
   * 发送音频帧（16kHz / 16bit / 单声道 PCM）。
   * 异步非阻塞，内部维护发送队列。
   */
  sendAudio(pcmFrame: Int16Array): void;

  /**
   * 通知服务端该语音段已结束（检测到 VAD 静音段）。
   * 触发服务端输出最终识别结果。
   */
  signalSegmentEnd(): void;

  /** 接收一条部分识别结果（is_final = false） */
  onPartialResult(handler: (result: AsrPartialResult) => void): void;

  /** 接收一条最终识别结果（is_final = true） */
  onFinalResult(handler: (result: AsrFinalResult) => void): void;

  /** 关闭连接 */
  close(): Promise<void>;
}

/** ASR 会话配置 */
interface AsrSessionConfig {
  /** 采样率（固定 16000） */
  sampleRate: 16000;
  /** 热词表：会议术语、人名、项目专有名词 */
  hotwords: Record<string, number>;
  /** 是否启用说话人区分（diarization） */
  enableDiarization: boolean;
  /** VAD 静音判定阈值（毫秒），超过则切分语音段 */
  vadSilenceThresholdMs: number;
  /** 最大单段时长（毫秒），防止过长段落影响延迟 */
  maxSegmentDurationMs: number;
  /** ITN（逆文本规范化）：数字/标点转换开关 */
  enableITN: boolean;
}

/** 部分识别结果（流式中间输出） */
interface AsrPartialResult {
  /** 当前最优文本猜测（可能变化） */
  text: string;
  /** 当前语音段 ID */
  segmentId: string;
  /** 当前段起始时间戳（音频帧时间） */
  startTime: number;
}

/** 最终识别结果（语音段结束后的确定输出） */
interface AsrFinalResult {
  /** 最终文本 */
  text: string;
  /** 语音段 ID */
  segmentId: string;
  /** 起始/结束时间（音频帧时间，毫秒） */
  startTime: number;
  endTime: number;
  /** 识别置信度 [0, 1] */
  confidence: Confidence;
  /** 说话人标签（diarization 输出，如 "SPK_0"；未启用时为 null） */
  speakerLabel: string | null;
  /** 与其他段的overlap比例 [0, 1] */
  overlapRatio: number;
}
```

### 3.4 与 TTS 的接口

System.Speech 通过 .NET 互操作层封装为 Node.js 可调用的本地服务进程（通过 stdin/stdout JSON-RPC 通信）。

```typescript
// ============================================================
// TTS 服务接口（System.Speech 封装）
// ============================================================

/**
 * TTS 播放器。
 * 封装 System.Speech.Synthesis.SpeechSynthesizer。
 */
interface ITtsPlayer {
  /**
   * 初始化 TTS 引擎。
   * 加载语音库、设置默认语速音量。
   */
  initialize(config: TtsConfig): Promise<void>;

  /**
   * 朗读一段文本（同步阻塞直到朗读完成或被中断）。
   * 
   * 实现细节：
   * 1. 将文本分句（按标点切分）
   * 2. 逐句调用 System.Speech 合成
   * 3. 每句合成后同时输出音频和参考信号（供 AEC）
   * 4. 检查中断标志，若被打断则立即停止
   * 
   * @param text 要朗读的文本
   * @param position 段落位置信息（用于进度回调）
   * @returns 朗读结果（完成/被中断/出错）
   */
  speak(text: string, position: ReadPosition): Promise<SpeakResult>;

  /**
   * 立即停止当前朗读。
   * 同步调用，延迟 < 300ms。
   */
  stop(): void;

  /**
   * 暂停当前朗读（System.Speech 原生支持）。
   * 与 stop() 的区别：pause 可 resume，stop 不可恢复。
   */
  pause(): void;

  /** 继续被暂停的朗读 */
  resume(): void;

  /** 设置语速（0.5 ~ 2.0） */
  setRate(rate: number): void;

  /** 设置音量（0 ~ 100） */
  setVolume(volume: number): void;

  /**
   * 注册朗读进度回调（按句触发）。
   */
  onSpeakProgress(handler: (progress: TtsSpeakProgress) => void): void;

  /**
   * 注册状态变更回调。
   */
  onStateChanged(handler: (state: TtsState) => void): void;
}

/** TTS 配置 */
interface TtsConfig {
  /** 语音名称（如 "Microsoft Huihui Desktop"） */
  voiceName: string;
  /** 语速（0.5 ~ 2.0，默认 1.0） */
  rate: number;
  /** 音量（0 ~ 100，默认 80） */
  volume: number;
  /** 音频输出设备 ID（默认系统默认设备） */
  outputDeviceId: string | null;
}

/** 朗读结果 */
interface SpeakResult {
  /** 是否完整读完 */
  completed: boolean;
  /** 是否被中断 */
  interrupted: boolean;
  /** 中断源发言 ID（被人类打断时记录） */
  interruptedBy: Id | null;
  /** 已朗读的字符数 */
  charsSpoken: number;
  /** 错误信息（出错时） */
  error: string | null;
}

/** TTS 朗读进度 */
interface TtsSpeakProgress {
  /** 段落索引 */
  paragraphIndex: number;
  /** 段内字符偏移 */
  charOffset: number;
  /** 当前朗读的句子文本 */
  currentSentence: string;
  /** 已朗读字符数 / 段落总字符数 */
  spokenChars: number;
  totalChars: number;
}

/** TTS 状态 */
enum TtsState {
  IDLE = 'IDLE',
  SPEAKING = 'SPEAKING',
  PAUSED = 'PAUSED',
  STOPPED = 'STOPPED',
}
```

---

## 4. 关键算法/流程设计

### 4.1 发言分类算法（规则 + LLM 混合）

**设计原则**：不是每句话都触发 LLM 推理。规则引擎先行覆盖高确定性模式，仅将模糊发言交给 LLM，在准确率和延迟/成本间取得平衡。

```
输入: Utterance u
输出: UtteranceClassification

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

阶段 1: 快速规则匹配（同步，< 5ms）

  按优先级依次尝试规则集（命中即返回）：

  R1 [打断] 文本 ∈ {"停", "等一下", "等等", "停一下", "别念了", "暂停"}
      → 返回 { type: INTERRUPTION, method: "rule", confidence: 1.0 }

  R2 [朗读] 文本匹配 /(念|读|播放|朗读|从头|从开始).{0,10}(一遍|一下|开始)?/
      → 返回 { type: READ_COMMAND, method: "rule", confidence: 0.95 }

  R3 [同意] 文本长度 ≤ 10 且匹配 /^(可以|同意|没问题|就这么定|好|行|没问题|按这个改|OK|嗯)$/
      → 返回 { type: AGREEMENT, method: "rule", confidence: 0.95 }

  R4 [反对] 文本匹配 /(不同意|反对|保留|不能改|不对|不妥|应该保留)/
      → 返回 { type: OBJECTION, method: "rule", confidence: 0.90 }

  R5 [裁决] 说话人角色 = LEADER 且 文本匹配 /(决定|就这么办|按.{1,4}意见|多数|裁决)/
      → 返回 { type: ARBITRATION, method: "rule", confidence: 0.90 }

  R6 [闲聊过滤] 文本匹配 /(天气|吃饭|休息|累|冷|热|手机|快递|外卖)/
      → 返回 { type: CHITCHAT, method: "rule", confidence: 0.90 }

  R7 [定位引用] 文本匹配 /(第[一二三四五六七八九十\d]+[条章节款])|刚才|上面|前面|那个/
      → 标记为 REFERENCE，暂存上下文

  若无一命中 → 进入阶段 2

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

阶段 2: LLM 语义分类（异步，~500ms）

  仅对阶段 1 未命中的发言调用 LLM。

  Prompt 设计（few-shot，使用当前会议上下文）：

    系统提示:
      你是会议发言分类器。将输入的发言分类为以下类型之一：
      PROPOSAL(修改建议), AGREEMENT(同意), OBJECTION(反对),
      ARBITRATION(裁决), READ_COMMAND(朗读指令), CHITCHAT(闲聊),
      UNCLEAR(无法确定)。

      如果是 PROPOSAL，提取实体：
      - target: 修改目标位置（如"第二条"）
      - original: 原文中被修改的文本
      - replacement: 替换后的新文本

    用户提示:
      [会议上下文摘要]
      文档: {document_name}
      当前议题: {active_topics_summary}
      最近发言: {last_3_utterances}

      [待分类发言]
      说话人角色: {speaker_role}
      内容: "{utterance_text}"

      以 JSON 格式返回分类结果。

  LLM 输出解析:
    { "type": "PROPOSAL", "confidence": 0.85,
      "entities": { "target": "第二条", "original": "国际领先水平",
                    "replacement": "满足任务书要求" } }

  降级策略:
    - LLM 不可用（网络断开/超时）→ 返回 { type: UNCLEAR, method: "rule" }
    - LLM 置信度 < 0.6 → 返回 { type: UNCLEAR }，提示秘书人工介入

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

阶段 3: 后处理（同步）

  若分类结果为 PROPOSAL 且包含 REFERENCE 类前置发言:
    → 合并解析：将 REFERENCE 的定位信息合并到 PROPOSAL 的 entities.target

  若分类结果为 UNCLEAR 且置信度 < 0.5:
    → 面板显示"未识别发言"，秘书可手动指定类型

  返回最终 UtteranceClassification
```

### 4.2 议题状态转换逻辑（伪代码）

```
状态转换合法性表（source → 允许的 targets）：

  INITIAL → { PROPOSED }                          // 创建议题
  PROPOSED → { DISCUSSING, CONFIRMED, FAILED }    // 讨论开始 / 直接通过 / 异常
  DISCUSSING → { CONFLICTED, CONFIRMED, FAILED }  // 出现反对 / 共识达成 / 异常
  CONFLICTED → { CONFIRMED, DISCUSSING, FAILED }  // 组长裁决 / 继续讨论 / 放弃
  CONFIRMED → { EXECUTING, DISCUSSING }           // 守卫通过→执行 / 讨论重启
  EXECUTING → { APPLIED, FAILED }                 // 执行成功 / 执行失败
  APPLIED → { VERIFIED, REVOKED, FAILED }         // 回读一致 / 撤销 / 回读不一致
  VERIFIED → { REVOKED }                          // 事后撤销
  REVOKED → {}                                    // 终态
  FAILED → { DISCUSSING }                         // 失败后重新讨论

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

函数 transitionTopic(topicId, targetStatus, trigger):

  topic ← getTopic(topicId)
  currentStatus ← topic.status

  // ---- 步骤 1: 合法性校验 ----
  if targetStatus ∉ ALLOWED_TRANSITIONS[currentStatus]:
    logAudit(ERROR, "非法状态转换", { from, to, topicId })
    throw InvalidTransitionError(currentStatus, targetStatus)

  // ---- 步骤 2: 前置条件检查 ----
  switch targetStatus:
    case CONFIRMED:
      // 必须有活跃提案
      assert topic.activeProposal ≠ null, "无提案不可确认"
      // 若从 CONFLICTED 进入，触发者必须是 LEADER 角色
      if currentStatus = CONFLICTED:
        assert trigger.speakerRole = LEADER, "冲突状态仅组长可裁决"

    case EXECUTING:
      // 守卫必须已评估且通过
      assert topic.decision.guardResult ≠ null
      assert topic.decision.guardResult.requiresConfirmation = false
          OR 人工确认已收到 (EditApproval.approved = true)

    case APPLIED:
      // 编辑必须成功执行
      assert trigger.result = SUCCESS

    case VERIFIED:
      // 回读必须与预期一致
      assert trigger.result = SUCCESS

  // ---- 步骤 3: 执行转换 ----
  topic.status ← targetStatus
  topic.statusHistory.append({
    from: currentStatus, to: targetStatus,
    triggeredBy: trigger.utteranceId ?? null,
    at: now(),
    note: generateTransitionNote(currentStatus, targetStatus, trigger)
  })
  topic.updatedAt ← now()

  // ---- 步骤 4: 副作用（根据目标状态触发） ----
  switch targetStatus:
    case CONFIRMED:
      // 生成决议
      decision ← createDecision(topic, trigger)
      topic.decision ← decision
      logAudit(DECISION_CONFIRMED, decision)

      // 触发守卫评估
      guardResult ← editGuard.evaluate(decision, session)
      decision.guardResult ← guardResult
      logAudit(GUARD_EVALUATED, guardResult)

      if guardResult.requiresConfirmation:
        // 弹出人工确认（等待秘书/组长操作）
        emitUIEvent('CONFIRMATION_REQUIRED', { decision, guardResult })
      else:
        // 低风险 → 自动推进到 EXECUTING
        transitionTopic(topicId, EXECUTING, { type: 'guard_passed', guardResult })

    case EXECUTING:
      // 触发编辑执行（异步）
      emitEvent('EXECUTE_EDIT', { decisionId: topic.decision.id })

    case APPLIED:
      // 触发回读验证（异步）
      emitEvent('VERIFY_EDIT', { operationId: trigger.operationId })

    case VERIFIED:
      // 更新 L3 记忆
      session.memory.L3.executedDecisionIds.append(topic.decision.id)

    case FAILED:
      // 面板报警
      emitUIEvent('EXECUTION_FAILED', { topicId, reason: trigger.note })

  // ---- 步骤 5: 审计 ----
  logAudit(TOPIC_STATUS_CHANGED, { topicId, from, to, trigger })

  return topic
```

### 4.3 编辑守卫决策树

```
输入: Decision d（含 finalEdit 内容）、MeetingSession s
输出: GuardResult（风险等级 + 是否需要人工确认）

                    ┌─────────────┐
                    │  收到决议    │
                    └──────┬──────┘
                           │
                           ▼
              ┌────────────────────────┐
              │ finalEdit 是否涉及     │
              │ 数字/物理量/单位?      │──── 是 ───→ RISK = HIGH
              │ HIGH_RISK_PATTERNS[0]  │             确认人 = LEADER
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 是否涉及条款编号?       │──── 是 ───→ RISK = HIGH
              │ HIGH_RISK_PATTERNS[1]  │             确认人 = LEADER
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 是否涉及验收结论?       │──── 是 ───→ RISK = HIGH
              │ (通过/合格/优秀/...)   │             确认人 = LEADER
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 是否涉及经费金额?       │──── 是 ───→ RISK = HIGH
              │ HIGH_RISK_PATTERNS[3]  │             确认人 = LEADER
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 是否涉及技术水平评级?   │──── 是 ───→ RISK = HIGH
              │ (国际领先/国内先进...) │             确认人 = LEADER
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 编辑类型是否为 DELETE   │──── 是 ───→ RISK = MEDIUM
              │ 且删除长度 > 20 字符?   │             确认人 = SECRETARY
              └──────────┬─────────────┘
                         │ 否
                         ▼
              ┌────────────────────────┐
              │ 替换文本长度与原文     │──── 差异>50% ──→ RISK = MEDIUM
              │ 长度差异 > 50%?        │                  确认人 = SECRETARY
              └──────────┬─────────────┘
                         │ 否
                         ▼
                    ┌─────────────┐
                    │  RISK = LOW  │
                    └──────┬──────┘
                           │
                           ▼
              ┌──────────────────────────────┐
              │  session.config.            │
              │  autoExecuteLowRisk?         │
              │                              │
              │  true ──→ requiresConfirm    │
              │           = false            │
              │                              │
              │  false ──→ requiresConfirm   │
              │            = true            │
              │            确认人 = SECRETARY │
              └──────────────────────────────┘
```

**执行完整流程**（GuardResult 确定后）：

```
函数 execute(decision, approval):

  // ═══ 步骤 1: 前置校验 ═══
  validation ← dshOffice.officeFind({ pattern: decision.finalEdit.find, isRegex: false })

  if validation.matchCount = 0:
    return EditOperation { result: TARGET_NOT_FOUND, ... }

  if validation.matchCount > 1:
    // 尝试用段落哈希消歧
    target ← validation.matches.find(m => m.paragraphHash = decision.topic.target.paragraphHash)
    if target = null:
      // 无法唯一确定，需要人工选择
      emitUIEvent('AMBIGUOUS_TARGET', { matches: validation.matches })
      return EditOperation { result: VALIDATION_FAILED, ... }

  // 校验段落哈希（检测文档是否被外部修改）
  paragraph ← dshOffice.officeReadParagraph(target.paragraphIndex)
  if paragraph.hash ≠ decision.topic.target.paragraphHash:
    emitUIEvent('DOC_MODIFIED_EXTERNALLY', { expectedHash, actualHash })
    return EditOperation { result: VALIDATION_FAILED, ... }

  // ═══ 步骤 2: 权限确认 ═══
  guard ← decision.guardResult
  if guard.requiresConfirmation:
    assert approval ≠ null, "需要人工确认但未收到"
    assert approval.approved = true, "人工拒绝执行"
    assert approval.approverRole = guard.requiredConfirmerRole,
           "确认人角色不符：需要 {guard.requiredConfirmerRole}，实际 {approval.approverRole}"
    logAudit(HUMAN_APPROVAL, approval)

  // ═══ 步骤 3: 执行编辑 ═══
  dshOffice.officeBeginUndoGroup(`Decision-${decision.id}`)

  switch decision.finalEdit.kind:
    case REPLACE:
      editResult ← dshOffice.officeReplace({
        find: decision.finalEdit.find,
        replace: decision.finalEdit.replace,
        occurrence: 0  // 使用第一个匹配（已在步骤 1 消歧）
      })
    case DELETE:
      editResult ← dshOffice.officeReplace({
        find: decision.finalEdit.find,
        replace: "",
        occurrence: 0
      })
    case INSERT:
      editResult ← dshOffice.officeInsert({
        anchor: decision.finalEdit.insertAnchor,
        text: decision.finalEdit.replace,
        position: decision.finalEdit.insertPosition,
        occurrence: 0
      })

  if editResult.success = false:
    dshOffice.officeEndUndoGroup(...)
    return EditOperation { result: COM_ERROR, error: editResult.error, ... }

  // ═══ 步骤 4: 回读验证（§4.5） ═══
  verifyResult ← verifyReadback(decision, editResult)
  dshOffice.officeEndUndoGroup(...)

  return verifyResult
```

### 4.4 共识判断逻辑

```
输入: Topic t（含关联发言链 utteranceIds）、Speaker[] participants
输出: ConsensusType 或 null（未达成共识）

共识判断在每次相关发言（PROPOSAL / AGREEMENT / OBJECTION / ARBITRATION）处理后触发。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

算法: evaluateConsensus(topic)

  // 提取讨论链中的立场发言
  positions ← topic.utteranceIds
    .map(id → getUtterance(id))
    .filter(u → u.classification.type ∈ {AGREEMENT, OBJECTION, ARBITRATION})
    .filter(u → u.confidence ≥ 0.6)  // 过滤低置信度

  agreeCount     ← positions.filter(type = AGREEMENT).length
  objectionCount ← positions.filter(type = OBJECTION).length
  arbitrations   ← positions.filter(type = ARBITRATION)

  // ---- 规则 1: 组长裁决（最高优先级） ----
  if arbitrations.length > 0:
    latestArb ← arbitrations.last()
    if latestArb.speakerRole = LEADER:
      // 检查裁决是否在最新提案之后（过时裁决无效）
      if latestArb.timestamp > topic.activeProposal.createdAt:
        return ARBITRATED  // 组长裁决，共识达成

  // ---- 规则 2: 反对意见存在 → 未达成共识 ----
  if objectionCount > 0:
    // 存在反对 → 需要组长裁决才能确认
    return null  // 保持 DISCUSSING 或 CONFLICTED

  // ---- 规则 3: 无异议快速通过 ----
  if agreeCount = 0 AND objectionCount = 0:
    // 提案发出后无任何人表态
    // 若提案人是 LEADER 角色 → 视为 DIRECT_CONFIRM
    if topic.activeProposal.proposer.role = LEADER:
      return ARBITRATED
    // 否则继续等待（不主动确认）
    return null

  // ---- 规则 4: 一致同意 ----
  if objectionCount = 0 AND agreeCount ≥ 1:
    // 检查所有参与者是否都表态同意
    activeSpeakers ← participants.filter(role ∈ {EXPERT, LEADER})
   表态Speakers   ← positions.map(speakerId).unique()
    unresponsive   ← activeSpeakers.filter(s ∉ 表态Speakers)

    if unresponsive.length = 0 AND agreeCount = activeSpeakers.length:
      return UNANIMOUS  // 全员一致同意

    if agreeCount ≥ 2:
      return MAJORITY   // 多数同意（≥2 人明确同意且无反对）

  // ---- 默认: 未达成共识 ----
  return null

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

共识确认后处理:

  consensusType ← evaluateConsensus(topic)
  if consensusType ≠ null:
    // 更新议题状态 → CONFIRMED
    transitionTopic(topic.id, CONFIRMED, {
      type: 'utterance',
      utteranceId: lastPosition.id,
      speakerRole: lastPosition.speakerRole
    })

  else if objectionCount > 0 AND topic.status = DISCUSSING:
    // 出现反对 → 标记冲突
    transitionTopic(topic.id, CONFLICTED, ...)
```

### 4.5 回读验证算法

```
输入: Decision d、OfficeEditResult editResult
输出: EditOperation（含验证结果）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

函数 verifyReadback(decision, editResult):

  // ═══ 步骤 1: 获取编辑后实际文本 ═══
  if editResult.success:
    actual ← dshOffice.officeReadParagraph(editResult.paragraphIndex)
  else:
    // COM 调用失败，无回读必要
    return EditOperation { result: COM_ERROR, ... }

  // ═══ 步骤 2: 构建预期文本 ═══
  expected ← buildExpectedText(decision, editResult)
  // buildExpectedText:
  //   REPLACE → beforeText.replace(find, replace)
  //   DELETE  → beforeText.replace(find, "")
  //   INSERT  → beforeText 在锚点前/后插入文本

  // ═══ 步骤 3: 比对 ═══
  if actual.text = expected:
    return EditOperation {
      result: SUCCESS,
      beforeText: decision.beforeText,
      afterText: actual.text,
      beforeHash: decision.beforeHash,
      afterHash: actual.hash,
      ...
    }

  // ═══ 步骤 4: 不一致 → 分析差异类型 ═══
  diffType ← analyzeDiff(expected, actual.text)

  switch diffType:
    case "missing":
      // 目标文本仍未被替换 — 编辑可能未生效
      logAudit(ERROR, "回读验证失败：编辑未生效", { decisionId })
      return EditOperation { result: READBACK_MISMATCH, ... }

    case "partial":
      // 部分替换 — 可能存在多处匹配，仅替换了一处
      logAudit(ERROR, "回读验证失败：部分替换", { decisionId })
      emitUIEvent('READBACK_WARNING', { decisionId, expected, actual: actual.text })
      return EditOperation { result: READBACK_MISMATCH, ... }

    case "unexpected":
      // 文本与预期完全不同 — 文档可能被外部修改
      logAudit(ERROR, "回读验证失败：文档内容异常", { decisionId })
      emitUIEvent('READBACK_ALERT', { decisionId, expected, actual: actual.text })
      return EditOperation { result: READBACK_MISMATCH, ... }

  // ═══ 步骤 5: 触发状态更新 ═══
  // 成功 → 议题推进到 VERIFIED
  // 失败 → 议题标记 FAILED，等待人工处理
```

---

## 5. 错误处理策略

### 5.1 错误码体系

```
错误码格式: VWRA-{模块}-{序号}
  VWRA = VoiceWordReviewAgent
  模块 = M1~M8
  序号 = 三位数字
```

#### M1 AudioService 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M1-001` | `MicPermissionDenied` | 麦克风权限被拒绝 | 弹出系统设置引导；用户授权后自动重试 |
| `VWRA-M1-002` | `MicDeviceNotFound` | 未检测到音频输入设备 | 提示检查 USB 麦克风连接；进入"仅编辑模式"（无监听） |
| `VWRA-M1-003` | `AudioBufferOverflow` | 音频缓冲溢出（消费速度不足） | 丢弃最旧帧，记录警告；连续 3 次则重启采集管道 |
| `VWRA-M1-004` | `AecInitFailed` | 回声消除器初始化失败 | 降级为无 AEC 模式（风险：打断检测误触发）；面板显著提示 |

#### M2 TranscriptService 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M2-001` | `AsrServiceOffline` | FunASR 服务不可达 | 自动重连（指数退避：1s→2s→4s→8s，上限 30s）；重连失败 → 提示检查 Python 服务 |
| `VWRA-M2-002` | `AsrTimeout` | 识别超时（单段 > 30s 无输出） | 强制结束当前段，标记 `is_final=true, confidence=0`；继续后续识别 |
| `VWRA-M2-003` | `LowConfidence` | 识别置信度过低 (< 0.5) | 不触发自动修改；面板显示低置信度标记；纳入人工处理队列 |

#### M3 MeetingStateMachine 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M3-001` | `InvalidTransition` | 非法状态转换（如 APPLIED → PROPOSED） | 拒绝转换，写入审计日志，面板警告；状态机保持当前状态 |
| `VWRA-M3-002` | `TopicNotFound` | 引用的议题不存在 | 若来自发言上下文 → 自动创建新议题；否则忽略并记录 |
| `VWRA-M3-003` | `ContextOverflow` | 会议上下文超出 LLM token 限制 | 触发滚动摘要压缩（保留最近 200 条发言 + 压缩摘要） |
| `VWRA-M3-004` | `SessionCorrupted` | 会话数据损坏（内存状态不一致） | 从审计日志重建会话状态；无法重建 → 提示结束当前会议并开启新会话 |

#### M4 AgentDispatcher 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M4-001` | `LlmUnavailable` | LLM 服务不可用（网络断开/超时） | 降级为纯规则分类；面板提示"LLM 离线，使用规则模式"；网络恢复后自动升级 |
| `VWRA-M4-002` | `LlmResponseInvalid` | LLM 返回格式不合法 | 重试一次（修正 Prompt 要求严格 JSON）；仍失败 → 标记 UNCLEAR |
| `VWRA-M4-003` | `DispatchTimeout` | 发言分发处理超时 (> 10s) | 跳过该发言，记录警告；不阻塞后续发言处理 |

#### M5 EditGuard 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M5-001` | `TargetNotFound` | 目标文本在 Word 中不存在 | 拒绝执行；面板提示"目标文本不存在，可能已被手动修改"；议题状态 → FAILED |
| `VWRA-M5-002` | `TargetAmbiguous` | 目标文本出现多次，无法消歧 | 弹出选择列表，秘书手动选择目标位置 |
| `VWRA-M5-003` | `HashMismatch` | 段落哈希与预期不一致 | 文档已被外部修改；刷新文档缓存，重新校验；仍不一致 → 拒绝执行 |
| `VWRA-M5-004` | `ComError` | Word COM 通信错误 | 重试 1 次；仍失败 → 检查 Word 是否关闭（health check）；Word 关闭 → 提示重新打开 |
| `VWRA-M5-005` | `ReadbackMismatch` | 回读验证不一致 | 标记 FAILED；面板显示预期 vs 实际对比；人工检查后决定重试或放弃 |
| `VWRA-M5-006` | `DocUnavailable` | Word 文档已关闭或不可访问 | 暂停编辑功能；监听和朗读不受影响；提示用户重新打开文档后自动恢复 |
| `VWRA-M5-007` | `ApprovalRoleMismatch` | 确认人角色与守卫要求不符 | 拒绝执行；面板提示需要组长/秘书确认 |

#### M6 DocumentReader 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M6-001` | `TtsInitFailed` | TTS 引擎初始化失败 | 尝试备选 TTS（Edge TTS）；均失败 → 禁用朗读功能，编辑功能不受影响 |
| `VWRA-M6-002` | `DocReadFailed` | 从 Word 读取文档失败 | 重试 1 次；失败 → 提示检查 Word 状态 |
| `VWRA-M6-003` | `EmptyDocument` | 文档为空或无可读内容 | 朗读模块提示"文档为空"；不执行朗读 |
| `VWRA-M6-004` | `TtsPlaybackError` | TTS 播放出错（音频设备异常） | 尝试切换输出设备；失败 → 停止朗读并提示检查音频设备 |

#### M7 AuditLogger 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M7-001` | `StorageFull` | 存储空间不足 | 提前预警（剩余 < 10% 时）；清理旧会话导出文件（需用户确认） |
| `VWRA-M7-002` | `IntegrityBroken` | 哈希链校验失败 | 标记损坏位置；从最后一个有效条目恢复；报告数据丢失范围 |

#### M8 SpeakerManager 错误码

| 错误码 | 名称 | 说明 | 恢复策略 |
|--------|------|------|----------|
| `VWRA-M8-001` | `VoiceprintTooShort` | 声纹样本时长不足 (< 5s) | 提示重新录入；使用默认 UNKNOWN 角色继续会议 |

### 5.2 全局错误恢复原则

```
┌─────────────────────────────────────────────────────┐
│                  错误恢复三层机制                       │
│                                                     │
│  L1 — 自动重试                                      │
│    瞬时错误（网络抖动、COM 忙）自动重试               │
│    策略：指数退避，最多 3 次                           │
│                                                     │
│  L2 — 优雅降级                                      │
│    核心服务不可用时，降级到备选方案                    │
│    LLM 离线 → 规则模式                                │
│    TTS A 故障 → TTS B                                 │
│    AEC 故障 → 无 AEC + 保守打断检测                   │
│                                                     │
│  L3 — 人工介入                                      │
│    无法自动恢复时，面板提示 + 操作引导                  │
│    所有 L3 错误均写入审计日志                         │
└─────────────────────────────────────────────────────┘
```

---

## 6. 配置管理

### 6.1 配置层级

```
┌──────────────────────────────────────────────┐
│            配置来源优先级（高 → 低）             │
│                                              │
│  1. 会话实时配置 (SessionConfig)              │
│     └─ 会议中通过面板调整，仅当前会话生效        │
│                                              │
│  2. 项目配置文件 (vwr.config.json)            │
│     └─ 项目根目录，随项目版本控制               │
│                                              │
│  3. 用户全局配置 (~/.vwr/config.json)         │
│     └─ 用户级默认，跨项目生效                   │
│                                              │
│  4. 内置默认值 (DEFAULT_CONFIG)               │
│     └─ 代码中硬编码，所有配置项的 fallback      │
└──────────────────────────────────────────────┘
```

### 6.2 完整配置类型定义

```typescript
/**
 * 全局应用配置 — 所有可配置项的完整定义。
 * 文件名：vwr.config.json（项目级）或 ~/.vwr/config.json（用户级）
 */
interface AppConfig {
  /** ========== ASR 配置 ========== */
  asr: {
    /** ASR 引擎：'funasr' | 'sensevoice' | 'iflytek' */
    engine: 'funasr' | 'sensevoice' | 'iflytek';
    /** FunASR WebSocket 服务地址 */
    serviceUrl: string;
    /** 采样率（固定 16000，不可修改） */
    sampleRate: 16000;
    /** 热词表：术语/人名/项目专有名词 → 权重 */
    hotwords: Record<string, number>;
    /** 是否启用说话人区分 */
    enableDiarization: boolean;
    /** VAD 静音切分阈值（毫秒） */
    vadSilenceMs: number;
    /** 置信度阈值：低于此值不触发自动修改 */
    confidenceThreshold: number;
    /** 是否启用逆文本规范化（数字/标点） */
    enableITN: boolean;
  };

  /** ========== LLM 配置 ========== */
  llm: {
    /** 默认模式：'cloud' (DeepSeek API) | 'local' (Ollama) | 'auto' */
    mode: 'cloud' | 'local' | 'auto';
    /** 云端配置 */
    cloud: {
      apiKey: string;
      baseUrl: string;
      model: string;
      /** 请求超时（毫秒） */
      timeoutMs: number;
    };
    /** 本地配置 */
    local: {
      baseUrl: string;       // 默认 http://localhost:11434
      model: string;         // 默认 qwen2.5:7b
      timeoutMs: number;
    };
    /** 分类器 Prompt 模板路径 */
    promptTemplatePath: string;
  };

  /** ========== TTS 配置 ========== */
  tts: {
    /** 首选引擎：'system-speech' | 'edge-tts' | 'cosyvoice' */
    engine: 'system-speech' | 'edge-tts' | 'cosyvoice';
    /** 语音名称 */
    voiceName: string;
    /** 语速（0.5 ~ 2.0） */
    rate: number;
    /** 音量（0 ~ 100） */
    volume: number;
    /** 音频输出设备 ID（null = 系统默认） */
    outputDeviceId: string | null;
  };

  /** ========== Word / dsh-office 配置 ========== */
  word: {
    /** dsh-office 插件名称（Cordis 注册名） */
    pluginName: string;
    /** 是否在会议开始时自动开启 TrackRevisions */
    autoEnableTrackRevisions: boolean;
    /** 编辑后是否自动保存文档 */
    autoSave: boolean;
    /** 自动保存间隔（毫秒）；0 = 仅手动保存 */
    autoSaveIntervalMs: number;
  };

  /** ========== 音频配置 ========== */
  audio: {
    /** 输入设备 ID（null = 系统默认麦克风） */
    inputDeviceId: string | null;
    /** 是否启用声学回声消除 */
    enableAEC: boolean;
    /** AEC 算法：'webrtc' | 'nlms' */
    aecAlgorithm: 'webrtc' | 'nlms';
    /** 打断检测灵敏度 */
    interruptSensitivity: 'low' | 'normal' | 'high';
  };

  /** ========== 编辑守卫配置 ========== */
  guard: {
    /** 高风险正则规则列表（可扩展） */
    highRiskPatterns: string[];
    /** 是否自动执行低风险修改（默认 false = 全部确认） */
    autoExecuteLowRisk: boolean;
    /** 回读验证重试次数 */
    verifyMaxRetries: number;
    /** 编辑超时（毫秒），超时则标记失败 */
    editTimeoutMs: number;
  };

  /** ========== 审计与存储配置 ========== */
  audit: {
    /** 审计日志存储路径 */
    storageDir: string;
    /** 加密密钥路径（AES-256-GCM） */
    encryptionKeyPath: string;
    /** 单次导出最大条目数（防止内存溢出） */
    maxExportEntries: number;
  };

  /** ========== 性能配置 ========== */
  performance: {
    /** 滚动摘要触发的发言数阈值 */
    summaryTriggerCount: number;
    /** 发言历史环形缓冲大小 */
    utteranceBufferSize: number;
    /** 并发 LLM 请求上限 */
    maxConcurrentLlmRequests: number;
  };

  /** ========== UI 配置 ========== */
  ui: {
    /** 面板语言：'zh-CN' | 'en-US' */
    language: 'zh-CN' | 'en-US';
    /** 决议列表面板字体大小 */
    panelFontSize: number;
    /** 是否显示实时波形 */
    showWaveform: boolean;
    /** 确认弹窗自动关闭时间（秒）；0 = 不自动关闭 */
    confirmDialogTimeoutSec: number;
  };
}

/**
 * 递归 Partial：将对象所有层级属性设为可选。
 * 用于配置文件合并（AppConfigInput）。
 */
type DeepPartial<T> = {
  [P in keyof T]?: T[P] extends object ? DeepPartial<T[P]> : T[P];
};

/** 配置文件中所有字段均为可选，与 DEFAULT_CONFIG 深合并 */
type AppConfigInput = DeepPartial<AppConfig>;
```

### 6.3 内置默认值

```typescript
/**
 * 默认配置 — 所有配置项的 fallback 值。
 * 用户配置和项目配置通过深合并覆盖这些默认值。
 */
const DEFAULT_CONFIG: AppConfig = {
  asr: {
    engine: 'funasr',
    serviceUrl: 'ws://localhost:10095',      // FunASR 默认 WebSocket 端口
    sampleRate: 16000,
    hotwords: {},
    enableDiarization: true,
    vadSilenceMs: 800,                       // 800ms 静音切分
    confidenceThreshold: 0.5,
    enableITN: true,
  },
  llm: {
    mode: 'cloud',                           // 默认云端（质量优先）
    cloud: {
      apiKey: '',                            // 用户必须配置
      baseUrl: 'https://api.deepseek.com/v1',
      model: 'deepseek-chat',
      timeoutMs: 10000,
    },
    local: {
      baseUrl: 'http://localhost:11434',
      model: 'qwen2.5:7b',
      timeoutMs: 15000,
    },
    promptTemplatePath: './prompts/classifier.txt',
  },
  tts: {
    engine: 'system-speech',
    voiceName: 'Microsoft Huihui Desktop',   // 中文女声
    rate: 1.0,
    volume: 80,
    outputDeviceId: null,
  },
  word: {
    pluginName: 'dsh-office',
    autoEnableTrackRevisions: true,          // 会议开始自动开启修订痕迹
    autoSave: true,
    autoSaveIntervalMs: 30000,               // 每 30 秒自动保存
  },
  audio: {
    inputDeviceId: null,
    enableAEC: true,                         // 必须启用（防回声循环）
    aecAlgorithm: 'webrtc',
    interruptSensitivity: 'normal',
  },
  guard: {
    highRiskPatterns: [
      // 物理量+单位
      '\\d+(\\.\\d+)?\\s*(ms|s|min|h|km|m|mm|GHz|MHz|dB|dBZ)',
      // 条款编号
      '第[一二三四五六七八九十\\d]+条',
      // 验收结论
      '(通过|不通过|合格|不合格|优秀|良好)',
      // 经费金额
      '[0-9]+(\\.[0-9]+)?\\s*(万元|亿元|万|亿)',
      // 技术水平评级
      '(国际领先|国内领先|国际先进|国内先进)',
    ],
    autoExecuteLowRisk: false,               // 默认全部手动确认
    verifyMaxRetries: 1,
    editTimeoutMs: 5000,
  },
  audit: {
    storageDir: '~/.vwr/audit',
    encryptionKeyPath: '~/.vwr/keys/audit.key',
    maxExportEntries: 10000,
  },
  performance: {
    summaryTriggerCount: 150,                // 150 条发言触发滚动摘要
    utteranceBufferSize: 200,                // L2 层环形缓冲
    maxConcurrentLlmRequests: 2,             // 防止 LLM 并发过高
  },
  ui: {
    language: 'zh-CN',
    panelFontSize: 14,
    showWaveform: true,
    confirmDialogTimeoutSec: 0,              // 确认弹窗不自动关闭（安全考虑）
  },
};
```

### 6.4 配置文件加载流程

```
1. 启动时按优先级合并配置：
   finalConfig = deepMerge(DEFAULT_CONFIG, userConfig, projectConfig)

2. 配置校验：
   - 必填项检查（如 cloud.apiKey 在 cloud 模式下必填）
   - 数值范围检查（如 confidenceThreshold ∈ [0, 1]）
   - 路径合法性检查
   → 校验失败：使用默认值并警告

3. 配置热更新：
   - 会话中通过面板修改 → 仅更新 SessionConfig（内存）
   - 配置文件修改 → 下一会话生效（不热加载，避免运行时不稳定）

4. 配置持久化：
   - 会话中修改的配置 → 可选保存到项目配置文件
   - 首次运行 → 自动生成带注释的默认配置文件模板
```

---

## 附录 A：术语表

| 术语 | 英文 | 说明 |
|------|------|------|
| 议题 | Topic | 一条评审意见的讨论单元，有独立状态机 |
| 提案 | Proposal | 从发言中提取的结构化修改意图 |
| 决议 | Decision | 已达成共识、待执行或已执行的修改决定 |
| 守卫 | EditGuard | 编辑前的风险校验和权限确认机制 |
| 回读验证 | Readback Verification | 编辑后从 Word 重新读取文本，与预期比对 |
| 五层记忆 | Five-Layer Memory | L1 实时缓冲 → L5 全局上下文的记忆模型 |
| 滚动摘要 | Rolling Summary | 长会议中定期压缩历史发言为摘要 |
| 修订痕迹 | TrackRevisions | Word 原生修订记录功能 |
| 声纹 | Voiceprint | 说话人的声学特征向量 |
| 回声消除 | AEC | Acoustic Echo Cancellation，防止 TTS 被重新采集 |

---

## 附录 B：文档变更记录

| 版本 | 日期 | 作者 | 变更内容 |
|------|------|------|----------|
| v1.0 | 2026-12-06 | 架构组 | 初始版本，基于 VWR-REQ-001 v1.0 和 VWR-FAS-002 v1.0 |
