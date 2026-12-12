"""Tunable thresholds of the MCP tools.

The table_stats flags are heuristics, not rules: they point the model at tables worth a
closer look. Defaults suit the demo database; override them with environment variables.
"""

from __future__ import annotations

import os


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return float(value) if value else default


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return int(value) if value else default


# table_stats: "high dead tuple ratio" when both hold.
DEAD_RATIO_FLAG = _env_float("MCP_DEAD_RATIO_FLAG", 0.2)
DEAD_TUPLES_FLAG = _env_int("MCP_DEAD_TUPLES_FLAG", 1000)

# table_stats: "read mostly by sequential scans" when all hold (and seq > index scans).
LARGE_TABLE_ROWS = _env_int("MCP_LARGE_TABLE_ROWS", 100_000)
MIN_SEQ_SCANS = _env_int("MCP_MIN_SEQ_SCANS", 20)
