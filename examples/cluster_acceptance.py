"""Bounded offline multi-process acceptance against disposable storage.

Two API replicas, independent worker processes, three plugins, two tenants,
claim-owner loss and deterministic approval/accounting checks. Never operates
on caller schemas or credentials. PostgreSQL mode uses a random test schema.
"""
import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from examples.general_harness import fixture
from harness_core.fencing import LeaseFence
from harness_core.storage import PostgresBackend
from harness_service.config import load_deployment

TENANTS=("cluster-a","cluster-b")
PLUGINS=("support","quant","knowledge")
TOOLS=("support_counts","quant_metrics","knowledge_counts")


def _require(condition):
    if not condition:
        raise RuntimeError("cluster acceptance invariant failed")


def _secret(path,content):
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w") as f:
        f.write(content)


def _manifest(batch):
    grants=[{"plugin_id":p,"version":"1.0.0","tools":[t]} for p,t in zip(PLUGINS,TOOLS)]
    return {"version":1,"plugins":["harness_plugins.support:support_plugin","harness_plugins.quant:quant_plugin",
        "harness_plugins.knowledge:knowledge_plugin"],
        "routes":[{"route":"offline-demo-v1","adapter":"structured","factory":"harness_service.offline:offline_adapter"}],
        "profiles":[{"name":name,"policy":{"route":"offline-demo-v1","adapter":"structured"},"worker":"worker",
                     "reviewer":"reviewer","tenants":list(TENANTS),"lease":{"seconds":seconds}}
                    for name,seconds in (("leased",30),("fault",3))],
        "tenants":[{"tenant":t,"max_calls":1,"max_active_tasks":batch} for t in TENANTS],
        "principals":[{"tenant":t,"actor":r,"role":r,"grants":grants,"ttl_seconds":86400}
                      for t in TENANTS for r in ("requester","worker","reviewer","auditor")]}


def _spec(kind,profile):
    if kind=="knowledge":
        skill,tool,ctx="inspect","knowledge_counts",{"documents":[{"id":"D1","category":"guide"}]}
    else:
        _,skill,tool,_,ctx=fixture(kind)
    return {"profile":profile,"plugin_id":kind,"version":"1.0.0","goal":"Synthetic acceptance fixture",
            "context":ctx,"skill":skill,"allowed_tools":[tool],"max_calls":1}


