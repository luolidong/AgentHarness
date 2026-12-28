"""Real independent CLI/API/worker processes with one durable SQLite volume."""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


class ServiceProcessTest(unittest.TestCase):
    profile="demo"
    def test_support_only_deployment_does_not_import_quant_domain(self):
        script = """
import sys
from harness_service.__main__ import main
from harness_service.config import load_deployment
d=load_deployment('examples/deployment.support.json')
assert [p[0] for p in d.registry.inventory()]==['support']
assert not any(m=='quant_harness' or m.startswith('quant_harness.') or m=='harness_plugins.quant' for m in sys.modules)
"""
        subprocess.run([sys.executable,"-c",script],check=True,timeout=15,capture_output=True)

    def storage_flags(self, directory, home):
        return [], ["--db",str(home/"db"/"harness.sqlite")]

    def test_bootstrap_http_and_worker_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory)/"service"
            boot_flags,storage_flags=self.storage_flags(Path(directory),home)
            boot=subprocess.run([sys.executable,"-m","harness_service","bootstrap","--data-dir",str(home),*boot_flags],
                                check=True,capture_output=True,text=True,timeout=15)
            requester=(home/"credentials"/"requester.token").read_text().strip()
            reviewer=(home/"credentials"/"reviewer.token").read_text().strip()
            worker=home/"credentials"/"worker.token"
            self.assertNotIn(requester,boot.stdout)
            self.assertNotIn(reviewer,boot.stdout)
            if os.name!="nt":
                self.assertEqual(worker.stat().st_mode&0o777,0o600)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port=sock.getsockname()[1]
            api=subprocess.Popen([sys.executable,"-m","harness_service","serve",*storage_flags,"--port",str(port)],
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                def req(method,path,token=None,body=None,key=None):
                    c=http.client.HTTPConnection("127.0.0.1",port,timeout=2)
                    headers={}
                    if token: headers["Authorization"]="Bearer "+token
                    if key: headers["Idempotency-Key"]=key
                    if body is not None: headers["Content-Type"]="application/json"
                    try:
                        c.request(method,path,body=json.dumps(body) if body is not None else None,headers=headers)
                        r=c.getresponse()
                        return r.status,json.loads(r.read())
                    finally:
                        c.close()
                for _ in range(80):
                    try:
                        if req("GET","/healthz")[0]==200:
                            break
                    except OSError:
                        pass
                    time.sleep(.05)
                else:
                    self.fail("API did not start")
                spec={"profile":self.profile,"plugin_id":"quant","version":"1.0.0","skill":"research",
                      "allowed_tools":["quant_metrics"],"goal":"Calculate synthetic fixture",
                      "context":{"kind":"prices","payload":[100,110]},"max_calls":1}
                status,task=req("POST","/v1/tasks",requester,spec,"process-1")
                self.assertEqual(status,202)
                path="/v1/tasks/"+task["id"]
                cmd=[sys.executable,"-m","harness_service","worker",*storage_flags,"--token-file",str(worker),"--once"]
                workers=[subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]
                try:
                    results=[]
                    for process in workers:
                        stdout,stderr=process.communicate(timeout=15)
                        self.assertEqual(process.returncode,0,stderr)
                        results.append(json.loads(stdout)["processed"])
                    self.assertEqual(sorted(results),[False,True])
                finally:
                    for process in workers:
                        if process.poll() is None:
                            process.kill()
                            process.communicate()
                status,pending=req("GET",path+"/pending",reviewer)
                self.assertEqual(status,200)
                self.assertEqual(req("POST",path+"/review",reviewer,{"call_id":pending["call_id"],
                    "binding":pending["binding"],"approve":True})[0],202)
                subprocess.run(cmd,check=True,timeout=15,capture_output=True)
                status,done=req("GET",path,requester)
                self.assertEqual((status,done["status"],done["queue"],done["calls_used"]),(200,"succeeded","done",1))
            finally:
                api.terminate()
                try:
                    out,err=api.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    api.kill()
                    out,err=api.communicate()
                self.assertNotIn(requester,out+err)
                self.assertNotIn(reviewer,out+err)


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresServiceProcessTest(unittest.TestCase):
    profile="leased"
    test_bootstrap_http_and_worker_restart=ServiceProcessTest.test_bootstrap_http_and_worker_restart

    def storage_flags(self,directory,home):
        from uuid import uuid4
        import psycopg
        from psycopg import sql
        dsn=os.environ["HARNESS_TEST_POSTGRES_DSN"]
        schema="qh_process_"+uuid4().hex
        dsn_file=directory/"connection.txt"
        dsn_file.write_text(dsn,encoding="utf-8")
        dsn_file.chmod(0o600)
        def cleanup():
            with psycopg.connect(dsn,autocommit=True) as db:
                db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        self.addCleanup(cleanup)
        flags=["--postgres-dsn-file",str(dsn_file),"--postgres-schema",schema]
        return flags,flags
