"""Deterministic descriptive price metrics (ratios, not trading performance)."""

from dataclasses import dataclass
from math import isfinite
from collections.abc import Sequence


@dataclass(frozen=True)
class PriceSummary:
    observations: int
    total_return: float
    max_drawdown: float


def summarize_prices(prices: Sequence[float]) -> PriceSummary:
    """Compute close-to-close return and peak-to-trough drawdown.

    Prices must be ordered by time and already adjusted where appropriate.
    No trades, cash flows, transaction costs or strategy signals are modeled.
    """
    if len(prices) < 2:
        raise ValueError("at least two prices are required")
    values: list[float] = []
    for price in prices:
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ValueError("prices must be finite positive numbers")
        try:
            value = float(price)
        except OverflowError as exc:
            raise ValueError("price outside supported range") from exc
        if not isfinite(value) or value <= 0:
            raise ValueError("prices must be finite positive numbers")
        values.append(value)

    total_return = values[-1] / values[0] - 1.0
    if not isfinite(total_return):
        raise ValueError("return outside supported range")
    peak = values[0]
    max_drawdown = 0.0
    for value in values:
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, 1.0 - value / peak)
    return PriceSummary(len(values), total_return, max_drawdown)
