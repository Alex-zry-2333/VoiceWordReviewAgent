# VoiceWordReviewAgent core — python:3.12-slim 多阶段构建
FROM python:3.12-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /install /usr/local
COPY app ./app
COPY static ./static

ENV PORT=8000 \
    HOST=0.0.0.0 \
    DOC_MODE=mock \
    EDIT_MODE=auto \
    OUTPUT_DIR=/app/output
VOLUME ["/app/output"]
EXPOSE 8000

# 容器内默认 mock 模式；真实 Word 由宿主机 word-agent 出站接入
CMD ["sh", "-c", "python -m app.server --port $PORT --host $HOST --mode $DOC_MODE --edit-mode $EDIT_MODE --output $OUTPUT_DIR"]
