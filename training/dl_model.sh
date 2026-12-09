#!/bin/bash
cd ~/models/Qwen3-1.7B || exit 1
for f in model-00001-of-00002.safetensors model-00002-of-00002.safetensors model.safetensors.index.json; do
  wget -q -c --timeout=30 "https://modelscope.cn/models/Qwen/Qwen3-1.7B/resolve/master/$f" || echo "FAIL $f"
done
ls -la
