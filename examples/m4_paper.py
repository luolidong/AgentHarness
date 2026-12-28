"""Host-run, local-only paper account CLI. No broker, network, or API key."""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import time

from quant_harness.quant.backtest import BacktestConfig, StrategySpec
from quant_harness.quant.market import Bar, Instrument, MarketSnapshot
from quant_harness.quant.paper import PaperPlan, PaperStore
from quant_harness.quant.paper_poll import PaperPoller
from quant_harness.quant.paper_risk import RiskLimits


def print_json(value):
    print(json.dumps(value, allow_nan=False), flush=True)


def demo():
    inst = Instrument("DEMO", "USD")
    plan = PaperPlan(inst, "synthetic replay", StrategySpec("buy-hold"),
                     BacktestConfig(), "50", RiskLimits("10000", "75", "25"))
    history = MarketSnapshot(inst, plan.source, tuple(
        Bar(date(2024, 1, 1) + timedelta(days=i), 10, 10, 10, 10, 10000)
        for i in range(35)))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "paper.sqlite"
        store = PaperStore(path, plan)
        store.enable()  # Explicit, synthetic-only demo; not a deployment command.
        while PaperStore(path).sync(history, limit=7):
            pass
        return PaperStore(path).report()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("demo", help="35 invented bars with simulated restart/replay")
    init = subs.add_parser("init", help="create a paused account with an immutable plan")
    init.add_argument("--db", required=True)
    for field in ("symbol", "currency", "source", "cash", "target-pct", "max-order-notional",
                  "max-position-pct", "max-drawdown-pct"):
        init.add_argument("--" + field, required=True)
    init.add_argument("--strategy", choices=["buy-hold", "sma-cross"], default="buy-hold")
    init.add_argument("--fast", type=int)
    init.add_argument("--slow", type=int)
    init.add_argument("--commission-bps", default="5")
    init.add_argument("--slippage-bps", default="5")
    init.add_argument("--participation-pct", default="1")
    for command in ("enable", "pause", "status", "reconcile", "sync", "watch"):
        child = subs.add_parser(command)
        child.add_argument("--db", required=True)
        if command in {"sync", "watch"}:
            child.add_argument("--csv", required=True)
            child.add_argument("--limit", type=int, default=100)
            child.add_argument("--as-of", type=date.fromisoformat,
                               help="explicit offline replay cutoff (exclusive); default UTC date")
        if command == "watch":
            child.add_argument("--interval", type=int, default=60, help="seconds between polls")
            child.add_argument("--cycles", type=int, default=0, help="0 means until stopped")
    args = parser.parse_args()
    try:
        if args.command == "demo":
            print_json(demo())
            return
        if args.command == "init":
            plan = PaperPlan(Instrument(args.symbol, args.currency), args.source,
                StrategySpec(args.strategy, args.fast, args.slow),
                BacktestConfig(args.cash, args.commission_bps, args.slippage_bps, args.participation_pct),
                args.target_pct,
                RiskLimits(args.max_order_notional, args.max_position_pct, args.max_drawdown_pct))
            print_json(PaperStore(args.db, plan).report())
            return
        store = PaperStore(args.db)
        if args.command == "enable":
            store.enable()
        elif args.command == "pause":
            store.pause()
        elif args.command == "reconcile":
            result = store.reconcile()
            print_json(result)
            if not result["ok"]:
                raise SystemExit(1)
            return
        elif args.command in {"sync", "watch"}:
            cycles = args.cycles if args.command == "watch" else 1
            interval = args.interval if args.command == "watch" else 1
            if not 1 <= interval <= 3600 or not 0 <= cycles <= 100000:
                parser.error("interval must be 1..3600 seconds; cycles 0..100000")
            poller = PaperPoller(store, args.csv)
            i = 0
            while cycles == 0 or i < cycles:
                count = poller.run_once(as_of=args.as_of, limit=args.limit)
                report = store.report()
                print_json({"processed": count, "mode": report["mode"],
                            "last_session": report["last_session"],
                            "reconciliation_ok": report["reconciliation"]["ok"],
                            "last_poll": report["last_poll"]})
                i += 1
                if cycles == 0 or i < cycles:
                    time.sleep(interval)
            return
        print_json(store.report())
    except KeyboardInterrupt:
        # Stopping the process is not an account state change; pause explicitly.
        raise SystemExit(130)
    except (ValueError, OSError, RuntimeError, ArithmeticError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