def _http(base,path,token=None,body=None,key=None):
    headers={}
    if token:
        headers["Authorization"]="Bearer "+token
    if body is not None:
        headers["Content-Type"]="application/json"
    if key is not None:
        headers["Idempotency-Key"]=key
    request=Request(base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
    with urlopen(request,timeout=10) as response:
        return json.load(response)


def _stop(proc, *, force=False):
    if proc.poll() is not None:
        return
    if force:
        proc.kill()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill();proc.wait(timeout=5)


def _await_file(proc,path,deadline):
    while time.monotonic()<deadline:
        if proc.poll() is not None:
            raise RuntimeError("acceptance child exited")
        try:
            value=json.loads(path.read_text())
            return value
        except (OSError,ValueError):
            time.sleep(.025)
    raise RuntimeError("acceptance child startup deadline")


def acceptance(*,dsn=None,rounds=2,batch=12,workers_per_tenant=2,max_p95_ms=60000,
               min_tasks_per_second=0,round_timeout=90,duration_seconds=None,round_interval_seconds=0):
    for value,lo,hi in ((rounds,1,10000),(batch,6,96),(workers_per_tenant,1,4),(round_timeout,10,300)):
        if type(value) is not int or not lo<=value<=hi:
            raise ValueError("acceptance workload out of bounds")
    if (rounds*batch>100000 or
            duration_seconds is not None and (type(duration_seconds) is not int or not 1<=duration_seconds<=172800) or
            type(round_interval_seconds) is not int or not 0<=round_interval_seconds<=3600 or
            duration_seconds is None and round_interval_seconds):
        raise ValueError("invalid duration or workload cap")
    if batch%6:
        raise ValueError("batch must be divisible by six")
    for value,lo,hi in ((max_p95_ms,1,300000),(min_tasks_per_second,0,10000)):
        if type(value) not in (int,float) or not math.isfinite(value) or not lo<=value<=hi:
            raise ValueError("invalid acceptance threshold")
    schema="qh_accept_"+uuid4().hex if dsn else None
    with ExitStack() as stack:
        root=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="qh-accept-")))
        config=root/"deployment.json";config.write_text(json.dumps(_manifest(batch)))
        if dsn:
            import psycopg
            from psycopg import sql
            def cleanup():
                with psycopg.connect(dsn,autocommit=True,connect_timeout=5) as db:
                    db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            stack.callback(cleanup)
            backend=PostgresBackend(dsn,schema=schema,pool_size=4)
            stack.callback(backend.close)
            dsn_file=root/"dsn";_secret(dsn_file,dsn)
            storage=["--postgres-dsn-file",str(dsn_file),"--postgres-schema",schema,"--postgres-pool-size","2"]
            dbpath=None
        else:
            dbpath=root/"store.sqlite";backend=None
            storage=["--db",str(dbpath)]
        common=storage+["--config",str(config)]
        dep=load_deployment(config)
        plane,queue,_=dep.open(dbpath,backend=backend,initialize=True)
        tokens=dep.provision(plane)
        def token(tenant,role):
            return tokens[tenant+"."+role]
        def launch(args,output=None):
            dest=subprocess.DEVNULL if output is None else output.open("wb")
            try:
                proc=subprocess.Popen([sys.executable,*args],stdin=subprocess.DEVNULL,stdout=dest,stderr=subprocess.DEVNULL)
            finally:
                if output is not None:
                    dest.close()
            stack.callback(_stop,proc)
            return proc
        def api(index):
            ready=root/f"api-{index}.json"
            proc=launch(["-m","harness_service","serve","--port","0",*common],ready)
            value=_await_file(proc,ready,time.monotonic()+20)
            url=f"http://127.0.0.1:{value['port']}"
            _require(_http(url,"/readyz")=={"status":"ok"})
            return proc,url
        api_a,url_a=api(0);api_b,url_b=api(1)
        first_tenant=TENANTS[0];first_spec=_spec("support","fault")
        start=time.monotonic()
        first=_http(url_a,"/v1/tasks",token(first_tenant,"requester"),first_spec,"0-0")
        _stop(api_a,force=True)
        same=_http(url_b,"/v1/tasks",token(first_tenant,"requester"),first_spec,"0-0")
        _require(same["id"]==first["id"])
        api_a,url_a=api(2)
        # A real separate claim-owner process acquires the first job. It is
        # killed before invocation; no mock clock or mutation of DB deadlines.
        worker_files={}
        for tenant in TENANTS:
            path=root/(tenant+".token");_secret(path,token(tenant,"worker"));worker_files[tenant]=path
        marker=root/"claim.json"
        script="""import json,sys,time
from pathlib import Path
from harness_service.config import load_deployment
from harness_core.storage import PostgresBackend
config,mode,store,schema,token,marker=sys.argv[1:]
dep=load_deployment(config)
backend=PostgresBackend(Path(store).read_text(),schema=schema) if mode=='pg' else None
_,q,_=dep.open(None if backend else store,backend=backend,initialize=False)
c=q.claim(Path(token).read_text())
Path(marker).write_text(json.dumps({'task_id':c.task_id,'claim_id':c.fence.claim_id,'generation':c.fence.generation}))
while True: time.sleep(1)
"""
        lost=launch(["-c",script,str(config),"pg" if dsn else "sqlite",str(dsn_file if dsn else dbpath),
                     schema or "-",str(worker_files[first_tenant]),str(marker)])
        old=_await_file(lost,marker,time.monotonic()+20)
        _require(old["task_id"]==first["id"])
        _stop(lost,force=True)
        runners=[]
        for tenant in TENANTS:
            for _ in range(workers_per_tenant):
                runners.append(launch(["-m","harness_service","worker","--poll","0.1","--token-file",str(worker_files[tenant]),*common]))
        latencies=[];completed=approved_count=0;tenant_completed=[0,0]
        def wait_stage(records,stage,deadline):
            pending=list(records)
            while pending:
                if time.monotonic()>deadline or any(p.poll() is not None for p in runners):
                    raise RuntimeError("acceptance workload deadline or worker exit")
                rest=[]
                for entry in pending:
                    tenant,tid,approved,begin,index=entry
                    view=_http(url_a if index%2 else url_b,"/v1/tasks/"+tid,token(tenant,"requester"))
                    if view["queue"]==stage:
                        if stage=="done":
                            _require(view["status"]=="succeeded" and view["calls_used"]==int(approved))
                            latencies.append((time.monotonic()-begin)*1000)
                    else:
                        _require(view["queue"] not in ("blocked","done") and view["status"] not in ("failed","cancelled"))
                        rest.append(entry)
                pending=rest
                if pending:
                    time.sleep(.05)
        # Start the soak clock only after both APIs and all workers launched.
        workload_start=time.monotonic()
        for cycle in range(rounds):
            if any(p.poll() is not None for p in [api_a,api_b,*runners]):
                raise RuntimeError("acceptance process exited")
            round_start=time.monotonic()
            records=[]
            deadline=time.monotonic()+round_timeout
            for i in range(batch):
                tenant=TENANTS[i%2];approved=(i//3)%2==0
                begin=time.monotonic()
                if cycle==0 and i==0:
                    task=first;begin=start
                else:
                    task=_http(url_a if i%2 else url_b,"/v1/tasks",token(tenant,"requester"),
                               _spec(PLUGINS[i%3],"leased"),f"{cycle}-{i}")
                records.append((tenant,task["id"],approved,begin,i))
            wait_stage(records,"parked",deadline)
            if cycle==0:
                try:
                    plane.session(token(first_tenant,"worker"),fence=LeaseFence(old["task_id"],old["claim_id"],old["generation"])).get_task(first["id"])
                except PermissionError:
                    stale=True
                else:
                    raise RuntimeError("stale claim retained authority")
            for tenant,tid,approved,_,i in records:
                reviewer=token(tenant,"reviewer")
                pending=_http(url_b,"/v1/tasks/"+tid+"/pending",reviewer)
                _http(url_a,"/v1/tasks/"+tid+"/review",reviewer,
                      {"call_id":pending["call_id"],"binding":pending["binding"],"approve":approved})
            wait_stage(records,"done",deadline)
            completed+=len(records);approved_count+=sum(int(r[2]) for r in records)
            for tenant,_,_,_,_ in records:
                tenant_completed[TENANTS.index(tenant)]+=1
            if duration_seconds is not None:
                remaining=duration_seconds-(time.monotonic()-workload_start)
                if remaining<=0:
                    break
                if cycle+1<rounds:
                    until=min(round_start+round_interval_seconds,time.monotonic()+remaining)
                    while time.monotonic()<until:
                        if any(p.poll() is not None for p in [api_a,api_b,*runners]):
                            raise RuntimeError("acceptance process exited during pacing")
                        time.sleep(min(.5,max(0,until-time.monotonic())))
        workload_elapsed=time.monotonic()-workload_start
        duration_met=duration_seconds is None or workload_elapsed>=duration_seconds
        if any(p.poll() is not None for p in [api_a,api_b,*runners]):
            raise RuntimeError("acceptance process exited")
        elapsed=time.monotonic()-start
        reports=[_http(url_b,"/v1/operations",token(t,"auditor")) for t in TENANTS]
        model_attempts=sum(p["model_attempts"]["succeeded"] for p in reports)
        recoveries=sum(p["leases"]["recoveries"] for p in reports)
        _require(model_attempts==3*completed and recoveries==1)
        for i,report in enumerate(reports):
            _require(report["queue"]["done"]==tenant_completed[i]
                     and report["model_attempts"]["succeeded"]==3*tenant_completed[i]
                     and report["model_usage"]["attempts"]==3*tenant_completed[i]
                     and report["leases"]["recoveries"]==int(i==0))
        p95=sorted(latencies)[math.ceil(.95*len(latencies))-1]
        rate=completed/elapsed
        return {"backend":"postgresql" if dsn else "sqlite","rounds":rounds,"rounds_completed":completed//batch,"batch":batch,
                "duration_seconds":duration_seconds,"duration_met":duration_met,
                "workload_elapsed_seconds":round(workload_elapsed,3),"round_interval_seconds":round_interval_seconds,
                "api_replicas":2,"worker_processes":len(runners),"plugins":list(PLUGINS),
                "completed":completed,"tenant_completed":tenant_completed,"approved_tools":approved_count,
                "rejected_tools":completed-approved_count,"model_attempts":model_attempts,
                "model_usage_unreported_attempts":sum(p["model_usage"]["unreported_attempts"] for p in reports),
                "api_failovers":1,"recovered_claims":recoveries,"stale_generation_rejected":stale,
                "idempotent_replay":True,"elapsed_seconds":round(elapsed,3),"tasks_per_second":round(rate,3),
                "task_latency_ms":{"p50":round(sorted(latencies)[math.ceil(.5*len(latencies))-1],3),
                                   "p95":round(p95,3),"max":round(max(latencies),3)},
                "thresholds":{"max_p95_ms":max_p95_ms,"min_tasks_per_second":min_tasks_per_second},
                "gate_passed":duration_met and p95<=max_p95_ms and rate>=min_tasks_per_second}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds",type=int,default=2);p.add_argument("--batch",type=int,default=12)
    p.add_argument("--workers-per-tenant",type=int,default=2)
    p.add_argument("--max-p95-ms",type=float,default=60000);p.add_argument("--min-tasks-per-second",type=float,default=0)
    p.add_argument("--round-timeout",type=int,default=90)
    p.add_argument("--duration-seconds",type=int);p.add_argument("--round-interval-seconds",type=int,default=0)
    p.add_argument("--postgres-dsn-file",type=Path);p.add_argument("--confirmed-test-cluster",action="store_true")
    args=p.parse_args(argv)
    if bool(args.postgres_dsn_file)!=args.confirmed_test_cluster:
        p.error("PostgreSQL requires explicit disposable test cluster confirmation")
    try:
        dsn=None
        if args.postgres_dsn_file:
            with args.postgres_dsn_file.open("rb") as f:
                raw=f.read(16385)
            if not 1<=len(raw)<=16384:
                raise ValueError("invalid test DSN")
            dsn=raw.decode().strip()
        report=acceptance(dsn=dsn,rounds=args.rounds,batch=args.batch,workers_per_tenant=args.workers_per_tenant,
            max_p95_ms=args.max_p95_ms,min_tasks_per_second=args.min_tasks_per_second,round_timeout=args.round_timeout,
            duration_seconds=args.duration_seconds,round_interval_seconds=args.round_interval_seconds)
        print(json.dumps(report,indent=2,allow_nan=False))
        return 0 if report["gate_passed"] else 1
    except Exception:
        print("Cluster acceptance failed; verify isolated storage and workload.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
