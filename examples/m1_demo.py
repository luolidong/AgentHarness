"""Offline M1 example: actual graph and approvals, scripted model responses.

Run from the repository root: python -m examples.m1_demo --decision approve
"""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from quant_harness.harness.deep_agent import DeepResearchAgent
from quant_harness.harness.runtime import METRICS_TOOL, ResearchStore


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision", choices=["approve", "reject"], required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "tasks.sqlite"
        checkpoint = Path(directory) / "graph.sqlite"
        store = ResearchStore(db)
        task = store.create_task("Summarize the synthetic prices", [100, 120, 90, 110],
                                 allowed_tools=(METRICS_TOOL,), max_calls=1)
        call = AIMessage(content="", tool_calls=[
            {"name": METRICS_TOOL, "args": {}, "id": "metrics-1", "type": "tool_call"},
        ])
        first = DeepResearchAgent(store, checkpoint, ScriptedModel(messages=iter([call])))
        waiting = first.start(task.id)
        pending = first.pending(task.id)
        answer = AIMessage(content="Offline demonstration completed; see the tool result.")
        reopened = ResearchStore(db)
        second = DeepResearchAgent(reopened, checkpoint, ScriptedModel(messages=iter([answer])))
        approved = args.decision == "approve"
        after = second.decide(task.id, pending.call_id, approve=approved)
        print(json.dumps({
            "model": "scripted_offline",
            "before": {"status": waiting.status, "calls_used": waiting.calls_used},
            "approval": asdict(pending),
            "after": {"status": after.status, "calls_used": after.calls_used},
            "result": reopened.get_result(task.id, pending.call_id) if approved else None,
            "audit": reopened.audit(task.id),
        }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
