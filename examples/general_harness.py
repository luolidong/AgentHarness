"""Run two replaceable business plugins on one Harness, offline."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from harness_core import HarnessRuntime, PluginRegistry, SQLiteTaskStore


def fixture(name):
    if name == "support":
        from harness_plugins.support import support_plugin
        return support_plugin(), "triage", "support_counts", {"status": "open"}, {
            "tickets": [{"id": "T-1", "category": "login", "status": "open"},
                        {"id": "T-2", "category": "billing", "status": "closed"}]}
    from harness_plugins.quant import quant_plugin
    return quant_plugin(), "research", "quant_metrics", {}, {
        "kind": "prices", "payload": [100, 120, 90, 110]}


def execute_demo(args, directory):
    plugin, skill, name, arguments, context = fixture(args.plugin)
    registry = PluginRegistry()
    registry.register(plugin)
    db = Path(directory) / "tasks.sqlite"
    runtime = HarnessRuntime(registry, SQLiteTaskStore(db))
    task = runtime.create_task(plugin_id=plugin.plugin_id, version=plugin.version,
        goal="Analyze the selected offline fixture", context=context, skill=skill,
        allowed_tools=[name], max_calls=1)
    approved = args.decision == "approve"
    call_id = "demo-1"
    if args.agent:
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
        from langchain_core.messages import AIMessage
        from harness_core.adapters.deep_agents import DeepHarnessAgent

        class ScriptedModel(GenericFakeChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        checkpoint = Path(directory) / "graph.sqlite"
        message = AIMessage(content="", tool_calls=[{"name": name,
            "args": {"arguments": arguments}, "id": call_id, "type": "tool_call"}])
        runner = DeepHarnessAgent(runtime, checkpoint, ScriptedModel(messages=iter([message])))
        before = runner.start(task.id)
        pending = runner.pending(task.id)
        reopened = HarnessRuntime(registry, SQLiteTaskStore(db))
        resumed = DeepHarnessAgent(reopened, checkpoint, ScriptedModel(messages=iter([
            AIMessage(content="Offline demonstration finished; see the authorized result.") ])))
        done = resumed.decide(task.id, pending, approve=approved)
        runtime = reopened
    else:
        runtime.claim(task.id, "created")
        before = runtime.get_task(task.id)
        pending = runtime.prepare_call(task.id, call_id, name, arguments)
        runtime.record_decision(pending, approve=approved)
        if approved:
            runtime.execute(task.id, call_id, name, arguments)
        runtime.finish(task.id, "succeeded", "Approved result ready" if approved else "Tool declined")
        done = runtime.get_task(task.id)
    return {"plugin": plugin.plugin_id, "version": plugin.version, "task_id": task.id,
            "mode": "scripted_deep_agents" if args.agent else "direct_host",
            "before": {"status": before.status, "calls_used": before.calls_used},
            "approval": asdict(pending),
            "after": {"status": done.status, "calls_used": done.calls_used},
            "result": runtime.get_result(task.id, call_id) if approved else None,
            "audit": runtime.audit(task.id)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", choices=["support", "quant"], default="support")
    parser.add_argument("--decision", choices=["approve", "reject"], required=True)
    parser.add_argument("--agent", action="store_true", help="Use the real graph with a scripted offline model")
    parser.add_argument("--workdir", type=Path, help="Persist tasks and checkpoints in this directory")
    args = parser.parse_args(argv)
    if args.workdir:
        args.workdir.mkdir(parents=True, exist_ok=True)
        report = execute_demo(args, args.workdir)
    else:
        with tempfile.TemporaryDirectory() as directory:
            report = execute_demo(args, directory)
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
