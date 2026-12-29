FROM ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b AS uv
FROM cgr.dev/chainguard/wolfi-base@sha256:046a67617955321254c25dcffa15f1e0d237249e244286edebf0e3a4ea526a22

RUN apk add --no-cache python-3.12 libstdc++ ca-certificates-bundle && \
    addgroup -S appuser && adduser -S -H -G appuser -h /app -s /sbin/nologin appuser

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    PATH="/app/.venv/bin:$PATH"

ARG INSTALL_RETRIEVAL=1
ARG INSTALL_KNOWLEDGE=0

COPY . /app
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --frozen --no-dev --package agent-runtime && \
    if [ "$INSTALL_KNOWLEDGE" = "1" ]; then \
        uv sync --frozen --no-dev --package agent-runtime --extra knowledge; \
    fi && \
    if [ "$INSTALL_RETRIEVAL" = "1" ]; then \
        uv pip install --python /app/.venv/bin/python --no-cache \
            --index-url https://download.pytorch.org/whl/cpu \
            "torch==2.12.0+cpu" && \
        uv pip install --python /app/.venv/bin/python --no-cache \
            "setuptools==81.0.0" "sentence-transformers==5.6.0" "transformers==5.25.0" \
            "tokenizers==0.23.3" "rank-bm25==0.2.2"; \
    fi && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8001
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health/live', timeout=3)"
CMD ["uvicorn", "agent_runtime.main:app", "--host", "0.0.0.0", "--port", "8001"]
