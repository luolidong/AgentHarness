"""Domain-neutral, versioned contracts. No business or LLM imports."""
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from typing import Any

API_VERSION = "1"
MAX_CONTEXT_BYTES = 4 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
MAX_ARGUMENT_BYTES = 8192
MAX_SUMMARY_BYTES = 16384
JsonObject = dict[str, Any]


def _check_json(value, depth=0):
    if depth > 32:
        raise ValueError("JSON nesting exceeds limit")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_json(item, depth + 1)
        return
    if isinstance(value, dict) and all(type(k) is str for k in value):
        for item in value.values():
            _check_json(item, depth + 1)
        return
    raise ValueError("strict finite JSON data required")


def encode(value: JsonObject, maximum: int = MAX_CONTEXT_BYTES) -> str:
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    _check_json(value)
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("invalid JSON data") from exc
    if len(encoded.encode("utf-8")) > maximum:
        raise ValueError("JSON payload exceeds limit")
    return encoded


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _name(value, *, tool=False):
    pattern = r"[a-z][a-z0-9_]{0,63}" if tool else r"[a-z][a-z0-9-]{0,63}"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("invalid capability identifier")


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("semantic version required")


def _text(value, limit=8000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("bounded nonempty text required")


@dataclass(frozen=True)
class Field:
    name: str
    kind: str
    required: bool = True

    def __post_init__(self):
        _name(self.name, tool=True)
        if self.kind not in {"string", "integer", "number", "boolean", "object", "array"}:
            raise ValueError("unsupported field type")
        if type(self.required) is not bool:
            raise ValueError("required must be boolean")

    def payload(self):
        return {"name": self.name, "kind": self.kind, "required": self.required}

    def accepts(self, value):
        return {"string": type(value) is str, "integer": type(value) is int,
                "number": type(value) in (int, float), "boolean": type(value) is bool,
                "object": type(value) is dict, "array": type(value) is list}[self.kind]


@dataclass(frozen=True)
class SkillSpec:
    name: str
    version: str
    instructions: str

    def __post_init__(self):
        _name(self.name)
        _version(self.version)
        _text(self.instructions)

    def payload(self):
        return {"name": self.name, "version": self.version, "instructions": self.instructions}


@dataclass(frozen=True)
class SubagentSpec:
    name: str
    description: str
    instructions: str

    def __post_init__(self):
        _name(self.name)
        _text(self.description, 2000)
        _text(self.instructions)

    def payload(self):
        return {"name": self.name, "description": self.description, "instructions": self.instructions}


def _identity(value):
    return value


def _empty_summary(_):
    return {}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    handler: Callable[[JsonObject, JsonObject], JsonObject] = field(repr=False, compare=False)
    fields: tuple[Field, ...] = ()
    # Fail closed on unclassified or side-effectful tools. External side effects
    # require a different execution contract with idempotency keys/outbox.
    effect: str = "read_only"
    summarize: Callable[[JsonObject], JsonObject] = field(default=_empty_summary, repr=False, compare=False)

    def __post_init__(self):
        _name(self.name, tool=True)
        _text(self.description, 2000)
        object.__setattr__(self, "fields", tuple(self.fields))
        if (len(self.fields) > 32 or not all(isinstance(f, Field) for f in self.fields)
                or len({f.name for f in self.fields}) != len(self.fields)):
            raise ValueError("invalid or duplicate fields")
        if self.effect != "read_only" or not callable(self.handler) or not callable(self.summarize):
            raise ValueError("only explicitly read-only bounded handlers are supported")

    def payload(self):
        return {"name": self.name, "description": self.description, "effect": self.effect,
                "fields": [f.payload() for f in self.fields]}

    def validate_arguments(self, args):
        encoded = encode(args, MAX_ARGUMENT_BYTES)
        normalized = json.loads(encoded)
        fields = {f.name: f for f in self.fields}
        if set(normalized) - fields.keys():
            raise ValueError("unexpected tool argument")
        for f in self.fields:
            if f.name not in normalized:
                if f.required:
                    raise ValueError("missing required tool argument")
            elif not f.accepts(normalized[f.name]):
                raise ValueError("invalid tool argument type")
        return encoded


@dataclass(frozen=True)
class PluginSpec:
    plugin_id: str
    version: str
    description: str
    tools: tuple[ToolSpec, ...]
    skills: tuple[SkillSpec, ...]
    validate_context: Callable[[JsonObject], JsonObject] = field(default=_identity, repr=False, compare=False)
    summarize_context: Callable[[JsonObject], JsonObject] = field(default=_empty_summary, repr=False, compare=False)
    subagents: tuple[SubagentSpec, ...] = ()
    api_version: str = API_VERSION
    instructions: str = "Complete the authorized task accurately."
    artifact_hash: str | None = None

    def __post_init__(self):
        _name(self.plugin_id)
        _version(self.version)
        _text(self.description, 2000)
        _text(self.instructions)
        if self.artifact_hash is not None and (not isinstance(self.artifact_hash,str)
            or not re.fullmatch("[0-9a-f]{64}",self.artifact_hash)):
            raise ValueError("invalid plugin artifact hash")
        if self.api_version != API_VERSION:
            raise ValueError("unsupported plugin API version")
        for name, typ, maximum in (("tools", ToolSpec, 32), ("skills", SkillSpec, 16),
                                   ("subagents", SubagentSpec, 8)):
            values = tuple(getattr(self, name))
            object.__setattr__(self, name, values)
            if (len(values) > maximum or not all(isinstance(v, typ) for v in values)
                    or len({v.name for v in values}) != len(values)):
                raise ValueError("invalid/duplicate plugin capability")
        if not self.tools or not self.skills or any(s.name == "general-purpose" for s in self.subagents):
            raise ValueError("plugin requires tools and skills; reserved subagent name")
        prefix = self.plugin_id.replace("-", "_") + "_"
        reserved = {"task", "ls", "read_file", "write_file", "edit_file", "glob", "grep",
                    "write_todos", "execute"}
        if any(not t.name.startswith(prefix) or t.name in reserved or t.name == prefix for t in self.tools):
            raise ValueError("tool names must use the plugin namespace and avoid reserved names")
        if not callable(self.validate_context) or not callable(self.summarize_context):
            raise ValueError("invalid context handlers")

    @property
    def manifest_hash(self):
        payload={"plugin_id": self.plugin_id, "version": self.version,
            "api_version": self.api_version, "description": self.description,
            "instructions": self.instructions, "tools": [t.payload() for t in self.tools],
            "skills": [s.payload() for s in self.skills],
            "subagents": [s.payload() for s in self.subagents]}
        if self.artifact_hash is not None:
            payload["artifact_hash"]=self.artifact_hash
        return fingerprint(encode(payload))

    def tool(self, name):
        return next((t for t in self.tools if t.name == name), None)

    def skill(self, name):
        return next((s for s in self.skills if s.name == name), None)


@dataclass(frozen=True)
class TaskRecord:
    id: str
    spec_json: str
    task_hash: str
    status: str
    calls_used: int
    answer: str | None

    @property
    def spec(self):
        return json.loads(self.spec_json)

    @property
    def context(self):
        return self.spec["context"]

    @property
    def plugin_id(self):
        return self.spec["plugin_id"]

    @property
    def version(self):
        return self.spec["version"]

    @property
    def goal(self):
        return self.spec["goal"]

    @property
    def allowed_tools(self):
        return tuple(self.spec["allowed_tools"])

    @property
    def max_calls(self):
        return self.spec["max_calls"]

    @property
    def context_hash(self):
        return fingerprint(encode(self.context))


@dataclass(frozen=True)
class ApprovalRequest:
    task_id: str
    task_hash: str
    call_id: str
    tool: str
    arguments_json: str
    calls_remaining: int

    @property
    def arguments(self):
        return json.loads(self.arguments_json)

    @property
    def binding(self):
        return fingerprint(encode({"task_id": self.task_id, "task_hash": self.task_hash,
            "call_id": self.call_id, "tool": self.tool, "arguments": self.arguments}))
