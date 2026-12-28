"""H2 domain-neutral model gateway, durable accounting, and execution state.

Host configures a fixed route and budget. No provider, business, or SDK imports.
Reservations use conservative UTF-8 byte-based estimates, not a provider tokenizer.
Provider-reported usage is separate. Failed/unknown calls retain reservations.
"""
from dataclasses import asdict, dataclass
import json
import re
import time
from typing import Protocol
from uuid import uuid4

from harness_core.contracts import encode, fingerprint
from harness_core import route_guard


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid model policy limit")


@dataclass(frozen=True)
class RunPolicy:
    route: str
    adapter: str
    max_model_calls: int = 12
    max_input_bytes: int = 200000
    max_output_bytes: int = 32768
    max_output_tokens: int = 2048
    max_total_tokens: int = 2500000
    max_cost_micros: int = 0
    input_micros_per_1k: int = 0
    output_micros_per_1k: int = 0

    def __post_init__(self):
        if not isinstance(self.route, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}", self.route):
            raise ValueError("invalid host model route")
        if not isinstance(self.adapter, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", self.adapter):
            raise ValueError("invalid host adapter identifier")
        for value, low, high in (
            (self.max_model_calls, 1, 100), (self.max_input_bytes, 1, 1000000),
            (self.max_output_bytes, 1, 1000000), (self.max_output_tokens, 1, 100000),
            (self.max_total_tokens, 1, 100000000), (self.max_cost_micros, 0, 10**12),
            (self.input_micros_per_1k, 0, 10**9), (self.output_micros_per_1k, 0, 10**9),
        ):
            _integer(value, low, high)

    def cost(self, input_tokens, output_tokens):
        return ((input_tokens * self.input_micros_per_1k + 999) // 1000
                + (output_tokens * self.output_micros_per_1k + 999) // 1000)


@dataclass(frozen=True)
class ModelReply:
    action: dict
    input_tokens: int | None = None
    output_tokens: int | None = None


class ModelCallFailure(RuntimeError):
    """Sanitized provider failure with optional verified reporting metadata."""
    REASONS=frozenset({"cancelled","deadline","connect_timeout","read_timeout","connection_failed",
                       "http_status","response_too_large","invalid_response","credential_unavailable"})

    def __init__(self,reason,*,input_tokens=None,output_tokens=None,output_bytes=None):
        if reason not in self.REASONS:
            raise ValueError("unknown model failure category")
        for value in (input_tokens,output_tokens,output_bytes):
            if value is not None:
                _integer(value,0,10**9)
        super().__init__(reason)
        self.input_tokens=input_tokens
        self.output_tokens=output_tokens
        self.output_bytes=output_bytes


class ModelProvider(Protocol):
    route: str
    def generate(self, request: dict, *, max_output_tokens: int) -> ModelReply: ...


class AgentAdapter(Protocol):
    """Shared orchestration API; independent review stays in the control plane."""
    def start(self, task_id: str): ...
    def retry(self, task_id: str): ...
    def pending(self, task_id: str): ...
    def decide(self, task_id: str, approval, *, approve: bool): ...


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS execution_runs(
        task_id TEXT PRIMARY KEY REFERENCES control_assignments(task_id), policy TEXT NOT NULL,
        state TEXT NOT NULL)""")
    db.execute(f"""CREATE TABLE IF NOT EXISTS execution_attempts(
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES execution_runs(task_id),
        request_hash TEXT NOT NULL, input_bytes INTEGER NOT NULL,
        reserved_input INTEGER NOT NULL, reserved_output INTEGER NOT NULL,
        reserved_cost BIGINT NOT NULL, status TEXT NOT NULL, latency_ms BIGINT,
        reported_input INTEGER, reported_output INTEGER, output_bytes INTEGER,
        reported_cost BIGINT, created_at TEXT NOT NULL DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)){db.ordinal})""")
    db.execute("CREATE INDEX IF NOT EXISTS execution_attempt_task ON execution_attempts(task_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS execution_attempt_fences(
        attempt_id TEXT PRIMARY KEY REFERENCES execution_attempts(id), generation BIGINT NOT NULL)""")
    route_guard.schema(db)


