"""Trusted signed pure-Python plugin artifacts, executed out of process.

A signature authorizes code provenance, not safety. Linux resource limits,
closed descriptors and a minimal environment are defense in depth, not an
OS filesystem/network/UID sandbox. Optional restricted mode adds Linux
namespace isolation and seccomp; it still requires trusted signed code.
"""
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import zipfile

from harness_core.contracts import (Field, PluginSpec, SkillSpec, SubagentSpec, ToolSpec,
    encode, MAX_CONTEXT_BYTES, MAX_RESULT_BYTES, MAX_SUMMARY_BYTES)
from harness_sdk import _validate_manifest, read_json

MAX_ARCHIVE=8*1024*1024
MAX_UNPACKED=16*1024*1024
MAX_WIRE=MAX_RESULT_BYTES+65536
_ED25519_PREFIX=bytes.fromhex("302a300506032b6570032100")


@dataclass(frozen=True)
class ExecutionLimits:
    wall_seconds: int=5
    cpu_seconds: int=2
    memory_mb: int=256
    sandbox: str="process"

    def __post_init__(self):
        if self.sandbox not in ("process","restricted"):
            raise ValueError("invalid plugin sandbox mode")
        for value,lo,hi in ((self.wall_seconds,1,30),(self.cpu_seconds,1,10),(self.memory_mb,64,1024)):
            if type(value) is not int or not lo<=value<=hi:
                raise ValueError("invalid plugin execution limit")


def _read(path,limit):
    with Path(path).open("rb") as f:
        raw=f.read(limit+1)
    if len(raw)>limit or not raw:
        raise ValueError("invalid bounded artifact file")
    return raw


def _archive(raw,manifest):
    root=manifest["plugin_id"].replace("-","_")+"_plugin"
    module=manifest["factory"].split(":")[0]
    if module!=root and not module.startswith(root+"."):
        raise ValueError("signed plugins require a dedicated package namespace")
    module_path=module.replace(".","/")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            seen=set()
            total=0
            entries=z.infolist()
            if not 1<=len(entries)<=256:
                raise ValueError("invalid artifact entry count")
            for item in entries:
                name=item.filename
                parts=PurePosixPath(name).parts
                mode=(item.external_attr>>16)&0o170000
                if (not parts or parts[0]!=root or name!=str(PurePosixPath(name))
                    or any(p in (".","..") for p in parts) or "\\" in name or name in seen
                    or item.is_dir() or mode not in (0,stat.S_IFREG)
                    or item.flag_bits&1 or not re.fullmatch(r"[A-Za-z0-9_./-]+",name)
                    or not name.endswith((".py",".md",".json"))
                    or "__pycache__" in parts):
                    raise ValueError("invalid artifact entry")
                seen.add(name)
                total+=item.file_size
                if total>MAX_UNPACKED:
                    raise ValueError("artifact expanded size exceeds limit")
                # Read every entry to verify CRC and central/local header consistency.
                with z.open(item) as f:
                    if len(f.read(item.file_size+1))!=item.file_size:
                        raise ValueError("invalid artifact entry size")
            if root+"/__init__.py" not in seen or not ({module_path+".py",module_path+"/__init__.py"} & seen):
                raise ValueError("factory package missing")
    except (zipfile.BadZipFile,NotImplementedError,RuntimeError,EOFError) as exc:
        raise ValueError("invalid artifact archive") from None


def _openssl(arguments):
    binary=shutil.which("openssl")
    if binary is None:
        raise ValueError("OpenSSL 3 with Ed25519 is required")
    try:
        result=subprocess.run([binary,*arguments],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,env={"PATH":os.defpath,"LANG":"C"},timeout=10,check=False)
    except (OSError,subprocess.TimeoutExpired):
        raise ValueError("artifact signature operation failed") from None
    if result.returncode:
        raise ValueError("artifact signature operation failed")
    return result.stdout


def _public_der(key, *, private=False):
    data=_openssl(["pkey",*([] if private else ["-pubin"]),"-in",str(key),"-pubout","-outform","DER"])
    if len(data)!=44 or not data.startswith(_ED25519_PREFIX):
        raise ValueError("Ed25519 key required")
    return data


