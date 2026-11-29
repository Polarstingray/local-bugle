# The Local Bugle: single-container deployment (design: Environment Overview, NFR Portability).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Optional: bundle the Claude Code CLI for the "claude_code" LLM backend (Claude
# subscription auth instead of an API key). Off by default to keep the image slim:
#   docker build --build-arg INSTALL_CLAUDE_CODE=true .
ARG INSTALL_CLAUDE_CODE=false
ARG CLAUDE_CODE_VERSION=latest
# Uses the standalone native build (no Node.js), copied onto PATH for all users.
RUN if [ "$INSTALL_CLAUDE_CODE" = "true" ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends curl ca-certificates \
        && curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_CODE_VERSION}" \
        && cp -L /root/.local/bin/claude /usr/local/bin/claude \
        && rm -rf /root/.local/share/claude /root/.local/bin/claude /root/.cache \
        && apt-get purge -y curl && apt-get autoremove -y \
        && rm -rf /var/lib/apt/lists/* \
        && claude --version; \
    fi

# Install dependencies first for better layer caching, then the package itself.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin bugle \
    && mkdir -p /data \
    && chown bugle:bugle /data

# All persistent state (SQLite DB, papers, archive, logs) lives on this volume.
VOLUME ["/data"]

# Bind the configuration API on all interfaces inside the container; publish the
# port only on your LAN (see docker-compose.yml).
ENV LOCAL_BUGLE_DATA_DIR=/data \
    LOCAL_BUGLE_API__HOST=0.0.0.0 \
    LOCAL_BUGLE_API__PORT=8420

USER bugle
EXPOSE 8420

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('LOCAL_BUGLE_API__PORT', '8420'), timeout=4)"]

ENTRYPOINT ["local-bugle"]
CMD ["--data-dir", "/data"]
