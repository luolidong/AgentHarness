"""Isolated offline capacity benchmark for the generic Harness reference service.

Generate synthetic tasks for two plugins; no API credentials or external calls.
Default is a new temporary SQLite DB. PostgreSQL requires an explicit test DSN
file and creates/drops only a fresh randomly named benchmark schema.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from examples.general_harness import fixture
from harness_core import ControlPlane, LeasePolicy
from harness_core.execution import RunPolicy
from harness_core.storage import SQLiteBackend, PostgresBackend
from harness_service.demo import registry
from harness_service.offline import ROUTE, offline_adapter
from harness_service.queue import RelationalTaskQueue, ServiceProfile
from harness_service.worker import AdapterCatalog, Worker


def _bounded(value,lo,hi):
    if type(value) is not int or not lo<=value<=hi:
        raise ValueError("benchmark workload out of bounds")
    return value


def benchmark(backend,*,tasks=40,workers=4,tenants=2):
    _bounded(tasks,1,1000)
    _bounded(workers,1,16)
    _bounded(tenants,1,min(tasks,16))
    names=tuple("bench-"+str(i) for i in range(tenants))
    plane=ControlPlane(registry(),backend=backend,initialize=True)
    policy=RunPolicy(route=ROUTE,adapter="structured")
    queue=RelationalTaskQueue(plane,[ServiceProfile("bench",policy,"worker","reviewer",names,
                                                   lease=LeasePolicy(seconds=120))])
    catalog=AdapterCatalog()
    catalog.register(ROUTE,"structured",offline_adapter)
    grants={("quant","1.0.0"):["quant_metrics"],("support","1.0.0"):["support_counts"]}
    identities={}
    for tenant in names:
        plane.provision_tenant(tenant,max_active_tasks=tasks)
        identities[tenant]={role:plane.issue_principal(tenant,role,role,grants=grants)
                            for role in ("requester","worker","reviewer","auditor")}
    records=[]
    latencies=[]
    started=time.perf_counter()
    for i in range(tasks):
        tenant=names[i%tenants]
        plugin,skill,tool,_,context=fixture("support" if i%4 in (0,3) else "quant")
        task=queue.submit(identities[tenant]["requester"],str(i),
                          dict(profile="bench",plugin_id=plugin.plugin_id,version=plugin.version,
                               skill=skill,allowed_tools=[tool],goal="Synthetic capacity fixture",
                               context=context,max_calls=1))
        records.append((tenant,task["id"],i%4 in (0,1)))
    submitted=time.perf_counter()
    def drain():
        def lane(index):
            local=[]
            runners=[Worker(queue,identities[names[(index+j)%tenants]]["worker"],catalog)
                     for j in range(tenants)]
            while True:
                progressed=False
                for runner in runners:
                    t=time.perf_counter()
                    if runner.run_once():
                        local.append((time.perf_counter()-t)*1000)
                        progressed=True
                if not progressed:
                    return local
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for samples in pool.map(lane,range(workers)):
                latencies.extend(samples)
    drain()
    parked=time.perf_counter()
    for tenant,tid,approved in records:
        token=identities[tenant]["reviewer"]
        pending=queue.pending(token,tid)
        queue.review(token,tid,pending["call_id"],pending["binding"],approved)
    reviewed=time.perf_counter()
    drain()
    finished=time.perf_counter()
    approved_count=0
    for tenant,tid,approved in records:
        done=queue.get(identities[tenant]["requester"],tid)
        if (done["status"],done["queue"],done["calls_used"])!=("succeeded","done",int(approved)):
            raise RuntimeError("benchmark task failed outcome contract")
        approved_count+=int(approved)
    reports=[queue.operations(identities[tenant]["auditor"]) for tenant in names]
    counts=[r["queue"]["done"] for r in reports]
    attempts=sum(r["model_attempts"]["succeeded"] for r in reports)
    if sum(counts)!=tasks or attempts!=3*tasks or len(latencies)!=2*tasks:
        raise RuntimeError("benchmark ledger/count mismatch")
    ordered=sorted(latencies)
    def percentile(q):
        return round(ordered[max(0,math.ceil(len(ordered)*q)-1)],3)
    elapsed=finished-started
    return {"backend":"postgresql" if isinstance(backend,PostgresBackend) else "sqlite",
            "tasks":tasks,"workers":workers,"tenants":tenants,"completed":sum(counts),
            "tenant_completed":counts,"approved_tools":approved_count,"rejected_tools":tasks-approved_count,
            "model_attempts":attempts,"elapsed_seconds":round(elapsed,6),
            "phase_seconds":{"submit":round(submitted-started,6),"start":round(parked-submitted,6),
                             "review":round(reviewed-parked,6),"resume":round(finished-reviewed,6)},
            "tasks_per_second":round(tasks/elapsed,3),
            "worker_job_latency_ms":{"count":len(ordered),"p50":percentile(.5),"p95":percentile(.95),
                                     "max":round(ordered[-1],3)}}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks",type=int,default=40)
    parser.add_argument("--workers",type=int,default=4)
    parser.add_argument("--tenants",type=int,default=2)
    parser.add_argument("--postgres-dsn-file",type=Path,help="Explicit test database only")
    parser.add_argument("--postgres-pool-size",type=int,default=0)
    args=parser.parse_args(argv)
    options=dict(tasks=args.tasks,workers=args.workers,tenants=args.tenants)
    if args.postgres_dsn_file:
        import psycopg
        from psycopg import sql
        with args.postgres_dsn_file.open("rb") as file:
            dsn=file.read(16385)
        if len(dsn)>16384:
            raise ValueError("test DSN too large")
        dsn=dsn.decode("utf-8").strip()
        schema="qh_bench_"+uuid4().hex
        backend=PostgresBackend(dsn,schema=schema,pool_size=args.postgres_pool_size)
        try:
            result=benchmark(backend,**options)
        finally:
            backend.close()
            # Generated test schema only; never use a caller-provided schema.
            try:
                with psycopg.connect(dsn,autocommit=True,connect_timeout=5) as db:
                    db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            except psycopg.Error:
                raise RuntimeError("benchmark schema cleanup failed") from None
    else:
        if args.postgres_pool_size:
            parser.error("pool size requires test PostgreSQL DSN file")
        with tempfile.TemporaryDirectory() as tmp:
            result=benchmark(SQLiteBackend(Path(tmp)/"bench.sqlite"),**options)
    print(json.dumps(result,indent=2,allow_nan=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
