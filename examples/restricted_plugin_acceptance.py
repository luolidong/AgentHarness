"""Real Linux restricted signed plugin acceptance using only synthetic fixtures."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from harness_core import ControlPlane, PluginRegistry
from harness_core.contracts import PluginSpec, SkillSpec, ToolSpec
from harness_sdk import describe
from harness_sdk.signed import ExecutionLimits, load_signed_plugin, sign_bundle


def acceptance():
    with tempfile.TemporaryDirectory(prefix="ah-restricted-") as tmp:
        root=Path(tmp)
        marker=root/"host-marker"; marker.write_text("synthetic")
        key,pub=root/"key.pem",root/"pub.pem"
        subprocess.run(["openssl","genpkey","-algorithm","ED25519","-out",str(key)],
                       check=True,capture_output=True,timeout=10)
        subprocess.run(["openssl","pkey","-in",str(key),"-pubout","-out",str(pub)],
                       check=True,capture_output=True,timeout=10)
        spec=PluginSpec("probe","1.0.0","Probe",tools=(ToolSpec("probe_read","Probe",lambda c,a:{}),),
                        skills=(SkillSpec("inspect","1.0.0","Inspect."),))
        manifest=root/"manifest.json";manifest.write_text(json.dumps(describe(spec,"probe_plugin:plugin")))
        # The fixture attempts reads/writes only on its own temporary marker;
        # sockets are created, never connected to any address.
        source=f'''import os, socket
from pathlib import Path
from harness_sdk import PluginSpec, SkillSpec, ToolSpec
def blocked(fn):
    try:
        value=fn()
        if hasattr(value,"close"): value.close()
        return False
    except OSError:
        return True
def probe(context,args):
    marker=Path({str(marker)!r})
    def spawn():
        pid=os.fork()
        if pid==0: os._exit(0)
        os.waitpid(pid,0)
    return {{"host_file_hidden":blocked(marker.read_text),
             "host_write_denied":blocked(lambda: marker.write_text("changed")),
             "tcp_socket_denied":blocked(lambda: socket.socket(socket.AF_INET,socket.SOCK_STREAM)),
             "unix_socket_denied":blocked(lambda: socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)),
             "fork_denied":blocked(spawn), "root_write_denied":blocked(lambda:Path("/fixture").write_text("x")), "proc_hidden":not Path("/proc/self/status").exists(),
             "own_temp_writable":Path("/tmp/fixture").write_text("ok")==2}}
def plugin():
    return PluginSpec("probe","1.0.0","Probe",tools=(ToolSpec("probe_read","Probe",probe),),
                      skills=(SkillSpec("inspect","1.0.0","Inspect."),))
'''
        archive=root/"probe.zip";descriptor=root/"descriptor.json";signature=root/"signature.bin"
        with zipfile.ZipFile(archive,"w") as z:z.writestr("probe_plugin/__init__.py",source)
        sign_bundle(archive,manifest,key,descriptor,signature)
        def load(mode):
            return load_signed_plugin(archive,descriptor,signature,pub,limits=ExecutionLimits(sandbox=mode))
        plugin=load("restricted")
        registry=PluginRegistry();registry.register(plugin)
        database=root/"db.sqlite";plane=ControlPlane(registry,database)
        plane.provision_tenant("team")
        sessions={r:plane.session(plane.issue_principal("team",r,r,grants={("probe","1.0.0"):["probe_read"]}))
                  for r in ("requester","worker","reviewer")}
        task=sessions["requester"].create_task(plugin_id="probe",version="1.0.0",skill="inspect",goal="Probe",
              context={},allowed_tools=["probe_read"],max_calls=1,worker="worker",reviewer="reviewer")
        worker=sessions["worker"];worker.claim(task.id,"created")
        request=worker.prepare_call(task.id,"probe","probe_read",{})
        sessions["reviewer"].record_decision(request,approve=True)
        result=worker.execute(task.id,"probe","probe_read",{})
        if len(result)!=8 or not all(value is True for value in result.values()) or marker.read_text()!="synthetic":
            raise RuntimeError("restricted invariant failed")
        legacy=load("process")  # factory only; never invoke its probe
        weaker=PluginRegistry();weaker.register(legacy)
        try:ControlPlane(weaker,database)
        except ValueError as exc:
            if "manifest" not in str(exc):raise
        else:raise RuntimeError("security profile downgrade not rejected")
        return {**result,"durable_approved_calls":sessions["requester"].get_task(task.id).calls_used,
                "downgrade_rejected":True,"gate_passed":True}


if __name__=="__main__":
    try:
        print(json.dumps(acceptance(),indent=2))
    except Exception:
        print("Restricted plugin acceptance failed; verify Linux isolation prerequisites.",file=sys.stderr)
        raise SystemExit(1)
