"""Durable domain-neutral task journal and storage port."""
from collections.abc import Callable
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from typing import Protocol
from uuid import uuid4

from harness_core.contracts import (
    ApprovalRequest, TaskRecord, JsonObject, encode, fingerprint, MAX_RESULT_BYTES,
)


class TaskRepository(Protocol):
    """Storage contract: transitions, exact approval and execution must be atomic."""
    path: str
    def create(self, spec: JsonObject) -> TaskRecord: ...
    def get(self, task_id: str) -> TaskRecord: ...
    def claim(self, task_id: str, expected: str) -> None: ...
    def finish(self, task_id: str, status: str, answer: str | None = None) -> None: ...
    def decide(self, call: ApprovalRequest, approved: bool) -> None: ...
    def perform(self, call: ApprovalRequest, invoke: Callable[[], JsonObject]) -> JsonObject: ...
    def result(self, task_id: str, call_id: str) -> JsonObject: ...
    def audit(self, task_id: str) -> list[JsonObject]: ...
    def deny(self, task_id: str, call_id: str, reason: str) -> None: ...
    def list_tasks(self, plugin_id: str | None, limit: int) -> list[TaskRecord]: ...


class SQLiteTaskStore:
    """Trusted local SQLite journal. Only pure bounded tools within a transaction."""

    _managed_storage = False

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("durable repository requires a file")
        with self._tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS harness_tasks (
                id TEXT PRIMARY KEY, plugin_id TEXT NOT NULL, spec TEXT NOT NULL,
                task_hash TEXT NOT NULL, status TEXT NOT NULL, calls_used INTEGER NOT NULL DEFAULT 0,
                answer TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS harness_calls (
                task_id TEXT NOT NULL REFERENCES harness_tasks(id), call_id TEXT NOT NULL,
                tool TEXT NOT NULL, binding TEXT NOT NULL, approved INTEGER NOT NULL,
                outcome TEXT, result TEXT, PRIMARY KEY(task_id,call_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS harness_audit (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES harness_tasks(id),
                event TEXT NOT NULL, call_id TEXT, reason TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS harness_task_plugin ON harness_tasks(plugin_id)")

    @contextmanager
    def _tx(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            managed = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_mode'").fetchone()
            if managed and not self._managed_storage:
                raise PermissionError("managed database requires the ControlPlane")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _record(row):
        if row is None:
            raise KeyError("task unavailable")
        if fingerprint(row["spec"]) != row["task_hash"]:
            raise ValueError("task fingerprint mismatch")
        record = TaskRecord(row["id"], row["spec"], row["task_hash"], row["status"],
                            row["calls_used"], row["answer"])
        if record.plugin_id != row["plugin_id"]:
            raise ValueError("task plugin identity mismatch")
        return record

    @classmethod
    def _get(cls, db, task_id):
        return cls._record(db.execute("SELECT * FROM harness_tasks WHERE id=?", (task_id,)).fetchone())

    @staticmethod
    def _event(db, task_id, event, call_id=None, reason=None):
        db.execute("INSERT INTO harness_audit(task_id,event,call_id,reason) VALUES(?,?,?,?)",
                   (task_id, event, call_id, reason))

    def create(self, spec):
        encoded = encode(spec)
        task_id = str(uuid4())
        with self._tx() as db:
            db.execute("INSERT INTO harness_tasks(id,plugin_id,spec,task_hash,status) VALUES(?,?,?,?,'created')",
                       (task_id, spec["plugin_id"], encoded, fingerprint(encoded)))
            self._event(db, task_id, "created")
            return self._get(db, task_id)

    def get(self, task_id):
        with self._tx() as db:
            return self._get(db, task_id)

    def claim(self, task_id, expected):
        if expected not in {"created", "waiting_approval", "failed"}:
            raise RuntimeError("task is not claimable")
        with self._tx() as db:
            if self._get(db, task_id).status != expected:
                raise RuntimeError("task state changed")
            db.execute("UPDATE harness_tasks SET status='running' WHERE id=?", (task_id,))
            self._event(db, task_id, "claimed")

    def finish(self, task_id, status, answer=None):
        if status not in {"waiting_approval", "succeeded", "failed"}:
            raise ValueError("invalid task outcome")
        if answer is not None and (not isinstance(answer, str) or len(answer) > 100000):
            raise ValueError("invalid task answer")
        with self._tx() as db:
            # Failure can be recorded after a corrupted spec is detected.
            row = db.execute("SELECT status FROM harness_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row["status"] != "running":
                raise RuntimeError("task not running")
            db.execute("UPDATE harness_tasks SET status=?,answer=? WHERE id=?", (status, answer, task_id))
            self._event(db, task_id, status)

    @staticmethod
    def _authorized(task, call):
        return (task.status == "running" and task.task_hash == call.task_hash
                and call.tool in task.allowed_tools)

    def decide(self, call, approved):
        if type(approved) is not bool:
            raise ValueError("boolean decision required")
        with self._tx() as db:
            task = self._get(db, call.task_id)
            if not self._authorized(task, call):
                raise PermissionError("not authorized")
            old = db.execute("SELECT binding,approved FROM harness_calls WHERE task_id=? AND call_id=?",
                             (call.task_id, call.call_id)).fetchone()
            if old is not None:
                if old["binding"] != call.binding or bool(old["approved"]) != approved:
                    raise PermissionError("decision already bound to another action")
                return
            if approved and task.calls_used >= task.max_calls:
                raise PermissionError("call budget exhausted")
            db.execute("INSERT INTO harness_calls(task_id,call_id,tool,binding,approved) VALUES(?,?,?,?,?)",
                       (call.task_id, call.call_id, call.tool, call.binding, int(approved)))
            self._event(db, call.task_id, "approved" if approved else "rejected", call.call_id)

    def perform(self, call, invoke):
        result = None
        reason = None
        failed = False
        with self._tx() as db:
            task = self._get(db, call.task_id)
            record = db.execute("SELECT * FROM harness_calls WHERE task_id=? AND call_id=?",
                                (call.task_id, call.call_id)).fetchone()
            if not self._authorized(task, call):
                reason = "not_authorized"
            elif record is None or not record["approved"] or record["binding"] != call.binding:
                reason = "approval_required_or_mismatch"
            elif record["outcome"] == "succeeded":
                return json.loads(record["result"])
            elif record["outcome"] == "failed":
                failed = True
            elif task.calls_used >= task.max_calls:
                reason = "budget_exhausted"
            else:
                db.execute("UPDATE harness_tasks SET calls_used=calls_used+1 WHERE id=?", (task.id,))
                try:
                    encoded = encode(invoke(), MAX_RESULT_BYTES)
                    result = json.loads(encoded)
                except Exception:
                    failed = True
                    db.execute("UPDATE harness_calls SET outcome='failed' WHERE task_id=? AND call_id=?",
                               (task.id, call.call_id))
                    self._event(db, task.id, "tool_failed", call.call_id, "handler_error")
                else:
                    db.execute("UPDATE harness_calls SET outcome='succeeded',result=? WHERE task_id=? AND call_id=?",
                               (encoded, task.id, call.call_id))
                    self._event(db, task.id, "tool_succeeded", call.call_id)
            if reason:
                self._event(db, task.id, "tool_denied", call.call_id, reason)
        if reason:
            raise PermissionError(reason)
        if failed:
            raise RuntimeError("tool execution failed")
        return result

    def result(self, task_id, call_id):
        with self._tx() as db:
            self._get(db, task_id)
            row = db.execute("SELECT result FROM harness_calls WHERE task_id=? AND call_id=? AND outcome='succeeded'",
                             (task_id, call_id)).fetchone()
            if row is None:
                raise KeyError(call_id)
            return json.loads(row["result"])

    def audit(self, task_id):
        with self._tx() as db:
            self._get(db, task_id)
            return [dict(r) for r in db.execute("SELECT * FROM harness_audit WHERE task_id=? ORDER BY sequence",
                                                (task_id,))]

    def deny(self, task_id, call_id, reason):
        with self._tx() as db:
            self._get(db, task_id)
            self._event(db, task_id, "tool_denied", call_id, reason)

    def list_tasks(self, plugin_id, limit):
        with self._tx() as db:
            rows = db.execute("SELECT * FROM harness_tasks WHERE (? IS NULL OR plugin_id=?) "
                              "ORDER BY rowid DESC LIMIT ?", (plugin_id, plugin_id, limit))
            return [self._record(row) for row in rows]
