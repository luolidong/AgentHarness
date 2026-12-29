"""Fail-closed, offline release-candidate evidence collector for the source tree.

Package profile validates the built wheel in a clean venv. Full profile also
requires a disposable PostgreSQL cluster and every optional test dependency.
No profile certifies production readiness.
"""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from email.parser import BytesParser

ROOT=Path(__file__).resolve().parents[1]
PACKAGES=("harness_core","harness_plugins","harness_sdk","harness_service","quant_harness")


def test_result(output,code,*,require_no_skips):
    """Parse unittest's terminal summary, not progress lines or a zero exit alone."""
    match=re.search(r"(?m)^Ran (\d+) tests? in [0-9.]+s\s*\n\s*OK(?: \(skipped=(\d+)\))?\s*\Z",output)
    if not match:
        return {"tests":0,"skipped":0,"passed":False}
    total=int(match.group(1));skipped=int(match.group(2) or 0)
    return {"tests":total,"skipped":skipped,"passed":code==0 and total>skipped and (not require_no_skips or skipped==0)}


def require(condition):
    if not condition:
        raise RuntimeError("release check failed")


def clean_env():
    env=dict(os.environ)
    for key in ("PYTHONPATH","PYTHONHOME","HARNESS_TEST_POSTGRES_DSN"):
        env.pop(key,None)
    env.update(PIP_NO_INDEX="1",PIP_DISABLE_PIP_VERSION_CHECK="1",PYTHONDONTWRITEBYTECODE="1")
    return env


def run(argv,*,cwd,env,timeout=120):
    return subprocess.run([str(x) for x in argv],cwd=cwd,env=env,capture_output=True,
                          text=True,encoding="utf-8",errors="replace",timeout=timeout)


def checked(argv,**kwargs):
    result=run(argv,**kwargs)
    require(result.returncode==0)
    return result.stdout


def stage_source(dest):
    """Build from a clean allowlisted copy, never from stale build/egg-info."""
    digest=hashlib.sha256()
    dest.mkdir()
    files=[ROOT/"pyproject.toml",ROOT/"README.md"]
    for package in PACKAGES:
        files.extend(p for p in (ROOT/package).rglob("*") if p.is_file()
                     and "__pycache__" not in p.parts and p.suffix in {".py",".json",".md"})
    for src in sorted(files):
        require(not src.is_symlink() and src.resolve().is_relative_to(ROOT))
        rel=src.relative_to(ROOT)
        data=src.read_bytes()
        target=dest/rel
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(data)
        digest.update(rel.as_posix().encode()+b"\0"+hashlib.sha256(data).digest())
    return digest.hexdigest()


def inspect_wheel(wheel,version):
    with zipfile.ZipFile(wheel) as z:
        names=z.namelist()
        require(len(names)==len(set(names)))
        dist=[n for n in names if n.endswith(".dist-info/METADATA")]
        require(len(dist)==1)
        meta=BytesParser().parsebytes(z.read(dist[0]))
        require(meta["Name"]=="quant-harness" and meta["Version"]==version)
        # The default install must not pull the optional LLM or database stack.
        require(all("extra ==" in dep for dep in meta.get_all("Requires-Dist",[])))
        required={"harness_core/actions.py","harness_service/__main__.py","harness_sdk/__main__.py",
                  "harness_plugins/knowledge/manifest.json","harness_plugins/knowledge/fixture.json",
                  "harness_plugins/knowledge/skills/inspect/SKILL.md","quant_harness/__main__.py"}
        require(required<=set(names))
        for name in names:
            path=PurePosixPath(name)
            require(not path.is_absolute() and ".." not in path.parts and "\\" not in name)
            root=path.parts[0]
            require(root in PACKAGES or root==dist[0].split("/")[0])
            require(not any(p.startswith(".env") or p.endswith((".token",".dsn",".db",".sqlite",".pyc"))
                            for p in path.parts))
    return len(names)


