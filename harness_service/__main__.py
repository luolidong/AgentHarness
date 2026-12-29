"""Local reference service CLI. Provisioning/recovery are trusted host operations."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event

from harness_core.control import CONTROL_STORAGE_VERSION
from harness_core.storage import PostgresBackend, StorageUnavailable
from harness_service.http import make_server
from harness_service.worker import Worker


def bootstrap(home, deployment=None, backend=None):
    # Refuse existing directory rather than overwriting secrets or identities.
    home.mkdir(parents=True,exist_ok=False,mode=0o700)
    cred=home/"credentials"
    cred.mkdir(mode=0o700)
    db=None
    if backend is None:
        dbdir=home/"db"
        dbdir.mkdir(mode=0o700)
        db=dbdir/"harness.sqlite"
    if deployment:
        plane,_,_=deployment.open(db,backend=backend,initialize=True)
        tokens=deployment.provision(plane)
    else:
        from harness_service.demo import open_demo,issue_demo_identities
        plane,_,_=open_demo(db,backend=backend,initialize=True)
        tokens=issue_demo_identities(plane)
    for role,token in tokens.items():
        with os.fdopen(os.open(cred/(role+".token"),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w",encoding="utf-8") as f:
            f.write(token+"\n")
    print(json.dumps({"status":"bootstrapped","db":plane.path,"credentials_directory":str(cred)}))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest="command",required=True)
    init=subs.add_parser("bootstrap",help="Initialize a new offline reference deployment")
    init.add_argument("--data-dir",type=Path,required=True)
    serve=subs.add_parser("serve",help="Start the authenticated local HTTP API")
    serve.add_argument("--host",default="127.0.0.1")
    serve.add_argument("--port",type=int,default=8080)
    serve.add_argument("--http-concurrency",type=int,default=32,help="Maximum concurrent HTTP connections (1..128)")
    serve.add_argument("--json-logs",action="store_true",help="Emit sanitized JSON operations events to stderr")
    worker=subs.add_parser("worker",help="Poll jobs using the scoped worker credential")
    worker.add_argument("--token-file",type=Path,required=True)
    worker.add_argument("--once",action="store_true")
    worker.add_argument("--poll",type=float,default=.5)
    worker.add_argument("--concurrency",type=int,default=1,help="Maximum active worker lanes in this process (1..16)")
    worker.add_argument("--json-logs",action="store_true",help="Emit sanitized JSON operations events to stderr")
    recover=subs.add_parser("recover",help="Host: recover claim after confirming old worker stopped")
    recover.add_argument("--tenant",required=True)
    recover.add_argument("--task-id",required=True)
    recover.add_argument("--confirmed-stopped",action="store_true",required=True)
    upgrade=subs.add_parser("upgrade",help="Host: offline upgrade after stopping all old API/Worker processes")
    upgrade.add_argument("--confirmed-stopped",action="store_true",required=True)
    revoke=subs.add_parser("revoke",help="Host: revoke a principal")
    revoke.add_argument("--tenant",required=True)
    revoke.add_argument("--actor",required=True)
    admission=subs.add_parser("admission",help="Host: persist active claim limit (0 unlimited)")
    admission.add_argument("--tenant",help="Omit for global limit")
    admission.add_argument("--max-claimed",required=True,type=int)
    guard=subs.add_parser("route-guard",help="Host: persist model route limits (0 disables a limit)")
    guard.add_argument("--tenant",required=True)
    guard.add_argument("--route",required=True)
    guard.add_argument("--max-calls-per-minute",default=0,type=int)
    guard.add_argument("--failure-threshold",default=0,type=int)
    guard.add_argument("--cooldown-seconds",default=60,type=int)
    guard.add_argument("--max-latency-ms",default=0,type=int)
    plugins=subs.add_parser("plugins",help="Host: list versioned plugin inventory")
    state=subs.add_parser("plugin-state",help="Host: change plugin admission state")
    state.add_argument("--plugin-id",required=True)
    state.add_argument("--version",required=True)
    state.add_argument("--state",required=True,choices=("enabled","draining","disabled"))
    rollback=subs.add_parser("plugin-rollback",help="Host: atomically switch version admission")
    rollback.add_argument("--plugin-id",required=True)
    rollback.add_argument("--from-version",required=True)
    rollback.add_argument("--to-version",required=True)
    binding=subs.add_parser("bind-identity",help="Host: bind an existing human principal to provider subject")
    binding.add_argument("--tenant",required=True)
    binding.add_argument("--actor",required=True)
    binding.add_argument("--subject",required=True)
    audit=subs.add_parser("audit-export",help="Tenant auditor: export one cursor page as JSON")
    audit.add_argument("--token-file",type=Path,required=True)
    audit.add_argument("--after",type=int,default=0)
    audit.add_argument("--limit",type=int,default=100)
    action_config=subs.add_parser("action-configure",help="Host: install immutable action policies from trusted config")
    action_state=subs.add_parser("action-state",help="Host: enable or pause action policy")
    action_state.add_argument("--tenant",required=True)
    action_state.add_argument("--action-key",required=True)
    action_state.add_argument("--state",required=True,choices=("enabled","disabled"))
    action_worker=subs.add_parser("action-worker",help="Dispatch one approved outbox item; never replay uncertain writes")
    action_worker.add_argument("--token-file",type=Path,required=True)
    action_reconcile=subs.add_parser("action-reconcile",help="Host: read-only lookup after old dispatcher stopped")
    action_reconcile.add_argument("--tenant",required=True)
    action_reconcile.add_argument("--action-id",required=True)
    action_reconcile.add_argument("--confirmed-stopped",action="store_true",required=True)
    quarantine=subs.add_parser("action-restore-quarantine",help="Host: disable policies and quarantine restored nonterminal actions before startup")
    quarantine.add_argument("--confirmed-stopped",action="store_true",required=True)
    quarantine.add_argument("--confirmed-restored",action="store_true",required=True)
    for command in (init,serve,worker,recover,revoke,upgrade,admission,guard,plugins,state,rollback,binding,audit,action_config,action_state,action_worker,action_reconcile,quarantine):
        storage=command.add_mutually_exclusive_group(required=command is not init)
        if command is not init:
            storage.add_argument("--db",type=Path,help="Existing local SQLite database")
        storage.add_argument("--postgres-dsn-file",type=Path,help="Trusted file containing PostgreSQL connection settings")
        command.add_argument("--postgres-pool-size",type=int,default=0,help="Per-process connection pool (0 disables; max 32)")
        command.add_argument("--postgres-schema",help="Dedicated managed schema (default: harness)")
        command.add_argument("--config",type=Path,help="Trusted local deployment manifest")
    args=parser.parse_args(argv)
    os.umask(0o077)
    backend=None
    try:
        deployment=None
        if args.postgres_dsn_file:
            with args.postgres_dsn_file.open("rb") as f:
                dsn=f.read(16385)
            if len(dsn)>16384:
                raise ValueError("PostgreSQL configuration too large")
            backend=PostgresBackend(dsn.decode("utf-8").strip(),schema=args.postgres_schema or "harness",pool_size=args.postgres_pool_size)
        elif args.postgres_schema or args.postgres_pool_size:
            raise ValueError("PostgreSQL schema requires connection file")
        if args.command=="action-restore-quarantine":
            # No deployment factory / plugin / adapter code is loaded by this
            # recovery command. Existing v7 schema only, never bootstrap.
            if args.config or (backend is None and not args.db.is_file()):
                raise ValueError("quarantine requires existing storage without config")
            from harness_core import ControlPlane,PluginRegistry
            plane=ControlPlane(PluginRegistry(),args.db,backend=backend,initialize=False)
            print(json.dumps(plane.quarantine_restored_actions(
                confirmed_stopped=args.confirmed_stopped,confirmed_restored=args.confirmed_restored)))
            return 0
        if args.config:
            from harness_service.config import load_deployment
            deployment=load_deployment(args.config)
        if args.command=="bootstrap":
            bootstrap(args.data_dir,deployment,backend)
            return 0
        if backend is None and not args.db.is_file():
            raise ValueError("bootstrap deployment first")
        if deployment:
            plane,queue,catalog=deployment.open(args.db,backend=backend,initialize=False,upgrade=args.command=="upgrade")
        else:
            from harness_service.demo import open_demo
            plane,queue,catalog=open_demo(args.db,backend=backend,initialize=False,upgrade=args.command=="upgrade")
        events=None
        if getattr(args,"json_logs",False):
            from harness_service.observability import JsonEvents
            events=JsonEvents(sys.stderr)
        if args.command=="upgrade":
            print(json.dumps({"status":"upgraded","storage_version":CONTROL_STORAGE_VERSION}))
        elif args.command=="bind-identity":
            plane.bind_external_identity(args.tenant,args.actor,args.subject)
            print(json.dumps({"status":"bound"}))
        elif args.command=="audit-export":
            with args.token_file.open("rb") as f:
                raw=f.read(8193)
            print(json.dumps(plane.session(raw.decode().strip()).audit_page(after=args.after,limit=args.limit)))
        elif args.command=="plugins":
            print(json.dumps(plane.plugin_inventory()))
        elif args.command=="plugin-state":
            plane.set_plugin_state(args.plugin_id,args.version,args.state)
            print(json.dumps({"status":"configured","state":args.state}))
        elif args.command=="plugin-rollback":
            plane.rollback_plugin(args.plugin_id,args.from_version,args.to_version)
            print(json.dumps({"status":"configured","from_state":"draining","to_state":"enabled"}))
        elif args.command=="admission":
            print(json.dumps(queue.configure_admission(args.max_claimed,tenant=args.tenant)))
        elif args.command=="route-guard":
            plane.configure_route_guard(args.tenant,args.route,max_calls_per_minute=args.max_calls_per_minute,
                failure_threshold=args.failure_threshold,cooldown_seconds=args.cooldown_seconds,max_latency_ms=args.max_latency_ms)
            print(json.dumps({"status":"configured"}))
        elif args.command.startswith("action-"):
            actions=getattr(queue,"actions",None)
            if actions is None or deployment is None:
                raise ValueError("explicit action configuration required")
            if args.command=="action-configure":
                deployment.configure_actions(plane)
                print(json.dumps({"status":"configured"}))
            elif args.command=="action-state":
                actions.set_enabled(args.tenant,args.action_key,args.state=="enabled")
                print(json.dumps({"status":"configured"}))
            elif args.command=="action-worker":
                with args.token_file.open("rb") as file:
                    raw=file.read(8193)
                print(json.dumps({"processed":actions.run_once(raw.decode().strip())}))
            elif args.command=="action-reconcile":
                view=actions.reconcile(args.tenant,args.action_id,confirmed_stopped=args.confirmed_stopped)
                print(json.dumps({k:view[k] for k in ("id","state","receipt_hash")}))
        elif args.command=="serve":
            with make_server(queue,args.host,args.port,events=events,max_connections=args.http_concurrency) as server:
                print(json.dumps({"status":"listening","port":server.server_port}),flush=True)
                server.serve_forever()
        elif args.command=="worker":
            token=args.token_file.read_text(encoding="utf-8").strip()
            runner=Worker(queue,token,catalog,events=events)
            if not 1<=args.concurrency<=16 or (args.once and args.concurrency!=1):
                raise ValueError("--once requires a single worker lane")
            if args.once:
                print(json.dumps({"processed":runner.run_once()}))
            else:
                stop=Event()
                signal.signal(signal.SIGTERM,lambda *_:stop.set())
                signal.signal(signal.SIGINT,lambda *_:stop.set())
                runner.serve(poll_seconds=args.poll,stop=stop.is_set,concurrency=args.concurrency)
        elif args.command=="recover":
            view=queue.recover_claim(args.tenant,args.task_id,confirmed_stopped=args.confirmed_stopped)
            print(json.dumps({k:view[k] for k in ("id","status","queue")}))
        elif args.command=="revoke":
            plane.revoke_principal(args.tenant,args.actor)
            print(json.dumps({"status":"revoked"}))
    except KeyboardInterrupt:
        return 0
    except ValueError as exc:
        if str(exc)=="offline managed storage upgrade required":
            print("Storage requires offline upgrade; stop old processes, back up and use upgrade --confirmed-stopped.",file=sys.stderr)
        else:
            print("Service command failed; verify deployment, credential and task state.",file=sys.stderr)
        return 1
    except (OSError,PermissionError,RuntimeError,TypeError,ImportError,AttributeError,StorageUnavailable):
        # No traceback with credentials, arguments, or provider exception text.
        print("Service command failed; verify deployment, credential and task state.",file=sys.stderr)
        return 1
    finally:
        if backend is not None:
            backend.close()
    return 0


if __name__=="__main__":
    raise SystemExit(main())
