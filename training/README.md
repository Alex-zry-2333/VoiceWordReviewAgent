# training — 语义分类小模型微调与部署

用 Unsloth 在 **Qwen3-1.7B** 上微调 LoRA 适配器，导出 GGUF 后接入 Ollama，
替代大模型做评审口语的实时语义分类（单条 0.7–1.4 秒，可完全离线）。

## 文件

| 文件 | 说明 |
|------|------|
| `train_unsloth.py` | LoRA 微调脚本（Unsloth + TRL SFTTrainer），训练完自动导出 GGUF |
| `dl_model.sh` | 基座模型下载脚本（Qwen3-1.7B 分片 safetensors） |
| `ollama/Modelfile.vwr` | 生产模型 `vwr-classifier` 的 Ollama 配置（BF16，temp 0.1，ctx 4096） |
| `ollama/Modelfile.9b-4k` | `qwen3.5:9b-4k` — 数据生成/打标用的 4096 上下文派生 |
| `ollama/Modelfile.36-4k` | `qwen3.6:4k` — 同上 |

## 训练环境

- WSL2 (Ubuntu) + RTX 3060 12GB，uv venv：torch 2.7.1+cu126 / unsloth / trl 1.15.0 / gguf
- TRL 1.15.0 注意：`SFTConfig` 用 `max_length`、`warmup_steps`；`SFTTrainer` 用 `processing_class`
- 训练时长：437 样本 × 3 epochs ≈ 7 分钟（84 步）

```bash
# WSL2 内
python train_unsloth.py --data ~/vwr-data --model ~/models/Qwen3-1.7B --epochs 3
# 产物：~/vwr-out/gguf_gguf/Qwen3-1.7B.{BF16,Q4_K_M}.gguf
# （BF16 中间产物会被 Unsloth 清理，需用 llama.cpp convert_hf_to_gguf.py --outtype bf16 手动补转）
```

## 部署

GGUF 二进制（1.2–4GB）不入库。复现或获取后：

```bash
ollama create vwr-classifier -f training/ollama/Modelfile.vwr   # FROM 指向本地 GGUF 路径
```

服务端通过 `--llm-model vwr-classifier` 接入（见根目录 `启动评审服务.vbs`）。

## 版本记录与评估（6 典型案例）

| 版本 | 数据集 | 量化 | proposal | agreement | verdict | irrelevant | 备注 |
|------|--------|------|----------|-----------|---------|------------|------|
| v1 | 126 条 | F16 | ✅ | ✅ | ❌→agreement | ✅ | 基线 |
| v2 | 363 条 | Q4_K_M | ✅ | ✅ | ❌→proposal | ❌→reference | 补少数类后 verdict 仍错 |
| **v3** | **437 条** | **BF16** | ✅ | ✅ | ✅ | ✅ | **生产版本** |
| v3 | 437 条 | Q4_K_M | ✅ | ✅ | ✅ | ❌→reference | 量化损伤边界样本判断力 |

**关键结论**：Q4_K_M 量化会稳定误判 irrelevant（"中午去哪吃"→reference），
同权重 BF16 全部正确——边界样本对量化敏感，生产环境用 BF16。
