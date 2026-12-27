FROM ghcr.io/astral-sh/uv:0.11.32-python3.14-trixie-slim@sha256:c2971e36c3f826c5d0c59f009ecc5c2c5e90fe2ad2087d258b711cb7a453697f

ARG VERSION=1.0.0
ARG REVISION=unknown
ARG SOURCE=https://github.com/Artemon-line/ai-memory-hub

LABEL org.opencontainers.image.title="ai-memory-hub" \
      org.opencontainers.image.description="Local-first deterministic memory ingestion hub with FastAPI and MCP interfaces" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    UV_CACHE_DIR=/app/.uv-cache

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      apt=3.0.4 \
      bsdutils=1:2.41.5-0+deb13u1 \
      gzip=1.13-1+deb13u1 \
      libblkid1=2.41.5-0+deb13u1 \
      libapt-pkg7.0=3.0.4 \
      libc-bin=2.41-12+deb13u6 \
      libc6=2.41-12+deb13u6 \
      liblastlog2-2=2.41.5-0+deb13u1 \
      libmount1=2.41.5-0+deb13u1 \
      libpcre2-8-0=10.46-1~deb13u3 \
      libsmartcols1=2.41.5-0+deb13u1 \
      libsqlite3-0=3.46.1-7+deb13u2 \
      libssl3t64=3.5.10-1~deb13u1 \
      libzstd1=1.5.7+dfsg-1+deb13u1 \
      libuuid1=2.41.5-0+deb13u1 \
      login=1:4.16.0-2+really2.41.5-0+deb13u1 \
      login.defs=1:4.17.5-0+deb13u1 \
      mount=2.41.5-0+deb13u1 \
      openssl=3.5.10-1~deb13u1 \
      openssl-provider-legacy=3.5.10-1~deb13u1 \
      passwd=1:4.17.5-0+deb13u1 \
      perl-base=5.40.1-6+deb13u1 \
      util-linux=2.41.5-0+deb13u1 \
      zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./

RUN uv sync --frozen --no-dev --no-install-project

COPY memory ./memory
COPY examples/container/config.yaml /app/config.yaml

RUN uv sync --frozen --no-dev && \
    test -x /app/.venv/bin/aim && \
    /app/.venv/bin/python -c "import memory; from memory.cli import main; assert callable(main)" && \
    mkdir -p /app/data /app/logs /app/.uv-cache && \
    useradd --uid 1001 --gid 0 --home-dir /tmp --no-create-home \
      --shell /usr/sbin/nologin ai-memory-hub && \
    chgrp -R 0 /app && \
    chmod -R g=u /app && \
    chown -R 1001:0 /app/.uv-cache && \
    chmod -R g=u /app/.uv-cache

EXPOSE 8000

USER 1001

CMD ["/app/.venv/bin/aim", "serve", "--host", "0.0.0.0", "--port", "8000"]
