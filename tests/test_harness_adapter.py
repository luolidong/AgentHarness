import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from harness_core import HarnessRuntime, SQLiteTaskStore, PluginRegistry
from harness_core.adapters.deep_agents import DeepHarnessAgent
from harness_plugins.support import support_plugin
from harness_plugins.quant import quant_plugin
from test_deep_agent import model


def call(name, call_id, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {"arguments": args},
                    "id": call_id, "type": "tool_call"}])


class HarnessAdapterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "tasks.sqlite"
        self.checkpoint = Path(tmp.name) / "graph.sqlite"
        self.registry = PluginRegistry()
        self.registry.register(support_plugin())
        self.registry.register(quant_plugin())
        self.runtime = HarnessRuntime(self.registry, SQLiteTaskStore(self.db))

    def runner(self, *messages):
        return DeepHarnessAgent(HarnessRuntime(self.registry, SQLiteTaskStore(self.db)),
                                self.checkpoint, model(*messages))

    def support_task(self):
        return self.runtime.create_task(plugin_id="support", version="1.0.0", goal="Inspect ticket records",
            context={"tickets": [{"id": "A-1", "category": "login", "status": "open"},
                                 {"id": "A-2", "category": "billing", "status": "closed"}]},
            skill="triage", allowed_tools=["support_counts", "support_lookup"], max_calls=2)

    def test_real_graph_multi_tool_resume_and_exact_approval(self):
        task = self.support_task()
        first = self.runner(call("support_counts", "c1", {"status": "open"}))
        self.assertEqual(first.start(task.id).status, "waiting_approval")
        pending = first.pending(task.id)
        self.assertEqual(pending.arguments, {"status": "open"})
        self.assertEqual(pending.task_hash, task.task_hash)
        with self.assertRaises(PermissionError):
            self.runtime.execute(task.id, "c1", "support_counts", {"status": "open"})
        second = self.runner(call("support_lookup", "c2", {"ticket_id": "A-2"}))
        with self.assertRaises(ValueError):
            second.decide(task.id, "wrong", approve=True)
        from dataclasses import replace
        with self.assertRaises(ValueError):
            second.decide(task.id, replace(pending, arguments_json='{"status":"closed"}'), approve=True)
        self.assertEqual(second.decide(task.id, pending, approve=True).status, "waiting_approval")
        self.assertEqual(second.pending(task.id).tool, "support_lookup")
        final = self.runner(AIMessage(content="Completed"))
        done = final.decide(task.id, second.pending(task.id), approve=True)
        self.assertEqual(done.status, "succeeded")
        self.assertEqual(done.calls_used, 2)
        self.assertEqual(self.runtime.get_result(task.id, "c1")["total"], 1)
        self.assertEqual(self.runtime.get_result(task.id, "c2")["ticket"]["id"], "A-2")
        with SqliteSaver.from_conn_string(str(self.checkpoint)) as saver:
            state = final._graph(done, saver).get_state(final._config(task.id))
        outputs = [json.loads(m.content) for m in state.values["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(outputs[0]["total"], 1)
        self.assertTrue(outputs[1]["found"])

    def test_quant_plugin_uses_same_agent_graph(self):
        task = self.runtime.create_task(plugin_id="quant", version="1.0.0", goal="Assess synthetic data",
            context={"kind": "prices", "payload": [100, 120, 90, 110]},
            skill="research", allowed_tools=["quant_metrics"])
        runner = self.runner(call("quant_metrics", "q1", {}))
        runner.start(task.id)
        after = self.runner(AIMessage(content="Research complete")).decide(task.id, runner.pending(task.id), approve=True)
        self.assertEqual(after.status, "succeeded")
        self.assertAlmostEqual(self.runtime.get_result(task.id, "q1")["total_return"], .1)

    def test_reject_and_invalid_arguments_no_execution(self):
        task = self.support_task()
        runner = self.runner(call("support_counts", "reject", {}))
        runner.start(task.id)
        after = self.runner(AIMessage(content="Declined")).decide(task.id, runner.pending(task.id), approve=False)
        self.assertEqual(after.calls_used, 0)
        another = self.support_task()
        with self.assertRaises(ValueError):
            self.runner(call("support_lookup", "bad", {"ticket_id": 42})).start(another.id)
        self.assertEqual(self.runtime.get_task(another.id).calls_used, 0)
        self.assertEqual(self.runtime.get_task(another.id).status, "failed")

    def test_subagent_cannot_execute_business_tool(self):
        task = self.support_task()
        delegate = AIMessage(content="", tool_calls=[{"name": "task", "args": {
            "description": "Critique the request", "subagent_type": "general-purpose"},
            "id": "delegate", "type": "tool_call"}])
        runner = self.runner(delegate, call("support_counts", "attempt", {}),
                             AIMessage(content="No tool available"), AIMessage(content="No execution"))
        result = runner.start(task.id)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.calls_used, 0)
        self.assertNotIn("tool_succeeded", [e["event"] for e in self.runtime.audit(task.id)])
