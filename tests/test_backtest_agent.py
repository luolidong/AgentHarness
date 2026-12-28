"""Native graph integration using a scripted, offline model."""
import importlib.util
import json
import unittest

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver

import test_deep_agent
from test_backtest import market
from quant_harness.harness.deep_agent import DeepResearchAgent
from quant_harness.harness.runtime import BACKTEST_TOOL, ResearchStore
from quant_harness.quant.backtest import BacktestRequest, BacktestConfig, StrategySpec


class BacktestAgentTest(unittest.TestCase):
    setUp = test_deep_agent.DeepAgentTest.setUp
    runner = test_deep_agent.DeepAgentTest.runner

    def task(self):
        request = BacktestRequest(market([(10, 10, 1000), (10, 12, 1000)]),
                                  StrategySpec("buy-hold"), BacktestConfig())
        return self.store.create_backtest_task("Evaluate fixed history", request,
                                               allowed_tools=[BACKTEST_TOOL])

    @staticmethod
    def call():
        return AIMessage(content="", tool_calls=[{"name": BACKTEST_TOOL, "args": {},
            "id": "backtest-1", "type": "tool_call"}])

    def test_native_approval_restart_and_summary_only(self):
        task = self.task()
        runner = self.runner(self.call())
        self.assertEqual(runner.start(task.id).status, "waiting_approval")
        pending = runner.pending(task.id)
        self.assertEqual(pending.tool, BACKTEST_TOOL)
        self.assertEqual(pending.experiment_id, task.backtest_request.experiment_id)
        self.assertEqual(pending.dataset_hash, task.dataset_hash)
        with self.assertRaises(ValueError):
            runner.decide(task.id, "wrong", approve=True)
        fresh = self.runner(AIMessage(content="Historical simulation completed."))
        done = fresh.decide(task.id, pending.call_id, approve=True)
        self.assertEqual(done.status, "succeeded")
        report = self.store.get_result(task.id, pending.call_id)
        self.assertIn("trades", report)
        self.assertIn("equity_curve", report)
        with SqliteSaver.from_conn_string(str(self.graph_db)) as saver:
            state = fresh._graph(done, saver).get_state(fresh._config(task.id))
        output = next(m for m in state.values["messages"] if isinstance(m, ToolMessage))
        summary = json.loads(output.content)
        self.assertEqual(summary["experiment_id"], pending.experiment_id)
        self.assertNotIn("trades", summary)
        self.assertNotIn("equity_curve", summary)

    def test_native_rejection(self):
        task = self.task()
        self.runner(self.call()).start(task.id)
        done = self.runner(AIMessage(content="Approval was rejected.")).decide(
            task.id, "backtest-1", approve=False)
        self.assertEqual(done.calls_used, 0)
        with self.assertRaises(KeyError):
            self.store.get_result(task.id, "backtest-1")
