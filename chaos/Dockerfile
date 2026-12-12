# Small image for the psycopg-only helper services: `chaos` (live problems) and
# `kb-loader` (loads runbooks/ into kb.runbooks once at startup). Same image, different command.
# Build context is the repo root (see docker-compose.yml) so the lock file is shared.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
# Only the `chaos` dependency group (psycopg), not the agent's dependencies.
RUN uv sync --frozen --only-group chaos

COPY chaos/run.py chaos/run.py
COPY kb/ kb/
COPY runbooks/ runbooks/

RUN useradd --create-home chaos
USER chaos
CMD ["/app/.venv/bin/python", "chaos/run.py"]
