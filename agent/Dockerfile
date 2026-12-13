# Agent + MCP server in one image. The agent starts the MCP server as a child process
# (python -m mcp_server) over stdio. Build context is the repo root (see docker-compose.yml).
#
# Secrets are never part of the image: .env is excluded by .dockerignore and nothing here
# reads it. ANTHROPIC_API_KEY reaches the container only at runtime, through the app service's
# environment allowlist in docker-compose.yml.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
# Runtime dependencies only (no dev group). Platform markers in uv.lock keep Windows-only
# packages (pywin32) out of this Linux image.
RUN uv sync --frozen --no-dev

COPY mcp_server/ mcp_server/
COPY agent/ agent/

RUN useradd --create-home agent
USER agent
ENTRYPOINT ["/app/.venv/bin/python", "-m", "agent"]
