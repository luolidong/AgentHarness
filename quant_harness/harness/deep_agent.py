"""Real Deep Agents adapter, optional dependency group `agent`.

Only the trusted host owns the graph/checkpointer and approval methods.
The model sees a read-only research operation and virtual planning/files.
"""

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from deepagents.backends.utils import create_file_data
from deepagents.middleware.filesystem import FilesystemPermission
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from quant_harness.harness.runtime import BACKTEST_TOOL, METRICS_TOOL, STUDY_TOOL, ResearchStore, ResearchTask
from quant_harness.quant.study import study_summary


@dataclass(frozen=True)
class ApprovalRequest:
    task_id: str
    call_id: str
    tool: str
    dataset_hash: str
    observations: int
    calls_remaining: int
    experiment_id: str | None = None


class DeepResearchAgent:
    def __init__(self, store: ResearchStore, checkpoint_path: str | Path, model: Any):
        if Path(store.path).resolve() == Path(checkpoint_path).resolve():
            raise ValueError("use separate task and graph checkpoint databases")
        if str(checkpoint_path) == ":memory:":
            raise ValueError("graph checkpoint requires a persistent file")
        if model is None:
            raise ValueError("the host must explicitly choose a model")
        self.store = store
        self.checkpoint_path = str(checkpoint_path)
        self.model = model

    def _graph(self, task: ResearchTask, checkpointer: SqliteSaver):
        store = self.store

        @tool(METRICS_TOOL)
        def research_price_metrics(runtime: ToolRuntime) -> str:
            """Compute descriptive return/drawdown on the immutable task snapshot."""
            if not runtime.tool_call_id:
                raise PermissionError("missing tool call identity")
            return json.dumps(store.run_metrics(task.id, runtime.tool_call_id))

        @tool(BACKTEST_TOOL)
        def research_run_backtest(runtime: ToolRuntime) -> str:
            """Evaluate the fixed historical backtest request; no user-defined arguments."""
            if not runtime.tool_call_id:
                raise PermissionError("missing tool call identity")
            result = store.run_backtest(task.id, runtime.tool_call_id)
            # Preserve the complete ledger in the business store, not model context.
            return json.dumps({k: v for k, v in result.items()
                               if k not in {"trades", "equity_curve"}})

        @tool(STUDY_TOOL)
        def research_run_study(runtime: ToolRuntime) -> str:
            """Run the fixed walk-forward research plan and return independent gate results."""
            if not runtime.tool_call_id:
                raise PermissionError("missing tool call identity")
            return json.dumps(study_summary(store.run_study(task.id, runtime.tool_call_id)))

        domain = {BACKTEST_TOOL: research_run_backtest, METRICS_TOOL: research_price_metrics,
                  STUDY_TOOL: research_run_study}[task.domain_tool]
        tools = [domain] if task.domain_tool in task.allowed_tools else []
        request = task.backtest_request
        context = (f"Task has {len(task.prices)} synthetic observations; " if request is None
                   else f"Task has {len(request.snapshot.bars)} daily historical observations; "
                        f"experiment SHA-256 {request.experiment_id}. "
                        f"Strategy {json.dumps(request.strategy.payload())}. "
                        f"Configuration {json.dumps(request.config.payload())}. ")

        subagents = [{
            "name": "general-purpose",
            "description": "Provide text-only critique of research assumptions.",
            "system_prompt": "Critique claims only; you cannot calculate via domain tools.",
            "tools": [],
            "interrupt_on": {},  # no domain tools; do not inherit parent approval interrupts
            "middleware": [ModelCallLimitMiddleware(run_limit=4, exit_behavior="error")],
        }]
        if task.study_request is not None:
            study = task.study_request
            context = (f"Fixed research study SHA-256 {study.study_id}; "
                       f"{study.fold_count} rolling folds; "
                       f"candidate specs {json.dumps([s.payload() for s in study.candidates])}; "
                       f"train {study.train_bars}, test {study.test_bars} bars; "
                       f"costs {json.dumps(study.config.payload())}; "
                       f"predeclared gate {json.dumps(study.gate.payload())}. ")
            for name, description, instructions in (
                ("hypothesis-analyst", "Critique fixed candidate research hypotheses.",
                 "Discuss economic rationale and assumptions; never modify the plan or invent metrics."),
                ("evaluation-critic", "Independently critique out-of-sample and stress evidence.",
                 "Look for selection bias, leakage and omitted market constraints. Do not override gates."),
            ):
                subagents.append({"name": name, "description": description,
                    "system_prompt": instructions, "tools": [], "interrupt_on": {},
                    "middleware": [ModelCallLimitMiddleware(run_limit=4, exit_behavior="error")]})
        return create_deep_agent(
            model=self.model,
            tools=tools,
            system_prompt=(
                "You are a research-only quantitative analyst. Do not trade or promise "
                "profit. Select research tools only when useful. Request one domain tool "
                "call at a time, by itself. It is approval-gated. Report tool failure or "
                "rejection honestly; do not invent metrics. "
                f"Trusted skill ({task.skill.name} v{task.skill.version}): "
                f"{task.skill.instructions}\n"
                f"{context}"
                f"snapshot SHA-256 {task.dataset_hash}. "
                "The data is fixed by the host, not by tool arguments."
            ),
            backend=StateBackend(),
            skills=["/skills/"],
            permissions=[FilesystemPermission(
                operations=["write"], paths=["/skills/**"], mode="deny")],
            # Replace the automatic general-purpose subagent so it cannot
            # inherit the research tool or circumvent main-agent approvals.
            subagents=subagents,
            middleware=[ModelCallLimitMiddleware(thread_limit=12, run_limit=8,
                                                exit_behavior="error")],
            interrupt_on={task.domain_tool: {"allowed_decisions": ["approve", "reject"]}}
                         if tools else None,
            checkpointer=checkpointer,
        )

    @staticmethod
    def _config(task_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": task_id}, "recursion_limit": 48}

    @staticmethod
    def _initial(task: ResearchTask) -> dict[str, Any]:
        # Fixed skill metadata; its trusted instructions are also in the
        # system prompt so virtual file content is never an authorization source.
        skill_file = (
            f"---\nname: {task.skill.name}\ndescription: Analyze the authorized immutable research snapshot and limitations.\n"
            f"---\n{task.skill.instructions}\n"
        )
        return {
            "messages": [HumanMessage(content=task.goal, id=task.id)],
            "files": {f"/skills/{task.skill.name}/SKILL.md": create_file_data(skill_file)},
        }

    @staticmethod
    def _approval(task: ResearchTask, state: Any) -> ApprovalRequest:
        interrupts = state.interrupts
        if len(interrupts) != 1:
            raise RuntimeError("expected one research approval interrupt")
        value = interrupts[0].value
        requests = value.get("action_requests", []) if isinstance(value, dict) else []
        messages = state.values.get("messages", [])
        last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
        calls = last_ai.tool_calls if last_ai is not None else []
        # Fail closed on parallel/edited/unrecognized actions or subagent interrupts.
        if (task.domain_tool not in task.allowed_tools or len(requests) != 1
                or requests[0].get("name") != task.domain_tool
                or requests[0].get("args") != {} or len(calls) != 1
                or calls[0]["name"] != task.domain_tool or calls[0]["args"] != {}
                or not calls[0].get("id")):
            raise RuntimeError("unsupported approval request")
        return ApprovalRequest(task.id, calls[0]["id"], task.domain_tool, task.dataset_hash,
                               len(task.prices), task.max_calls - task.calls_used,
                               (task.study_request.study_id if task.study_request else
                                task.backtest_request.experiment_id if task.backtest_request else None))

    def _settle(self, task: ResearchTask, graph: Any) -> ResearchTask:
        state = graph.get_state(self._config(task.id))
        if state.interrupts:
            self._approval(self.store.get_task(task.id), state)
            self.store.finish(task.id, "waiting_approval")
        else:
            messages = state.values.get("messages", [])
            if state.next or not messages or not isinstance(messages[-1], AIMessage):
                raise RuntimeError("graph has no completed answer")
            answer = messages[-1].text
            if messages[-1].tool_calls or not isinstance(answer, str) or not answer.strip():
                raise RuntimeError("graph final response is not a text answer")
            self.store.finish(task.id, "succeeded", answer)
        return self.store.get_task(task.id)

    def _run(self, task_id: str, expected: str) -> ResearchTask:
        self.store.claim(task_id, expected)
        try:
            task = self.store.get_task(task_id)
            with SqliteSaver.from_conn_string(self.checkpoint_path) as saver:
                graph = self._graph(task, saver)
                config = self._config(task_id)
                state = graph.get_state(config)
                if not state.values:
                    graph.invoke(self._initial(task), config)
                elif state.next and not state.interrupts:
                    # Restart the failed node using the existing checkpoint.
                    graph.invoke(None, config)
                return self._settle(task, graph)
        except BaseException:
            self.store.finish(task_id, "failed")
            raise

    def start(self, task_id: str) -> ResearchTask:
        return self._run(task_id, "created")

    def retry(self, task_id: str) -> ResearchTask:
        return self._run(task_id, "failed")

    def pending(self, task_id: str) -> ApprovalRequest:
        task = self.store.get_task(task_id)
        if task.status != "waiting_approval":
            raise RuntimeError("task is not awaiting approval")
        with SqliteSaver.from_conn_string(self.checkpoint_path) as saver:
            graph = self._graph(task, saver)
            return self._approval(task, graph.get_state(self._config(task_id)))

    def decide(self, task_id: str, call_id: str, *, approve: bool) -> ResearchTask:
        if type(approve) is not bool:
            raise ValueError("approval must be boolean")
        pending = self.pending(task_id)
        if pending.call_id != call_id:
            raise ValueError("approval does not match the pending tool call")
        if approve and pending.calls_remaining <= 0:
            raise PermissionError("tool budget exhausted; reject the pending call")
        self.store.claim(task_id, "waiting_approval")
        try:
            task = self.store.get_task(task_id)
            with SqliteSaver.from_conn_string(self.checkpoint_path) as saver:
                graph = self._graph(task, saver)
                config = self._config(task_id)
                current = self._approval(task, graph.get_state(config))
                if current.call_id != call_id:
                    raise ValueError("approval changed")
                self.store.record_decision(task_id, call_id, approve)
                kind = "approve" if approve else "reject"
                graph.invoke(Command(resume={"decisions": [{"type": kind}]}), config)
                return self._settle(task, graph)
        except BaseException:
            self.store.finish(task_id, "failed")
            raise
