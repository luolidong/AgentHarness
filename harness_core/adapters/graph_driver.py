"""Shared graph task lifecycle for optional Deep Agents adapters.

The domain-specific subclass builds tools and verifies native interrupts;
this driver owns checkpoint, claim, settle, retry and resume orchestration.
"""
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from harness_core.storage import StorageUnavailable


class GraphDriver:
    def __init__(self, store: Any, checkpoint_path: str | Path, model: Any):
        if Path(store.path).resolve() == Path(checkpoint_path).resolve():
            raise ValueError("use separate task and graph checkpoint databases")
        if str(checkpoint_path) == ":memory:":
            raise ValueError("graph checkpoint requires a persistent file")
        if model is None:
            raise ValueError("the host must explicitly choose a model")
        self.store = store
        self.checkpoint_path = str(checkpoint_path)
        self.model = model

    def _checkpoint(self):
        return SqliteSaver.from_conn_string(self.checkpoint_path)

    @staticmethod
    def _config(task_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": task_id}, "recursion_limit": 48}

    def _record_decision(self, task_id, pending, approve):
        raise NotImplementedError

    def _settle(self, task: Any, graph: Any) -> Any:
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

    def _claim(self, task_id, expected):
        self.store.claim(task_id, expected)

    def _run(self, task_id: str, expected: str) -> Any:
        self._claim(task_id, expected)
        try:
            task = self.store.get_task(task_id)
            with self._checkpoint() as saver:
                graph = self._graph(task, saver)
                config = self._config(task_id)
                state = graph.get_state(config)
                if not state.values:
                    graph.invoke(self._initial(task), config)
                elif state.next and not state.interrupts:
                    # Restart the failed node using the existing checkpoint.
                    graph.invoke(None, config)
                return self._settle(task, graph)
        except StorageUnavailable:
            # Do not overwrite a task state whose commit may have succeeded.
            raise
        except BaseException:
            self.store.finish(task_id, "failed")
            raise

    def start(self, task_id: str) -> Any:
        return self._run(task_id, "created")

    def retry(self, task_id: str) -> Any:
        return self._run(task_id, "failed")

    def pending(self, task_id: str) -> Any:
        task = self.store.get_task(task_id)
        if task.status != "waiting_approval":
            raise RuntimeError("task is not awaiting approval")
        with self._checkpoint() as saver:
            graph = self._graph(task, saver)
            return self._approval(task, graph.get_state(self._config(task_id)))

    def decide(self, task_id: str, call_id: str, *, approve: bool) -> Any:
        return self._decide(task_id, call_id, approve=approve)

    def _decide(self, task_id, call_id, *, approve, expected=None):
        if type(approve) is not bool:
            raise ValueError("approval must be boolean")
        pending = self.pending(task_id)
        if pending.call_id != call_id or (expected is not None and pending != expected):
            raise ValueError("approval does not match the pending tool call")
        if approve and pending.calls_remaining <= 0:
            raise PermissionError("tool budget exhausted; reject the pending call")
        self._claim(task_id, "waiting_approval")
        try:
            task = self.store.get_task(task_id)
            with self._checkpoint() as saver:
                graph = self._graph(task, saver)
                config = self._config(task_id)
                current = self._approval(task, graph.get_state(config))
                if current != pending:
                    raise ValueError("approval changed")
                self._record_decision(task_id, current, approve)
                kind = "approve" if approve else "reject"
                graph.invoke(Command(resume={"decisions": [{"type": kind}]}), config)
                return self._settle(task, graph)
        except StorageUnavailable:
            # Do not overwrite a task state whose commit may have succeeded.
            raise
        except BaseException:
            self.store.finish(task_id, "failed")
            raise
