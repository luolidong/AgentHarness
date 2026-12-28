"""Actual Deep Agents graph using H2 accounting; no network model required."""
import importlib.util
import tempfile
from pathlib import Path
import unittest

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage
from harness_core.execution import ExecutionLedger, RunPolicy
import test_execution as fixtures
from test_deep_agent import model


class DeepExecutionTest(unittest.TestCase):
    # Share only the real provisioning fixture; don't repeat the parent's tests.
    setUp = fixtures.ExecutionTest.setUp
    session = fixtures.ExecutionTest.session
    task = fixtures.ExecutionTest.task
    snapshot = fixtures.ExecutionTest.snapshot

    def runner(self, *messages, **changes):
        from harness_core.adapters.deep_agents import BudgetedDeepHarnessAgent
        from dataclasses import replace
        policy = replace(RunPolicy(route="graph-test-v1", adapter="deep-agents"), **changes)
        return BudgetedDeepHarnessAgent(self.session("worker"), self.db.with_name("graph.sqlite"),
                                        model(*messages), policy)

    def test_two_plugins_real_graph_budget_and_review(self):
        for plugin, tool, key, value in [("support","support_counts","total",1),
                                         ("quant","quant_metrics","total_return",.1)]:
            task = self.task(plugin)
            message = AIMessage(content="", tool_calls=[{"name":tool,"args":{"arguments":{}},
                "id":"call-q","type":"tool_call"}], usage_metadata={"input_tokens":10,"output_tokens":5,"total_tokens":15})
            runner = self.runner(message)
            self.assertEqual(runner.start(task.id).status, "waiting_approval")
            pending = runner.pending(task.id)
            finisher = self.runner(AIMessage(content="Done",usage_metadata={"input_tokens":12,"output_tokens":3,"total_tokens":15}))
            with self.assertRaises(PermissionError):
                finisher.decide(task.id,pending,approve=True)
            self.session("reviewer").record_decision(pending,approve=True)
            self.assertEqual(finisher.decide(task.id,pending,approve=True).status,"succeeded")
            self.assertAlmostEqual(self.session("requester").get_result(task.id,"call-q")[key],value)
            stats = self.snapshot(task)
            self.assertEqual(stats["usage"]["model_calls"],2)
            self.assertEqual(stats["usage"]["reported_input_tokens"],22)
            self.assertEqual(stats["usage"]["reported_output_tokens"],8)

    def test_graph_call_budget_and_route_are_pinned(self):
        task = self.task()
        # First response requests an internal planning tool; second model call must be denied.
        first = AIMessage(content="",tool_calls=[{"name":"write_todos","args":{"todos":[
            {"content":"inspect","status":"in_progress"}]},"id":"todo","type":"tool_call"}])
        runner = self.runner(first, AIMessage(content="Done"), max_model_calls=1)
        with self.assertRaises(PermissionError):
            runner.start(task.id)
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"],1)
        self.assertEqual(self.session("requester").get_task(task.id).status,"failed")
        with self.assertRaises(PermissionError):
            self.runner(AIMessage(content="Done"),max_model_calls=2).retry(task.id)

    def test_subagent_calls_share_parent_budget(self):
        task = self.task()
        delegate = AIMessage(content="", tool_calls=[{"name":"task","args":{
            "description":"Critique the request","subagent_type":"general-purpose"},
            "id":"delegate","type":"tool_call"}])
        runner = self.runner(delegate, AIMessage(content="Subagent response"), AIMessage(content="Done"))
        self.assertEqual(runner.start(task.id).status,"succeeded")
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"],3)

    def test_legacy_graph_cannot_bypass_configured_h2_policy(self):
        from harness_core.adapters.deep_agents import ManagedDeepHarnessAgent
        task = self.task()
        worker = self.session("worker")
        ExecutionLedger(worker).configure(task.id, RunPolicy(route="graph-test-v1", adapter="deep-agents"))
        legacy = ManagedDeepHarnessAgent(worker, self.db.with_name("legacy.sqlite"), model(AIMessage(content="Bypass")))
        with self.assertRaises(PermissionError):
            legacy.start(task.id)
        self.assertEqual(self.session("requester").get_task(task.id).status,"created")
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"],0)

    def test_langchain_json_provider_uses_same_structured_gateway(self):
        import json
        from harness_core.adapters.langchain_provider import LangChainJsonProvider
        from harness_core.adapters.structured import StructuredAgent
        task = self.task()
        provider = LangChainJsonProvider("json-route", model(
            AIMessage(content=json.dumps({"kind":"plan","steps":["Review"]}),
                      usage_metadata={"input_tokens":20,"output_tokens":8,"total_tokens":28}),
            AIMessage(content=json.dumps({"kind":"final","answer":"No tools required"}),
                      usage_metadata={"input_tokens":19,"output_tokens":6,"total_tokens":25})))
        agent = StructuredAgent(self.session("worker"),RunPolicy(route="json-route",adapter="structured"),provider)
        self.assertEqual(agent.start(task.id).status,"succeeded")
        self.assertEqual(self.snapshot(task)["usage"]["reported_output_tokens"],14)

    def test_small_model_profile_does_not_trigger_unmetered_summary_calls(self):
        from harness_core.adapters.deep_agents import BudgetedDeepHarnessAgent
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

        class Model(GenericFakeChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        # A tiny context profile forces the SDK's default summarization path
        # on longer history unless the budgeted adapter replaces that path.
        consumed = []
        actions = [
            AIMessage(content="", tool_calls=[{"name":"write_todos","args":{"todos":[
                {"content":"x"*450,"status":"in_progress"}]},"id":"todo","type":"tool_call"}]),
            AIMessage(content="Done"),
            AIMessage(content="unexpected extra call"),
        ]
        def responses():
            for message in actions:
                consumed.append(1)
                yield message

        task = self.task()
        agent = BudgetedDeepHarnessAgent(self.session("worker"),self.db.with_name("graph.sqlite"),
            Model(messages=responses(),profile={"max_input_tokens":100}),
            RunPolicy(route="small-profile",adapter="deep-agents"))
        self.assertEqual(agent.start(task.id).status,"succeeded")
        self.assertEqual(len(consumed),2)
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"],len(consumed))
