"""H2 offline demo: two execution backends, two business plugins, one policy."""
import argparse
import json
from pathlib import Path
import tempfile

from examples.general_harness import fixture
from harness_core import ControlPlane, PluginRegistry
from harness_core.execution import ExecutionLedger, ModelReply, RunPolicy
from harness_core.adapters.structured import StructuredAgent


class ScriptedProvider:
    route = "demo-structured-v1"

    def __init__(self, actions):
        self.actions = iter(actions)

    def generate(self, request, *, max_output_tokens):
        # Scripted, not a live inference provider; no usage metadata fabricated.
        return ModelReply(next(self.actions))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", choices=("quant", "support"), default="support")
    parser.add_argument("--adapter", choices=("structured", "deep-agents"), default="structured")
    parser.add_argument("--decision", choices=("approve", "reject"), required=True)
    args = parser.parse_args(argv)
    plugin, skill, tool, arguments, context = fixture(args.plugin)
    registry = PluginRegistry()
    registry.register(plugin)
    approved = args.decision == "approve"
    answer = "Authorized tool finished; see result." if approved else "Tool declined; no result."
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "control.sqlite"
        cp = Path(directory) / "graph.sqlite"
        plane = ControlPlane(registry, db)
        plane.provision_tenant("demo")
        grants = {(plugin.plugin_id, plugin.version): [tool]}
        tokens = {role: plane.issue_principal("demo", role, role, grants=grants)
                  for role in ("requester", "worker", "reviewer")}
        requester, worker, reviewer = (plane.session(tokens[role]) for role in ("requester", "worker", "reviewer"))
        task = requester.create_task(plugin_id=plugin.plugin_id, version=plugin.version,
            goal="Analyze permitted synthetic fixture", context=context, skill=skill, allowed_tools=[tool],
            worker="worker", reviewer="reviewer", max_calls=1)
        if args.adapter == "structured":
            policy = RunPolicy(route=ScriptedProvider.route, adapter="structured")
            first = StructuredAgent(worker, policy, ScriptedProvider([
                {"kind":"plan", "steps":["Run the authorized analysis"]},
                {"kind":"tool", "step":1, "tool":tool, "arguments":arguments}]))
            before = first.start(task.id)
            request = first.pending(task.id)
            reviewer.record_decision(reviewer.pending_request(task.id, request.call_id), approve=approved)
            reopened = ControlPlane(registry, db).session(tokens["worker"])
            runner = StructuredAgent(reopened, policy, ScriptedProvider([{"kind":"final", "answer":answer}]))
        else:
            from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
            from langchain_core.messages import AIMessage
            from harness_core.adapters.deep_agents import BudgetedDeepHarnessAgent

            class ScriptedModel(GenericFakeChatModel):
                def bind_tools(self, tools, **kwargs):
                    return self

            policy = RunPolicy(route="demo-deep-agents-v1", adapter="deep-agents")
            first = BudgetedDeepHarnessAgent(worker, cp, ScriptedModel(messages=iter([
                AIMessage(content="", tool_calls=[{"name":tool,"args":{"arguments":arguments},
                                                    "id":"demo-call","type":"tool_call"}])])), policy)
            before = first.start(task.id)
            request = first.pending(task.id)
            reviewer.record_decision(reviewer.pending_request(task.id, request.call_id), approve=approved)
            reopened = ControlPlane(registry, db).session(tokens["worker"])
            runner = BudgetedDeepHarnessAgent(reopened, cp, ScriptedModel(messages=iter([AIMessage(content=answer)])), policy)
        after = runner.decide(task.id, request, approve=approved)
        state = ExecutionLedger(requester).snapshot(task.id)
        print(json.dumps({"plugin":plugin.plugin_id, "adapter":args.adapter,
            "before": {"status":before.status,"calls_used":before.calls_used},
            "after": {"status":after.status,"calls_used":after.calls_used},
            "result": requester.get_result(task.id, request.call_id) if approved else None,
            "plan":state["plan"],"memory":state["memory"],"usage":state["usage"],"trace":state["trace"]},
            indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
