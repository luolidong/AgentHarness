import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_backtest import market
from quant_harness.harness.runtime import BACKTEST_TOOL, METRICS_TOOL, ResearchStore
from quant_harness.quant.backtest import BacktestRequest, BacktestConfig, StrategySpec, run_backtest


class BacktestRuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tasks.sqlite"
        self.store = ResearchStore(self.path)
        self.request = BacktestRequest(market([(10, 10, 1000), (10, 12, 1000)]),
                                       StrategySpec("buy-hold"), BacktestConfig())

    def task(self, allowed=(BACKTEST_TOOL,)):
        return self.store.create_backtest_task("Research historical returns", self.request,
                                               allowed_tools=allowed)

    def test_approval_budget_persistent_report_and_wrong_tool(self):
        task = self.task()
        self.assertEqual(task.backtest_request, self.request)
        self.assertEqual(task.dataset_hash, self.request.snapshot.dataset_hash)
        self.store.claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.store.run_backtest(task.id, "run")
        self.store.record_decision(task.id, "run", True)
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "run")
        report = self.store.run_backtest(task.id, "run")
        self.assertEqual(report, run_backtest(self.request).payload())
        recovered = ResearchStore(self.path)
        self.assertEqual(recovered.run_backtest(task.id, "run"), report)
        self.assertEqual(recovered.get_result(task.id, "run"), report)
        self.assertEqual(recovered.get_task(task.id).calls_used, 1)
        with self.assertRaises(PermissionError):
            recovered.record_decision(task.id, "new", True)

    def test_default_deny_rejection_and_cross_task(self):
        denied = self.store.create_backtest_task("Denied", self.request)
        self.store.claim(denied.id, "created")
        with self.assertRaises(PermissionError):
            self.store.record_decision(denied.id, "run", True)
        with self.assertRaises(ValueError):
            self.task((METRICS_TOOL,))
        task = self.task()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "run", False)
        with self.assertRaises(PermissionError):
            self.store.run_backtest(task.id, "run")
        another = self.task()
        self.store.claim(another.id, "created")
        with self.assertRaises(PermissionError):
            self.store.run_backtest(another.id, "run")
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)

    def test_request_tampering_fails_closed(self):
        task = self.task()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "run", True)
        changed = self.request.payload()
        changed["config"]["initial_cash"] = "9000"
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE backtest_requests SET request=? WHERE task_id=?",
                       (json.dumps(changed), task.id))
        with self.assertRaises(ValueError):
            self.store.get_task(task.id)
        with self.assertRaises(RuntimeError):
            self.store.run_backtest(task.id, "run")
        with self.assertRaises(KeyError):
            self.store.get_result(task.id, "run")

    def test_legacy_metrics_database(self):
        task = self.store.create_task("Old task", [10, 12], allowed_tools=[METRICS_TOOL])
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE backtest_requests")
        reopened = ResearchStore(self.path)
        self.assertEqual(reopened.get_task(task.id), task)
        reopened.claim(task.id, "created")
        reopened.record_decision(task.id, "legacy", True)
        self.assertEqual(reopened.run_metrics(task.id, "legacy")["dataset_hash"], task.dataset_hash)
