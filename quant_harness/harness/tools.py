"""A synchronous tool boundary for trusted, in-process research handlers.

Not a sandbox: the calling process and registered handlers must be trusted.
An Agent adapter must expose only ToolSession.call, not registry or session setup.
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class AuditEvent:
    task_id: str
    sequence: int
    tool: str
    status: Literal["succeeded", "denied", "failed"]
    reason: str | None = None


class ToolRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, Callable[..., Any]] = {}

    def register(self, name: str, handler: Callable[..., Any]) -> None:
        if not isinstance(name, str) or not name.strip() or not callable(handler):
            raise ValueError("tool requires a name and callable handler")
        if name in self._handlers:
            raise ValueError(f"duplicate tool: {name}")
        self._handlers[name] = handler


class ToolSession:
    """One sequential research task with a fixed allowlist and call budget.

    Denied calls do not consume the execution budget; admitted calls do,
    including failures. Audit is in-memory, contains no arguments/results, and
    is not durable. Do not share sessions between concurrent workers.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        task_id: str,
        allowed_tools: Collection[str] = (),
        max_calls: int,
    ) -> None:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id is required")
        if type(max_calls) is not int or max_calls < 0:
            raise ValueError("max_calls must be a non-negative integer")
        if isinstance(allowed_tools, str) or any(
            not isinstance(name, str) for name in allowed_tools
        ):
            raise ValueError("allowed_tools must be a collection of names")
        self._task_id = task_id
        self._allowed = frozenset(allowed_tools)
        # Snapshot known handlers so registration after session creation
        # cannot silently broaden the task's capabilities.
        self._handlers = {
            name: handler for name, handler in registry._handlers.items()
            if name in self._allowed
        }
        self._max_calls = max_calls
        self._calls_used = 0
        self._audit: list[AuditEvent] = []

    @property
    def calls_used(self) -> int:
        return self._calls_used

    @property
    def audit(self) -> tuple[AuditEvent, ...]:
        return tuple(self._audit)

    def _record(
        self,
        tool: str,
        status: Literal["succeeded", "denied", "failed"],
        reason: str | None = None,
    ) -> None:
        self._audit.append(AuditEvent(
            self._task_id, len(self._audit) + 1, tool, status, reason,
        ))

    def call(self, name: str, **arguments: Any) -> Any:
        if name not in self._handlers:
            self._record(name, "denied", "not_authorized")
            raise PermissionError("tool is not authorized for this task")
        if self._calls_used >= self._max_calls:
            self._record(name, "denied", "budget_exhausted")
            raise PermissionError("tool-call budget exhausted")
        self._calls_used += 1
        try:
            result = self._handlers[name](**arguments)
        except Exception:
            self._record(name, "failed", "handler_error")
            raise
        self._record(name, "succeeded")
        return result
