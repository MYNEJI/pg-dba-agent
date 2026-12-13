"""The app container gets an explicit environment allowlist, never the whole .env."""

from __future__ import annotations

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"

# Credentials the agent must never hold as plain variables (it gets role URLs instead).
FORBIDDEN = {
    "POSTGRES_PASSWORD",
    "APP_USER_PASSWORD",
    "APP_DATABASE_URL",
    "AGENT_RO_PASSWORD",
    "TELEMETRY_WRITER_PASSWORD",
}


def app_service() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]["app"]


def test_app_has_no_env_file() -> None:
    assert "env_file" not in app_service()


def test_app_environment_is_an_allowlist() -> None:
    env = app_service()["environment"]
    assert isinstance(env, dict)
    assert not FORBIDDEN & env.keys()
    assert {"ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "AGENT_PROMPT_VERSION"} <= env.keys()
    assert env["AGENT_RO_DATABASE_URL"].startswith("postgresql://agent_ro:")
    assert env["TELEMETRY_DATABASE_URL"].startswith("postgresql://telemetry_writer:")
    allowed_prefixes = ("ANTHROPIC_", "AGENT_", "PRICE_", "MCP_", "TELEMETRY_DATABASE_URL")
    assert all(k.startswith(allowed_prefixes) for k in env), sorted(env)
