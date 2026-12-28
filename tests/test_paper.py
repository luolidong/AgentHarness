import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from quant_harness.quant.market import Bar, Instrument, MarketSnapshot
from quant_harness.quant.backtest import BacktestConfig, StrategySpec
from quant_harness.quant.paper_risk import RiskLimits, check_order
from quant_harness.quant.paper import PaperPlan, PaperStore


def snap(rows, *, source="synthetic", symbol="TEST"):
    return MarketSnapshot(Instrument(symbol, "USD"), source,
        tuple(Bar(date(2024, 1, 1) + timedelta(days=i), op, max(op, close),
                  min(op, close), close, volume)
              for i, (op, close, volume) in enumerate(rows)))


def plan(**kw):
    params = dict(instrument=Instrument("TEST", "USD"), source="synthetic",
                  strategy=StrategySpec("buy-hold"), config=BacktestConfig("1000", "0", "0", "100"),
                  target_pct="50", limits=RiskLimits("1000", "75", "25"))
    params.update(kw)
    return PaperPlan(**params)


class PaperTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "paper.sqlite"

    def store(self, **kw):
        return PaperStore(self.path, plan(**kw))

    def test_default_paused_and_explicit_enable(self):
        store = self.store()
        history = snap([(10, 10, 1000)] * 3)
        self.assertEqual(store.report()["mode"], "paused")
        store.sync(history, limit=1)
        self.assertEqual(store.report()["orders"], [])
        store.enable()
        store.sync(history, limit=1)
        state = store.report()
        self.assertEqual(state["orders"][0]["status"], "pending")
        self.assertEqual(state["orders"][0]["signal_date"], "2024-01-02")
        self.assertEqual(state["fills"], [])
        store.sync(history)
        self.assertEqual(store.report()["fills"][0]["fill_date"], "2024-01-03")
        self.assertTrue(store.reconcile()["ok"])

    def test_next_open_and_previous_volume_partial_cancel(self):
        store = self.store()
        store.enable()
        history = snap([(10, 10, 20), (12, 15, 1), (15, 15, 1000)])
        store.sync(history, limit=2)
        report = store.report()
        order = report["orders"][0]
        self.assertEqual((order["quantity"], order["status"], order["filled_qty"]),
                         (50, "partial_cancelled", 20))
        fill = report["fills"][0]
        self.assertEqual((fill["signal_date"], fill["fill_date"], fill["price"], fill["quantity"]),
                         ("2024-01-01", "2024-01-02", "12", 20))
        self.assertEqual(report["cash"], "760")
        self.assertEqual(report["shares"], 20)
        self.assertEqual(report["equity"], "1060")
        self.assertTrue(store.reconcile()["ok"])

    def test_risk_pretrade_and_open_gap_checks(self):
        store = self.store(limits=RiskLimits("600", "60", "90"))
        store.enable()
        store.sync(snap([(10, 10, 1000), (20, 20, 1000)]))
        report = store.report()
        self.assertEqual(report["orders"][0]["status"], "rejected")
        self.assertEqual(report["orders"][0]["reason"], "order_notional")
        self.assertEqual(report["fills"], [])
        self.assertEqual(report["cash"], "1000")

    def test_cash_fee_slippage_and_sell(self):
        store = self.store(strategy=StrategySpec("sma-cross", 1, 2),
                           config=BacktestConfig("1000", "10", "100", "100"),
                           limits=RiskLimits("1000", "75", "90"))
        store.enable()
        history = snap([(10, 10, 1000), (20, 20, 1000), (20, 10, 1000),
                        (10, 10, 1000)])
        store.sync(history)
        report = store.report()
        first, second = report["fills"]
        self.assertEqual((first["side"], first["quantity"], first["price"], first["fee"]),
                         ("buy", 25, "20.2", "0.51"))
        self.assertEqual((second["side"], second["quantity"], second["price"], second["fee"]),
                         ("sell", 25, "9.9", "0.25"))
        self.assertEqual(report["shares"], 0)
        self.assertEqual(report["cash"], "741.74")
        self.assertTrue(store.reconcile()["ok"])

    def test_sticky_drawdown_halt_blocks_pending_and_later_trades(self):
        store = self.store(limits=RiskLimits("1000", "90", "10"))
        store.enable()
        store.sync(snap([(10, 10, 30), (10, 10, 1000), (1, 1, 1000), (30, 30, 1000)]))
        state = store.report()
        self.assertEqual(state["mode"], "halted")
        self.assertEqual(state["halt_reason"], "max_drawdown")
        self.assertEqual(len(state["fills"]), 1)
        self.assertEqual(state["shares"], 30)
        self.assertEqual(state["orders"][1]["status"], "cancelled")
        self.assertTrue(store.reconcile()["ok"])
        with self.assertRaises(PermissionError):
            store.enable()
        store.pause()
        self.assertEqual(store.report()["mode"], "halted")

    def test_pause_cancels_pending_and_config_is_immutable(self):
        store = self.store()
        store.enable()
        history = snap([(10, 10, 1000)] * 3)
        store.sync(history, limit=1)
        store.pause()
        store.sync(history)
        state = store.report()
        self.assertEqual(state["orders"][0]["status"], "cancelled")
        self.assertEqual(state["fills"], [])
        self.assertEqual(state["mode"], "paused")
        with self.assertRaises(ValueError):
            PaperStore(self.path, plan(target_pct="60"))

    def test_restart_idempotence_and_conflicting_prefix(self):
        store = self.store()
        store.enable()
        history = snap([(10, 10, 1000)] * 35)
        self.assertEqual(store.sync(history, limit=12), 12)
        reopened = PaperStore(self.path)
        self.assertEqual(reopened.sync(history), 23)
        before = reopened.report()
        self.assertEqual(before["observations"], 35)
        self.assertEqual(len(before["fills"]), 1)
        self.assertEqual(reopened.sync(history), 0)
        self.assertEqual(reopened.report(), before)
        with self.assertRaises(ValueError):
            reopened.sync(snap([(11, 11, 1000)] + [(10, 10, 1000)] * 35))
        with self.assertRaises(ValueError):
            reopened.sync(snap([(10, 10, 1000)] * 34))
        with self.assertRaises(ValueError):
            reopened.sync(snap([(10, 10, 1000)] * 35, source="other"))
        self.assertEqual(reopened.report(), before)
        self.assertTrue(reopened.reconcile()["ok"])

    def test_reconciliation_detects_corrupt_cash_and_blocks_sync(self):
        store = self.store()
        store.enable()
        store.sync(snap([(10, 10, 1000)] * 2))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE account SET cash='9999'")
        self.assertFalse(store.reconcile()["ok"])
        with self.assertRaises(RuntimeError):
            store.sync(snap([(10, 10, 1000)] * 3))

    def test_independent_risk_limits(self):
        limits = RiskLimits("100", "50", "25")
        def check(**changes):
            args = dict(side="buy", quantity=10, execution_price=Decimal("10"),
                        mark=Decimal("10"), fee=Decimal("0"), cash=Decimal("1000"),
                        shares=0, limits=limits)
            args.update(changes)
            return check_order(**args)
        self.assertIsNone(check())
        self.assertEqual(check(quantity=11), "order_notional")
        self.assertEqual(check(limits=RiskLimits("1000", "5", "25")), "position_limit")
        self.assertEqual(check(cash=Decimal("50")), "insufficient_cash")
        self.assertEqual(check(side="sell"), "insufficient_position")
        with self.assertRaises(ValueError):
            RiskLimits("0", "50", "25")

    def test_batch_failure_rolls_back_fills_and_bars(self):
        store = self.store()
        store.enable()
        history = snap([(10, 10, 1000)] * 3)
        store.sync(history, limit=1)
        before = store.report()
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                        WHEN NEW.event='bar_processed'
                        BEGIN SELECT RAISE(ABORT,'injected write failure'); END""")
        with self.assertRaises(sqlite3.DatabaseError):
            store.sync(history)
        self.assertEqual(store.report(), before)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER fail_event")
        self.assertEqual(store.sync(history), 2)
        self.assertEqual(len(store.report()["fills"]), 1)

    def test_concurrent_workers_replay_once(self):
        from concurrent.futures import ThreadPoolExecutor
        store = self.store()
        store.enable()
        history = snap([(10, 10, 1000)] * 35)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: PaperStore(self.path).sync(history), range(2)))
        self.assertEqual(sorted(results), [0, 35])
        self.assertEqual(len(store.report()["fills"]), 1)
        self.assertTrue(store.reconcile()["ok"])

    def test_orphan_ledger_detected(self):
        store = self.store()
        store.enable()
        store.sync(snap([(10, 10, 1000)] * 2))
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO fills VALUES('orphan','1999-01-01','1999-01-02','buy',1,'1','1','0','0')")
        self.assertFalse(store.reconcile()["ok"])

    def test_extreme_valid_prices_do_not_overflow_order_storage(self):
        store = self.store(config=BacktestConfig("1000000000000", "0", "0", "100"),
                           limits=RiskLimits("1000000000000", "75", "99"))
        store.enable()
        history = snap([("0.00000001", "0.00000001", 10**12)] * 2)
        store.sync(history)
        self.assertEqual(store.report()["fills"][0]["quantity"], 10**12)
        self.assertTrue(store.reconcile()["ok"])

    def test_pretrade_order_rejected_without_waiting_for_next_session(self):
        store = self.store(limits=RiskLimits("100", "75", "25"))
        store.enable()
        store.sync(snap([(10, 10, 1000)] * 2), limit=1)
        order, = store.report()["orders"]
        self.assertEqual(order["status"], "rejected")
        self.assertEqual(order["resolved_date"], order["signal_date"])
        self.assertEqual(order["reason"], "order_notional")
        self.assertEqual(store.report()["fills"], [])

    def test_reconciliation_detects_wrong_fill_price(self):
        store = self.store()
        store.enable()
        history = snap([(10, 10, 1000)] * 2)
        store.sync(history)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE fills SET price='9'")
        self.assertFalse(store.reconcile()["ok"])
        with self.assertRaises(RuntimeError):
            store.sync(snap([(10, 10, 1000)] * 3))

    def test_plan_fingerprint_binding_and_validation(self):
        with self.assertRaises(ValueError):
            plan(target_pct="90")
        original = plan()
        self.assertEqual(PaperPlan.from_payload(original.payload()).plan_id, original.plan_id)
        store = self.store()
        with sqlite3.connect(self.path) as db:
            import json
            changed = original.payload()
            changed["limits"]["max_position_pct"] = "99"
            db.execute("UPDATE account SET plan=?", (json.dumps(changed),))
        with self.assertRaises(ValueError):
            store.enable()
