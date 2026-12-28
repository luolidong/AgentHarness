"""Relational transaction backends for trusted Host deployments.

The managed business/control/queue operations use the same transaction on
both engines. PostgreSQL scoped transactions share a schema advisory lock and take an
exclusive row lock for the authenticated tenant. Host operations take the
exclusive schema lock. Neither lock is an expiring worker lease.
"""
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Lock
import re
import sqlite3
from typing import ContextManager, Protocol


class StorageUnavailable(Exception):
    """Sanitized storage failure; never includes SQL, DSN or parameters."""


class RelationalTransaction(Protocol):
    """Static dialect metadata and parameterized operations for shared SQL."""
    identity: str
    ordinal: str
    order_column: str
    for_update: str
    partitioned: bool
    def bind_tenant(self, tenant: str) -> bool: ...
    def execute(self, statement: str, parameters=()): ...
    def tables(self) -> set[str]: ...
    def clock_ms(self) -> int: ...


class RelationalBackend(Protocol):
    path: str
    def transaction(self, *, initialize: bool = False, partitioned: bool = False) -> ContextManager[RelationalTransaction]: ...


class _TenantTransaction:
    """One authenticated tenant per scoped transaction (including nested calls)."""
    def __init__(self, partitioned):
        self.partitioned=partitioned
        self._tenant=None

    def bind_tenant(self, tenant):
        if not self.partitioned:
            return False
        if self._tenant is not None:
            if self._tenant!=tenant:
                raise PermissionError("cross-tenant transaction denied")
            return False
        waited=self._lock_tenant(tenant)
        self._tenant=tenant
        return waited

    def _require_bound(self):
        if self.partitioned and self._tenant is None:
            raise PermissionError("tenant lock required")