def installed_smoke(wheel,version,work):
    env=clean_env()
    venv=work/"install-venv"
    checked([sys.executable,"-m","venv",venv],cwd=work,env=env)
    bins=venv/("Scripts" if os.name=="nt" else "bin")
    py=bins/("python.exe" if os.name=="nt" else "python")
    cli=lambda name: bins/(name+(".exe" if os.name=="nt" else ""))
    checked([py,"-I","-m","pip","install","--no-index","--no-deps",wheel],cwd=work,env=env)
    checked([py,"-I","-m","pip","check"],cwd=work,env=env)
    info=json.loads(checked([py,"-I","-c",
        "import importlib.metadata as m,json,harness_core,harness_plugins.knowledge as k;"
        "from pathlib import Path;print(json.dumps({'version':m.version('quant-harness'),"
        "'core':harness_core.__file__,'knowledge':str(Path(k.__file__).parent)}))"],cwd=work,env=env))
    require(info["version"]==version and Path(info["core"]).resolve().is_relative_to(venv.resolve()))
    knowledge=Path(info["knowledge"])
    require(knowledge.resolve().is_relative_to(venv.resolve()))
    checked([cli("harness-sdk"),"check",knowledge/"manifest.json","--fixture",knowledge/"fixture.json"],cwd=work,env=env)
    quant=json.loads(checked([py,"-I","-m","quant_harness"],cwd=work,env=env))
    require(quant["mode"]=="research_only")
    home=work/"service"
    service=cli("harness-service")
    checked([service,"bootstrap","--data-dir",home],cwd=work,env=env)
    db=home/"db"/"harness.sqlite"
    worker=home/"credentials"/"worker.token"
    ready_file=work/"api-ready.json"
    with ready_file.open("wb") as out, subprocess.Popen([str(service),"serve","--db",str(db),"--port","0"],
            cwd=work,env=env,stdout=out,stderr=subprocess.DEVNULL) as api:
        try:
            deadline=time.monotonic()+20
            while True:
                require(api.poll() is None and time.monotonic()<deadline)
                try:
                    port=json.loads(ready_file.read_text())["port"]
                    break
                except (ValueError,KeyError):
                    time.sleep(.05)
            def call(method,path,role=None,body=None,key=None,expected=(200,202)):
                headers={}
                if role:
                    headers["Authorization"]="Bearer "+(home/"credentials"/(role+".token")).read_text().strip()
                if key: headers["Idempotency-Key"]=key
                if body is not None: headers["Content-Type"]="application/json"
                conn=http.client.HTTPConnection("127.0.0.1",port,timeout=5)
                try:
                    conn.request(method,path,json.dumps(body) if body is not None else None,headers)
                    res=conn.getresponse();payload=json.loads(res.read())
                    require(res.status in expected)
                    return payload
                finally:
                    conn.close()
            require(call("GET","/readyz")["status"]=="ok")
            call("GET","/v1/actions","auditor",expected=(404,))
            for approve in (True,False):
                spec={"profile":"leased","plugin_id":"support","version":"1.0.0","skill":"triage",
                    "allowed_tools":["support_counts"],"goal":"Offline package smoke",
                    "context":{"tickets":[{"id":"T1","category":"login","status":"open"}]},"max_calls":1}
                task=call("POST","/v1/tasks","requester",spec,str(approve))
                path="/v1/tasks/"+task["id"]
                require(json.loads(checked([service,"worker","--db",db,"--token-file",worker,"--once"],cwd=work,env=env))["processed"])
                pending=call("GET",path+"/pending","reviewer")
                call("POST",path+"/review","reviewer",{"call_id":pending["call_id"],"binding":pending["binding"],"approve":approve})
                require(json.loads(checked([service,"worker","--db",db,"--token-file",worker,"--once"],cwd=work,env=env))["processed"])
                done=call("GET",path,"requester")
                require(done["status"]=="succeeded" and done["queue"]=="done" and done["calls_used"]==int(approve))
        finally:
            api.terminate()
            try: api.wait(timeout=5)
            except subprocess.TimeoutExpired: api.kill();api.wait(timeout=5)


