# datagen — 训练数据生成与评估

用本地 Ollama 的 `qwen3.5:9b` 批量生成"评审会口语 → 结构化语义"训练样本，
自动打标、校验、去重，产出与运行时完全一致的 chat messages 格式数据集。

## 文件

| 文件 | 说明 |
|------|------|
| `pipeline.py` | 数据生成流水线：生成 → 打标 → 质量校验 → 配额控制 |
| `eval_finetuned.py` | 微调模型评估脚本（6 个典型案例端到端打分） |
| `data/train.jsonl` | 训练集 437 条（messages 格式，system prompt 与运行时一致） |
| `data/val.jsonl` | 验证集 46 条 |

## 数据集分布（v3）

| 类型 | 训练 | 说明 |
|------|------|------|
| proposal | 220 | 修改建议（含 replace/delete/insert 结构化操作） |
| agreement | 62 | 附和共识 |
| objection | 35 | 反对/保留意见 |
| irrelevant | 33 | 与评审无关的闲聊 |
| verdict | 31 | 组长裁决（含"就按专家A说的改"采纳型） |
| read_aloud | 27 | 朗读请求 |
| reference | 23 | 引用文档内容 |
| interruption | 6 | 打断/暂停 |

## 用法

```bash
# 全量生成（每类默认配额，5-12 分钟）
python datagen/pipeline.py --per-type 20

# 只补少数类并合并进现有数据集（不覆盖）
python datagen/pipeline.py --only verdict,irrelevant --per-type 20 --append

# 评估微调模型
python datagen/eval_finetuned.py vwr-classifier
```

环境变量：`OLLAMA_HOST`（默认指向局域网 Ollama）、`--label-model` 可换打标模型。

## 质量校验规则

- JSON 必须可解析、type 必须合法
- proposal 必须带 operation；replace/delete 的 `old_text` 必须是文档原文子串
- 打标类型与目标类型不符的样本按打标类型保留，但不占该类配额
