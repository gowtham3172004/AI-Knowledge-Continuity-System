# syntax=docker/dockerfile:1
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/opt/fastembed-cache
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Bake the embedding model into the image so the first request does not download it (set to "" to skip).
ARG PRELOAD_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
RUN if [ -n "$PRELOAD_EMBEDDING_MODEL" ]; then \
      python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='$PRELOAD_EMBEDDING_MODEL')"; fi

COPY app ./app
COPY migrations ./migrations
COPY alembic.ini pyproject.toml ./
COPY scripts ./scripts
COPY examples ./examples

# Run as an unprivileged user; /data is the only writable location.
RUN useradd --create-home --uid 10001 aikcs && mkdir -p /data && chown -R aikcs /data /opt/fastembed-cache
USER aikcs
ENV DATA_DIR=/data NICEGUI_STORAGE_PATH=/data/.nicegui APP_ENV=production PORT=8080 TRUST_PROXY_HEADERS=true
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/api/v1/health'%os.environ.get('PORT','8080'),timeout=4)"
CMD ["sh", "-c", "exec uvicorn app.main:get_app --factory --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*'"]
