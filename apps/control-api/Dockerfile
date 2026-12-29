FROM ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b AS uv
FROM cgr.dev/chainguard/wolfi-base@sha256:046a67617955321254c25dcffa15f1e0d237249e244286edebf0e3a4ea526a22

RUN apk add --no-cache python-3.12 libstdc++ ca-certificates-bundle && \
    addgroup -S appuser && adduser -S -H -G appuser -h /app -s /sbin/nologin appuser

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY . /app
ARG KNOWLEDGE_RETRIEVAL=false
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    if [ "$KNOWLEDGE_RETRIEVAL" = "true" ]; then \
        uv sync --frozen --no-dev --package control-api --extra retrieval; \
    else uv sync --frozen --no-dev --package control-api; fi && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=3)"
CMD ["uvicorn", "control_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