class ExecutionLedger:
    """Scoped relational ledger; use only an authenticated ManagedRuntime.
    Trace contains hashes and metrics, never prompts, replies, or exception strings.
    """
    def __init__(self, runtime):
        from harness_core.control import ManagedRuntime
        if not isinstance(runtime, ManagedRuntime):
            raise ValueError("H2 requires the managed control plane")
        self.runtime = runtime

    def _task(self, action, task_id, role, fn, *, participants=False):
        def op(db, p, task, assignment):
            if participants:
                self.runtime._plane._participants(db, assignment, task)
            return fn(db, task)
        return self.runtime._task_op(action, task_id, role, op)

    @staticmethod
    def _row(db, task_id):
        row = db.execute("SELECT * FROM execution_runs WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise PermissionError("execution policy not configured")
        return row

    @staticmethod
    def _state(row):
        return json.loads(row["state"])

    @staticmethod
    def _save(db, task_id, state):
        db.execute("UPDATE execution_runs SET state=? WHERE task_id=?", (encode(state, 524288), task_id))

    @staticmethod
    def _pin(db, task, policy, *, allow_create=False):
        encoded = encode(asdict(policy))
        row = db.execute("SELECT * FROM execution_runs WHERE task_id=?", (task.id,)).fetchone()
        if row is None:
            if not allow_create or task.status != "created":
                raise PermissionError("execution policy not configured")
            db.execute("INSERT INTO execution_runs VALUES(?,?,?)", (task.id, encoded,
                encode({"plan": [], "memory": [], "pending": None})))
        elif row["policy"] != encoded:
            raise PermissionError("execution route or policy is pinned")
        return row

    def configure(self, task_id, policy):
        if not isinstance(policy, RunPolicy):
            raise ValueError("host run policy required")
        return self._task("configure_execution", task_id, "worker",
                          lambda db, task: self._pin(db, task, policy, allow_create=True), participants=True)

    def require_legacy(self, task_id):
        def check(db, task):
            if db.execute("SELECT 1 FROM execution_runs WHERE task_id=?", (task.id,)).fetchone():
                raise PermissionError("H2 task requires its configured budgeted adapter")
        return self._task("check_legacy_execution", task_id, "worker", check, participants=True)

    def require(self, task_id, policy):
        return self._task("check_execution_policy", task_id, "worker",
                          lambda db, task: self._pin(db, task, policy), participants=True)

    def _state_change(self, task_id, policy, action, fn):
        """Atomically apply trusted adapter state and control-plane transitions."""
        def op(db, task):
            state = self._state(self._pin(db, task, policy))
            result = fn(task, state)
            self._save(db, task.id, state)
            return result
        return self._task(action, task_id, "worker", op, participants=True)

    def model_context(self,task_id,policy):
        """One scoped read of the state and authorized model context.

        Unlike an audit snapshot, this does not load all historical attempts.
        Reservation and applying the reply still independently check the fence,
        participants, and pinned policy in their respective transactions.
        """
        def op(db,task):
            row=self._pin(db,task,policy)
            if task.status!="running":
                return task,None,None,None
            runtime=self.runtime._plane._runtime
            return task,self._state(row),runtime.plugin_for(task),runtime.context_summary(task)
        return self._task("read_model_context",task_id,"worker",op,participants=True)

    def reserve(self, task_id, policy, request):
        encoded = encode(request, 1000000)
        size = len(encoded.encode("utf-8"))
        if size > policy.max_input_bytes:
            raise PermissionError("model context byte budget exhausted")
        # JSON bytes + fixed framing estimate. Not a real provider tokenizer.
        estimated = size + 256
        charge = policy.cost(estimated, policy.max_output_tokens)
        def op(db, task):
            self._pin(db, task, policy)
            if task.status != "running":
                raise PermissionError("model invocation requires a claimed task")
            totals = db.execute("""SELECT count(*) AS calls,
                coalesce(sum(reserved_input + reserved_output),0) AS tokens,
                coalesce(sum(reserved_cost),0) AS cost,
                coalesce(sum(CASE WHEN status='overrun' THEN 1 ELSE 0 END),0) AS overrun
                FROM execution_attempts WHERE task_id=?""", (task.id,)).fetchone()
            if (totals["overrun"] or totals["calls"] >= policy.max_model_calls
                or totals["tokens"] + estimated + policy.max_output_tokens > policy.max_total_tokens
                or totals["cost"] + charge > policy.max_cost_micros):
                raise PermissionError("model call, token estimate or cost budget exhausted")
            admission=route_guard.before_reserve(db,task.id,policy.route)
            attempt = str(uuid4())
            db.execute("""INSERT INTO execution_attempts(id,task_id,request_hash,input_bytes,
                reserved_input,reserved_output,reserved_cost,status) VALUES(?,?,?,?,?,?,?,'reserved')""",
                (attempt, task.id, fingerprint(encoded), size, estimated, policy.max_output_tokens, charge))
            if self.runtime._fence is not None:
                db.execute("INSERT INTO execution_attempt_fences VALUES(?,?)",
                           (attempt,self.runtime._fence.generation))
            route_guard.record(db,attempt,admission)
            return attempt, estimated
        return self._task("reserve_model_call", task_id, "worker", op, participants=True)

    def settle(self, task_id, policy, attempt, status, latency_ms,
               *, input_tokens=None, output_tokens=None, output_bytes=None):
        if status not in ("succeeded", "failed", "overrun"):
            raise ValueError("invalid model outcome")
        def op(db, task):
            self._pin(db, task, policy)
            if self.runtime._fence is not None:
                epoch=db.execute("SELECT generation FROM execution_attempt_fences WHERE attempt_id=?",
                                 (attempt,)).fetchone()
                if epoch is None or epoch["generation"]!=self.runtime._fence.generation:
                    raise PermissionError("model attempt belongs to a different execution epoch")
            outcome=route_guard.outcome(db,task.id,attempt,status,latency_ms)
            cost = policy.cost(input_tokens, output_tokens) if input_tokens is not None and output_tokens is not None else None
            changed = db.execute("""UPDATE execution_attempts SET status=?,latency_ms=?,
                reported_input=?,reported_output=?,output_bytes=?,reported_cost=?
                WHERE id=? AND task_id=? AND status='reserved'""",
                (outcome, latency_ms, input_tokens, output_tokens, output_bytes, cost, attempt, task.id)).rowcount
            if changed != 1:
                raise PermissionError("model attempt unavailable or already settled")
            route_guard.settled(db,attempt)
            return outcome
        # Even when reviewer is revoked mid-call, account for an already started invocation.
        return self._task("settle_model_call", task_id, "worker", op)

    def snapshot(self, task_id):
        def op(db, task):
            row = self._row(db, task.id)
            state = self._state(row)
            trace = [dict(r) for r in db.execute(f"""SELECT id,task_id,request_hash,input_bytes,
                reserved_input,reserved_output,reserved_cost,status,latency_ms,reported_input,reported_output,
                output_bytes,reported_cost,created_at FROM execution_attempts WHERE task_id=? ORDER BY {db.order_column}""",
                (task.id,))]
            usage = {
                "model_calls": len(trace),
                "reserved_tokens": sum(x["reserved_input"] + x["reserved_output"] for x in trace),
                "reserved_cost_micros": sum(x["reserved_cost"] for x in trace),
                "reported_input_tokens": sum(x["reported_input"] or 0 for x in trace),
                "reported_output_tokens": sum(x["reported_output"] or 0 for x in trace),
                "reported_cost_micros": sum(x["reported_cost"] or 0 for x in trace),
                "unreported_calls": sum(x["reported_input"] is None or x["reported_output"] is None for x in trace),
            }
            return {**state, "policy": json.loads(row["policy"]), "usage": usage, "trace": trace}
        return self._task("read_execution", task_id, None, op)


class ModelGateway:
    """One accounting path for structured providers and native graph middleware.

    invoke returns (opaque response, serializable output, reported input, reported output).
    Network/provider execution occurs outside the database transaction.
    """
    def __init__(self, ledger: ExecutionLedger, policy: RunPolicy):
        self.ledger, self.policy = ledger, policy

    def call(self, task_id, request, invoke):
        attempt, reserved_input = self.ledger.reserve(task_id, self.policy, request)
        started = time.monotonic()
        elapsed = lambda: max(0, round((time.monotonic() - started) * 1000))
        try:
            response, output, input_tokens, output_tokens = invoke()
            for value in (input_tokens, output_tokens):
                if value is not None:
                    _integer(value, 0, 10**9)
            output_bytes = len(encode(output, 1000000).encode("utf-8"))
        except ModelCallFailure as failure:
            # A syntactically bad reply may still report bounded real usage.
            # Transport failures without a reply keep unknown usage, not zero.
            exceeded=((failure.output_bytes is not None and failure.output_bytes>self.policy.max_output_bytes)
                or (failure.input_tokens is not None and failure.input_tokens>reserved_input)
                or (failure.output_tokens is not None and failure.output_tokens>self.policy.max_output_tokens))
            self.ledger.settle(task_id,self.policy,attempt,"overrun" if exceeded else "failed",elapsed(),
                input_tokens=failure.input_tokens,output_tokens=failure.output_tokens,output_bytes=failure.output_bytes)
            raise RuntimeError("model invocation failed") from None
        except Exception:
            self.ledger.settle(task_id, self.policy, attempt, "failed", elapsed())
            raise RuntimeError("model invocation failed") from None
        exceeded = (output_bytes > self.policy.max_output_bytes
                    or (input_tokens is not None and input_tokens > reserved_input)
                    or (output_tokens is not None and output_tokens > self.policy.max_output_tokens))
        outcome=self.ledger.settle(task_id, self.policy, attempt, "overrun" if exceeded else "succeeded", elapsed(),
                           input_tokens=input_tokens, output_tokens=output_tokens, output_bytes=output_bytes)
        if exceeded:
            raise PermissionError("model response exceeded reserved budget")
        if outcome!="succeeded":
            raise RuntimeError("model route completion deadline exceeded")
        return response
