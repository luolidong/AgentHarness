"""Plugin SDK contract, independent scaffold and managed lifecycle."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness_core import ControlPlane, PluginRegistry
from harness_service.config import load_deployment
from harness_service.queue import RelationalTaskQueue
from harness_service.worker import Worker
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest


class PluginSDKTest(unittest.TestCase):
    def test_scaffold_is_independent_and_contract_check_runs_real_approval(self):
        from harness_sdk import scaffold, load_plugin, verify_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"sample"
            manifest=scaffold(root,"inventory")
            self.assertTrue((root/"inventory_plugin/skills/inspect/SKILL.md").is_file())
            # A separately launched interpreter imports the generated package
            # through a Host-owned PYTHONPATH, not a core code branch.
            env={**os.environ,"PYTHONPATH":os.pathsep.join((str(root),str(Path.cwd())))}
            done=subprocess.run([sys.executable,"-m","harness_sdk","check",str(manifest),
                "--fixture",str(root/"fixture.json")],env=env,capture_output=True,text=True,timeout=20,check=True)
            result=json.loads(done.stdout)
            self.assertEqual((result["plugin_id"],result["tools_checked"],result["approved_calls"],
                              result["rejected_calls"]),("inventory",1,1,0))
            with self.assertRaises(FileExistsError):
                scaffold(root,"inventory")

    def test_manifest_version_and_digest_mismatch_fail_closed(self):
        from harness_sdk import load_plugin
        source=Path("harness_plugins/knowledge/manifest.json")
        original=json.loads(source.read_text())
        self.assertEqual(load_plugin(source).plugin_id,"knowledge")
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.json"
            # Reject API mismatch BEFORE importing a non-existing module.
            path.write_text(json.dumps({**original,"api_version":"99","factory":"not_installed:factory"}))
            with self.assertRaisesRegex(ValueError,"API"):
                load_plugin(path)
            for change in ({"manifest_hash":"0"*64},{"plugin_version":"9.9.9"},{"plugin_id":"other"}):
                path.write_text(json.dumps({**original,**change}))
                with self.assertRaises(ValueError):
                    load_plugin(path)
            path.write_text('{"version":1,"version":1}')
            with self.assertRaises(ValueError):
                load_plugin(path)

    def test_knowledge_manifest_config_executes_without_quant_import(self):
        script="""
import sys,tempfile
from pathlib import Path
from harness_service.config import load_deployment
from harness_service.worker import Worker
d=load_deployment('examples/deployment.knowledge.json')
with tempfile.TemporaryDirectory() as tmp:
    p,q,c=d.open(Path(tmp)/'db.sqlite')
    t=d.provision(p)
    s={'profile':'knowledge-leased','plugin_id':'knowledge','version':'1.0.0',
       'skill':'inspect','goal':'Count documents','context':{'documents':[{'id':'D1','category':'policy'}]},
       'allowed_tools':['knowledge_counts'],'max_calls':1}
    job=q.submit(t['knowledge-org.author'],'a',s)
    w=Worker(q,t['knowledge-org.executor'],c)
    assert w.run_once()
    review=q.pending(t['knowledge-org.approver'],job['id'])
    q.review(t['knowledge-org.approver'],job['id'],review['call_id'],review['binding'],True)
    assert w.run_once()
    assert q.get(t['knowledge-org.author'],job['id'])['status']=='succeeded'
    assert q.result(t['knowledge-org.author'],job['id'],review['call_id'])['total']==1