def execute(profile,*,build_python,dsn_file=None,pg_bin_dir=None,artifacts_dir=None):
    version=tomllib.loads((ROOT/"pyproject.toml").read_text())["project"]["version"]
    report={"version":version,"profile":profile,"production_ready":False,"gate_passed":False,
            "full_candidate_gate_passed":False,"steps":{}}
    steps=report["steps"]
    current="package"
    try:
        with tempfile.TemporaryDirectory(prefix="qh-release-") as tmp:
            work=Path(tmp)
            stage=work/"source";dist=work/"dist";dist.mkdir()
            source_hash=stage_source(stage)
            checked([build_python,"-m","pip","wheel","--no-index","--no-deps","--no-build-isolation","--wheel-dir",dist,stage],
                    cwd=work,env=clean_env())
            wheels=list(dist.glob("*.whl"));require(len(wheels)==1);wheel=wheels[0]
            members=inspect_wheel(wheel,version)
            installed_smoke(wheel,version,work)
            steps[current]={"passed":True,"wheel":wheel.name,"sha256":hashlib.sha256(wheel.read_bytes()).hexdigest(),
                            "package_source_sha256":source_hash,"wheel_members":members,"installed_http_tasks":2,
                            "knowledge_sdk_fixture":True,"default_action_disabled":True}
            if artifacts_dir is not None:
                shutil.copyfile(wheel,artifacts_dir/wheel.name)
            if profile=="full":
                current="full_tests"
                require(dsn_file is not None)
                with dsn_file.open("rb") as f: raw=f.read(16385)
                require(1<=len(raw)<=16384)
                dsn=raw.decode().strip();require(bool(dsn))
                env=clean_env();env["HARNESS_TEST_POSTGRES_DSN"]=dsn
                result=run([sys.executable,"-m","unittest","discover","-s","tests","-v"],cwd=ROOT,env=env,timeout=900)
                steps[current]=test_result(result.stderr,result.returncode,require_no_skips=True)
                require(steps[current]["passed"])
                for backend in ("sqlite","postgresql"):
                    current=backend+"_cluster"
                    flags=["--postgres-dsn-file",str(dsn_file),"--confirmed-test-cluster"] if backend=="postgresql" else []
                    result=json.loads(checked([sys.executable,"-m","examples.cluster_acceptance",
                        "--rounds","5","--batch","24","--max-p95-ms","60000","--min-tasks-per-second","1",*flags],
                        cwd=ROOT,env=clean_env(),timeout=300))
                    require(result["gate_passed"] and result["completed"]==120)
                    steps[current]={"passed":True,"completed":result["completed"],"tasks_per_second":result["tasks_per_second"],
                                    "p95_ms":result["task_latency_ms"]["p95"],"recovered_claims":result["recovered_claims"]}
                    current=backend+"_backup_restore"
                    if backend=="postgresql" and pg_bin_dir: flags += ["--pg-bin-dir",str(pg_bin_dir)]
                    result=json.loads(checked([sys.executable,"-m","examples.recovery_drill",*flags],cwd=ROOT,env=clean_env(),timeout=300))
                    require(result["restored_tasks"]==2 and result["exact_bindings"] and result["quota_preserved"])
                    steps[current]={"passed":True,"restored_tasks":result["restored_tasks"]}
                current="action_restore"
                result=json.loads(checked([sys.executable,"-c","import json;from examples.recovery_drill import action_restore_drill;print(json.dumps(action_restore_drill()))"],
                                           cwd=ROOT,env=clean_env()))
                require(result["external_effects"]==result["recovered_actions"]==result["blocked_replays"]==1)
                steps[current]={"passed":True,**result}
                report["full_candidate_gate_passed"]=True
        report["gate_passed"]=True
    except Exception:
        # Never include command output, credentials, file paths or raw exceptions.
        steps.setdefault(current,{})["passed"]=False
        report["failed_step"]=current
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile",choices=("package","full"),required=True)
    parser.add_argument("--build-python",type=Path,default=Path(sys.executable))
    parser.add_argument("--postgres-dsn-file",type=Path)
    parser.add_argument("--confirmed-test-cluster",action="store_true")
    parser.add_argument("--pg-bin-dir",type=Path)
    parser.add_argument("--artifacts-dir",type=Path)
    args=parser.parse_args(argv)
    if args.profile=="full":
        if not args.postgres_dsn_file or not args.confirmed_test_cluster:
            parser.error("full gate requires an explicit disposable test cluster")
    elif args.postgres_dsn_file or args.confirmed_test_cluster or args.pg_bin_dir:
        parser.error("PostgreSQL options require full profile")
    output=args.artifacts_dir
    if output:
        try:
            output.mkdir(mode=0o700,parents=True,exist_ok=False)
        except OSError:
            parser.error("artifact directory must be new")
    report=execute(args.profile,build_python=args.build_python.absolute(),
                   dsn_file=args.postgres_dsn_file.resolve() if args.postgres_dsn_file else None,
                   pg_bin_dir=args.pg_bin_dir.resolve() if args.pg_bin_dir else None,artifacts_dir=output)
    payload=json.dumps(report,indent=2,allow_nan=False)
    if output:
        (output/"release-evidence.json").write_text(payload+"\n")
    print(payload)
    return 0 if report["gate_passed"] else 1


if __name__=="__main__":
    raise SystemExit(main())
