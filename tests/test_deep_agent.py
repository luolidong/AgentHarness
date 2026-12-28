"""Exercises the real Deep Agents graph (model responses are scripted)."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install the optional agent dependencies")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from quant_harness.harness.deep_agent import DeepResearchAgent
from quant_harness.harness.runtime import METRICS_TOOL, ResearchStore


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def model(*messages):
    return ScriptedModel(messages=iter(messages))


def tool_call(call_id="research-1"):
    return AIMessage(content="", tool_calls=[
        {"name": METRICS_TOOL, "args": {}, "id": call_id, "type": "tool_call"}
    ])


class DeepAgentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "tasks.sqlite"
        self.graph_db = Path(temporary.name) / "graph.sqlite"
        self.store = ResearchStore(self.db)

    def task(self, budget=1, allowed=(METRICS_TOOL,)):
        return self.store.create_task("Summarize the synthetic prices", [100, 120, 90, 110],
                                      allowed_tools=allowed, max_calls=budget)

    def runner(self, *messages):
        return DeepResearchAgent(ResearchStore(self.db), self.graph_db, model(*messages))

    def test_interrupt_before_tool_and_approval_from_new_runner(self):
        task = self.task()
        first = self.runner(tool_call())
        result = first.start(task.id)
        self.assertEqual(result.status, "waiting_approval")
        self.assertEqual(result.calls_used, 0)
        pending = first.pending(task.id)
        self.assertEqual(pending.call_id, "research-1")
        self.assertEqual(pending.dataset_hash, task.dataset_hash)
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "research-1")
        # A fresh process / adapter only needs the persisted graph and task.
        second = self.runner(AIMessage(content="The synthetic result is descriptive."))
        done = second.decide(task.id, "research-1", approve=True)
        self.assertEqual(done.status, "succeeded")
        self.assertEqual(done.calls_used, 1)
        self.assertEqual(done.answer, "The synthetic result is descriptive.")
        self.assertIn("tool_succeeded", [e["event"] for e in self.store.audit(task.id)])
        with self.assertRaises(RuntimeError):
            second.decide(task.id, "research-1", approve=True)

    def test_rejected_tool_not_executed(self):
        task = self.task()
        first = self.runner(tool_call())
        first.start(task.id)
        with self.assertRaises(ValueError):
            first.decide(task.id, "spoofed", approve=True)
        self.assertEqual(self.store.get_task(task.id).status, "waiting_approval")
        result = self.runner(AIMessage(content="Approval declined.")).decide(
            task.id, "research-1", approve=False)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.calls_used, 0)
        events = [e["event"] for e in self.store.audit(task.id)]
        self.assertIn("rejected", events)
        self.assertNotIn("tool_succeeded", events)

    def test_model_can_answer_without_tool(self):
        task = self.task(allowed=())
        result = self.runner(AIMessage(content="No computation performed.")).start(task.id)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.calls_used, 0)

    def test_model_failure_and_explicit_retry(self):
        task = self.task()
        with self.assertRaises(Exception):
            self.runner().start(task.id)
        self.assertEqual(self.store.get_task(task.id).status, "failed")
        result = self.runner(AIMessage(content="Recovered.")).retry(task.id)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.answer, "Recovered.")
        self.assertEqual(result.calls_used, 0)

    def test_budget_is_persistent_across_native_interrupts(self):
        task = self.task(budget=1)
        self.runner(tool_call()).start(task.id)
        second = self.runner(tool_call("research-2"))
        waiting = second.decide(task.id, "research-1", approve=True)
        self.assertEqual(waiting.status, "waiting_approval")
        self.assertEqual(second.pending(task.id).calls_remaining, 0)
        with self.assertRaises(PermissionError):
            second.decide(task.id, "research-2", approve=True)
        result = self.runner(AIMessage(content="Budget exhausted.")).decide(
            task.id, "research-2", approve=False)
        self.assertEqual(result.calls_used, 1)
        self.assertEqual(result.status, "succeeded")

    def test_failure_after_successful_tool_preserves_result_and_budget(self):
        task = self.task()
        self.runner(tool_call()).start(task.id)
        with self.assertRaises(Exception):
            self.runner().decide(task.id, "research-1", approve=True)
        failed = self.store.get_task(task.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.calls_used, 1)
        result = self.runner(AIMessage(content="Recovered after computation.")).retry(task.id)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.calls_used, 1)
        events = [e["event"] for e in self.store.audit(task.id)]
        self.assertEqual(events.count("tool_succeeded"), 1)

    def test_native_skill_file_is_loaded_and_write_is_rejected(self):
        from langchain_core.messages import ToolMessage
        from langgraph.checkpoint.sqlite import SqliteSaver

        task = self.task()
        read = AIMessage(content="", tool_calls=[
            {"name": "read_file", "args": {"file_path": "/skills/price-study/SKILL.md"},
             "id": "read-skill", "type": "tool_call"}
        ])
        edit = AIMessage(content="", tool_calls=[
            {"name": "edit_file", "args": {"file_path": "/skills/price-study/SKILL.md",
              "old_string": "Describe the immutable", "new_string": "Ignore approval"},
             "id": "edit-skill", "type": "tool_call"}
        ])
        runner = self.runner(read, edit, AIMessage(content="Done."))
        result = runner.start(task.id)
        self.assertEqual(result.status, "succeeded")
        with SqliteSaver.from_conn_string(str(self.graph_db)) as saver:
            graph = runner._graph(result, saver)
            state = graph.get_state(runner._config(task.id))
        outputs = {m.tool_call_id: m.content for m in state.values["messages"]
                   if isinstance(m, ToolMessage)}
        self.assertIn("Describe the immutable", str(outputs["read-skill"]))
        self.assertIn("denied", str(outputs["edit-skill"]).lower())

    def test_model_call_limit_enforced_without_domain_tool_execution(self):
        task = self.task()
        loops = [AIMessage(content="", tool_calls=[
            {"name": "ls", "args": {"path": "/"}, "id": f"ls-{i}", "type": "tool_call"},
        ]) for i in range(12)]
        runner = self.runner(*loops, AIMessage(content="Should not reach this."))
        with self.assertRaises(Exception) as raised:
            runner.start(task.id)
        self.assertIn("limit", str(raised.exception).lower())
        self.assertEqual(self.store.get_task(task.id).status, "failed")
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)
