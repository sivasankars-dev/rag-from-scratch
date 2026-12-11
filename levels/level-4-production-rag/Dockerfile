FROM ghcr.io/astral-sh/uv:0.9.17@sha256:5cb6b54d2bc3fe2eb9a8483db958a0b9eebf9edff68adedb369df8e7b98711a2 AS uv
FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/rag
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/rag/levels/level-4-production-rag \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HOME=/tmp/huggingface
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY levels/level-4-production-rag/app ./levels/level-4-production-rag/app
COPY levels/level-4-production-rag/services ./levels/level-4-production-rag/services
COPY levels/level-4-production-rag/scripts ./levels/level-4-production-rag/scripts
COPY levels/level-4-production-rag/migrations ./levels/level-4-production-rag/migrations
COPY levels/level-4-production-rag/alembic.ini ./levels/level-4-production-rag/alembic.ini
WORKDIR /opt/rag/levels/level-4-production-rag
USER 10001:10001
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
