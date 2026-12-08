# Research Hub 生产级容器镜像（多阶段精简构建，非 root 运行，内含 git 支持托管仓库）
FROM python:3.12-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /bin/uv

WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src ./src
COPY static ./static

RUN uv build --wheel --out-dir /dist

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RESEARCH_HUB_DATA_DIR=/data \
    RESEARCH_HUB_HOST=0.0.0.0 \
    RESEARCH_HUB_PORT=8770 \
    RESEARCH_HUB_ALLOW_LOCALHOST_NO_AUTH=0 \
    RESEARCH_HUB_PLAYGROUND_ALLOWED_PORTS=8780-8799 \
    RESEARCH_HUB_MCP_PROFILE=compact \
    RESEARCH_HUB_ENABLE_DEV_FEEDBACK=0

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin rh \
    && mkdir -p /data \
    && chown -R rh:rh /data

COPY --from=builder /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl \
    && rm -f /tmp/*.whl

USER rh
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8770

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8770/health', timeout=3)"

ENTRYPOINT ["rh", "serve", "--host", "0.0.0.0", "--port", "8770"]
