# StoreLink MCP server image — runs the FastMCP server over stdio.
FROM python:3.12-slim

# uv provides reproducible, lockfile-driven installs.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

# Install dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev
COPY src ./src
RUN uv sync --frozen --no-dev

# Environment defaults per CLAUDE.md (compose overrides DB/audit to a shared volume).
ENV STORELINK_SECRET_BACKEND=file \
    STORELINK_SECRET_DIR=/etc/storelink/keys \
    STORELINK_SECRET_TTL=300 \
    STORELINK_BACKEND=stub \
    STORELINK_STORES=47,102,3 \
    STORELINK_DB_PATH=/data/events.db \
    STORELINK_AUDIT_LOG=/data/audit.log \
    STORELINK_RETENTION_DAYS=30

# Default transport is stdio (an agent launches the server as a subprocess).
# Set STORELINK_TRANSPORT=streamable-http to expose the MCP endpoint on this port
# (docker-compose does this so an external client's traffic is captured).
EXPOSE 8080

# storelink-mcp is the installed console script (-> server.main()).
ENTRYPOINT ["storelink-mcp"]
