"""Disposable end-to-end action API/CLI demonstration with actual process loss."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import Request,urlopen



def _require(condition):
    if not condition:
        raise RuntimeError("action demonstration invariant failed")


def acceptance():
    with tempfile.TemporaryDirectory(prefix="qh-action-") as tmp:
        root=Path(tmp)
        manifest=json.loads((Path(__file__).parent/"deployment.support.json").read_text())
        external=root/"external-fixture.sqlite"
        keys=("support@1.0.0:label","support@1.0.0:unlabel","knowledge@1.0.0:archive","quant@1.0.0:publish_research")
        manifest["actions"]={"factories":[{"factory":"harness_plugins.action_fixture:fixture_actions",
            "config":{"fixture_db":str(external),"crash_after_knowledge_commit":True}}],
            "policies":[{"tenant":"other-org","action_key":k,"requester":"author","reviewer":"approver",
                         "worker":"executor","lease_seconds":3} for k in keys]}
        config=root/"config.json";config.write_text(json.dumps(manifest))
        home=root/"home"
        def invoke(*args,expected=0):
            result=subprocess.run([sys.executable,"-m","harness_service",*args],capture_output=True,timeout=30)
            _require(result.returncode==expected)
            return json.loads(result.stdout) if expected==0 else None
        invoke("bootstrap","--data-dir",str(home),"--config",str(config))
        store=home/"db"/"harness.sqlite"
        common=["--db",str(store),"--config",str(config)]
        credentials=home/"credentials"
        token=lambda actor:(credentials/("other-org."+actor+".token")).read_text().strip()
        worker_file=credentials/"other-org.executor.token"
        ready_path=root/"api-ready.json"
        with ready_path.open("wb") as out, subprocess.Popen(
                [sys.executable,"-m","harness_service","serve","--port","0",*common],
                stdout=out,stderr=subprocess.DEVNULL) as api:
            try:
                deadline=time.monotonic()+20
                while True:
                    if api.poll() is not None or time.monotonic()>=deadline:
                        raise RuntimeError("action API startup failed")
                    try:
                        ready=json.loads(ready_path.read_text())
                        break
                    except ValueError:
                        time.sleep(.025)
                url=f"http://127.0.0.1:{ready['port']}"
                def call(actor,path,body=None,key=None):
                    headers={"Authorization":"Bearer "+token(actor)}
                    if body is not None: headers["Content-Type"]="application/json"
                    if key: headers["Idempotency-Key"]=key
                    with urlopen(Request(url+path,headers=headers,data=None if body is None else json.dumps(body).encode()),timeout=10) as response:
                        return json.load(response)
                def submit(key,action_key,args):
                    return call("author","/v1/actions",{"action_key":action_key,"arguments":args},key)
                def review(view,approve):
                    return call("approver","/v1/actions/"+view["id"]+"/review",{"binding":view["binding"],"approve":approve})
                def worker(expected=0):
                    return invoke("action-worker","--token-file",str(worker_file),*common,expected=expected)
                a=submit("label",keys[0],{"ticket":"fixture-ticket"})
                _require(a["state"]=="pending" and worker()=={"processed":False})
                _require(submit("label",keys[0],{"ticket":"fixture-ticket"})["id"]==a["id"])
                review(a,True)
                _require(worker()=={"processed":True})
                _require(call("author","/v1/actions/"+a["id"])["state"]=="succeeded")
                denied=submit("reject",keys[0],{"ticket":"rejected-ticket"})
                review(denied,False);_require(worker()=={"processed":False})
                undo=call("author","/v1/actions/"+a["id"]+"/compensate",{"action_key":keys[1]},"undo")
                _require(undo["state"]=="pending");review(undo,True)
                _require(worker()=={"processed":True})
                b=submit("crash",keys[2],{"document":"fixture-document"})
                review(b,True);worker(expected=73)
                _require(call("author","/v1/actions/"+b["id"])["state"]=="dispatching")
                # Actual lease expiration (no mutation of the stored deadline).
                time.sleep(3.1)
                _require(worker()=={"processed":False})
                _require(call("author","/v1/actions/"+b["id"])["state"]=="uncertain")
                result=invoke("action-reconcile","--tenant","other-org","--action-id",b["id"],"--confirmed-stopped",*common)
                _require(result["state"]=="succeeded" and result["receipt_hash"])
                _require(worker()=={"processed":False})
                research=submit("research",keys[3],{"report_id":"synthetic-report"})
                review(research,True)
                _require(worker()=={"processed":True})
                rows=call("audits","/v1/actions")
                _require(len(rows)==5 and all("arguments" not in row for row in rows))
                _require(sum(row["state"]=="succeeded" for row in rows)==4)
                with sqlite3.connect(external) as db:
                    effects=db.execute("SELECT kind,count(*) FROM effects GROUP BY kind").fetchall()
                _require(dict(effects)=={"label":1,"unlabel":1,"archive":1,"publish_research":1})
                return {"proposals":5,"succeeded":4,"rejected":1,"external_effects":4,
                    "duplicate_effects":0,"process_crashes":1,"reconciled":1,"compensated":1,
                    "reference_businesses":["support","knowledge","quant"],"fixture_only":True}
            finally:
                api.terminate()
                try: api.wait(timeout=5)
                except subprocess.TimeoutExpired: api.kill();api.wait(timeout=5)


if __name__=="__main__":
    print(json.dumps(acceptance(),indent=2))
