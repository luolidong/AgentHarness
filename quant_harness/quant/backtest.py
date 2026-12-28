"""Deterministic, bounded daily research backtest (long-only, one asset).

The trusted engine owns accounting and execution. There are no external side
effects, broker APIs, dividends, splits, shorting, leverage or order books.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import hashlib
import math
import statistics
from collections.abc import Sequence
from typing import Any, Literal, Protocol

from quant_harness.quant.market import Bar, MarketSnapshot, canonical_json, decimal_text, decimal_value

ENGINE_VERSION = "daily-long-v1"
STRATEGY_VERSION = "1.0.0"
CENT = Decimal("0.01")
BPS = Decimal("10000")


class Strategy(Protocol):
    def target(self, history: Sequence[Bar]) -> Literal[0, 1]: ...


@dataclass(frozen=True)
class StrategySpec:
    name: str
    fast: int | None = None
    slow: int | None = None

    def __post_init__(self) -> None:
        if self.name == "buy-hold":
            if self.fast is not None or self.slow is not None:
                raise ValueError("buy-hold has no SMA parameters")
        elif self.name == "sma-cross":
            if (type(self.fast) is not int or type(self.slow) is not int
                    or not 1 <= self.fast < self.slow <= 1000):
                raise ValueError("SMA requires 1 <= fast < slow <= 1000")
        else:
            raise ValueError("unknown strategy")

    def payload(self) -> dict[str, Any]:
        return {"name": self.name, "version": STRATEGY_VERSION,
                "fast": self.fast, "slow": self.slow}

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "StrategySpec":
        if (not isinstance(value, dict) or set(value) != {"name", "version", "fast", "slow"}
                or value["version"] != STRATEGY_VERSION):
            raise ValueError("unsupported strategy version")
        return cls(value["name"], value["fast"], value["slow"])

    def target(self, history: Sequence[Bar]) -> Literal[0, 1]:
        """Receive only the prefix through the current session's close."""
        if not history:
            return 0
        if self.name == "buy-hold":
            return 1
        assert self.fast is not None and self.slow is not None
        if len(history) < self.slow:
            return 0
        fast = sum(b.close for b in history[-self.fast:]) / self.fast
        slow = sum(b.close for b in history[-self.slow:]) / self.slow
        return 1 if fast > slow else 0


@dataclass(frozen=True)
class BacktestConfig:
    initial_cash: Decimal = Decimal("10000")
    commission_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("5")
    max_participation_pct: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        specs = (
            ("initial_cash", CENT, Decimal("1000000000000"), 2),
            ("commission_bps", Decimal("0"), Decimal("1000"), 4),
            ("slippage_bps", Decimal("0"), Decimal("1000"), 4),
            ("max_participation_pct", Decimal("0.0001"), Decimal("100"), 4),
        )
        for name, minimum, maximum, places in specs:
            object.__setattr__(self, name, decimal_value(getattr(self, name),
                minimum=minimum, maximum=maximum, places=places, label=name))

    def payload(self) -> dict[str, str]:
        return {name: decimal_text(getattr(self, name)) for name in
                ("initial_cash", "commission_bps", "slippage_bps", "max_participation_pct")}

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "BacktestConfig":
        if not isinstance(value, dict) or set(value) != {
            "initial_cash", "commission_bps", "slippage_bps", "max_participation_pct"
        }:
            raise ValueError("invalid backtest configuration")
        return cls(**value)


@dataclass(frozen=True)
class BacktestRequest:
    snapshot: MarketSnapshot
    strategy: StrategySpec
    config: BacktestConfig

    def __post_init__(self) -> None:
        if (not isinstance(self.snapshot, MarketSnapshot) or
                not isinstance(self.strategy, StrategySpec) or
                not isinstance(self.config, BacktestConfig)):
            raise ValueError("validated snapshot, strategy and configuration required")

    @property
    def experiment_id(self) -> str:
        fingerprint = {"dataset_hash": self.snapshot.dataset_hash,
                       "engine_version": ENGINE_VERSION,
                       "strategy": self.strategy.payload(), "config": self.config.payload()}
        return hashlib.sha256(canonical_json(fingerprint).encode()).hexdigest()

    def payload(self) -> dict[str, Any]:
        return {"engine_version": ENGINE_VERSION, "snapshot": self.snapshot.payload(),
                "strategy": self.strategy.payload(), "config": self.config.payload()}

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "BacktestRequest":
        if (not isinstance(value, dict) or set(value) !=
                {"engine_version", "snapshot", "strategy", "config"}
                or value["engine_version"] != ENGINE_VERSION):
            raise ValueError("unsupported backtest request version")
        return cls(MarketSnapshot.from_payload(value["snapshot"]),
                   StrategySpec.from_payload(value["strategy"]),
                   BacktestConfig.from_payload(value["config"]))


@dataclass(frozen=True)
class Trade:
    signal_date: date
    fill_date: date
    side: Literal["buy", "sell"]
    quantity: int
    reference_open: Decimal
    price: Decimal
    fee: Decimal
    slippage: Decimal

    def payload(self) -> dict[str, Any]:
        return {"signal_date": self.signal_date.isoformat(), "fill_date": self.fill_date.isoformat(),
                "side": self.side, "quantity": self.quantity,
                "reference_open": decimal_text(self.reference_open),
                "price": decimal_text(self.price), "fee": decimal_text(self.fee),
                "slippage": decimal_text(self.slippage)}


