import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage, ToolMessage
from test_deep_agent import model
from test_paper import plan, snap
from quant_harness.quant.paper import PaperStore
from quant_harness.harness.paper_monitor import create_paper_monitor, PAPER_STATUS_TOOL


class PaperMonitorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = PaperStore(Path(temp.name) / "paper.sqlite", plan())

    def test_monitor_reads_frozen_summary_and_cannot_enable(self):
        before = self.store.report()
        read = AIMessage(content="", tool_calls=[{"name": PAPER_STATUS_TOOL, "args": {},
                            "id": "read", "type": "tool_call"}])
        unauthorized = AIMessage(content="", tool_calls=[{"name": "paper_enable", "args": {},
                            "id": "bad", "type": "tool_call"}])
        graph = create_paper_monitor(self.store, model(read, unauthorized, AIMessage(content="Done")))
        state = graph.invoke({"messages": [{"role": "user", "content": "Inspect paper account"}]},
                             {"recursion_limit": 24})
        outputs = {m.tool_call_id: m for m in state["messages"] if isinstance(m, ToolMessage)}
        self.assertEqual(json.loads(outputs["read"].content)["mode"], "paused")
        self.assertEqual(outputs["bad"].status, "error")
        self.assertEqual(self.store.report(), before)
        self.assertNotIn("orders", json.loads(outputs["read"].content))

    def test_snapshot_does_not_follow_live_db_changes(self):
        read = AIMessage(content="", tool_calls=[{"name": PAPER_STATUS_TOOL, "args": {},
                            "id": "read", "type": "tool_call"}])
        graph = create_paper_monitor(self.store, model(read, AIMessage(content="Done")))
        self.store.enable()
        self.store.sync(snap([(10, 10, 1000)] * 2))
        state = graph.invoke({"messages": [{"role": "user", "content": "Inspect old snapshot"}]},
                             {"recursion_limit": 24})
        output = next(m for m in state["messages"] if isinstance(m, ToolMessage))
        self.assertEqual(json.loads(output.content)["observations"], 0)
        self.assertEqual(self.store.report()["observations"], 2)
