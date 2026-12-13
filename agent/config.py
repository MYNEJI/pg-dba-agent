"""Agent settings, all from the environment (.env). Nothing model- or price-specific is
hard-coded in the logic.

Limits keep one run from costing more than expected: a per-request timeout and retry
count for the Anthropic client, a wall-clock limit per run, a cap on cumulative input
tokens per run, and a maximum number of model turns.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import Decimal
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, field_validator

from agent.prompts import DEFAULT_PROMPT_VERSION, PROMPTS

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ConfigError(ValueError):
    """A required setting is missing or invalid."""


class Prices(BaseModel):
    """USD per million tokens. None = not configured."""

    model_config = ConfigDict(frozen=True)

    input: Decimal | None = None
    output: Decimal | None = None
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    model: str
    effort: Effort | None = None  # None: the model's default effort
    prompt_version: str = DEFAULT_PROMPT_VERSION  # a key of agent.prompts.PROMPTS
    max_turns: int = 8
    max_output_tokens: int = 16_000
    request_timeout_s: float = 60.0
    max_retries: int = 2
    run_timeout_s: float = 180.0
    max_input_tokens: int = 300_000  # uncached + cache read + cache write, all turns
    prices: Prices = Prices()
    agent_ro_url: str
    telemetry_url: str | None = None

    @field_validator("prompt_version")
    @classmethod
    def _known_prompt(cls, value: str) -> str:
        if value not in PROMPTS:
            raise ValueError(f"unknown prompt version {value!r}")
        return value

    @property
    def effort_label(self) -> str:
        return self.effort or "default"


def _get(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _number[T: (int, float, Decimal)](env: Mapping[str, str], name: str, kind: type[T]) -> T | None:
    value = _get(env, name)
    if value is None:
        return None
    try:
        number = kind(value)
    except (ValueError, ArithmeticError) as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if number <= 0:
        raise ConfigError(f"{name} must be positive")
    return number


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    model = _get(env, "ANTHROPIC_MODEL")
    if not model:
        raise ConfigError("ANTHROPIC_MODEL is not set")
    agent_ro_url = _get(env, "AGENT_RO_DATABASE_URL")
    if not agent_ro_url:
        raise ConfigError("AGENT_RO_DATABASE_URL is not set")
    effort = _get(env, "ANTHROPIC_EFFORT")
    if effort is not None and effort not in get_args(Effort):
        raise ConfigError(f"ANTHROPIC_EFFORT must be one of {', '.join(get_args(Effort))}")
    prompt_version = _get(env, "AGENT_PROMPT_VERSION") or DEFAULT_PROMPT_VERSION
    if prompt_version not in PROMPTS:
        raise ConfigError(f"AGENT_PROMPT_VERSION must be one of {', '.join(PROMPTS)}")

    optional: dict[str, object] = {
        "max_turns": _number(env, "AGENT_MAX_TURNS", int),
        "max_output_tokens": _number(env, "AGENT_MAX_OUTPUT_TOKENS", int),
        "request_timeout_s": _number(env, "ANTHROPIC_TIMEOUT_S", float),
        "max_retries": _get(env, "ANTHROPIC_MAX_RETRIES"),
        "run_timeout_s": _number(env, "AGENT_RUN_TIMEOUT_S", float),
        "max_input_tokens": _number(env, "AGENT_MAX_INPUT_TOKENS", int),
    }
    if optional["max_retries"] is not None:
        try:
            optional["max_retries"] = int(optional["max_retries"])  # 0 is allowed
        except ValueError as exc:
            raise ConfigError("ANTHROPIC_MAX_RETRIES must be an integer") from exc
    prices = Prices(
        input=_number(env, "PRICE_INPUT_PER_MTOK", Decimal),
        output=_number(env, "PRICE_OUTPUT_PER_MTOK", Decimal),
        cache_read=_number(env, "PRICE_CACHE_READ_PER_MTOK", Decimal),
        cache_write=_number(env, "PRICE_CACHE_WRITE_PER_MTOK", Decimal),
    )
    return Settings(
        model=model,
        effort=effort,
        prompt_version=prompt_version,
        prices=prices,
        agent_ro_url=agent_ro_url,
        telemetry_url=_get(env, "TELEMETRY_DATABASE_URL"),
        **{k: v for k, v in optional.items() if v is not None},
    )
