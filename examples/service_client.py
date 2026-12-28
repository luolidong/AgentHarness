"""Exercise the reference service with explicit approval/rejection and synthetic data."""
import argparse
import http.client
import json
from pathlib import Path
import time
from uuid import uuid4

from examples.general_harness import fixture


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir",type=Path,default=Path(".qh/service"))
    parser.add_argument("--port",type=int,default=8080)
    parser.add_argument("--profile",choices=["demo","leased"],default="demo")
    parser.add_argument("--plugin",choices=["support","quant"],default="support")
    parser.add_argument("--decision",choices=["approve","reject"],required=True)
    parser.add_argument("--timeout",type=float,default=30)
    args=parser.parse_args(argv)
    if not 0<args.timeout<=300:
        parser.error("timeout must be between 0 and 300 seconds")
    def request(method,path,role=None,body=None,key=None):
        headers={}
        if role:
            token=(args.data_dir/"credentials"/(role+".token")).read_text().strip()
            headers["Authorization"]="Bearer "+token
        if key: headers["Idempotency-Key"]=key
        if body is not None: headers["Content-Type"]="application/json"
        c=http.client.HTTPConnection("127.0.0.1",args.port,timeout=3)
        try:
            c.request(method,path,body=json.dumps(body) if body is not None else None,headers=headers)
            r=c.getresponse()
            status,payload=r.status,json.loads(r.read())
            if status not in (200,202):
                raise RuntimeError(f"Service returned HTTP {status}")
            return payload
        finally:
            c.close()
    def wait_for(check,accept):
        deadline=time.monotonic()+args.timeout
        while time.monotonic()<deadline:
            try:
                value=check()
            except OSError:
                time.sleep(.2)
                continue
            if accept(value):
                return value
            if isinstance(value,dict) and value.get("queue")=="blocked":
                raise RuntimeError("Task blocked; investigate before retrying")
            time.sleep(.2)
        raise RuntimeError("Service wait timed out")
    wait_for(lambda:request("GET","/healthz"),lambda r:r["status"]=="ok")
    plugin,skill,tool,_,context=fixture(args.plugin)
    spec=dict(profile=args.profile,plugin_id=plugin.plugin_id,version=plugin.version,
              skill=skill,allowed_tools=[tool],goal="Analyze synthetic fixture",
              context=context,max_calls=1)
    task=request("POST","/v1/tasks","requester",spec,uuid4().hex)
    path="/v1/tasks/"+task["id"]
    check=lambda:request("GET",path,"requester")
    wait_for(check,lambda r:r["queue"]=="parked")
    pending=request("GET",path+"/pending","reviewer")
    approved=args.decision=="approve"
    request("POST",path+"/review","reviewer",dict(call_id=pending["call_id"],
            binding=pending["binding"],approve=approved))
    done=wait_for(check,lambda r:r["queue"]=="done")
    if done["status"]!="succeeded" or done["calls_used"]!=int(approved):
        raise RuntimeError("Unexpected terminal state or tool budget")
    result=request("GET",path+"/result/"+pending["call_id"],"requester") if approved else None
    print(json.dumps({"task":done,"decision":args.decision,"result":result},indent=2,
                     ensure_ascii=False,allow_nan=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
