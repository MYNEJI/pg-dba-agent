"""Cost of a run from the configured prices. None (never 0) when a needed price is unset."""

from __future__ import annotations

from decimal import Decimal

from agent.config import Prices
from agent.models import Usage

MTOK = Decimal(1_000_000)


def run_cost(usage: Usage, prices: Prices) -> Decimal | None:
    """Input and output prices are always required. Cache prices are required only when
    the run actually read or wrote cache tokens."""
    if prices.input is None or prices.output is None:
        return None
    parts = [
        (usage.input_tokens, prices.input),
        (usage.output_tokens, prices.output),
        (usage.cache_read_input_tokens, prices.cache_read),
        (usage.cache_creation_input_tokens, prices.cache_write),
    ]
    total = Decimal(0)
    for tokens, price in parts:
        if tokens == 0:
            continue
        if price is None:
            return None
        total += Decimal(tokens) * price / MTOK
    return total.quantize(Decimal("0.000001"))
