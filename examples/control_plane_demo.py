"""Offline H1 demonstration with independent identities and two tenant boundaries."""
import argparse
import json
from pathlib import Path
import tempfile

from examples.general_harness import fixture
from harness_core import PluginRegistry
from harness_core.control import ControlPlane


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", choices=["support", "quant"], default="support")
    parser.add_argument("--decision", choices=["approve", "reject"], required=True)
    parser.add_argument("--agent", action="store_true", help="Actual Deep Agents graph, scripted model")
    args = parser.parse_args(argv)
    plugin, skill, tool, arguments, context = fixture(args.plugin)
    registry = PluginRegistry()
    registry.register(plugin)
    grants = {(plugin.plugin_id, plugin.version): [tool]}
    approved = args.decision == "approve"
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "control.sqlite"
        plane = ControlPlane(registry, db)
        for tenant in ("demo-a", "demo-b"):
            plane.provision_tenant(tenant, max_calls=1, max_active_tasks=3)
        tokens = {role: plane.issue_principal("demo-a", role, role, grants=grants)
                  for role in ("requester", "worker", "reviewer", "auditor")}
        foreign = plane.session(plane.issue_principal("demo-b", "auditor", "auditor", grants=grants))
        requester, worker, reviewer, auditor = (plane.session(tokens[r]) for r in
                                                ("requester", "worker", "reviewer", "auditor"))
        task = requester.create_task(plugin_id=plugin.plugin_id, version=plugin.version,
            goal="Analyze the synthetic fixture", context=context, skill=skill, allowed_tools=[tool],
            worker="worker", reviewer="reviewer", max_calls=1)
        try:
            foreign.get_task(task.id)
        except PermissionError:
            boundary = "denied"
        else:
            raise AssertionError("cross-tenant read was not denied")
        call_id = "demo-call"
        if args.agent:
            from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
            from langchain_core.messages import AIMessage
            from harness_core.adapters.deep_agents import ManagedDeepHarnessAgent

            class ScriptedModel(GenericFakeChatModel):
                def bind_tools(self, tools, **kwargs):
                    return self

            checkpoint = Path(directory) / "graph.sqlite"
            call = AIMessage(content="", tool_calls=[{"name": tool, "args": {"arguments": arguments},
                                                       "id": call_id, "type": "tool_call"}])
            runner = ManagedDeepHarnessAgent(worker, checkpoint, ScriptedModel(messages=iter([call])))
            before = runner.start(task.id)
            pending = reviewer.pending_request(task.id, call_id)
            reviewer.record_decision(pending, approve=approved)
            reopened = ControlPlane(registry, db).session(tokens["worker"])
            runner = ManagedDeepHarnessAgent(reopened, checkpoint, ScriptedModel(messages=iter([
                AIMessage(content="Offline reviewed task completed.") ])))
            after = runner.decide(task.id, pending, approve=approved)
        else:
            worker.claim(task.id, "created")
            before = worker.get_task(task.id)
            worker.prepare_call(task.id, call_id, tool, arguments)
            pending = reviewer.pending_request(task.id, call_id)
            reviewer.record_decision(pending, approve=approved)
            worker.confirm_decision(pending, approve=approved)
            if approved:
                worker.execute(task.id, call_id, tool, arguments)
            worker.finish(task.id, "succeeded", "Approved result ready" if approved else "Tool declined")
            after = requester.get_task(task.id)
        report = {"plugin": plugin.plugin_id, "tenant_boundary": boundary,
                  "requester": "requester", "worker": "worker", "reviewer": "reviewer",
                  "before": {"status": before.status, "calls_used": before.calls_used},
                  "after": {"status": after.status, "calls_used": after.calls_used},
                  "decision": args.decision,
                  "result": requester.get_result(task.id, call_id) if approved else None,
                  "audit": auditor.security_audit()}
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
