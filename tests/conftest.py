"""Shared fixtures. Tests run against the real compose database (make demo), not mocks.

Connection URLs come from the environment; `make test` / `uv run --env-file .env pytest`
loads them from .env.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator

import psycopg
import pytest


def database_url(env_var: str) -> str:
    url = os.environ.get(env_var)
    if not url:
        pytest.fail(f"{env_var} is not set: run tests with `uv run --env-file .env pytest`")
    return url


def connect(env_var: str) -> psycopg.Connection:
    try:
        return psycopg.connect(database_url(env_var), autocommit=True)
    except psycopg.OperationalError as exc:
        pytest.fail(f"cannot connect with {env_var} (is `make demo` running?): {exc}")


@pytest.fixture
def agent_ro() -> Iterator[psycopg.Connection]:
    with connect("AGENT_RO_DATABASE_URL") as conn:
        yield conn


@pytest.fixture
def app_user() -> Iterator[psycopg.Connection]:
    """Owner of the shop and kb schemas (chaos, runbook loader). Tests that write through it
    must roll back."""
    with connect("APP_DATABASE_URL") as conn:
        yield conn


@pytest.fixture
def telemetry_writer() -> Iterator[psycopg.Connection]:
    with connect("TELEMETRY_DATABASE_URL") as conn:
        yield conn


def wait_for[T](check: Callable[[], T | None], timeout_s: float = 30, interval_s: float = 1) -> T:
    """Poll `check` until it returns a truthy value. Live problems (chaos) need a moment
    after startup; polling avoids fixed sleeps that are either flaky or slow."""
    deadline = time.monotonic() + timeout_s
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {timeout_s}s: {check.__doc__ or check}")
        time.sleep(interval_s)
