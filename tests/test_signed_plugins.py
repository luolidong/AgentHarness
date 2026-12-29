"""Signed bundles, bounded child process and atomic version rollback."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from harness_core import ControlPlane, PluginRegistry
from harness_core.contracts import PluginSpec, SkillSpec, ToolSpec
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest


@unittest.skipUnless(sys.platform=="linux" and shutil.which("openssl"),"requires Linux and OpenSSL Ed25519")
class SignedPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.key=self.root/"private.pem"
        self.pub=self.root/"public.pem"
        subprocess.run(["openssl","genpkey","-algorithm","ED25519","-out",str(self.key)],check=True,capture_output=True)
        subprocess.run(["openssl","pkey","-in",str(self.key),"-pubout","-out",str(self.pub)],check=True,capture_output=True)
        self.archive=self.root/"artifact.zip"
        self.manifest=self.root/"manifest.json"
        self.desc=self.root/"descriptor.json"
        self.signature=self.root/"signature.bin"

    def artifact(self, extra="", body='return {"ok": True}', version="1.0.0"):
        from harness_sdk import describe
        spec=PluginSpec("sample",version,"Sample",tools=(ToolSpec("sample_read","Read",lambda c,a:{}),),
                        skills=(SkillSpec("inspect","1.0.0","Inspect."),))
        self.manifest.write_text(json.dumps(describe(spec,"sample_plugin:plugin")))
        source=f'''import os, time
from harness_sdk import PluginSpec, SkillSpec, ToolSpec
{extra}
def read(context, args):
    {body}
def plugin():
    return PluginSpec("sample",{version!r},"Sample",tools=(ToolSpec("sample_read","Read",read),),
        skills=(SkillSpec("inspect","1.0.0","Inspect."),))
'''
        with zipfile.ZipFile(self.archive,"w") as z:
            z.writestr("sample_plugin/__init__.py",source)

    def sign(self):
        from harness_sdk.signed import sign_bundle
        sign_bundle(self.archive,self.manifest,self.key,self.desc,self.signature)

    def load(self, **limits):
        from harness_sdk.signed import load_signed_plugin, ExecutionLimits
        return load_signed_plugin(self.archive,self.desc,self.signature,self.pub,limits=ExecutionLimits(**limits))

    def test_signed_child_without_host_environment_and_immutable_snapshot(self):
        self.artifact(extra="assert not os.environ.get('HOST_TEST_SECRET')",
            body='return {"pid":os.getpid(),"secret":os.environ.get("HOST_TEST_SECRET")}')
        self.sign()
        with patch.dict(os.environ,{"HOST_TEST_SECRET":"private"}):
            plugin=self.load()
            self.assertNotIn("sample_plugin",sys.modules)
            self.archive.write_bytes(b"changed after verification")
            result=plugin.tool("sample_read").handler({}, {})
        self.assertNotEqual(result["pid"],os.getpid())
        self.assertIsNone(result["secret"])
        self.assertIsNotNone(plugin.artifact_hash)
        self.assertNotIn("sample_plugin",sys.modules)
        with self.assertRaises(ValueError):
            self.load()

    def test_restricted_mode_fails_closed_when_launcher_missing(self):
        self.artifact();self.sign()
        with patch("harness_sdk._restricted.command",side_effect=RuntimeError("launcher unavailable")):
            with self.assertRaises(RuntimeError):
                self.load(sandbox="restricted")

    def test_invalid_sandbox_mode_rejected(self):
        from harness_sdk.signed import ExecutionLimits
        for invalid in ("auto",True,None):
            with self.assertRaises(ValueError):
                ExecutionLimits(sandbox=invalid)

    def test_signature_tamper_wrong_key_and_invalid_archive(self):
        self.artifact();self.sign()
        data=self.signature.read_bytes()
        self.signature.write_bytes(bytes([data[0]^1])+data[1:])
        with self.assertRaises(ValueError):
            self.load()
        self.signature.write_bytes(data)
        other=self.root/"other.pem"
        subprocess.run(["openssl","genpkey","-algorithm","ED25519","-out",str(other)],check=True,capture_output=True)
        subprocess.run(["openssl","pkey","-in",str(other),"-pubout","-out",str(self.pub)],check=True,capture_output=True)
        with self.assertRaises(ValueError):
            self.load()
        self.desc.unlink();self.signature.unlink()
        with zipfile.ZipFile(self.archive,"a") as z:
            z.writestr("../escape.py","pass")
        with self.assertRaises(ValueError):
            self.sign()

    def test_timeout_and_failed_call_are_bounded_and_durably_charged(self):
        self.artifact(body='time.sleep(10); return {"ok":True}')
        self.sign(); plugin=self.load(wall_seconds=1)
        registry=PluginRegistry();registry.register(plugin)
        plane=ControlPlane(registry,self.root/"db.sqlite")
        plane.provision_tenant("team")
        sessions={r:plane.session(plane.issue_principal("team",r,r,grants={("sample","1.0.0"):["sample_read"]}))
                  for r in ("requester","worker","reviewer")}
        task=sessions["requester"].create_task(plugin_id="sample",version="1.0.0",skill="inspect",goal="Check",
            context={},allowed_tools=["sample_read"],max_calls=1,worker="worker",reviewer="reviewer")
        w=sessions["worker"];w.claim(task.id,"created")
        request=w.prepare_call(task.id,"call","sample_read",{})
        sessions["reviewer"].record_decision(request,approve=True)
        before=time.monotonic()
        with self.assertRaisesRegex(RuntimeError,"tool execution failed"):
            w.execute(task.id,"call","sample_read",{})
        self.assertLess(time.monotonic()-before,4)
        self.assertEqual(sessions["requester"].get_task(task.id).calls_used,1)
        with self.assertRaises(RuntimeError):
            w.execute(task.id,"call","sample_read",{})
        self.assertEqual(sessions["requester"].get_task(task.id).calls_used,1)

    def test_memory_crash_and_oversize_output_rejected(self):
        self.artifact(body='return {"x":"x"*(32*1024*1024)}')
        self.sign(); plugin=self.load(memory_mb=128)
        with self.assertRaises(RuntimeError):
            plugin.tool("sample_read").handler({}, {})
        self.desc.unlink();self.signature.unlink()
        self.artifact(body='os._exit(9)')
        self.sign();plugin=self.load()
        with self.assertRaises(RuntimeError):
            plugin.tool("sample_read").handler({}, {})

    def test_resource_limits_apply_to_cpu_and_memory(self):
        self.artifact(body='bytearray(512*1024*1024); return {"ok":True}')
        self.sign(); plugin=self.load(memory_mb=96)
        with self.assertRaises(RuntimeError):
            plugin.tool("sample_read").handler({}, {})
        self.signature.unlink();self.desc.unlink()
        self.artifact(body='while True: pass')
        self.sign();plugin=self.load(cpu_seconds=1,wall_seconds=5)
        before=time.monotonic()
        with self.assertRaisesRegex(RuntimeError,"execution failed"):
            plugin.tool("sample_read").handler({}, {})
        self.assertLess(time.monotonic()-before,4)

    def test_cli_pack_sign_check_fixture(self):
        from harness_sdk import scaffold
        source=self.root/"scaffold"
        manifest=scaffold(source,"inventory")
        def cli(*args):
            return subprocess.run([sys.executable,"-m","harness_sdk",*map(str,args)],check=True,
                                  capture_output=True,text=True,timeout=20)
        cli("pack",source/"inventory_plugin",manifest,self.archive)
        cli("sign",self.archive,manifest,self.key,self.desc,self.signature)
        result=cli("check-signed",self.archive,self.desc,self.signature,self.pub,
                   "--fixture",source/"fixture.json")
        self.assertEqual(json.loads(result.stdout)["approved_calls"],1)
        self.assertFalse(any(p.suffix==".pem" for p in source.rglob("*")))

    def test_signed_artifact_identity_pins_code_only_changes(self):
        self.artifact();self.sign();first=self.load()
        reg=PluginRegistry();reg.register(first);db=self.root/"pin.sqlite"
        ControlPlane(reg,db)
        self.desc.unlink();self.signature.unlink()
        self.artifact(body='return {"ok":False}');self.sign();second=self.load()
        self.assertNotEqual(first.manifest_hash,second.manifest_hash)
        reg=PluginRegistry();reg.register(second)
        with self.assertRaisesRegex(ValueError,"manifest"):
            ControlPlane(reg,db)

    def test_signed_descriptor_binds_factory_even_with_same_archive(self):
        self.artifact(extra="def other(): return plugin()")
        self.sign();first=self.load()
        self.desc.unlink();self.signature.unlink()
        manifest=json.loads(self.manifest.read_text())
        manifest["factory"]="sample_plugin:other"
        self.manifest.write_text(json.dumps(manifest))
        self.sign();second=self.load()
        self.assertNotEqual(first.manifest_hash,second.manifest_hash)

    def test_restricted_deployment_requires_every_bundle_before_loading(self):
        from harness_service.config import load_deployment
        config=json.loads(Path("examples/deployment.support.json").read_text())
        config["require_restricted_plugins"]=True
        path=self.root/"deployment.json"
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError,"signed-only"):
            load_deployment(path)
        config["require_signed_plugins"]=True
        config["plugins"]=[
            {"signed_bundle":{"archive":"one","descriptor":"one","signature":"one",
                              "public_key":"one","limits":{"sandbox":"restricted"}}},
            {"signed_bundle":{"archive":"two","descriptor":"two","signature":"two",
                              "public_key":"two"}}]
        path.write_text(json.dumps(config))
        with patch("harness_sdk.signed.load_signed_plugin") as load:
            with self.assertRaisesRegex(ValueError,"restricted"):
                load_deployment(path)
            load.assert_not_called()

    def test_strict_deployment_refuses_unsigned_before_import(self):
        from harness_service.config import load_deployment
        config=json.loads(Path("examples/deployment.support.json").read_text())
        config["require_signed_plugins"]=True
        config["plugins"]=["nonexistent:factory"]
        path=self.root/"deployment.json";path.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError,"signed"):
            load_deployment(path)
        self.artifact();self.sign()
        config["plugins"]=[{"signed_bundle":{"archive":self.archive.name,"descriptor":self.desc.name,
              "signature":self.signature.name,"public_key":self.pub.name}}]
        for principal in config["principals"]:
            principal["grants"]=[{"plugin_id":"sample","version":"1.0.0","tools":["sample_read"]}]
        path.write_text(json.dumps(config))
        d=load_deployment(path)
        self.assertEqual(d.registry.resolve("sample","1.0.0").tool("sample_read").handler({},{}),{"ok":True})
        from harness_service.worker import Worker
        plane,queue,catalog=d.open(self.root/"service.sqlite")
        tokens=d.provision(plane)
        spec={"profile":"tickets-leased","plugin_id":"sample","version":"1.0.0","skill":"inspect",
              "goal":"Inspect","context":{},"allowed_tools":["sample_read"],"max_calls":1}
        job=queue.submit(tokens["other-org.author"],"case",spec)
        runner=Worker(queue,tokens["other-org.executor"],catalog)
        self.assertTrue(runner.run_once())
        review=queue.pending(tokens["other-org.approver"],job["id"])
        queue.review(tokens["other-org.approver"],job["id"],review["call_id"],review["binding"],True)
        self.assertTrue(runner.run_once())
        self.assertEqual(queue.get(tokens["other-org.author"],job["id"])["status"],"succeeded")
        self.assertEqual(queue.result(tokens["other-org.author"],job["id"],review["call_id"]),{"ok":True})


class RollbackContracts:
    setUp=LeaseContracts.setUp
    task=LeaseContracts.task
    reopened=LeaseContracts.reopened
    catalog=LeaseContracts.catalog

    def test_atomic_rollback_keeps_old_tasks_and_pins_versions(self):
        task=self.task()
        self.registry.register(replace(self.registry.resolve("support","1.0.0"),version="2.0.0"))
        plane=self.open_plane()
        plane.set_plugin_state("support","2.0.0","draining")
        with self.assertRaises(ValueError):
            plane.rollback_plugin("support","1.0.0","1.0.0")
        plane.rollback_plugin("support","1.0.0","2.0.0")
        states={p["version"]:p["state"] for p in plane.plugin_inventory()}
        self.assertEqual(states,{"1.0.0":"draining","2.0.0":"enabled"})
        reopened=self.reopened()
        self.assertEqual(reopened.get(self.tokens["requester"],task["id"])["status"],"created")
        with self.assertRaises(PermissionError):
            reopened.submit(self.tokens["requester"],"new",self.spec)
        def attempt(db,p):
            with self.assertRaises(PermissionError):
                plane.rollback_plugin("support","2.0.0","1.0.0")
        plane.session(self.tokens["auditor"])._op("test",attempt)
        plane.rollback_plugin("support","2.0.0","1.0.0")
        self.assertIsNotNone(reopened.submit(self.tokens["requester"],"again",self.spec))


class SQLiteRollbackTest(RollbackContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL DSN")
class PostgresRollbackTest(RollbackContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane


del SQLiteLeaseTest,PostgresLeaseTest