@dataclass(frozen=True)
class EquityPoint:
    session: date
    cash: Decimal
    shares: int
    equity: Decimal
    close_target: int

    def payload(self) -> dict[str, Any]:
        return {"date": self.session.isoformat(), "cash": decimal_text(self.cash),
                "shares": self.shares, "equity": decimal_text(self.equity),
                "close_target": self.close_target}


@dataclass(frozen=True)
class BacktestReport:
    request: BacktestRequest
    trades: tuple[Trade, ...]
    equity_curve: tuple[EquityPoint, ...]
    total_fees: Decimal
    total_slippage: Decimal
    final_equity: Decimal
    ending_cash: Decimal
    ending_shares: int
    total_return: float
    max_drawdown: float
    sharpe: float | None

    @property
    def dataset_hash(self) -> str:
        return self.request.snapshot.dataset_hash

    @property
    def experiment_id(self) -> str:
        return self.request.experiment_id

    def summary(self) -> dict[str, Any]:
        return {
            "dataset_hash": self.dataset_hash, "experiment_id": self.experiment_id,
            "engine_version": ENGINE_VERSION, "strategy": self.request.strategy.payload(),
            "config": self.request.config.payload(), "currency": self.request.snapshot.instrument.currency,
            "symbol": self.request.snapshot.instrument.symbol,
            "start": self.equity_curve[0].session.isoformat(),
            "end": self.equity_curve[-1].session.isoformat(),
            "observations": len(self.equity_curve), "fill_count": len(self.trades),
            "final_equity": decimal_text(self.final_equity),
            "ending_cash": decimal_text(self.ending_cash), "ending_shares": self.ending_shares,
            "total_fees": decimal_text(self.total_fees),
            "total_slippage": decimal_text(self.total_slippage),
            "total_return": self.total_return, "max_drawdown": self.max_drawdown,
            "sharpe": self.sharpe, "sharpe_annualization": 252,
        }

    def payload(self) -> dict[str, Any]:
        return {**self.summary(), "trades": [trade.payload() for trade in self.trades],
                "equity_curve": [point.payload() for point in self.equity_curve]}


def _fee(price: Decimal, quantity: int, commission_bps: Decimal) -> Decimal:
    return (price * quantity * commission_bps / BPS).quantize(CENT, rounding=ROUND_CEILING)


def _affordable(cash: Decimal, price: Decimal, cap: int, commission_bps: Decimal) -> int:
    # Binary search includes cent rounding, even for very low-priced shares.
    lower, upper = 0, cap
    while lower < upper:
        quantity = (lower + upper + 1) // 2
        if price * quantity + _fee(price, quantity, commission_bps) <= cash:
            lower = quantity
        else:
            upper = quantity - 1
    return lower


def run_backtest(request: BacktestRequest) -> BacktestReport:
    """At close t, calculate target on prefix. At t+1 open, fill under constraints.

    No forced liquidation. Mark the remaining position at the final close.
    Prior observed volume is a sizing proxy only; no opening liquidity guarantee.
    """
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        cfg = request.config
        bars = request.snapshot.bars
        cash, shares = cfg.initial_cash, 0
        total_fees = total_slippage = Decimal("0")
        trades: list[Trade] = []
        points: list[EquityPoint] = []
        previous_target = 0
        peak = previous_equity = cfg.initial_cash
        drawdown = Decimal("0")
        returns = []
        history: list[Bar] = []
        for index, bar in enumerate(bars):
            # Only the current open and the already observed previous bar
            # determine simulated fills. No current close/volume/high/low here.
            if index:
                previous = bars[index - 1]
                cap = int((Decimal(previous.volume) * cfg.max_participation_pct / 100)
                          .to_integral_value(rounding=ROUND_FLOOR))
                side = "buy" if previous_target else "sell"
                price = bar.open * (1 + cfg.slippage_bps / BPS if side == "buy"
                                    else 1 - cfg.slippage_bps / BPS)
                quantity = (_affordable(cash, price, cap, cfg.commission_bps)
                            if side == "buy" else min(shares, cap))
                fee = _fee(price, quantity, cfg.commission_bps)
                # If sale proceeds cannot even cover the fee, do not simulate a fill.
                if side == "sell" and price * quantity < fee:
                    quantity = 0
                if quantity:
                    notional = price * quantity
                    slippage = abs(price - bar.open) * quantity
                    cash += (-notional - fee if side == "buy" else notional - fee)
                    shares += quantity if side == "buy" else -quantity
                    total_fees += fee
                    total_slippage += slippage
                    trades.append(Trade(previous.session, bar.session, side, quantity,
                                        bar.open, price, fee, slippage))
            equity = cash + shares * bar.close
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
            returns.append(float(equity / previous_equity - 1))
            previous_equity = equity
            history.append(bar)
            # Only append current bar after opening execution is complete.
            previous_target = request.strategy.target(tuple(history))
            points.append(EquityPoint(bar.session, cash, shares, equity, previous_target))
        deviation = statistics.stdev(returns) if len(returns) >= 2 else 0
        sharpe = (statistics.mean(returns) / deviation * math.sqrt(252)) if deviation > 0 else None
        return BacktestReport(request, tuple(trades), tuple(points), total_fees,
                              total_slippage, previous_equity, cash, shares,
                              float(previous_equity / cfg.initial_cash - 1),
                              float(drawdown), sharpe)