class _SQLiteTransaction(_TenantTransaction):
    identity = "INTEGER PRIMARY KEY AUTOINCREMENT"
    ordinal = ""
    order_column = "rowid"
    for_update = ""

    def __init__(self, connection, partitioned):
        super().__init__(partitioned)
        self._connection = connection
        self._clock = None

    def _lock_tenant(self, tenant):
        return False  # BEGIN IMMEDIATE already excludes all writers

    def clock_ms(self):
        self._require_bound()
        # Snapshot after acquiring the write lock. Nested task operations
        # share an authorization snapshot until this transaction commits.
        if self._clock is None:
            self._clock=self.execute("SELECT CAST((julianday('now')-2440587.5)*86400000 AS INTEGER) AS ms").fetchone()["ms"]
        return self._clock

    def execute(self, statement, parameters=()):
        return self._connection.execute(statement, parameters)

    def tables(self):
        return {r["name"] for r in self.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


class SQLiteBackend:
    """Default dependency-free local storage. Existing database files unchanged."""
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("durable repository requires a file")

    @contextmanager
    def transaction(self, *, initialize=False, partitioned=False):
        if initialize and partitioned:
            raise ValueError("initialization requires exclusive storage transaction")
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                yield _SQLiteTransaction(db,partitioned)
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
        except sqlite3.OperationalError:
            # Match PostgreSQL's sanitized failure contract. Do not retry a
            # transaction (including one whose commit outcome is unknown).
            raise StorageUnavailable("database operation failed") from None


class _PostgresTransaction(_TenantTransaction):
    identity = "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
    ordinal = ", insertion_order BIGINT GENERATED ALWAYS AS IDENTITY"
    order_column = "insertion_order"
    for_update = " FOR UPDATE"

    def __init__(self, connection, schema, partitioned):
        super().__init__(partitioned)
        self._connection = connection
        self._schema = schema
        self._clock = None

    def _lock_tenant(self, tenant):
        # NO KEY UPDATE excludes other scoped writers for this tenant, without
        # excluding unrelated foreign-key checks on the referenced primary key.
        if self.execute("SELECT tenant FROM control_tenants WHERE tenant=? FOR NO KEY UPDATE",
                        (tenant,)).fetchone() is None:
            raise PermissionError("tenant unavailable")
        return True

    def clock_ms(self):
        self._require_bound()
        if self._clock is None:
            self._clock=self.execute("SELECT CAST(EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())*1000 AS BIGINT) AS ms").fetchone()["ms"]
        return self._clock

    def execute(self, statement, parameters=()):
        # All callers use internal static SQL and bind values separately.
        # The common statements contain '?' only as parameter markers.
        return self._connection.execute(statement.replace("?", "%s"), parameters)

    def tables(self):
        # Include all table-like objects: a dedicated schema must not already
        # contain unrelated relations, views, sequences or foreign tables.
        return {r["relname"] for r in self.execute(
            """SELECT c.relname FROM pg_catalog.pg_class c
               JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname=?""", (self._schema,))}


class PostgresBackend:
    """Optional PostgreSQL backend with a dedicated, Host-controlled schema.

    The DSN is only held in memory and never used as the public repository path.
    No application-level automatic transaction retry (commit may be uncertain).
    """
    def __init__(self, dsn, *, schema="harness", pool_size=0):
        if not isinstance(dsn, str) or not 1 <= len(dsn) <= 16384 or "\x00" in dsn:
            raise ValueError("database connection configuration required")
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema) or schema=="public" or schema.startswith("pg_") or schema=="information_schema":
            raise ValueError("dedicated PostgreSQL schema required")
        if type(pool_size) is not int or not 0<=pool_size<=32:
            raise ValueError("invalid PostgreSQL pool size")
        self._dsn = dsn
        self._slots=BoundedSemaphore(pool_size) if pool_size else None
        self._lock=Lock()
        self._idle=[]
        self._closed=False
        self.schema = schema
        self.path = "postgresql:" + schema

    def close(self):
        """Close idle connections; checked-out connections close upon return."""
        with self._lock:
            self._closed=True
            for db in self._idle:
                db.close()
            self._idle.clear()

    @contextmanager
    def _connection(self,connect):
        # A bounded, lazy, process-local pool, with no background threads,
        # retries, external pool dependency or connection-error logging.
        if self._slots is not None and not self._slots.acquire(timeout=10):
            raise StorageUnavailable("database connection pool exhausted")
        db=None
        reusable=False
        try:
            with self._lock:
                if self._closed:
                    raise StorageUnavailable("database backend closed")
                while self._idle:
                    candidate=self._idle.pop()
                    if not candidate.closed and not candidate.broken:
                        db=candidate
                        break
                    candidate.close()
            if db is None:
                db=connect()
            yield db
            reusable=True
        finally:
            try:
                if db is not None:
                    with self._lock:
                        if self._slots is not None and reusable and not self._closed and not db.closed and not db.broken:
                            self._idle.append(db)
                        else:
                            db.close()
            finally:
                if self._slots is not None:
                    self._slots.release()

    @contextmanager
    def transaction(self, *, initialize=False, partitioned=False):
        if initialize and partitioned:
            raise ValueError("initialization requires exclusive storage transaction")
        # Import only for explicitly selected PostgreSQL deployments.
        try:
            import psycopg
            from psycopg import sql
            from psycopg.rows import dict_row
        except ImportError:
            raise RuntimeError("install optional postgres dependencies") from None
        try:
            with self._connection(lambda:psycopg.connect(self._dsn,connect_timeout=5,row_factory=dict_row)) as db, db.transaction():
                # READ COMMITTED is required: after waiting on the lock, the
                # next statement must see the previous transaction's changes.
                # Static transaction settings in one round trip. Quoted schema
                # is Host configuration, never a tenant/request identifier.
                db.execute(sql.SQL("""SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
                    SET LOCAL lock_timeout = '10s';
                    SET LOCAL statement_timeout = '30s';
                    SET LOCAL idle_in_transaction_session_timeout = '60s';
                    SET LOCAL search_path TO {}, pg_catalog""").format(sql.Identifier(self.schema)))
                lock = "pg_advisory_xact_lock_shared" if partitioned else "pg_advisory_xact_lock"
                db.execute(f"SELECT pg_catalog.{lock}(pg_catalog.hashtextextended(%s,0))",
                           ("quant-harness:managed:v1:"+self.schema,))
                present=db.execute("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname=%s",
                                   (self.schema,)).fetchone()
                if not present:
                    if not initialize:
                        raise ValueError("bootstrap PostgreSQL schema first")
                    db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
                yield _PostgresTransaction(db,self.schema,partitioned)
                # Transaction context commits on success and rolls back on error.
                # Any exception discards the connection; never retry a commit.
        except psycopg.Error as exc:
            # A SQLSTATE is safe and useful for debugging without SQL/DSN text.
            state=exc.sqlstate
            raise StorageUnavailable("database operation failed" + (f" ({state})" if state else "")) from None
