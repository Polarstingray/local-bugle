# The Local Bugle: single-container deployment (design: Environment Overview, NFR Portability).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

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
