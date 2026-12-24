FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser && \
    pip install --no-cache-dir "uv==0.11.26"

COPY . /app
ARG KNOWLEDGE_PROCESSING=false
ARG RUN_KNOWLEDGE=false
RUN if [ "$RUN_KNOWLEDGE" = "true" ] && [ "$KNOWLEDGE_PROCESSING" = "true" ]; then \
      uv sync --frozen --no-dev --package jobs-worker --extra rag --extra text-processing --extra indexing; \
    elif [ "$RUN_KNOWLEDGE" = "true" ]; then \
      uv sync --frozen --no-dev --package jobs-worker --extra rag; \
    elif [ "$KNOWLEDGE_PROCESSING" = "true" ]; then \
      uv sync --frozen --no-dev --package jobs-worker --extra text-processing --extra indexing; \
    else \
      uv sync --frozen --no-dev --package jobs-worker; \
    fi && chown -R appuser:appuser /app

USER appuser

CMD ["python", "-m", "jobs_worker.main"]
