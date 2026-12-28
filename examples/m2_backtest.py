"""Offline deterministic research: synthetic demo or host-authorized raw CSV."""
import argparse
from datetime import date
import json

from quant_harness.quant.backtest import BacktestConfig, BacktestRequest, StrategySpec, run_backtest
from quant_harness.quant.market import Bar, CsvBarProvider, Instrument, MarketSnapshot, SnapshotStore


def demo_snapshot() -> MarketSnapshot:
    # Invented prices only; deliberately not drawn from a real market.
    rows = [(100, 101), (101, 103), (104, 99), (98, 97), (99, 104), (105, 106)]
    sessions = [2, 3, 4, 5, 8, 9]
    return MarketSnapshot(Instrument("DEMO", "USD"), "synthetic demonstration",
        tuple(Bar(date(2024, 1, day), op, max(op, close), min(op, close), close, 10000)
              for day, (op, close) in zip(sessions, rows)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", help="authorized raw daily OHLCV CSV")
    parser.add_argument("--symbol")
    parser.add_argument("--currency")
    parser.add_argument("--source", help="data provenance label")
    parser.add_argument("--strategy", choices=["buy-hold", "sma-cross"], default="buy-hold")
    parser.add_argument("--fast", type=int)
    parser.add_argument("--slow", type=int)
    parser.add_argument("--cash", default="10000")
    parser.add_argument("--commission-bps", default="5")
    parser.add_argument("--slippage-bps", default="5")
    parser.add_argument("--participation-pct", default="1")
    parser.add_argument("--snapshot-dir", help="optional content-addressed local snapshot directory")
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
        strategy = StrategySpec(args.strategy, args.fast, args.slow)
        config = BacktestConfig(args.cash, args.commission_bps, args.slippage_bps,
                                args.participation_pct)
        if args.snapshot_dir:
            store = SnapshotStore(args.snapshot_dir)
            snapshot = store.load(store.save(snapshot))
        print(json.dumps(run_backtest(BacktestRequest(snapshot, strategy, config)).payload(),
                         indent=2, ensure_ascii=False, allow_nan=False))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
