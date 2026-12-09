"""Unsloth LoRA 微调 Qwen3-1.7B → 导出 GGUF（WSL2 + RTX 3060 12GB）。

用法（WSL2）：
    source ~/train-venv/bin/activate
    python ~/train_classifier.py --data ~/vwr-data --model ~/models/Qwen3-1.7B

产物：~/vwr-out/gguf/ 下的 Q4_K_M GGUF 文件 + Modelfile
"""
from __future__ import annotations

import argparse
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(Path.home() / "vwr-data"))
    ap.add_argument("--model", default=str(Path.home() / "models" / "Qwen3-1.7B"))
    ap.add_argument("--out", default=str(Path.home() / "vwr-out"))
    ap.add_argument("--epochs", type=float, default=3.0)
    ap.add_argument("--max-seq", type=int, default=4096)
    args = ap.parse_args()

    from datasets import load_dataset
    from trl import SFTConfig, SFTTrainer
    from unsloth import FastLanguageModel

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=args.model,
        max_seq_length=args.max_seq,
        load_in_4bit=True,
    )
    model = FastLanguageModel.get_peft_model(
        model,
        r=32,
        lora_alpha=32,
        lora_dropout=0.0,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"],
        use_gradient_checkpointing="unsloth",
    )

    ds = load_dataset("json", data_files={
        "train": str(Path(args.data) / "train.jsonl"),
        "val": str(Path(args.data) / "val.jsonl"),
    })

    def to_text(ex):
        return {"text": tokenizer.apply_chat_template(
            ex["messages"], tokenize=False, add_generation_prompt=False)}

    ds = ds.map(to_text)
    print(f"train={len(ds['train'])} val={len(ds['val'])}")
    print("样例预览:\n", ds["train"][0]["text"][:600])

    trainer = SFTTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=ds["train"],
        eval_dataset=ds["val"],
        args=SFTConfig(
            dataset_text_field="text",
            max_length=args.max_seq,
            per_device_train_batch_size=2,
            gradient_accumulation_steps=8,
            num_train_epochs=args.epochs,
            learning_rate=2e-4,
            lr_scheduler_type="cosine",
            warmup_steps=5,
            logging_steps=5,
            eval_strategy="epoch",
            bf16=True,
            output_dir=str(Path(args.out) / "ckpt"),
            save_strategy="no",
            report_to=[],
            seed=42,
        ),
    )
    trainer.train()

    gguf_dir = Path(args.out) / "gguf"
    gguf_dir.mkdir(parents=True, exist_ok=True)
    # 合并 LoRA 并导出 Q4_K_M GGUF
    model.save_pretrained_gguf(str(gguf_dir), tokenizer,
                               quantization_method="q4_k_m")
    ggufs = list(gguf_dir.glob("*.gguf"))
    print("GGUF 产物:", [str(p) for p in ggufs])

    if ggufs:
        (gguf_dir / "Modelfile").write_text(
            f'FROM ./{ggufs[0].name}\n'
            'PARAMETER temperature 0.1\n'
            'PARAMETER num_ctx 4096\n',
            encoding="utf-8")
        print("Modelfile 已生成。在 Windows 侧执行：")
        print(f'  copy the gguf, then: ollama create vwr-classifier -f Modelfile')


if __name__ == "__main__":
    main()
