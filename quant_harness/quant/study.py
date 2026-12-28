"""Bounded walk-forward research. No LLM, external I/O or order interfaces."""
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
import statistics
from typing import Any

from quant_harness.quant.backtest import (
    ENGINE_VERSION, BacktestConfig, BacktestRequest, StrategySpec, run_backtest,
)
from quant_harness.quant.market import Bar, MarketSnapshot, canonical_json, decimal_text, decimal_value

STUDY_VERSION = "rolling-research-v1"
MAX_CANDIDATES = 16
MAX_FOLDS = 12


@dataclass(frozen=True)
class EvaluationGate:
    """Host-defined, precommitted research thresholds (not release approval)."""
    min_mean_return: Decimal = Decimal("0")
    max_drawdown: Decimal = Decimal("0.25")
    max_stress_drawdown: Decimal = Decimal("0.35")
    min_fills: int = 2

    def __post_init__(self):
        for name, lo, hi in (("min_mean_return", "-1", "100"),
                             ("max_drawdown", "0", "1"), ("max_stress_drawdown", "0", "1")):
            object.__setattr__(self, name, decimal_value(getattr(self, name),
                minimum=Decimal(lo), maximum=Decimal(hi), places=6, label=name))
        if type(self.min_fills) is not int or not 1 <= self.min_fills <= 10000:
            raise ValueError("min_fills must be a positive bounded integer")

    def payload(self):
        return {"min_mean_return": decimal_text(self.min_mean_return),
                "max_drawdown": decimal_text(self.max_drawdown),
                "max_stress_drawdown": decimal_text(self.max_stress_drawdown),
                "min_fills": self.min_fills}


@dataclass(frozen=True)
class StudyRequest:
    """Immutable candidate registry, data, fold schedule, costs and gate."""
    snapshot: MarketSnapshot
    candidates: tuple[StrategySpec, ...]
    config: BacktestConfig
    train_bars: int
    test_bars: int
    gate: EvaluationGate

    def __post_init__(self):
        if (not isinstance(self.snapshot, MarketSnapshot) or
                not isinstance(self.config, BacktestConfig) or not isinstance(self.gate, EvaluationGate)):
            raise ValueError("validated snapshot, configuration and gate required")
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if (not 1 <= len(self.candidates) <= MAX_CANDIDATES
                or not all(isinstance(s, StrategySpec) for s in self.candidates)
                or len(set(self.candidates)) != len(self.candidates)):
            raise ValueError("register 1 to 16 unique supported strategy specifications")
        if (type(self.train_bars) is not int or type(self.test_bars) is not int
                or not 3 <= self.train_bars <= 500 or not 3 <= self.test_bars <= 500):
            raise ValueError("train and test windows must each be 3 to 500 bars")
        if any(s.slow is not None and s.slow >= min(self.train_bars, self.test_bars)
               for s in self.candidates):
            raise ValueError("each SMA must leave at least one next-open fill opportunity")
        if not 2 <= self.fold_count <= MAX_FOLDS:
            raise ValueError("study requires 2 to 12 full test folds")
        # Reserve room for the fixed additive cost stress.
        if self.config.commission_bps > 990 or self.config.slippage_bps > 990:
            raise ValueError("baseline costs must leave room for +10 bps stress")
        # Preserve at least one representable price tick under a 10% shock.
        if any(b.low < Decimal("0.00000002") for b in self.snapshot.bars):
            raise ValueError("price too small for supported stress transformation")

    @property
    def fold_count(self):
        return (len(self.snapshot.bars) - self.train_bars) // self.test_bars

    def _settings(self):
        return {"study_version": STUDY_VERSION, "engine_version": ENGINE_VERSION,
                "candidates": [s.payload() for s in self.candidates], "config": self.config.payload(),
                "train_bars": self.train_bars, "test_bars": self.test_bars, "gate": self.gate.payload()}

    @property
    def study_id(self):
        identity = {**self._settings(), "dataset_hash": self.snapshot.dataset_hash}
        return hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()

    def payload(self):
        return {**self._settings(), "snapshot": self.snapshot.payload()}

    @classmethod
    def from_payload(cls, value):
        required = {"study_version", "engine_version", "snapshot", "candidates", "config",
                    "train_bars", "test_bars", "gate"}
        if (not isinstance(value, dict) or set(value) != required
                or value["study_version"] != STUDY_VERSION or value["engine_version"] != ENGINE_VERSION
                or not isinstance(value["candidates"], list)
                or not isinstance(value["gate"], dict)
                or set(value["gate"]) != {"min_mean_return", "max_drawdown", "max_stress_drawdown", "min_fills"}):
            raise ValueError("invalid research study schema or version")
        return cls(MarketSnapshot.from_payload(value["snapshot"]),
                   tuple(StrategySpec.from_payload(s) for s in value["candidates"]),
                   BacktestConfig.from_payload(value["config"]), value["train_bars"],
                   value["test_bars"], EvaluationGate(**value["gate"]))


