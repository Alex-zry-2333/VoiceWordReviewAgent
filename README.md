# VoiceWordReviewAgent

> AI 语音修改 Word 助手 — 实时会议感知型文档编辑智能体

## 概述

在评审会现场，专家组对 Word 文档进行口头修改。系统自动：

1. **听** — ASR 实时转写，区分发言人角色
2. **记** — 议题状态机追踪每条意见的全生命周期
3. **判** — 语义分类 + 共识检测（支持组长裁决）
4. **守** — 编辑守卫拦截高风险修改（数值/结论/签署）
5. **改** — 精准定位 Word 文本，执行编辑并验证
6. **念** — TTS 朗读当前原文，随时打断、跳段

## 架构

```
VoiceWordReviewAgent/
├── specs/
│   ├── 01-requirements.md     # 需求文档 VWR-REQ-001
│   └── 02-feasibility.md      # 可行性分析 VWR-FAS-002
├── src/
│   ├── types/index.ts         # 共享类型定义
│   ├── meeting/
│   │   ├── state-machine.ts   # 议题状态机 (13 tests ✓)
│   │   ├── decision-manager.ts# 决议管理器 (11 tests ✓)
│   │   └── coordinator.ts     # 会议协调器 (13 tests ✓)
│   ├── guard/
│   │   └── edit-guard.ts      # 编辑守卫 (15 tests ✓)
│   ├── editor/
│   │   └── word-adapter.ts    # Word 适配器 (11 tests ✓)
│   └── reader/
│       └── document-reader.ts # 文档朗读器
└── tests/                     # 63 tests, all passing
```

## 核心流程

```
ASR 转写 → 语义分类 → 路由处理
                        │
          ┌─────────────┼──────────────┐
          ▼             ▼              ▼
      修改建议        朗读指令        打断/暂停
          │             │              │
          ▼             ▼              ▼
     议题管理 ←──── 朗读打断/恢复
          │
          ▼
     共识检测 → 决议确认 → 守卫检查 → Word 编辑 → 验证
                                                   │
                                              朗读回听
```

## 守卫风险等级

| 级别 | 触发条件 | 行为 |
|------|---------|------|
| LOW | 普通措辞 | 直接执行 |
| MEDIUM | 决策性用语（建议/要求/决定） | 执行 + 记录 |
| HIGH | 数值/质量评级/物理量 | 人工确认后执行 |
| CRITICAL | 最终结论/签署/验收意见 | 必须逐字确认 |

## 快速开始

```bash
npm install
npm test        # 63 tests
npm run build   # TypeScript → dist/
```

## 技术栈

- **运行时**: Node.js ≥ 18, TypeScript 5.5
- **ASR**: FunASR (Paraformer) / Whisper
- **TTS**: System.Speech / Edge-TTS / CosyVoice
- **Word**: DSH office-* 工具 / Office.js
- **LLM**: Qwen2.5-7B (语义分类/指代消解)

## 设计参考

- **状态机**: Martin Fowler《Domain-Specific Languages》状态机模式
- **守卫模式**: Rust 所有权检查 + 航空 pre-flight checklist
- **会议感知**: Herbert Clark《Using Language》对话分析理论
