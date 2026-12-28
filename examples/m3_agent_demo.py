"""Actual Research Harness graph; synthetic data and scripted model (no API key)."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from langchain_core.messages import AIMessage
from examples.m1_demo import ScriptedModel
from examples.m3_study import demo_request
from quant_harness.harness.deep_agent import DeepResearchAgent
from quant_harness.harness.runtime import ResearchStore, STUDY_TOOL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision", choices=["approve", "reject"], required=True)
    parser.add_argument("--workdir", help="optional local directory for task and checkpoint databases")
    args = parser.parse_args()

    def run(directory):
        db, checkpoint = directory / "tasks.sqlite", directory / "graph.sqlite"
        store = ResearchStore(db)
        task = store.create_study_task("Critique and evaluate the fixed research plan", demo_request(),
                                       allowed_tools=[STUDY_TOOL])
        delegation = AIMessage(content="", tool_calls=[{"name": "task", "args": {
            "description": "Critique the fixed candidate hypotheses.",
            "subagent_type": "hypothesis-analyst"}, "id": "hypothesis-1", "type": "tool_call"}])
        critique = AIMessage(content="The invented series is too short for investment conclusions.")
        call = AIMessage(content="", tool_calls=[{"name": STUDY_TOOL, "args": {},
                                                 "id": "study-1", "type": "tool_call"}])
        first = DeepResearchAgent(store, checkpoint,
                                  ScriptedModel(messages=iter([delegation, critique, call])))
        before = first.start(task.id)
        pending = first.pending(task.id)
        approved = args.decision == "approve"
        answer = AIMessage(content="Offline research demonstration, not a strategy release.")
        reopened = ResearchStore(db)
        second = DeepResearchAgent(reopened, checkpoint, ScriptedModel(messages=iter([answer])))
        done = second.decide(task.id, pending.call_id, approve=approved)
        print(json.dumps({"model": "scripted_offline", "task_id": task.id,
            "before": {"status": before.status, "calls_used": before.calls_used},
            "approval": asdict(pending), "after": {"status": done.status, "calls_used": done.calls_used},
            "memory": reopened.study_memory(study_id=task.study_request.study_id, limit=1),
            "audit": reopened.audit(task.id)}, indent=2, allow_nan=False))

    if args.workdir:
        directory = Path(args.workdir)
        directory.mkdir(parents=True, exist_ok=True)
        run(directory)
    else:
        with tempfile.TemporaryDirectory() as directory:
            run(Path(directory))


if __name__ == "__main__":
    main()
