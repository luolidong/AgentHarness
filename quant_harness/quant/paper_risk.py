"""Independent deterministic pre-trade limits for a single cash-only paper account."""
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from quant_harness.quant.market import decimal_text, decimal_value


@dataclass(frozen=True)
class RiskLimits:
    max_order_notional: Decimal
    max_position_pct: Decimal
    max_drawdown_pct: Decimal

    def __post_init__(self):
        for name, lo, hi, places in (
            ("max_order_notional", "0.01", "1000000000000", 2),
            ("max_position_pct", "0.0001", "100", 4),
            ("max_drawdown_pct", "0.0001", "100", 4),
        ):
            object.__setattr__(self, name, decimal_value(getattr(self, name),
                minimum=Decimal(lo), maximum=Decimal(hi), places=places, label=name))

    def payload(self):
        return {name: decimal_text(getattr(self, name)) for name in
                ("max_order_notional", "max_position_pct", "max_drawdown_pct")}

    @classmethod
    def from_payload(cls, value):
        if not isinstance(value, dict) or set(value) != {
            "max_order_notional", "max_position_pct", "max_drawdown_pct"
        }:
            raise ValueError("invalid risk limits")
        return cls(**value)


def check_order(*, side, quantity, execution_price, mark, fee, cash, shares, limits: RiskLimits):
    """Return a stable rejection reason or None; test signal and fill independently."""
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        if (side not in {"buy", "sell"} or type(quantity) is not int or quantity <= 0
                or type(shares) is not int or shares < 0 or not isinstance(limits, RiskLimits)
                or any(not isinstance(v, Decimal) or not v.is_finite()
                       for v in (execution_price, mark, fee, cash))
                or execution_price <= 0 or mark <= 0 or fee < 0 or cash < 0):
            return "invalid_order"
        notional = quantity * execution_price
        if notional > limits.max_order_notional:
            return "order_notional"
        if side == "sell":
            if quantity > shares:
                return "insufficient_position"
            if cash + notional < fee:
                return "insufficient_cash"
            # A reducing sale need not restore the entire position limit in one fill.
            return None
        cash_after = cash - notional - fee
        if cash_after < 0:
            return "insufficient_cash"
        position = (shares + quantity) * mark
        equity = cash_after + position
        if equity <= 0 or position * 100 > equity * limits.max_position_pct:
            return "position_limit"
        return None


def drawdown_exceeded(equity: Decimal, peak: Decimal, limits: RiskLimits) -> bool:
    # Compare against previous closing high-water mark, including the initial cash.
    return (peak - equity) * 100 >= peak * limits.max_drawdown_pct
