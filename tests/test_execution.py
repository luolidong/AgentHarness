"""H2 model budget, structured execution and task-local memory contracts."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from harness_core import ControlPlane, PluginRegistry
from harness_plugins.support import support_plugin
from harness_plugins.quant import quant_plugin


class Script:
    route = "test-v1"

    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    def generate(self, request, *, max_output_tokens):
        from harness_core.execution import ModelReply
        self.requests.append((request, max_output_tokens))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return ModelReply(reply, input_tokens=10, output_tokens=5)


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "control.sqlite"
        registry = PluginRegistry()
        registry.register(support_plugin())
        registry.register(quant_plugin())
        self.registry = registry
        self.plane = ControlPlane(registry, self.db)
        grants = {("support","1.0.0"): ["support_counts"],
                  ("quant","1.0.0"): ["quant_metrics"]}
        self.tokens = {}
        for tenant in ["alpha","beta"]:
            self.plane.provision_tenant(tenant)
            for role in ("requester","worker","reviewer","auditor"):
                self.tokens[tenant,role] = self.plane.issue_principal(tenant, role, role, grants=grants)

    def session(self, role, tenant="alpha"):
        return ControlPlane(self.registry, self.db).session(self.tokens[tenant,role])

    def task(self, plugin="support"):
        tool, skill, context = ("support_counts","triage",{"tickets":[
            {"id":"SECRET-TICKET","category":"login","status":"open"}]}) if plugin == "support" else (
            "quant_metrics","research",{"kind":"prices","payload":[100,110]})
        return self.session("requester").create_task(plugin_id=plugin, version="1.0.0",
            goal="Summarize the fixture", context=context, skill=skill, allowed_tools=[tool],
            worker="worker", reviewer="reviewer")

    def policy(self, **changes):
        from harness_core.execution import RunPolicy
        return replace(RunPolicy(route="test-v1", adapter="structured", max_model_calls=5,
            max_input_bytes=16000, max_output_bytes=4096, max_output_tokens=100,
            max_total_tokens=50000, max_cost_micros=100000,
            input_micros_per_1k=100, output_micros_per_1k=200), **changes)

    def agent(self, provider, **changes):
        from harness_core.adapters.structured import StructuredAgent
        return StructuredAgent(self.session("worker"), self.policy(**changes), provider)

    def snapshot(self, task, role="requester", tenant="alpha"):
        from harness_core.execution import ExecutionLedger
        return ExecutionLedger(self.session(role, tenant)).snapshot(task.id)

    def test_plan_approval_reopen_memory_and_cost(self):
        task = self.task()
        first = Script({"kind":"plan","steps":["Count tickets"]},
                       {"kind":"tool","step":1,"tool":"support_counts","arguments":{}})
        run = self.agent(first)
        self.assertEqual(run.start(task.id).status, "waiting_approval")
        req = run.pending(task.id)
        self.assertNotIn("SECRET-TICKET", str(first.requests))
        self.assertNotIn(self.tokens["alpha","worker"], str(first.requests))
        second = Script({"kind":"final","answer":"One open ticket"})
        resumed = self.agent(second)
        with self.assertRaises(PermissionError):
            resumed.decide(task.id, req, approve=True)
        self.session("reviewer").record_decision(req, approve=True)
        self.assertEqual(resumed.decide(task.id, req, approve=True).status, "succeeded")
        state = self.snapshot(task)
        self.assertEqual(state["plan"][0]["status"], "succeeded")
        self.assertEqual(state["memory"][0]["result"]["total"], 1)
        self.assertEqual(state["usage"]["model_calls"], 3)
        self.assertEqual(state["usage"]["reported_input_tokens"], 30)
        self.assertEqual(state["usage"]["reported_output_tokens"], 15)
        self.assertGreater(state["usage"]["reserved_cost_micros"], 0)
        self.assertTrue(all("request" not in e and "response" not in e for e in state["trace"]))
        self.assertEqual(second.requests[0][0]["memory"][0]["result"]["total"], 1)
        with self.assertRaises(PermissionError):
            self.snapshot(task, "auditor", "beta")

    def test_second_plugin_rejection_and_revoked_reviewer(self):
        task = self.task("quant")
        run = self.agent(Script({"kind":"plan","steps":["Inspect prices"]},
                               {"kind":"tool","step":1,"tool":"quant_metrics","arguments":{}}))
        run.start(task.id)
        req = run.pending(task.id)
        self.session("reviewer").record_decision(req, approve=False)
        resumed = self.agent(Script({"kind":"final","answer":"Tool declined"}))
        with self.assertRaises(PermissionError):
            resumed.decide(task.id, req, approve=True)
        done = resumed.decide(task.id, req, approve=False)
        self.assertEqual(done.calls_used, 0)
        self.assertEqual(self.snapshot(task)["plan"][0]["status"], "rejected")
        self.assertNotIn("result", self.snapshot(task)["memory"][0])

    def test_failed_model_attempt_consumes_budget_and_recovers(self):
        task = self.task()
        provider = Script(RuntimeError("SECRET_PROVIDER_ERROR"))
        with self.assertRaisesRegex(RuntimeError, "model invocation failed"):
            self.agent(provider).start(task.id)
        state = self.snapshot(task)
        self.assertEqual(state["usage"]["model_calls"], 1)
        self.assertEqual(state["trace"][-1]["status"], "failed")
        self.assertNotIn("SECRET_PROVIDER_ERROR", str(state))
        retry = self.agent(Script({"kind":"plan","steps":["Review available info"]},
                                  {"kind":"final","answer":"No calculation"}))
        self.assertEqual(retry.retry(task.id).status, "succeeded")
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"], 3)

    def test_model_and_context_budgets_fail_before_invocation(self):
        task = self.task()
        model = Script({"kind":"plan","steps":["Inspect"]}, {"kind":"final","answer":"Done"})
        with self.assertRaises(PermissionError):
            self.agent(model, max_model_calls=1).start(task.id)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(self.snapshot(task)["usage"]["model_calls"], 1)
        small = self.task()
        blocked = Script({"kind":"plan","steps":["Inspect"]})
        with self.assertRaises(PermissionError):
            self.agent(blocked, max_input_bytes=64).start(small.id)
        self.assertEqual(blocked.requests, [])
        self.assertEqual(self.snapshot(small)["usage"]["model_calls"], 0)

    def test_bad_action_never_executes_and_policy_pin(self):
        task = self.task()
        bad = Script({"kind":"plan","steps":["Analyze"]},
                     {"kind":"tool","step":1,"tool":"quant_metrics","arguments":{}})
        with self.assertRaises(PermissionError):
            self.agent(bad).start(task.id)
        self.assertEqual(self.session("requester").get_task(task.id).calls_used, 0)
        wrong = Script({"kind":"final","answer":"Done"})
        with self.assertRaises(PermissionError):
            self.agent(wrong, max_model_calls=6).retry(task.id)
        self.assertEqual(wrong.requests, [])

    def test_claim_requires_matching_h2_policy_and_cost_cap(self):
        from harness_core.execution import ExecutionLedger
        task = self.task()
        worker = self.session("worker")
        policy = self.policy(max_cost_micros=0)
        ExecutionLedger(worker).configure(task.id, policy)
        with self.assertRaises(PermissionError):
            worker.claim(task.id,"created")
        self.assertEqual(self.session("requester").get_task(task.id).status,"created")
        blocked = Script({"kind":"plan","steps":["Inspect"]})
        with self.assertRaises(PermissionError):
            self.agent(blocked,max_cost_micros=0).start(task.id)
        self.assertEqual(blocked.requests,[])

    def test_usage_overrun_blocks_retry_and_is_reported(self):
        from harness_core.execution import ModelReply
        class Overshooting:
            route = "test-v1"
            def generate(self, request, *, max_output_tokens):
                return ModelReply({"kind":"plan","steps":["Inspect"]}, input_tokens=10, output_tokens=101)
        task = self.task()
        with self.assertRaises(PermissionError):
            self.agent(Overshooting()).start(task.id)
        data = self.snapshot(task)
        self.assertEqual(data["trace"][-1]["status"],"overrun")
        self.assertEqual(data["usage"]["reported_output_tokens"],101)
        other = Script({"kind":"plan","steps":["Inspect"]})
        with self.assertRaises(PermissionError):
            self.agent(other).retry(task.id)
        self.assertEqual(other.requests,[])

    def test_revoked_reviewer_blocks_structured_resume(self):
        task = self.task()
        agent = self.agent(Script({"kind":"plan","steps":["Inspect"]},
                                  {"kind":"tool","step":1,"tool":"support_counts","arguments":{}}))
        agent.start(task.id)
        pending = agent.pending(task.id)
        self.session("reviewer").record_decision(pending,approve=True)
        self.plane.revoke_principal("alpha","reviewer")
        with self.assertRaises(PermissionError):
            self.agent(Script({"kind":"final","answer":"Done"})).decide(task.id,pending,approve=True)
        self.assertEqual(self.session("requester").get_task(task.id).calls_used,0)

    def test_demo_both_businesses_without_sdk(self):
        import json, subprocess, sys
        for plugin, decision, calls in [("quant","approve",1),("support","reject",0)]:
            report = json.loads(subprocess.check_output([sys.executable,"-m","examples.execution_demo",
                "--plugin",plugin,"--decision",decision],text=True))
            self.assertEqual(report["after"]["calls_used"],calls)
            self.assertEqual(report["usage"]["model_calls"],3)
            self.assertEqual(report["adapter"],"structured")

    def test_new_adapter_identifier_can_be_pinned_without_core_changes(self):
        from harness_core.execution import ExecutionLedger
        task = self.task()
        policy = self.policy(adapter="third-party-v1")
        worker = self.session("worker")
        ExecutionLedger(worker).configure(task.id,policy)
        worker.claim(task.id,"created",execution_policy=policy)
        self.assertEqual(self.snapshot(task)["policy"]["adapter"],"third-party-v1")

    def test_abandoned_model_reservation_cannot_be_refunded_by_restart(self):
        from harness_core.execution import ExecutionLedger
        task = self.task()
        worker = self.session("worker")
        policy = self.policy(max_model_calls=1)
        ledger = ExecutionLedger(worker)
        ledger.configure(task.id,policy)
        worker.claim(task.id,"created",execution_policy=policy)
        ledger.reserve(task.id,policy,{"data":"request"})
        self.plane.recover_task("alpha",task.id,confirmed_stopped=True)
        provider = Script({"kind":"plan","steps":["Inspect"]})
        with self.assertRaises(PermissionError):
            self.agent(provider,max_model_calls=1).retry(task.id)
        self.assertEqual(provider.requests,[])
        self.assertEqual(self.snapshot(task)["trace"][0]["status"],"reserved")
