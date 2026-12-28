import tempfile
import unittest
from pathlib import Path

from harness_core import PluginRegistry, HarnessRuntime, SQLiteTaskStore
from harness_plugins.quant import quant_plugin, paper_context
from harness_plugins.support import support_plugin
from test_backtest import market
from test_study import request
from test_paper import plan, snap
from quant_harness.quant.backtest import BacktestRequest, BacktestConfig, StrategySpec
from quant_harness.quant.paper import PaperStore


class BusinessPluginTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        registry = PluginRegistry()
        for plugin in (quant_plugin(), support_plugin()):
            registry.register(plugin)
        self.runtime = HarnessRuntime(registry, SQLiteTaskStore(self.root / "harness.sqlite"))

    def run_tool(self, plugin_id, context, skill, name, args):
        task = self.runtime.create_task(plugin_id=plugin_id, version="1.0.0", goal="Evaluate",
            context=context, skill=skill, allowed_tools=[name])
        self.runtime.claim(task.id, "created")
        approval = self.runtime.prepare_call(task.id, "call", name, args)
        self.runtime.record_decision(approval, approve=True)
        result = self.runtime.execute(task.id, "call", name, args)
        self.runtime.finish(task.id, "succeeded", "Done")
        return task, result

    def test_quant_metrics_and_support_share_unmodified_runtime(self):
        task, result = self.run_tool("quant", {"kind": "prices", "payload": [100, 120, 90, 110]},
                                     "research", "quant_metrics", {})
        self.assertAlmostEqual(result["total_return"], .1)
        tickets = {"tickets": [{"id": "A-1", "category": "login", "status": "open"},
                               {"id": "A-2", "category": "login", "status": "closed"},
                               {"id": "B-1", "category": "billing", "status": "open"}]}
        other, stats = self.run_tool("support", tickets, "triage", "support_counts", {"status": "open"})
        self.assertEqual(stats, {"total": 2, "categories": {"billing": 1, "login": 1}})
        self.assertNotEqual(task.plugin_id, other.plugin_id)
        self.assertEqual(len(self.runtime.list_tasks()), 2)
        self.assertEqual(len(self.runtime.list_tasks(plugin_id="quant")), 1)
        with self.assertRaises(ValueError):
            self.runtime.create_task(plugin_id="support", version="1.0.0", goal="No",
                context=tickets, skill="triage", allowed_tools=["quant_metrics"])

    def test_quant_backtest_and_walk_forward_full_ledger_same_core(self):
        backtest = BacktestRequest(market([(10, 10, 1000), (10, 12, 1000)]),
                                   StrategySpec("buy-hold"), BacktestConfig())
        task, report = self.run_tool("quant", {"kind": "backtest", "payload": backtest.payload()},
                                     "research", "quant_backtest", {})
        self.assertEqual(report["experiment_id"], backtest.experiment_id)
        self.assertIn("equity_curve", report)
        summary = self.runtime.model_result(task.id, "quant_backtest", report)
        self.assertNotIn("equity_curve", summary)
        self.assertNotIn("trades", summary)
        study = request()
        task, report = self.run_tool("quant", {"kind": "study", "payload": study.payload()},
                                     "research", "quant_study", {})
        self.assertEqual(report["study_id"], study.study_id)
        self.assertEqual(len(report["folds"]), 2)
        self.assertNotIn("folds", self.runtime.model_result(task.id, "quant_study", report))

    def test_paper_case_cannot_change_account(self):
        paper = PaperStore(self.root / "paper.sqlite", plan())
        before = paper.report()
        context = paper_context(paper)
        _, report = self.run_tool("quant", context, "research", "quant_paper_status", {})
        self.assertEqual(report["mode"], "paused")
        self.assertNotIn("orders", report)
        self.assertEqual(paper.report(), before)
        paper.enable()
        paper.sync(snap([(10, 10, 1000)] * 2))
        _, old = self.run_tool("quant", context, "research", "quant_paper_status", {})
        self.assertEqual(old["observations"], 0)
        self.assertEqual(paper.report()["observations"], 2)

    def test_support_context_validation_and_lookup(self):
        ctx = {"tickets": [{"id": "S-1", "category": "login", "status": "open"}]}
        _, report = self.run_tool("support", ctx, "triage", "support_lookup", {"ticket_id": "S-1"})
        self.assertEqual(report, {"found": True, "ticket": ctx["tickets"][0]})
        with self.assertRaises(ValueError):
            self.runtime.create_task(plugin_id="support", version="1.0.0", goal="Invalid",
                context={"tickets": ctx["tickets"] * 2}, skill="triage")
