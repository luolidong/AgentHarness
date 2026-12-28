"""Offline demo of fenced Deep Agents on two independent worker connections."""
import argparse
import json
from pathlib import Path
import tempfile

from examples.general_harness import fixture
from harness_core import ControlPlane, PluginRegistry, LeasePolicy
from harness_core.execution import RunPolicy
from harness_core.adapters.deep_agents import RelationalDeepHarnessAgent
from harness_service.queue import RelationalTaskQueue, ServiceProfile
from harness_service.worker import AdapterCatalog, Worker
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self,tools,**kwargs):
        return self


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin",choices=("quant","support"),default="support")
    parser.add_argument("--decision",choices=("approve","reject"),required=True)
    args=parser.parse_args(argv)
    plugin,skill,tool,arguments,context=fixture(args.plugin)
    registry=PluginRegistry()
    registry.register(plugin)
    approved=args.decision=="approve"
    policy=RunPolicy(route="offline-graph-v1",adapter="deep-agents-relational")
    profile=ServiceProfile("graph",policy,"worker","reviewer",("demo",),lease=LeasePolicy())
    def catalog(message):
        c=AdapterCatalog()
        c.register(policy.route,policy.adapter,lambda session,p,task_id:
                   RelationalDeepHarnessAgent(session,ScriptedModel(messages=iter([message])),p))
        return c
    with tempfile.TemporaryDirectory() as tmp:
        db=Path(tmp)/"shared.sqlite"
        plane=ControlPlane(registry,db)
        plane.provision_tenant("demo")
        tokens={role:plane.issue_principal("demo",role,role,grants={(plugin.plugin_id,plugin.version):[tool]})
                for role in ("requester","worker","reviewer")}
        q=RelationalTaskQueue(plane,[profile])
        task=q.submit(tokens["requester"],"demo",dict(profile="graph",plugin_id=plugin.plugin_id,
            version=plugin.version,skill=skill,allowed_tools=[tool],goal="Analyze synthetic fixture",
            context=context,max_calls=1))
        tid=task["id"]
        Worker(q,tokens["worker"],catalog(AIMessage(content="",tool_calls=[
            {"name":tool,"args":{"arguments":arguments},"id":"demo-call","type":"tool_call"}]))).run_once()
        pending=q.pending(tokens["reviewer"],tid)
        q.review(tokens["reviewer"],tid,pending["call_id"],pending["binding"],approved)
        second=RelationalTaskQueue(ControlPlane(registry,db),[profile])
        Worker(second,tokens["worker"],catalog(AIMessage(content="Authorized analysis finished."
                if approved else "Tool declined."))).run_once()
        done=second.get(tokens["requester"],tid)
        if (done["status"],done["calls_used"])!=("succeeded",int(approved)):
            raise RuntimeError("unexpected graph task state")
        print(json.dumps({"task":done,"result":second.result(tokens["requester"],tid,"demo-call")
                          if approved else None,"usage":second.execution(tokens["requester"],tid)["usage"]},
                         indent=2,ensure_ascii=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
