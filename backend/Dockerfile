# Stage 1: Builder
FROM python:3.14-slim@sha256:fb83750094b46fd6b8adaa80f66e2302ecbe45d513f6cece637a841e1025b4ca AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Install build dependencies and apply OS security patches
# (apt-get upgrade pulls patched openssl/libssl3/libcurl from the Debian
#  security suite, clearing base-image CVEs flagged by Trivy code scanning)
RUN apt-get update && apt-get upgrade -y && \
    apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install uv
RUN pip install --no-cache-dir uv==0.11.2

# Copy dependency files and README (needed by pyproject.toml)
COPY pyproject.toml uv.lock README.md ./

# Install the locked runtime dependencies. `uv pip install .` ignored uv.lock and
# pulled SQLAlchemy 2.1, whose default postgresql:// driver (psycopg 3) the
# image does not ship, so migrations crashed at container start.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --locked --no-dev --no-install-project

# Stage 2: Production
FROM python:3.14-slim@sha256:fb83750094b46fd6b8adaa80f66e2302ecbe45d513f6cece637a841e1025b4ca AS production

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:/usr/lib/postgresql/17/bin:$PATH" \
    PYTHONPATH=/app

# SECURITY: Apply OS security patches to the shipped image. The base image's
# openssl/libssl3/libcurl/libxml2 etc. carry CVEs (e.g. CVE-2026-45447 OpenSSL
# PKCS7_verify UAF) until upgraded against the Debian security suite. This is
# the layer that clears the Trivy code-scanning alerts on the backend image.
# postgresql-client: pg_dump, pg_restore and psql for in-app backup and restore. pg_dump
# refuses a newer server, so keep the major version in step with postgres/Dockerfile (17 is
# also what Debian trixie, this image's base, ships).
RUN apt-get update && apt-get upgrade -y && \
    apt-get install -y --no-install-recommends postgresql-client-17 && \
    rm -rf /var/lib/apt/lists/*

# SECURITY: Remove unnecessary binaries from base image that carry CVEs
# - gosu: Go binary for privilege dropping (17 CVEs from Go stdlib)
#   We use the USER instruction instead, gosu is never invoked
# - pip/setuptools: Not needed at runtime (UV installs in builder stage)
#   Eliminates pip path traversal CVE
RUN rm -f /usr/local/bin/gosu /usr/local/sbin/gosu && \
    pip uninstall -y pip setuptools 2>/dev/null || true && \
    rm -rf /usr/local/lib/python3*/ensurepip

# Create non-root user with explicit UID/GID
RUN groupadd -r -g 1000 kidney-api && \
    useradd -r -u 1000 -g kidney-api -m -s /bin/bash kidney-api

WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder /opt/venv /opt/venv

# Remove pip/setuptools from the virtual environment copied from builder
RUN rm -rf /opt/venv/lib/python3*/site-packages/pip* \
           /opt/venv/lib/python3*/site-packages/setuptools* \
           /opt/venv/bin/pip*

# Copy application code
COPY --chown=kidney-api:kidney-api . .

# Create writable directories for caching and bulk data downloads.
# In production, these are overridden by named Docker volumes (backend_cache
# and backend_data) defined in docker-compose.prod.yml to persist bulk
# downloads (~600 MB), HTTP cache, release exports and backups across container
# recreations.
# Volumes must be owned by uid=1000 (kidney-api).
RUN mkdir -p /app/.cache /app/data && chown kidney-api:kidney-api /app/.cache /app/data

# Switch to non-root user
USER 1000:1000

# Health check using Python instead of curl (no curl in production image).
# Uses /health (not /api/health) - this is the actual endpoint defined in
# backend/app/main.py; the /api prefix only applies to resource routers.
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"]

EXPOSE 8000

# Entrypoint runs migrations then starts the app
COPY --chown=kidney-api:kidney-api docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh
ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
