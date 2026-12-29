"""Non-destructive backup/restore rehearsal using generated synthetic deployments.

No production DB or credentials are exported. PostgreSQL mode requires an
explicit disposable test cluster, CREATE DATABASE privilege, and pg_dump/restore.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from examples.general_harness import fixture
from harness_core.storage import SQLiteBackend, PostgresBackend
from harness_service.demo import open_demo, issue_demo_identities, TENANT, ROUTE
from harness_service.worker import Worker


def _require(condition):
    if not condition:
        raise RuntimeError("restore drill invariant failed")


def _seed(backend):
    plane,queue,catalog=open_demo(backend=backend,initialize=True)
    tokens=issue_demo_identities(plane)
    queue.configure_admission(2,tenant=TENANT)
    plane.configure_route_guard(TENANT,ROUTE,max_calls_per_minute=30,failure_threshold=3)
    proposals=[]
    runner=Worker(queue,tokens["worker"],catalog)
    for kind in ("support","quant"):
        plugin,skill,tool,_,context=fixture(kind)
        task=queue.submit(tokens["requester"],kind,dict(profile="leased",plugin_id=plugin.plugin_id,
            version=plugin.version,skill=skill,goal="Synthetic recovery fixture",context=context,
            allowed_tools=[tool],max_calls=1))
        _require(runner.run_once())
        proposals.append(queue.pending(tokens["reviewer"],task["id"]))
    approved=proposals[0]
    queue.review(tokens["reviewer"],approved["task_id"],approved["call_id"],approved["binding"],True)
    return tokens,proposals


def _verify(backend,tokens,proposals):
    plane,queue,catalog=open_demo(backend=backend,initialize=False)
    report=queue.operations(tokens["auditor"])
    _require(report["queue"]["ready"]==1 and report["queue"]["parked"]==1)
    _require(report["admission"]["max_claimed"]==2)
    _require(report["model_attempts"]["succeeded"]==4)
    # Host-only check of preserved route configuration and event ledger.
    with plane._store._tx(require_exclusive=True) as db:
        policy=db.execute("SELECT max_calls_per_minute,failure_threshold FROM execution_route_policies WHERE tenant=? AND route=?",
                          (TENANT,ROUTE)).fetchone()
        _require(policy is not None and policy["max_calls_per_minute"]==30 and policy["failure_threshold"]==3)
        _require(db.execute("SELECT count(*) AS n FROM execution_route_events").fetchone()["n"]==4)
    approved,pending=proposals
    _require(queue.pending(tokens["reviewer"],pending["task_id"])==pending)
    claim=queue.claim(tokens["worker"])
    _require(claim is not None and claim.task_id==approved["task_id"] and claim.fence.generation==2)
    request,decision=queue.reviewed(tokens["worker"],claim)
    _require(request.binding==approved["binding"] and decision is True)
    adapter=catalog.build(queue.session(tokens["worker"],claim),claim.policy,claim.task_id)
    _require(adapter.decide(claim.task_id,request,approve=decision).status=="succeeded")
    queue.settle(tokens["worker"],claim)
    queue.review(tokens["reviewer"],pending["task_id"],pending["call_id"],pending["binding"],False)
    runner=Worker(queue,tokens["worker"],catalog)
    _require(runner.run_once() and not runner.run_once())
    first,second=[queue.get(tokens["requester"],p["task_id"]) for p in proposals]
    _require((first["status"],first["calls_used"],second["status"],second["calls_used"])==("succeeded",1,"succeeded",0))
    _require(queue.result(tokens["requester"],first["id"],approved["call_id"])["total"]==2)
    after=queue.operations(tokens["auditor"])
    _require(after["queue"]["done"]==2 and after["model_attempts"]["succeeded"]==6)
    return {"restored_tasks":2,"model_attempts_before":4,"model_attempts_after":6,
            "approved_tools":1,"rejected_tools":1,"exact_bindings":True,"quota_preserved":True,
            "route_guard_preserved":True}


def sqlite_drill():
    start=time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)
        source=base/"source.sqlite"
        target=base/"restored.sqlite"
        tokens,proposals=_seed(SQLiteBackend(source))
        # Consistent SQLite backup API; no copying arbitrary active DB/WAL files.
        with closing(sqlite3.connect(source)) as src,closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            _require(dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok")
        result=_verify(SQLiteBackend(target),tokens,proposals)
        return {"backend":"sqlite",**result,"elapsed_seconds":round(time.monotonic()-start,3)}


def action_restore_drill():
    """True old SQLite snapshot, separate effect ledger, and fail-closed restore."""
    from harness_core.actions import ActionService
    from harness_plugins.action_fixture import fixture_actions
    with tempfile.TemporaryDirectory(prefix="qh-action-restore-") as tmp:
        base=Path(tmp)
        source,target=base/"source.sqlite",base/"restored.sqlite"
        external=base/"external-fixture.sqlite"
        specs=fixture_actions({"fixture_db":str(external),"crash_after_knowledge_commit":False})
        plane,_,_=open_demo(source,initialize=True)
        tokens=issue_demo_identities(plane)
        actions=ActionService(plane,specs)
        key=specs[0].key
        actions.configure(TENANT,key,requester="requester",reviewer="reviewer",worker="worker")
        ready=actions.submit(tokens["requester"],"ready",key,{"ticket":"synthetic-1"})
        pending=actions.submit(tokens["requester"],"pending",key,{"ticket":"synthetic-2"})
        actions.review(tokens["reviewer"],ready["id"],ready["binding"],True)
        # Snapshot before the real external write; restore cannot infer that
        # the write was subsequently made in the original environment.
        with closing(sqlite3.connect(source)) as src,closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            _require(dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok")
        _require(actions.run_once(tokens["worker"]))
        _require(actions.get(tokens["requester"],ready["id"])["state"]=="succeeded")
        # Use the exact operator CLI, which imports no configured factory.
        result=subprocess.run([sys.executable,"-m","harness_service","action-restore-quarantine",
            "--db",str(target),"--confirmed-stopped","--confirmed-restored"],
            capture_output=True,timeout=30,check=True)
        quarantine=json.loads(result.stdout)
        _require(quarantine=={"policies_disabled":1,"actions_quarantined":2})
        restored,_,_=open_demo(target,initialize=False)
        restored_actions=ActionService(restored,specs)
        _require(not restored_actions.run_once(tokens["worker"]))
        _require(restored_actions.get(tokens["requester"],ready["id"])["state"]=="uncertain")
        _require(restored_actions.reconcile(TENANT,ready["id"],confirmed_stopped=True)["state"]=="succeeded")
        _require(restored_actions.reconcile(TENANT,pending["id"],confirmed_stopped=True)["state"]=="uncertain")
        # Even explicit re-enable cannot resurrect a quarantined intent.
        restored_actions.set_enabled(TENANT,key,True)
        _require(not restored_actions.run_once(tokens["worker"]))
        with closing(sqlite3.connect(external)) as db:
            effects=db.execute("SELECT count(*) FROM effects").fetchone()[0]
        _require(effects==1)
        return {"external_effects":effects,"recovered_actions":1,"blocked_replays":1,
                "remaining_uncertain":1,"policies_disabled":quarantine["policies_disabled"]}


def postgres_drill(dsn,*,bin_dir=None):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    start=time.monotonic()
    created=[]
    prefix="qh_drill_"+uuid4().hex
    source_name,target_name=prefix+"_src",prefix+"_dst"
    # Connections use generated databases only; never dump the input database.
    try:
        config=conninfo_to_dict(dsn)
        if ("service" in config or not all(config.get(k) for k in ("host","port","user","dbname"))
                or any(not key.isidentifier() or "\n" in val or "\r" in val or val!=val.strip()
                       for key,val in config.items())):
            raise ValueError("test DSN needs explicit host/port/user/database")
        config.pop("dbname")
        with tempfile.TemporaryDirectory() as tmp,psycopg.connect(dsn,autocommit=True,connect_timeout=5) as admin:
            try:
                for name in (source_name,target_name):
                    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                    created.append(name)
                source=PostgresBackend(make_conninfo(dsn,dbname=source_name),schema="harness",pool_size=4)
                target=PostgresBackend(make_conninfo(dsn,dbname=target_name),schema="harness",pool_size=4)
                try:
                    tokens,proposals=_seed(source)
                    source.close()
                    base=Path(tmp)
                    dump=base/"synthetic.dump"
                    service=base/"pg_service.conf"
                    # Credentials live in a private temp service file, not
                    # pg_dump/pg_restore argv, output, or repository.
                    with os.fdopen(os.open(service,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w",encoding="utf-8") as file:
                        for section,name in (("source",source_name),("target",target_name)):
                            file.write(f"[{section}]\ndbname={name}\n")
                            for key,val in config.items():
                                file.write(f"{key}={val}\n")
                    env={k:v for k,v in os.environ.items() if not k.startswith("PG")}
                    env["PGSERVICEFILE"]=str(service)
                    def utility(name,args):
                        executable=str(Path(bin_dir)/name) if bin_dir is not None else name
                        subprocess.run([executable,*args],env=env,check=True,timeout=60,
                                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    utility("pg_dump",["--dbname=service=source","--format=custom","--no-owner",
                                       "--no-privileges","--file",str(dump)])
                    utility("pg_restore",["--dbname=service=target","--exit-on-error","--no-owner",
                                          "--no-privileges",str(dump)])
                    result=_verify(target,tokens,proposals)
                finally:
                    source.close()
                    target.close()
            finally:
                # Never drop a DB not successfully created by this invocation.
                for name in reversed(created):
                    admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
    except (psycopg.Error,OSError,ValueError,subprocess.SubprocessError):
        raise RuntimeError("isolated PostgreSQL recovery drill failed") from None
    return {"backend":"postgresql",**result,"elapsed_seconds":round(time.monotonic()-start,3)}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-dsn-file",type=Path,help="Disposable PostgreSQL test cluster only")
    parser.add_argument("--pg-bin-dir",type=Path,help="Directory containing PostgreSQL client utilities")
    parser.add_argument("--confirmed-test-cluster",action="store_true",help="Confirm database creation/deletion in isolated cluster")
    args=parser.parse_args(argv)
    if args.postgres_dsn_file:
        if not args.confirmed_test_cluster:
            parser.error("PostgreSQL mode requires --confirmed-test-cluster")
        try:
            with args.postgres_dsn_file.open("rb") as file:
                raw=file.read(16385)
            if len(raw)>16384:
                raise ValueError
            result=postgres_drill(raw.decode("utf-8").strip(),bin_dir=args.pg_bin_dir)
        except (OSError,ValueError,RuntimeError,ImportError):
            print("Recovery drill failed; check isolated cluster and utilities.",file=sys.stderr)
            return 1
    else:
        if args.pg_bin_dir or args.confirmed_test_cluster:
            parser.error("PostgreSQL options require an explicit test DSN")
        result=sqlite_drill()
    print(json.dumps(result,indent=2,allow_nan=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
