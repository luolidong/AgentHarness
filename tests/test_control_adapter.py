import importlib.util
from pathlib import Path
import tempfile
import unittest

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage
from harness_core import PluginRegistry
from harness_core.control import ControlPlane
from harness_plugins.support import support_plugin
from harness_plugins.quant import quant_plugin
from test_deep_agent import model


class ControlAgentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "control.sqlite"
        self.checkpoint = Path(tmp.name) / "graph.sqlite"
        registry = PluginRegistry()
        registry.register(support_plugin())
        registry.register(quant_plugin())
        self.registry = registry
        self.plane = ControlPlane(registry, self.db)
        self.plane.provision_tenant("org")
        self.tokens = {}
        for role in ["requester", "worker", "reviewer"]:
            self.tokens[role] = self.plane.issue_principal("org", role, role,
                grants={("support","1.0.0"): ["support_counts"], ("quant","1.0.0"): ["quant_metrics"]})

    def session(self, role):
        return ControlPlane(self.registry, self.db).session(self.tokens[role])

    def runner(self, *messages):
        from harness_core.adapters.deep_agents import ManagedDeepHarnessAgent
        return ManagedDeepHarnessAgent(self.session("worker"), self.checkpoint, model(*messages))

    def test_independent_approval_survives_restart_for_two_plugins(self):
        for plugin, tool, skill, context, result_key, expected, approve in [
            ("support", "support_counts", "triage", {"tickets": [
                {"id": "T-1", "category": "login", "status": "open"}]}, "total", 1, True),
            ("quant", "quant_metrics", "research", {"kind": "prices", "payload": [100,110]},
             "total_return", .1, True),
            ("support", "support_counts", "triage", {"tickets": [
                {"id": "T-1", "category": "login", "status": "open"}]}, "total", 1, False),
        ]:
            task = self.session("requester").create_task(plugin_id=plugin, version="1.0.0",
                goal="Analyze fixture", context=context, skill=skill, allowed_tools=[tool],
                worker="worker", reviewer="reviewer")
            call = AIMessage(content="", tool_calls=[{"name": tool, "args": {"arguments": {}},
                                                      "id": "tool-1", "type": "tool_call"}])
            runner = self.runner(call)
            self.assertEqual(runner.start(task.id).status, "waiting_approval")
            pending = runner.pending(task.id)
            resumer = self.runner(AIMessage(content="Completed"))
            with self.assertRaises(PermissionError):
                resumer.decide(task.id, pending, approve=approve)
            self.assertEqual(self.session("requester").get_task(task.id).status, "waiting_approval")
            self.session("reviewer").record_decision(self.session("reviewer").pending_request(task.id, "tool-1"), approve=approve)
            with self.assertRaises(PermissionError):
                resumer.decide(task.id, pending, approve=not approve)
            self.assertEqual(resumer.decide(task.id, pending, approve=approve).status, "succeeded")
            done = self.session("requester").get_task(task.id)
            self.assertEqual(done.calls_used, int(approve))
            if approve:
                self.assertAlmostEqual(self.session("requester").get_result(task.id, "tool-1")[result_key], expected)

    def test_revoked_reviewer_cannot_resume_checkpoint(self):
        task = self.session("requester").create_task(plugin_id="quant", version="1.0.0",
            goal="Analyze fixture", context={"kind":"prices", "payload":[100,110]}, skill="research",
            allowed_tools=["quant_metrics"], worker="worker", reviewer="reviewer")
        runner = self.runner(AIMessage(content="", tool_calls=[{"name":"quant_metrics",
            "args":{"arguments":{}}, "id":"tool-1", "type":"tool_call"}]))
        runner.start(task.id)
        pending = runner.pending(task.id)
        self.session("reviewer").record_decision(pending, approve=True)
        self.plane.revoke_principal("org","reviewer")
        with self.assertRaises(PermissionError):
            self.runner(AIMessage(content="Done")).decide(task.id, pending, approve=True)
        self.assertEqual(self.session("requester").get_task(task.id).calls_used, 0)
