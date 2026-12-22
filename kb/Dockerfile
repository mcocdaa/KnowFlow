# syntax=docker/dockerfile:1.7
# KnowFlow Headless KB Service — stateless CPU-only multi-stage image.
# Build context: kb/

FROM python:3.12-slim AS builder

WORKDIR /build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /bin/uv

RUN uv venv /opt/venv

# Install package dependencies (including PostgreSQL+pgvector backend) for Docker layer caching.
COPY pyproject.toml ./
RUN uv pip install --python /opt/venv/bin/python --no-cache -r pyproject.toml --extra postgres

# Install knowflow-kb package (console script: /opt/venv/bin/knowflow-kb).
COPY src ./src
RUN uv pip install --python /opt/venv/bin/python --no-cache --no-deps .


FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR="/tmp" \
    KNOWFLOW_KB_HOST="0.0.0.0" \
    KNOWFLOW_KB_PORT="8080" \
    KNOWFLOW_KB_SNAPSHOT_ROOT="/data/kb/snapshots" \
    FASTEMBED_CACHE_PATH="/tmp/knowflow-cache/fastembed" \
    HF_HOME="/tmp/knowflow-cache/huggingface"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 knowflow \
    && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home --home-dir /home/knowflow knowflow \
    && mkdir -p /data/kb/snapshots /data/kb/models /tmp/knowflow-cache/fastembed /tmp/knowflow-cache/huggingface \
    && chown -R 10001:10001 /app /data/kb /tmp/knowflow-cache \
    && chmod 1777 /tmp

COPY --from=builder --chown=10001:10001 /opt/venv /opt/venv

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('KNOWFLOW_KB_PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3)" || exit 1

ENTRYPOINT ["knowflow-kb", "serve"]
