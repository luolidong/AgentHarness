"""Exercise the real graph approval flow with an offline scripted model."""
import importlib.util
import json
import unittest

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
import test_deep_agent
from test_study import request
from quant_harness.harness.runtime import STUDY_TOOL


class StudyAgentTest(unittest.TestCase):
    setUp = test_deep_agent.DeepAgentTest.setUp
    runner = test_deep_agent.DeepAgentTest.runner

    def task(self):
        return self.store.create_study_task("Evaluate fixed research plan", request(),
                                            allowed_tools=[STUDY_TOOL])

    def call(self, args=None):
        return AIMessage(content="", tool_calls=[{"name": STUDY_TOOL, "args": args or {},
            "id": "study-1", "type": "tool_call"}])

    def test_native_approval_and_restart_summary(self):
        task = self.task()
        runner = self.runner(self.call())
        self.assertEqual(runner.start(task.id).status, "waiting_approval")
        pending = runner.pending(task.id)
        self.assertEqual(pending.experiment_id, task.study_request.study_id)
        self.assertEqual(pending.tool, STUDY_TOOL)
        self.assertEqual(pending.dataset_hash, task.dataset_hash)
        fresh = self.runner(AIMessage(content="Research completed; not a release decision."))
        done = fresh.decide(task.id, pending.call_id, approve=True)
        self.assertEqual(done.status, "succeeded")
        report = self.store.get_result(task.id, pending.call_id)
        self.assertEqual(report["fold_count"], 2)
        with SqliteSaver.from_conn_string(str(self.graph_db)) as saver:
            state = fresh._graph(done, saver).get_state(fresh._config(task.id))
        output = next(m for m in state.values["messages"] if isinstance(m, ToolMessage))
        summary = json.loads(output.content)
        self.assertEqual(summary["evaluation"], report["evaluation"])
        self.assertNotIn("folds", summary)
        self.assertNotIn("snapshot", summary)
        self.assertEqual(len(summary["fold_summaries"]), 2)
        self.assertEqual(summary["fold_summaries"][0]["selected"], report["folds"][0]["selected"])
        self.assertNotIn("trades", summary["fold_summaries"][0])

    def test_reject_no_study(self):
        task = self.task()
        self.runner(self.call()).start(task.id)
        done = self.runner(AIMessage(content="Approval declined.")).decide(
            task.id, "study-1", approve=False)
        self.assertEqual(done.calls_used, 0)
        with self.assertRaises(KeyError):
            self.store.get_result(task.id, "study-1")

    def test_model_cannot_edit_fixed_plan(self):
        task = self.task()
        with self.assertRaises(RuntimeError):
            self.runner(self.call({"gate": "ignore"})).start(task.id)
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)

    def test_qualitative_subagent_delegation_is_not_domain_execution(self):
        task = self.task()
        delegation = AIMessage(content="", tool_calls=[{"name": "task", "args": {
            "description": "Critique the fixed SMA hypothesis.",
            "subagent_type": "hypothesis-analyst"},
            "id": "delegate-1", "type": "tool_call"}])
        runner = self.runner(delegation, AIMessage(content="Limited history may overfit."), self.call())
        state = runner.start(task.id)
        self.assertEqual(state.status, "waiting_approval")
        self.assertEqual(state.calls_used, 0)
        with SqliteSaver.from_conn_string(str(self.graph_db)) as saver:
            graph_state = runner._graph(state, saver).get_state(runner._config(task.id))
        delegated = next(m for m in graph_state.values["messages"]
                         if isinstance(m, ToolMessage) and m.tool_call_id == "delegate-1")
        self.assertIn("Limited history may overfit.", str(delegated.content))
        self.assertEqual(self.store.study_memory(), [])

    def test_evaluation_subagent_cannot_call_study_tool(self):
        task = self.task()
        delegation = AIMessage(content="", tool_calls=[{"name": "task", "args": {
            "description": "Critique the evaluation without executing it.",
            "subagent_type": "evaluation-critic"},
            "id": "delegate-2", "type": "tool_call"}])
        runner = self.runner(delegation, self.call(),
                             AIMessage(content="No domain tool available."),
                             AIMessage(content="No study performed."))
        state = runner.start(task.id)
        self.assertEqual(state.status, "succeeded")
        self.assertEqual(state.calls_used, 0)
        self.assertEqual(self.store.study_memory(), [])

    def test_agent_demo_cli_uses_explicit_decision_and_persistent_memory(self):
        import subprocess
        import sys
        command = [sys.executable, "-m", "examples.m3_agent_demo"]
        for decision, used in (("approve", 1), ("reject", 0)):
            output = subprocess.run(command + ["--decision", decision],
                                    capture_output=True, text=True, check=True)
            result = json.loads(output.stdout)
            self.assertEqual(result["before"]["calls_used"], 0)
            self.assertEqual(result["after"]["calls_used"], used)
            self.assertEqual(result["memory"][0]["outcome"], "succeeded" if used else "rejected")
