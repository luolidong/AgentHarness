"""Run a bounded walk-forward study on synthetic or authorized daily CSV data."""
import argparse
from datetime import date, timedelta
import json

from quant_harness.quant.market import Bar, CsvBarProvider, Instrument, MarketSnapshot
from quant_harness.quant.backtest import BacktestConfig, StrategySpec
from quant_harness.quant.study import EvaluationGate, StudyRequest, run_study


def demo_snapshot():
    prices = [10, 9, 8, 7, 10, 11, 12, 13, 10, 9, 8, 7]
    return MarketSnapshot(Instrument("DEMO", "USD"), "synthetic demonstration",
        tuple(Bar(date(2024, 1, 1) + timedelta(days=i), p, p, p, p, 10000)
              for i, p in enumerate(prices)))


def demo_request():
    return StudyRequest(demo_snapshot(), (StrategySpec("buy-hold"), StrategySpec("sma-cross", 1, 2)),
                        BacktestConfig(), 4, 4, EvaluationGate())


def candidate(text):
    if text == "buy-hold":
        return StrategySpec(text)
    name, fast, slow = text.split(":")
    return StrategySpec(name, int(fast), int(slow))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv")
    parser.add_argument("--symbol")
    parser.add_argument("--currency")
    parser.add_argument("--source")
    parser.add_argument("--strategy", action="append", help="buy-hold or sma-cross:FAST:SLOW (repeat)")
    parser.add_argument("--train-bars", type=int, default=4)
    parser.add_argument("--test-bars", type=int, default=4)
    parser.add_argument("--cash", default="10000")
    parser.add_argument("--commission-bps", default="5")
    parser.add_argument("--slippage-bps", default="5")
    parser.add_argument("--participation-pct", default="1")
    parser.add_argument("--min-return", default="0")
    parser.add_argument("--max-drawdown", default="0.25")
    parser.add_argument("--max-stress-drawdown", default="0.35")
    parser.add_argument("--min-fills", type=int, default=2)
    args = parser.parse_args()
    try:
        if args.csv:
            if not all((args.symbol, args.currency, args.source)):
                parser.error("--csv requires --symbol, --currency and --source")
            snapshot = CsvBarProvider(args.csv, source=args.source).load(
                Instrument(args.symbol, args.currency))
        else:
            if any((args.symbol, args.currency, args.source)):
                parser.error("symbol, currency and source require --csv")
            snapshot = demo_snapshot()
        strategies = tuple(candidate(s) for s in (args.strategy or ["buy-hold", "sma-cross:1:2"]))
        config = BacktestConfig(args.cash, args.commission_bps, args.slippage_bps, args.participation_pct)
        gate = EvaluationGate(args.min_return, args.max_drawdown, args.max_stress_drawdown, args.min_fills)
        plan = StudyRequest(snapshot, strategies, config, args.train_bars, args.test_bars, gate)
        print(json.dumps(run_study(plan), indent=2, allow_nan=False))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
