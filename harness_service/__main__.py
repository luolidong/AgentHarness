"""Local reference service CLI. Provisioning/recovery are trusted host operations."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event

from harness_service.http import make_server
from harness_service.worker import Worker


def bootstrap(home, deployment=None):
    # Refuse existing directory rather than overwriting secrets or identities.
    home.mkdir(parents=True,exist_ok=False,mode=0o700)
    dbdir=home/"db"
    cred=home/"credentials"
    dbdir.mkdir(mode=0o700)
    cred.mkdir(mode=0o700)
    if deployment:
        plane,_,_=deployment.open(dbdir/"harness.sqlite")
        tokens=deployment.provision(plane)
    else:
        from harness_service.demo import open_demo,issue_demo_identities
        plane,_,_=open_demo(dbdir/"harness.sqlite")
        tokens=issue_demo_identities(plane)
    for role,token in tokens.items():
        with os.fdopen(os.open(cred/(role+".token"),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w",encoding="utf-8") as f:
            f.write(token+"\n")
    print(json.dumps({"status":"bootstrapped","db":str(dbdir/"harness.sqlite"),"credentials_directory":str(cred)}))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest="command",required=True)
    init=subs.add_parser("bootstrap",help="Initialize a new offline reference deployment")
    init.add_argument("--data-dir",type=Path,required=True)
    serve=subs.add_parser("serve",help="Start the authenticated local HTTP API")
    serve.add_argument("--db",type=Path,required=True)
    serve.add_argument("--host",default="127.0.0.1")
    serve.add_argument("--port",type=int,default=8080)
    worker=subs.add_parser("worker",help="Poll jobs using the scoped worker credential")
    worker.add_argument("--db",type=Path,required=True)
    worker.add_argument("--token-file",type=Path,required=True)
    worker.add_argument("--once",action="store_true")
    worker.add_argument("--poll",type=float,default=.5)
    recover=subs.add_parser("recover",help="Host: recover claim after confirming old worker stopped")
    recover.add_argument("--db",type=Path,required=True)
    recover.add_argument("--tenant",required=True)
    recover.add_argument("--task-id",required=True)
    recover.add_argument("--confirmed-stopped",action="store_true",required=True)
    revoke=subs.add_parser("revoke",help="Host: revoke a principal")
    revoke.add_argument("--db",type=Path,required=True)
    revoke.add_argument("--tenant",required=True)
    revoke.add_argument("--actor",required=True)
    for command in (init,serve,worker,recover,revoke):
        command.add_argument("--config",type=Path,help="Trusted local deployment manifest")
    args=parser.parse_args(argv)
    os.umask(0o077)
    try:
        deployment=None
        if args.config:
            from harness_service.config import load_deployment
            deployment=load_deployment(args.config)
        if args.command=="bootstrap":
            bootstrap(args.data_dir,deployment)
            return 0
        if not args.db.is_file():
            raise ValueError("bootstrap deployment first")
        if deployment:
            plane,queue,catalog=deployment.open(args.db)
        else:
            from harness_service.demo import open_demo
            plane,queue,catalog=open_demo(args.db)
        if args.command=="serve":
            with make_server(queue,args.host,args.port) as server:
                print(json.dumps({"status":"listening","port":server.server_port}),flush=True)
                server.serve_forever()
        elif args.command=="worker":
            token=args.token_file.read_text(encoding="utf-8").strip()
            runner=Worker(queue,token,catalog)
            if args.once:
                print(json.dumps({"processed":runner.run_once()}))
            else:
                stop=Event()
                signal.signal(signal.SIGTERM,lambda *_:stop.set())
                signal.signal(signal.SIGINT,lambda *_:stop.set())
                runner.serve(poll_seconds=args.poll,stop=stop.is_set)
        elif args.command=="recover":
            view=queue.recover_claim(args.tenant,args.task_id,confirmed_stopped=args.confirmed_stopped)
            print(json.dumps({k:view[k] for k in ("id","status","queue")}))
        elif args.command=="revoke":
            plane.revoke_principal(args.tenant,args.actor)
            print(json.dumps({"status":"revoked"}))
    except KeyboardInterrupt:
        return 0
    except (OSError,PermissionError,ValueError,RuntimeError,TypeError,ImportError,AttributeError):
        # No traceback with credentials, arguments, or provider exception text.
        print("Service command failed; verify deployment, credential and task state.",file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
