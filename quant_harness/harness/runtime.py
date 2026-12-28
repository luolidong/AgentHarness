"""Persistent task, context, approval and tool journal for read-only research.

Trusted host APIs, not a multi-tenant security boundary. SQLite transactions
are suitable here because the only registered operation is bounded pure math.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from quant_harness.harness.skills import Skill, SkillRegistry, default_skills
from quant_harness.quant.metrics import summarize_prices
from quant_harness.quant.backtest import BacktestRequest, run_backtest as evaluate_backtest
from quant_harness.quant.study import StudyRequest, run_study as evaluate_study, study_summary

METRICS_TOOL = "research_price_metrics"
BACKTEST_TOOL = "research_run_backtest"
STUDY_TOOL = "research_run_study"


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class ResearchTask:
    id: str
    goal: str
    prices: tuple[float, ...]
    dataset_hash: str
    skill: Skill
    allowed_tools: tuple[str, ...]
    max_calls: int
    calls_used: int
    status: str
    answer: str | None
    backtest_request: BacktestRequest | None = None
    study_request: StudyRequest | None = None

    @property
    def domain_tool(self) -> str:
        if self.study_request is not None:
            return STUDY_TOOL
        return BACKTEST_TOOL if self.backtest_request is not None else METRICS_TOOL


class ResearchStore:
    def __init__(self, path: str | Path, *, skills: SkillRegistry | None = None):
        self.path = str(path)
        self._skills = skills if skills is not None else default_skills()
        if self.path == ":memory:":
            raise ValueError("research store requires a persistent file")
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, goal TEXT NOT NULL, prices TEXT NOT NULL,
                    dataset_hash TEXT NOT NULL, skill TEXT NOT NULL,
                    allowed_tools TEXT NOT NULL, max_calls INTEGER NOT NULL,
                    calls_used INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
                    answer TEXT
                );
                CREATE TABLE IF NOT EXISTS backtest_requests (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                    request TEXT NOT NULL, experiment_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS study_requests (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                    request TEXT NOT NULL, study_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS study_request_identity ON study_requests(study_id);
                CREATE TABLE IF NOT EXISTS approvals (
                    task_id TEXT NOT NULL REFERENCES tasks(id), call_id TEXT NOT NULL,
                    approved INTEGER NOT NULL,
                    PRIMARY KEY(task_id, call_id)
                );
                CREATE TABLE IF NOT EXISTS results (
                    task_id TEXT NOT NULL REFERENCES tasks(id), call_id TEXT NOT NULL,
                    result TEXT, outcome TEXT NOT NULL, PRIMARY KEY(task_id, call_id)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id), event TEXT NOT NULL,
                    call_id TEXT, reason TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _row(db: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return row

    @staticmethod
    def _event(db: sqlite3.Connection, task_id: str, event: str,
               call_id: str | None = None, reason: str | None = None) -> None:
        db.execute("INSERT INTO audit(task_id,event,call_id,reason) VALUES(?,?,?,?)",
                   (task_id, event, call_id, reason))

    def create_task(self, goal: str, prices: Sequence[float], *,
                    allowed_tools: Sequence[str] = (), max_calls: int = 1,
                    skill_name: str = "price-study") -> ResearchTask:
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 8000:
            raise ValueError("goal must be nonempty and at most 8000 characters")
        if type(max_calls) is not int or not 0 <= max_calls <= 100:
            raise ValueError("tool budget must be an integer from 0 to 100")
        if isinstance(allowed_tools, str) or any(t != METRICS_TOOL for t in allowed_tools):
            raise ValueError("unknown research tool")
        if not 2 <= len(prices) <= 20000:
            raise ValueError("snapshot must contain 2 to 20000 observations")
        snapshot = tuple(prices)
        summarize_prices(snapshot)  # validates finite, positive, usable data
        data = _json(tuple(float(x) for x in snapshot))
        skill = self._skills.get(skill_name)
        task_id = str(uuid4())
        with self._transaction() as db:
            db.execute(
                """INSERT INTO tasks(id,goal,prices,dataset_hash,skill,allowed_tools,
                    max_calls,status) VALUES(?,?,?,?,?,?,?,?)""",
                (task_id, goal.strip(), data, hashlib.sha256(data.encode()).hexdigest(),
                 _json(asdict(skill)), _json(sorted(set(allowed_tools))), max_calls, "created"),
            )
            self._event(db, task_id, "created")
        return self.get_task(task_id)

    def create_backtest_task(self, goal: str, request: BacktestRequest, *,
                             allowed_tools: Sequence[str] = (), max_calls: int = 1,
                             skill_name: str = "backtest-study") -> ResearchTask:
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 8000:
            raise ValueError("goal must be nonempty and at most 8000 characters")
        if type(max_calls) is not int or not 0 <= max_calls <= 100:
            raise ValueError("tool budget must be an integer from 0 to 100")
        if isinstance(allowed_tools, str) or any(t != BACKTEST_TOOL for t in allowed_tools):
            raise ValueError("unknown research tool")
        if not isinstance(request, BacktestRequest):
            raise ValueError("validated backtest request required")
        skill = self._skills.get(skill_name)
        task_id = str(uuid4())
        with self._transaction() as db:
            # The closes column is retained for M1 schema compatibility; the
            # full validated request, not this projection, drives the backtest.
            db.execute(
                """INSERT INTO tasks(id,goal,prices,dataset_hash,skill,allowed_tools,
                    max_calls,status) VALUES(?,?,?,?,?,?,?,?)""",
                (task_id, goal.strip(), _json([float(b.close) for b in request.snapshot.bars]),
                 request.snapshot.dataset_hash, _json(asdict(skill)),
                 _json(sorted(set(allowed_tools))), max_calls, "created"),
            )
            db.execute("INSERT INTO backtest_requests VALUES(?,?,?)",
                       (task_id, _json(request.payload()), request.experiment_id))
            self._event(db, task_id, "created")
        return self.get_task(task_id)

    def create_study_task(self, goal: str, request: StudyRequest, *,
                          allowed_tools: Sequence[str] = (), max_calls: int = 1,
                          skill_name: str = "walk-forward-study") -> ResearchTask:
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 8000:
            raise ValueError("goal must be nonempty and at most 8000 characters")
        if type(max_calls) is not int or not 0 <= max_calls <= 1:
            raise ValueError("study budget must be zero or one")
        if isinstance(allowed_tools, str) or any(t != STUDY_TOOL for t in allowed_tools):
            raise ValueError("unknown research tool")
        if not isinstance(request, StudyRequest):
            raise ValueError("validated study request required")
        skill = self._skills.get(skill_name)
        task_id = str(uuid4())
        with self._transaction() as db:
            db.execute(
                """INSERT INTO tasks(id,goal,prices,dataset_hash,skill,allowed_tools,
                    max_calls,status) VALUES(?,?,?,?,?,?,?,?)""",
                (task_id, goal.strip(), _json([float(b.close) for b in request.snapshot.bars]),
                 request.snapshot.dataset_hash, _json(asdict(skill)),
                 _json(sorted(set(allowed_tools))), max_calls, "created"),
            )
            db.execute("INSERT INTO study_requests VALUES(?,?,?)",
                       (task_id, _json(request.payload()), request.study_id))
            self._event(db, task_id, "created")
        return self.get_task(task_id)

    @staticmethod
    def _study_request(db: sqlite3.Connection, row: sqlite3.Row) -> StudyRequest | None:
        record = db.execute("SELECT request,study_id FROM study_requests WHERE task_id=?",
                            (row["id"],)).fetchone()
        if record is None:
            return None
        request = StudyRequest.from_payload(json.loads(record["request"]))
        if (request.study_id != record["study_id"]
                or request.snapshot.dataset_hash != row["dataset_hash"]):
            raise ValueError("study request fingerprint mismatch")
        return request

    @staticmethod
    def _backtest_request(db: sqlite3.Connection, row: sqlite3.Row) -> BacktestRequest | None:
        record = db.execute("SELECT request,experiment_id FROM backtest_requests WHERE task_id=?",
                            (row["id"],)).fetchone()
        if record is None:
            return None
        request = BacktestRequest.from_payload(json.loads(record["request"]))
        if (request.experiment_id != record["experiment_id"]
                or request.snapshot.dataset_hash != row["dataset_hash"]):
            raise ValueError("backtest request fingerprint mismatch")
        return request

    @staticmethod
    def _domain_tool(db: sqlite3.Connection, task_id: str) -> str:
        if db.execute("SELECT 1 FROM study_requests WHERE task_id=?", (task_id,)).fetchone():
            return STUDY_TOOL
        return (BACKTEST_TOOL if db.execute(
            "SELECT 1 FROM backtest_requests WHERE task_id=?", (task_id,)).fetchone()
                else METRICS_TOOL)

    def get_task(self, task_id: str) -> ResearchTask:
        with self._transaction() as db:
            row = self._row(db, task_id)
            return ResearchTask(
                row["id"], row["goal"], tuple(json.loads(row["prices"])),
                row["dataset_hash"], Skill(**json.loads(row["skill"])),
                tuple(json.loads(row["allowed_tools"])), row["max_calls"],
                row["calls_used"], row["status"], row["answer"],
                self._backtest_request(db, row), self._study_request(db, row),
            )

    def claim(self, task_id: str, expected: str) -> None:
        if expected not in {"created", "waiting_approval", "failed"}:
            raise RuntimeError("task is not claimable")
        with self._transaction() as db:
            row = self._row(db, task_id)
            if row["status"] != expected:
                raise RuntimeError("task state changed; cannot claim")
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
            self._event(db, task_id, "claimed")

    def finish(self, task_id: str, status: str, answer: str | None = None) -> None:
        if status not in {"waiting_approval", "succeeded", "failed"}:
            raise ValueError("invalid outcome")
        with self._transaction() as db:
            if self._row(db, task_id)["status"] != "running":
                raise RuntimeError("task is not running")
            db.execute("UPDATE tasks SET status=?,answer=? WHERE id=?",
                       (status, answer, task_id))
            self._event(db, task_id, status)

    def recover_abandoned(self, task_id: str, *, confirmed_stopped: bool) -> None:
        if confirmed_stopped is not True:
            raise RuntimeError("confirm the previous worker has stopped first")
        self.finish(task_id, "failed")

    @staticmethod
    def _check_call_id(call_id: str) -> None:
        if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 256:
            raise ValueError("valid call ID required")

    def record_decision(self, task_id: str, call_id: str, approved: bool) -> None:
        """Host-only. The caller must bind this ID to an inspected graph interrupt."""
        self._check_call_id(call_id)
        if type(approved) is not bool:
            raise ValueError("decision must be boolean")
        with self._transaction() as db:
            row = self._row(db, task_id)
            if row["status"] != "running":
                raise PermissionError("task is not running")
            old = db.execute("SELECT approved FROM approvals WHERE task_id=? AND call_id=?",
                             (task_id, call_id)).fetchone()
            if old is not None:
                if bool(old["approved"]) != approved:
                    raise PermissionError("decision already recorded")
                return
            if approved and (self._domain_tool(db, task_id) not in json.loads(row["allowed_tools"])
                             or row["calls_used"] >= row["max_calls"]):
                raise PermissionError("tool denied or budget exhausted")
            db.execute("INSERT INTO approvals VALUES(?,?,?)",
                       (task_id, call_id, int(approved)))
            self._event(db, task_id, "approved" if approved else "rejected", call_id)

    def run_metrics(self, task_id: str, call_id: str) -> dict[str, Any]:
        def compute(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
            if hashlib.sha256(row["prices"].encode()).hexdigest() != row["dataset_hash"]:
                raise ValueError("price snapshot fingerprint mismatch")
            return {**asdict(summarize_prices(json.loads(row["prices"]))),
                    "dataset_hash": row["dataset_hash"]}
        return self._execute_tool(task_id, call_id, METRICS_TOOL, compute)

    def run_backtest(self, task_id: str, call_id: str) -> dict[str, Any]:
        def compute(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
            request = self._backtest_request(db, row)
            if request is None:
                raise ValueError("missing backtest request")
            return evaluate_backtest(request).payload()
        return self._execute_tool(task_id, call_id, BACKTEST_TOOL, compute)

    def run_study(self, task_id: str, call_id: str) -> dict[str, Any]:
        def compute(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
            request = self._study_request(db, row)
            if request is None:
                raise ValueError("missing study request")
            return evaluate_study(request)
        return self._execute_tool(task_id, call_id, STUDY_TOOL, compute)

    def study_memory(self, *, dataset_hash: str | None = None,
                     study_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Host-only structured research memory. No model-generated instructions."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("memory limit must be 1 to 100")
        for key in (dataset_hash, study_id):
            if key is not None and (not isinstance(key, str) or len(key) != 64
                                    or any(c not in "0123456789abcdef" for c in key)):
                raise ValueError("invalid research identity")
        with self._transaction() as db:
            rows = db.execute("""
                SELECT a.task_id,a.call_id,a.event,a.reason,a.at,t.dataset_hash,
                       t.status,s.study_id,r.result
                FROM audit a JOIN study_requests s ON s.task_id=a.task_id
                JOIN tasks t ON t.id=a.task_id
                LEFT JOIN results r ON r.task_id=a.task_id AND r.call_id=a.call_id
                WHERE a.event IN ('rejected','tool_succeeded','tool_failed')
                AND (? IS NULL OR t.dataset_hash=?) AND (? IS NULL OR s.study_id=?)
                ORDER BY a.sequence DESC LIMIT ?
            """, (dataset_hash, dataset_hash, study_id, study_id, limit))
            memory = []
            for row in rows:
                outcome = {"tool_succeeded": "succeeded", "tool_failed": "failed",
                           "rejected": "rejected"}[row["event"]]
                summary = study_summary(json.loads(row["result"])) if row["result"] else None
                if summary and (summary["study_id"] != row["study_id"]
                                or summary["dataset_hash"] != row["dataset_hash"]):
                    raise ValueError("research memory identity mismatch")
                memory.append({"task_id": row["task_id"], "call_id": row["call_id"],
                               "study_id": row["study_id"], "dataset_hash": row["dataset_hash"],
                               "outcome": outcome, "task_status": row["status"],
                               "reason": row["reason"], "at": row["at"], "summary": summary})
            return memory

    def _execute_tool(self, task_id: str, call_id: str, name: str,
                      compute: Callable[[sqlite3.Connection, sqlite3.Row], dict[str, Any]]
                      ) -> dict[str, Any]:
        self._check_call_id(call_id)
        reason = None
        result = None
        with self._transaction() as db:
            row = self._row(db, task_id)
            decision = db.execute(
                "SELECT approved FROM approvals WHERE task_id=? AND call_id=?",
                (task_id, call_id),
            ).fetchone()
            cached = db.execute(
                "SELECT result,outcome FROM results WHERE task_id=? AND call_id=?",
                (task_id, call_id),
            ).fetchone()
            if (row["status"] != "running" or name != self._domain_tool(db, task_id)
                    or name not in json.loads(row["allowed_tools"])):
                reason = "not_authorized"
            elif decision is None or not decision["approved"]:
                reason = "approval_required"
            elif cached is not None:
                if cached["outcome"] == "failed":
                    raise RuntimeError("previous tool execution failed")
                return json.loads(cached["result"])
            elif row["calls_used"] >= row["max_calls"]:
                reason = "budget_exhausted"
            if reason:
                self._event(db, task_id, "tool_denied", call_id, reason)
            else:
                db.execute("UPDATE tasks SET calls_used=calls_used+1 WHERE id=?", (task_id,))
                try:
                    result = compute(db, row)
                    encoded = _json(result)
                except (ValueError, TypeError, ArithmeticError):
                    result = None
                    db.execute("INSERT INTO results VALUES(?,?,?,?)",
                               (task_id, call_id, None, "failed"))
                    self._event(db, task_id, "tool_failed", call_id, "invalid_snapshot")
                else:
                    db.execute("INSERT INTO results VALUES(?,?,?,?)",
                               (task_id, call_id, encoded, "succeeded"))
                    self._event(db, task_id, "tool_succeeded", call_id)
        if reason:
            raise PermissionError(reason)
        if result is None:
            raise RuntimeError("research tool failed")
        return result

    def get_result(self, task_id: str, call_id: str) -> dict[str, Any]:
        """Read a verified successful computation without another execution."""
        with self._transaction() as db:
            self._row(db, task_id)
            row = db.execute(
                "SELECT result FROM results WHERE task_id=? AND call_id=? "
                "AND outcome='succeeded'", (task_id, call_id),
            ).fetchone()
            if row is None:
                raise KeyError(call_id)
            return json.loads(row["result"])

    def audit(self, task_id: str) -> list[dict[str, Any]]:
        with self._transaction() as db:
            self._row(db, task_id)
            return [dict(row) for row in db.execute(
                "SELECT sequence,task_id,event,call_id,reason,at FROM audit "
                "WHERE task_id=? ORDER BY sequence", (task_id,))]