def pack_bundle(package_dir, manifest_path, archive):
    """Build a bounded reproducible ZIP of a standalone pure-Python package."""
    manifest=_validate_manifest(read_json(manifest_path,65536))
    package=Path(package_dir)
    expected=manifest["plugin_id"].replace("-","_")+"_plugin"
    if package.name!=expected or not package.is_dir() or package.is_symlink():
        raise ValueError("dedicated plugin package directory required")
    stream=io.BytesIO()
    count=0
    total=0
    with zipfile.ZipFile(stream,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for path in sorted(package.rglob("*")):
            rel=path.relative_to(package.parent)
            if "__pycache__" in rel.parts:
                continue
            if path.is_symlink():
                raise ValueError("symlink in plugin package")
            if path.is_dir():
                continue
            if not path.is_file() or path.suffix not in (".py",".md",".json"):
                raise ValueError("unsupported plugin package file")
            count+=1
            raw=_read(path,MAX_UNPACKED) if path.stat().st_size else b""
            total+=len(raw)
            if count>256 or total>MAX_UNPACKED:
                raise ValueError("plugin package exceeds limit")
            entry=zipfile.ZipInfo(rel.as_posix())
            entry.compress_type=zipfile.ZIP_DEFLATED
            entry.external_attr=0o100644<<16
            z.writestr(entry,raw)
    raw=stream.getvalue()
    if len(raw)>MAX_ARCHIVE:
        raise ValueError("artifact exceeds limit")
    _archive(raw,manifest)
    with Path(archive).open("xb") as f:
        f.write(raw)


def sign_bundle(archive, manifest_path, private_key, descriptor, signature):
    """Offline signer; private key remains with publisher, never in a deployment."""
    manifest=_validate_manifest(read_json(manifest_path,65536))
    raw=_read(archive,MAX_ARCHIVE)
    _archive(raw,manifest)
    document=encode({"version":1,"artifact_sha256":hashlib.sha256(raw).hexdigest(),"manifest":manifest},65536).encode()
    if Path(descriptor).exists() or Path(signature).exists() or Path(descriptor).resolve()==Path(signature).resolve():
        raise FileExistsError("signature outputs must be new distinct paths")
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        key=root/"key.pem"
        key.write_bytes(_read(private_key,16384));key.chmod(0o600)
        _public_der(key,private=True)
        payload=root/"descriptor";payload.write_bytes(document)
        signed=_openssl(["pkeyutl","-sign","-rawin","-inkey",str(key),"-in",str(payload)])
    if len(signed)!=64:
        raise ValueError("invalid Ed25519 signature")
    with Path(descriptor).open("xb") as f:
        f.write(document)
    try:
        with Path(signature).open("xb") as f:
            f.write(signed)
    except OSError:
        Path(descriptor).unlink()
        raise


class _Executor:
    def __init__(self,raw,manifest,limits):
        if sys.platform!="linux":
            raise ValueError("signed process execution requires Linux")
        self.raw=raw
        self.manifest=manifest
        self.limits=limits

    def invoke(self,operation, data, maximum):
        request={"manifest":self.manifest,"operation":operation,"data":data,
                 "limits":{"cpu_seconds":self.limits.cpu_seconds,"memory_mb":self.limits.memory_mb}}
        wire=encode(request,MAX_WIRE).encode()
        runner=Path(__file__).with_name("_signed_runner.py").resolve()
        with tempfile.TemporaryDirectory(prefix="qh-plugin-") as tmp:
            root=Path(tmp)
            artifact=root/"artifact.zip";artifact.write_bytes(self.raw)
            input_file=root/"request";input_file.write_bytes(wire)
            output=root/"result"
            with input_file.open("rb") as inp, output.open("wb") as out, tempfile.TemporaryFile() as filter_file:
                argv=[sys.executable,"-I","-S","-B",str(runner),str(artifact)]
                pass_fds=()
                if self.limits.sandbox=="restricted":
                    from harness_sdk._restricted import command,export_filter
                    export_filter(filter_file.fileno())
                    argv=command(root,artifact,filter_file.fileno())
                    pass_fds=(filter_file.fileno(),)
                try:
                    proc=subprocess.Popen(argv,
                        cwd=root,env={"PATH":os.defpath,"LANG":"C","HOME":str(root),"TMPDIR":str(root)},
                        stdin=inp,stdout=out,stderr=subprocess.DEVNULL,close_fds=True,pass_fds=pass_fds,start_new_session=True)
                except OSError:
                    raise RuntimeError("isolated plugin launch failed") from None
                try:
                    code=proc.wait(timeout=self.limits.wall_seconds)
                except subprocess.TimeoutExpired:
                    raise RuntimeError("isolated plugin deadline exceeded") from None
                finally:
                    # Kill residual processes in the private process group.
                    try:
                        os.killpg(proc.pid,signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
            if code!=0:
                raise RuntimeError("isolated plugin execution failed")
            try:
                value=read_json(output,maximum)
                return json.loads(encode(value,maximum))
            except (ValueError,OSError,RecursionError):
                raise RuntimeError("invalid isolated plugin response") from None


def load_signed_plugin(archive,descriptor,signature,public_key, *, limits=ExecutionLimits()):
    """Verify exact artifact bytes before any plugin factory runs; retain snapshot."""
    if not isinstance(limits,ExecutionLimits):
        raise ValueError("execution limits required")
    if sys.platform!="linux":
        raise ValueError("signed process execution requires Linux")
    raw=_read(archive,MAX_ARCHIVE)
    doc=_read(descriptor,65536)
    sig=_read(signature,64)
    if len(sig)!=64:
        raise ValueError("invalid Ed25519 signature")
    # Snapshot trust inputs before invoking external verifier; no reopen of
    # mutable deployment paths between verification and execution.
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        key=root/"public.pem";key.write_bytes(_read(public_key,16384))
        der=root/"public.der";der.write_bytes(_public_der(key))
        payload=root/"descriptor";payload.write_bytes(doc)
        s=root/"signature";s.write_bytes(sig)
        _openssl(["pkeyutl","-verify","-rawin","-pubin","-keyform","DER","-inkey",str(der),
                  "-in",str(payload),"-sigfile",str(s)])
        value=read_json(payload,65536)
    if not isinstance(value,dict) or set(value)!={"version","artifact_sha256","manifest"} or type(value["version"]) is not int or value["version"]!=1:
        raise ValueError("invalid signed descriptor")
    digest=hashlib.sha256(raw).hexdigest()
    if value["artifact_sha256"]!=digest:
        raise ValueError("artifact digest mismatch")
    manifest=_validate_manifest(value["manifest"])
    _archive(raw,manifest)
    executor=_Executor(raw,manifest,limits)
    metadata=executor.invoke("describe",{},MAX_CONTEXT_BYTES)
    def handler(name):
        return lambda ctx,args:executor.invoke("tool",{"name":name,"context":ctx,"arguments":args},MAX_RESULT_BYTES)
    def summarize(name):
        return lambda result:executor.invoke("summarize",{"name":name,"result":result},MAX_SUMMARY_BYTES)
    try:
        tools=tuple(ToolSpec(t["name"],t["description"],handler(t["name"]),
            fields=tuple(Field(**f) for f in t["fields"]),effect=t["effect"],summarize=summarize(t["name"]))
            for t in metadata["tools"])
        plugin=PluginSpec(metadata["plugin_id"],metadata["version"],metadata["description"],
            tools=tools,skills=tuple(SkillSpec(**s) for s in metadata["skills"]),
            subagents=tuple(SubagentSpec(**s) for s in metadata["subagents"]),
            instructions=metadata["instructions"],api_version=metadata["api_version"],
            validate_context=lambda ctx:executor.invoke("validate",ctx,MAX_CONTEXT_BYTES),
            summarize_context=lambda ctx:executor.invoke("context_summary",ctx,MAX_SUMMARY_BYTES))
    except (ValueError,TypeError,KeyError):
        raise ValueError("invalid signed plugin metadata") from None
    from harness_sdk import describe
    if describe(plugin,manifest["factory"])!=manifest:
        raise ValueError("signed plugin manifest mismatch")
    from dataclasses import replace
    # Bind both ZIP bytes and the signed factory reference/contract to tasks.
    pin=encode(value,65536).encode()
    if limits.sandbox=="restricted":
        # Persist the execution security profile in the existing artifact hash;
        # a later Host cannot silently reopen the same version as process-only.
        pin=b"agentharness-restricted-v1\x00"+pin
    return replace(plugin,artifact_hash=hashlib.sha256(pin).hexdigest())