assert not any(m=='quant_harness' or m.startswith('quant_harness.') or m=='harness_plugins.quant' for m in sys.modules)
"""
        subprocess.run([sys.executable,"-c",script],check=True,timeout=30,capture_output=True)

    def test_skill_file_bounds_and_fixture_expected_result_mismatch(self):
        from harness_sdk import load_skill, load_plugin, verify_fixture
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/"SKILL.md"
            f.write_text("x"*8001)
            with self.assertRaises(ValueError):
                load_skill(f,name="inspect",version="1.0.0")
        p=load_plugin("harness_plugins/knowledge/manifest.json")
        fixture=json.loads(Path("harness_plugins/knowledge/fixture.json").read_text())
        self.assertEqual(verify_fixture(p,fixture)["tools_checked"],2)
        fixture["cases"][0]["expected"]={"total":999}
        with self.assertRaises(ValueError):
            verify_fixture(p,fixture)


class LifecycleContracts:
    setUp=LeaseContracts.setUp
    task=LeaseContracts.task
    reopened=LeaseContracts.reopened
    catalog=LeaseContracts.catalog

    def test_drain_blocks_new_tasks_but_allows_existing_approval_and_replay(self):
        task=self.task()
        tid=task["id"]
        runner=Worker(self.queue,self.tokens["worker"],self.catalog())
        self.assertTrue(runner.run_once())
        self.plane.set_plugin_state("support","1.0.0","draining")
        reopened=self.reopened()
        self.assertEqual(reopened.plane.plugin_inventory()[0]["state"],"draining")
        with self.assertRaises(PermissionError):
            reopened.submit(self.tokens["requester"],"new",self.spec)
        self.assertEqual(reopened.submit(self.tokens["requester"],"key",self.spec)["id"],tid)
        with self.assertRaises(ValueError):
            reopened.plane.set_plugin_state("support","1.0.0","disabled")
        p=reopened.pending(self.tokens["reviewer"],tid)
        reopened.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],True)
        self.assertTrue(runner.run_once())
        self.assertEqual(reopened.get(self.tokens["requester"],tid)["status"],"succeeded")
        reopened.plane.set_plugin_state("support","1.0.0","disabled")
        with self.assertRaises(PermissionError):
            self.task("denied")
        self.assertEqual(self.reopened().plane.plugin_inventory()[0]["state"],"disabled")
        self.assertEqual(reopened.get(self.tokens["requester"],tid)["calls_used"],1)
        self.plane.set_plugin_state("support","1.0.0","enabled")
        self.assertIsNotNone(self.task("enabled"))

    def test_state_is_host_only_and_versions_are_immutable(self):
        def attempt(db,p):
            with self.assertRaises(PermissionError):
                self.plane.set_plugin_state("support","1.0.0","draining")
        self.plane.session(self.tokens["auditor"])._op("test",attempt)
        self.assertEqual(self.plane.plugin_inventory()[0]["state"],"enabled")
        for state in ("unknown",None):
            with self.assertRaises(ValueError):
                self.plane.set_plugin_state("support","1.0.0",state)
        original=self.registry
        changed=PluginRegistry()
        changed.register(replace(original.resolve("support","1.0.0"),instructions="Changed same version"))
        self.registry=changed
        try:
            with self.assertRaisesRegex(ValueError,"manifest"):
                self.open_plane()
        finally:
            self.registry=original

    def test_exact_version_admission_is_independent(self):
        self.plane.set_plugin_state("support","1.0.0","disabled")
        second=replace(self.registry.resolve("support","1.0.0"),version="2.0.0")
        self.registry.register(second)
        plane=self.open_plane()
        states={(p["plugin_id"],p["version"]):p["state"] for p in plane.plugin_inventory()}
        self.assertEqual(states[("support","1.0.0")],"disabled")
        self.assertEqual(states[("support","2.0.0")],"enabled")
        with self.assertRaises(PermissionError):
            self.task("old")

    def test_v4_offline_upgrade_preserves_parked_approval(self):
        tid=self.task()["id"]
        Worker(self.queue,self.tokens["worker"],self.catalog()).run_once()
        p=self.queue.pending(self.tokens["reviewer"],tid)
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE control_plugin_versions")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=4))")
            db.execute("INSERT INTO control_mode VALUES(4)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        q=RelationalTaskQueue(self.open_plane(upgrade=True),[self.profile])
        self.assertEqual(q.pending(self.tokens["reviewer"],tid),p)
        q.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],True)
        self.assertTrue(Worker(q,self.tokens["worker"],self.catalog()).run_once())
        self.assertEqual(q.get(self.tokens["requester"],tid)["status"],"succeeded")


class SQLiteLifecycleTest(LifecycleContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresLifecycleTest(LifecycleContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane


del SQLiteLeaseTest,PostgresLeaseTest
