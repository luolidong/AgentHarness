"""Disposable single-host PostgreSQL synchronous replication and fenced promotion drill.

Creates both clusters from scratch; never accepts an existing DSN or data directory.
Run as a non-root user on an isolated test host with matching PostgreSQL binaries.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from examples.recovery_drill import _seed, _verify
from harness_core.storage import PostgresBackend, StorageUnavailable


def _require(condition):
    if not condition:
        raise RuntimeError("failover invariant failed")


def _ports():
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1",0))
        second.bind(("127.0.0.1",0))
        return first.getsockname()[1],second.getsockname()[1]


def _until(probe,seconds):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        if probe():
            return
        time.sleep(.1)
    raise RuntimeError("failover deadline exceeded")


def _probe(backend):
    # Retrying this read-only health check is safe; never retry application writes.
    try:
        with backend.transaction() as db:
            return db.execute("SELECT pg_is_in_recovery() AS recovery").fetchone()["recovery"] is False
    except StorageUnavailable:
        return False


def failover_drill(bin_dir):
    bin_dir=Path(bin_dir).resolve()
    for name in ("initdb","postgres","pg_ctl","pg_basebackup"):
        if not (bin_dir/name).is_file():
            raise ValueError("complete PostgreSQL server binaries required")
    import psycopg
    if any(key.startswith("PG") for key in os.environ):
        raise ValueError("clear PostgreSQL environment variables before isolated drill")
    env={key:value for key,value in os.environ.items() if not key.startswith("PG")}
    primary_port,standby_port=_ports()
    with tempfile.TemporaryDirectory(prefix="qh-pg-ha-") as tmp:
        root=Path(tmp)
        primary,standby=root/"primary",root/"standby"
        def utility(name,*args,check=True,timeout=60):
            return subprocess.run([str(bin_dir/name),*map(str,args)],env=env,check=check,
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=timeout)
        def ctl(data,*args,check=True):
            return utility("pg_ctl","-D",data,*args,check=check)
        def start(data,port):
            options=(f"-h 127.0.0.1 -p {port} -k '' "
                     "-c shared_memory_type=mmap -c dynamic_shared_memory_type=mmap "
                     "-c wal_level=replica -c max_wal_senders=4 -c hot_standby=on")
            ctl(data,"-l",root/(data.name+".log"),"-o",options,"-w","-t","30","start")
        def direct(port):
            return psycopg.connect(host="127.0.0.1",hostaddr="127.0.0.1",port=port,user="postgres",dbname="postgres",
                                   sslmode="disable",connect_timeout=3,autocommit=True,
                                   options="-c statement_timeout=5000")
        backend=None
        try:
            utility("initdb","-D",primary,"-U","postgres","-A","trust","--no-locale","--encoding=UTF8")
            start(primary,primary_port)
            utility("pg_basebackup","-h","127.0.0.1","-p",primary_port,"-U","postgres",
                    "-D",standby,"-R","-X","stream")
            start(standby,standby_port)
            def streaming(sync=False):
                with direct(primary_port) as db:
                    return bool(db.execute(
                        "SELECT 1 FROM pg_stat_replication WHERE state='streaming' "
                        "AND (NOT %s OR sync_state='sync')",(sync,)).fetchone())
            _until(streaming,20)
            with direct(standby_port) as db:
                _require(db.execute("SELECT pg_is_in_recovery()").fetchone()[0] is True)
            with direct(primary_port) as db:
                db.execute("ALTER SYSTEM SET synchronous_standby_names = '*'")
                db.execute("ALTER SYSTEM SET synchronous_commit = 'on'")
                db.execute("SELECT pg_reload_conf()")
            _until(lambda:streaming(True),20)
            # A fixed multi-host connection config rejects a read-only standby.
            dsn=(f"host=127.0.0.1,127.0.0.1 hostaddr=127.0.0.1,127.0.0.1 port={primary_port},{standby_port} "
                 "user=postgres dbname=postgres sslmode=disable target_session_attrs=read-write")
            backend=PostgresBackend(dsn,schema="harness",pool_size=2)
            tokens,proposals=_seed(backend)
            _require(streaming(True) and _probe(backend))
            with direct(primary_port) as db:
                _require(db.execute("SHOW synchronous_commit").fetchone()[0]=="on")
                lsn=db.execute("SELECT pg_current_wal_flush_lsn()").fetchone()[0]
            # Confirm replay through the last observed flushed WAL before crash.
            def replayed():
                with direct(standby_port) as db:
                    return db.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn",(lsn,)).fetchone()[0]
            _until(replayed,20)
            started=time.monotonic()
            ctl(primary,"-m","immediate","-w","stop")
            _require(ctl(primary,"status",check=False).returncode==3)
            _require(not _probe(backend))
            # Use a fresh connection too: a stale pool alone cannot prove the
            # standby rejects write routing before promotion.
            fresh=PostgresBackend(dsn,schema="harness")
            try:
                _require(not _probe(fresh))
            finally:
                fresh.close()
            ctl(standby,"-w","-t","30","promote")
            _until(lambda:_probe(backend),20)
            reconnect=time.monotonic()-started
            with direct(standby_port) as db:
                _require(db.execute("SELECT pg_is_in_recovery()").fetchone()[0] is False)
                _require(db.execute("SHOW transaction_read_only").fetchone()[0]=="off")
            _require(ctl(primary,"status",check=False).returncode==3)
            result=_verify(backend,tokens,proposals)
            return {"backend":"postgresql","topology":"single_host_streaming_replica",
                    "synchronous_replication":True,"wal_replayed_before_stop":True,
                    "old_primary_stopped":True,"no_writable_route_before_promotion":True,
                    "same_backend_reconnected":True,"manual_promotion":True,
                    "failover_seconds":round(reconnect,3),**result,"gate_passed":True}
        finally:
            if backend is not None:
                backend.close()
            try:
                if (standby/"postmaster.pid").exists():
                    ctl(standby,"-m","immediate","-w","stop")
            finally:
                if (primary/"postmaster.pid").exists():
                    ctl(primary,"-m","immediate","-w","stop")


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin-dir",type=Path,required=True)
    parser.add_argument("--confirmed-isolated-host",action="store_true")
    args=parser.parse_args(argv)
    if not args.confirmed_isolated_host:
        parser.error("isolated test host confirmation required")
    try:
        print(json.dumps(failover_drill(args.pg_bin_dir),indent=2,allow_nan=False))
        return 0
    except Exception:
        print("PostgreSQL failover drill failed; inspect isolated server prerequisites.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
