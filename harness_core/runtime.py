"""Portable runtime. Policy is driven by task manifests, not business branches."""
import json

from harness_core.contracts import (
    ApprovalRequest, TaskRecord, encode, MAX_SUMMARY_BYTES, _text,
)
from harness_core.registry import PluginRegistry
from harness_core.store import TaskRepository


class HarnessRuntime:
    def __init__(self, registry: PluginRegistry, repository: TaskRepository):
        self.registry = registry
        self.repository = repository
        self.path = repository.path

    def create_task(self, *, plugin_id, version, goal, context, skill,
                    allowed_tools=(), max_calls=1):
        _text(goal)
        if type(max_calls) is not int or not 0 <= max_calls <= 100:
            raise ValueError("max_calls must be 0..100")
        plugin = self.registry.resolve(plugin_id, version)
        selected = plugin.skill(skill)
        if selected is None:
            raise ValueError("unknown skill")
        if isinstance(allowed_tools, str):
            raise ValueError("tool grants must be a collection")
        allowed_tools = tuple(allowed_tools)
        if any(type(t) is not str or plugin.tool(t) is None for t in allowed_tools):
            raise ValueError("unknown tool")
        # Normalize and freeze user/host input; the plugin receives a private copy.
        normalized = json.loads(encode(context))
        validated = json.loads(encode(plugin.validate_context(normalized)))
        return self.repository.create({"plugin_id": plugin_id, "version": version,
            "manifest_hash": plugin.manifest_hash, "goal": goal.strip(), "context": validated,
            "skill": selected.payload(), "allowed_tools": sorted(set(allowed_tools)),
            "max_calls": max_calls})

    def get_task(self, task_id):
        return self.repository.get(task_id)

    def plugin_for(self, task: TaskRecord):
        plugin = self.registry.resolve(task.plugin_id, task.version)
        if task.spec["manifest_hash"] != plugin.manifest_hash:
            raise PermissionError("pinned plugin manifest mismatch")
        return plugin

    def claim(self, task_id, expected):
        self.plugin_for(self.get_task(task_id))
        self.repository.claim(task_id, expected)

    def finish(self, task_id, status, answer=None):
        self.repository.finish(task_id, status, answer)

    def recover_abandoned(self, task_id, *, confirmed_stopped):
        if confirmed_stopped is not True:
            raise RuntimeError("confirm previous worker stopped")
        self.finish(task_id, "failed")

    def prepare_call(self, task_id, call_id, name, args):
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 256:
            raise ValueError("valid call ID required")
        task = self.get_task(task_id)
        plugin = self.plugin_for(task)
        tool = plugin.tool(name)
        if task.status not in {"running", "waiting_approval"} or tool is None or name not in task.allowed_tools:
            raise PermissionError("tool not authorized")
        arguments = tool.validate_arguments(args)
        return ApprovalRequest(task.id, task.task_hash, call_id, name, arguments,
                               task.max_calls - task.calls_used)

    def record_decision(self, approval: ApprovalRequest, *, approve):
        if not isinstance(approval, ApprovalRequest):
            raise ValueError("approval request required")
        current = self.prepare_call(approval.task_id, approval.call_id, approval.tool, approval.arguments)
        if approval.binding != current.binding:
            raise PermissionError("approval binding mismatch")
        self.repository.decide(current, approve)

    def execute(self, task_id, call_id, name, args):
        try:
            call = self.prepare_call(task_id, call_id, name, args)
            task = self.get_task(task_id)
            plugin = self.plugin_for(task)
            tool = plugin.tool(name)
        except (PermissionError, ValueError):
            # No raw input or exception text enters the audit trail.
            if isinstance(call_id, str) and 0 < len(call_id) <= 256:
                self.repository.deny(task_id, call_id, "invalid_or_unauthorized")
            raise
        return self.repository.perform(call, lambda: tool.handler(task.context, call.arguments))

    def context_summary(self, task):
        plugin = self.plugin_for(task)
        return json.loads(encode(plugin.summarize_context(task.context), MAX_SUMMARY_BYTES))

    def model_result(self, task_id, name, result):
        task = self.get_task(task_id)
        tool = self.plugin_for(task).tool(name)
        if tool is None or name not in task.allowed_tools:
            raise PermissionError("tool not authorized")
        return json.loads(encode(tool.summarize(result), MAX_SUMMARY_BYTES))

    def get_result(self, task_id, call_id):
        return self.repository.result(task_id, call_id)

    def audit(self, task_id):
        return self.repository.audit(task_id)

    def list_tasks(self, *, plugin_id=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("task listing limit must be 1..100")
        return self.repository.list_tasks(plugin_id, limit)
