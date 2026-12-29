"""Enterprise IAM, scoped management and secret references."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest

def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

@unittest.skipUnless(shutil.which("openssl"),"requires OpenSSL Ed25519")
class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.key=self.root/"key";self.pub=self.root/"pub"
        subprocess.run(["openssl","genpkey","-algorithm","ED25519","-out",str(self.key)],check=True,capture_output=True)
        subprocess.run(["openssl","pkey","-in",str(self.key),"-pubout","-out",str(self.pub)],check=True,capture_output=True)

    def token(self, **overrides):
        claims={"iss":"https://id.example.test","sub":"alice","aud":"qh-api","iat":int(time.time()),"exp":int(time.time())+120,**overrides}
        header={"typ":"at+jwt","alg":"EdDSA","kid":"test"}
        signed=b64(json.dumps(header).encode())+"."+b64(json.dumps(claims).encode())
        msg=self.root/"message";msg.write_bytes(signed.encode())
        sig=subprocess.check_output(["openssl","pkeyutl","-sign","-rawin","-inkey",str(self.key),"-in",str(msg)])
        return signed+"."+b64(sig)

    def test_verified_identity_mapping_revocation_and_wrong_claims(self):
        from harness_service.identity import AccessTokenVerifier
        from harness_core import ControlPlane, PluginRegistry
        from harness_plugins.support import support_plugin
        verifier=AccessTokenVerifier("https://id.example.test","qh-api",{"test":self.pub})
        reg=PluginRegistry();reg.register(support_plugin())
        plane=ControlPlane(reg,self.root/"db",identity_verifier=verifier)
        plane.provision_tenant("a")
        legacy=plane.issue_principal("a","audit","auditor",grants={("support","1.0.0"):["support_counts"]})
        plane.bind_external_identity("a","audit","alice")
        token=self.token(role="worker",tenant="other")
        self.assertEqual(plane.session(token).admin_overview()["tenant"],"a")
        with self.assertRaises(PermissionError):
            plane.session(legacy).admin_overview()
        for bad in (self.token(aud="other"),self.token(iss="https://wrong.test"),self.token(sub="bob"),
                    self.token(exp=int(time.time())-1),self.token(nbf=int(time.time())+100),
                    token[:-4]+"AAAA"):
            with self.assertRaises(PermissionError):
                plane.session(bad).admin_overview()
        plane.revoke_principal("a","audit")
        with self.assertRaises(PermissionError):
            plane.session(token).admin_overview()

    def test_strict_config_bootstrap_external_no_local_token(self):
        from harness_service.config import load_deployment
        doc=json.loads(Path("examples/deployment.support.json").read_text())
        doc["identity_provider"]={"issuer":"https://id.example.test","audience":"qh-api","keys":{"test":str(self.pub)}}
        doc["principals"][-1]["external_subject"]="alice"
        path=self.root/"config.json";path.write_text(json.dumps(doc))
        dep=load_deployment(path);plane,queue,_=dep.open(self.root/"service")
        tokens=dep.provision(plane)
        self.assertNotIn("other-org.audits",tokens)
        self.assertEqual(queue.session(self.token()).admin_overview()["tenant"],"other-org")

class AdminContracts:
    setUp=LeaseContracts.setUp
    task=LeaseContracts.task
    reopened=LeaseContracts.reopened
    catalog=LeaseContracts.catalog

    def test_admin_acl_and_cursor(self):
        task=self.task()
        auditor=self.plane.session(self.tokens["auditor"])
        view=auditor.admin_overview()
        self.assertEqual(view["tenant"],"alpha")
        self.assertNotIn("token_hash",json.dumps(view))
        page=auditor.audit_page(after=0,limit=2)
        self.assertEqual(len(page["events"]),2)
        next_page=auditor.audit_page(after=page["next_cursor"],limit=100)
        self.assertTrue(all(row["sequence"]>page["next_cursor"] for row in next_page["events"]))
        self.assertNotIn("arguments",json.dumps(next_page))
        for role in ("requester","worker","reviewer"):
            with self.assertRaises(PermissionError):
                self.plane.session(self.tokens[role]).admin_overview()
            with self.assertRaises(PermissionError):
                self.plane.session(self.tokens[role]).audit_page()
        with self.assertRaises(ValueError):
            auditor.audit_page(after=-1)
        self.plane.provision_tenant("foreign")
        foreign=self.plane.issue_principal("foreign","audit","auditor",grants={("support","1.0.0"):["support_counts"]})
        self.assertNotIn(task["id"],json.dumps(self.plane.session(foreign).audit_page()))

    def test_admin_http_console_and_audit_cursor(self):
        from harness_service.http import make_server
        from threading import Thread
        from urllib.request import Request,urlopen
        from urllib.error import HTTPError
        with make_server(self.queue,port=0) as server:
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                root=f"http://127.0.0.1:{server.server_port}"
                with urlopen(root+"/admin") as response:
                    self.assertIn("Content-Security-Policy",response.headers)
                    self.assertIn("Harness",response.read().decode())
                def get(path,role):
                    with urlopen(Request(root+path,headers={"Authorization":"Bearer "+self.tokens[role]})) as response:
                        return json.load(response)
                self.assertEqual(get("/v1/admin/overview","auditor")["tenant"],"alpha")
                page=get("/v1/admin/audit/0","auditor")
                self.assertIn("next_cursor",page)
                with self.assertRaises(HTTPError) as err:
                    get("/v1/admin/overview","requester")
                self.assertEqual(err.exception.code,403)
            finally:
                server.shutdown();thread.join()

    def test_v5_offline_upgrade(self):
        task=self.task()
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE control_external_identities")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=5))")
            db.execute("INSERT INTO control_mode VALUES(5)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        plane=self.open_plane(upgrade=True)
        self.assertEqual(plane.session(self.tokens["requester"]).get_task(task["id"]).status,"created")
        self.assertTrue(plane.session(self.tokens["auditor"]).admin_overview())

class SQLiteAdminTest(AdminContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane

@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL")
class PostgresAdminTest(AdminContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane

del SQLiteLeaseTest,PostgresLeaseTest

class SecretTest(unittest.TestCase):
    def test_named_ref_resolves_without_value_in_config(self):
        from harness_service.http_model import resolve_route_config
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/"key").write_text("fake-test-only")
            doc={"version":1,"secrets":{"llm":"key"},"routes":{"r":{"endpoint":"https://example.test/v1","model":"m","api_key_ref":"llm"}}}
            result=resolve_route_config(doc,root,"r")
            self.assertEqual(result["api_key_file"],root/"key")
            self.assertNotIn("fake-test-only",str(result))
            doc["routes"]["r"]["api_key_ref"]="unknown"
            with self.assertRaises(ValueError):resolve_route_config(doc,root,"r")