def _window(snapshot, start, stop):
    return MarketSnapshot(snapshot.instrument, snapshot.source, snapshot.bars[start:stop])


def _simulate(snapshot, strategy, config):
    return run_backtest(BacktestRequest(snapshot, strategy, config))


def _stress(snapshot, strategy, cfg):
    cost = BacktestConfig(cfg.initial_cash, cfg.commission_bps + 10,
                          cfg.slippage_bps + 10, cfg.max_participation_pct)
    # Lower daily capacity by altering the observed volume itself, not using future volume.
    thin = MarketSnapshot(snapshot.instrument, snapshot.source,
        tuple(Bar(b.session, b.open, b.high, b.low, b.close, max(1, b.volume // 10))
              for b in snapshot.bars))
    tick = Decimal("0.00000001")
    def shock(value):
        return (value * Decimal("0.9")).quantize(tick, rounding=ROUND_HALF_EVEN)
    gap = MarketSnapshot(snapshot.instrument, snapshot.source,
        tuple(b if i < len(snapshot.bars) // 2 else
              Bar(b.session, shock(b.open), shock(b.high), shock(b.low), shock(b.close), b.volume)
              for i, b in enumerate(snapshot.bars)))
    return {"higher_cost": _simulate(snapshot, strategy, cost).summary(),
            "thin_liquidity": _simulate(thin, strategy, cfg).summary(),
            "price_gap": _simulate(gap, strategy, cfg).summary()}


def evaluate_folds(folds, gate: EvaluationGate) -> dict[str, Any]:
    """Independent deterministic checks; the candidate selector and LLM cannot override."""
    observed = {
        "mean_oos_return": statistics.mean(f["out_of_sample"]["total_return"] for f in folds),
        "worst_oos_drawdown": max(f["out_of_sample"]["max_drawdown"] for f in folds),
        "worst_stress_drawdown": max(s["max_drawdown"] for f in folds for s in f["stress"].values()),
        "oos_fills": sum(f["out_of_sample"]["fill_count"] for f in folds),
    }
    rules = (("mean_oos_return", ">=", float(gate.min_mean_return)),
             ("worst_oos_drawdown", "<=", float(gate.max_drawdown)),
             ("worst_stress_drawdown", "<=", float(gate.max_stress_drawdown)),
             ("oos_fills", ">=", gate.min_fills))
    checks = [{"name": name, "operator": operator, "threshold": threshold,
               "actual": observed[name], "passed": observed[name] >= threshold
                    if operator == ">=" else observed[name] <= threshold}
              for name, operator, threshold in rules]
    return {"passed": all(c["passed"] for c in checks), "observed": observed, "checks": checks}


def run_study(request: StudyRequest) -> dict[str, Any]:
    """Optimize each training slice only; never choose candidates from test performance."""
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        folds = []
        for i in range(request.fold_count):
            start = i * request.test_bars
            cutoff = start + request.train_bars
            stop = cutoff + request.test_bars
            train = _window(request.snapshot, start, cutoff)
            test = _window(request.snapshot, cutoff, stop)
            scores = [_simulate(train, s, request.config).summary() for s in request.candidates]
            # Highest training return, then lower drawdown, then stable declared order.
            winner = max(range(len(scores)),
                         key=lambda j: (scores[j]["total_return"], -scores[j]["max_drawdown"], -j))
            selected = request.candidates[winner]
            folds.append({
                "fold": i + 1,
                "train_range": [train.bars[0].session.isoformat(), train.bars[-1].session.isoformat()],
                "test_range": [test.bars[0].session.isoformat(), test.bars[-1].session.isoformat()],
                "training": scores, "selected": selected.payload(),
                "out_of_sample": _simulate(test, selected, request.config).payload(),
                "stress": _stress(test, selected, request.config),
            })
        return {"study_id": request.study_id, "dataset_hash": request.snapshot.dataset_hash,
                **request._settings(), "fold_count": len(folds),
                "unused_tail_bars": len(request.snapshot.bars) - request.train_bars
                                    - len(folds) * request.test_bars,
                "folds": folds, "evaluation": evaluate_folds(folds, request.gate)}


def study_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Bounded Agent context and research-memory record; excludes raw data and ledgers."""
    summary = {k: report[k] for k in ("study_id", "dataset_hash", "study_version", "fold_count",
                                      "unused_tail_bars", "evaluation")}
    summary["fold_summaries"] = [
        {"fold": f["fold"], "train_range": f["train_range"], "test_range": f["test_range"],
         "selected": f["selected"],
         "training_return": next(s["total_return"] for s in f["training"]
                                 if s["strategy"] == f["selected"]),
         "test_return": f["out_of_sample"]["total_return"],
         "test_drawdown": f["out_of_sample"]["max_drawdown"],
         "test_fills": f["out_of_sample"]["fill_count"],
         "stress": {name: {"return": s["total_return"], "drawdown": s["max_drawdown"]}
                    for name, s in f["stress"].items()}}
        for f in report["folds"]]
    return summary
