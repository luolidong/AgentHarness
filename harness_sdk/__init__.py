"""SDK for trusted, installed, domain-neutral Harness plugin packages."""
from importlib import import_module
import json
from pathlib import Path
import re
import tempfile

from harness_core import ControlPlane, PluginRegistry
from harness_core.actions import ActionSpec, ActionAdapter
from harness_core.contracts import (API_VERSION, Field, PluginSpec, SkillSpec, SubagentSpec,
    ToolSpec, encode, MAX_RESULT_BYTES, _name, _version)

__all__ = ["API_VERSION","Field","PluginSpec","SkillSpec","SubagentSpec","ToolSpec","ActionSpec","ActionAdapter",
           "load_skill","describe","load_plugin","verify_fixture","scaffold"]


def load_skill(path, *, name, version):
    if isinstance(path,(str,Path)):
        path=Path(path)
    with path.open("rb") as f:
        raw=f.read(32001)
    if len(raw)>32000:
        raise ValueError("skill file exceeds limit")
    return SkillSpec(name,version,raw.decode("utf-8"))


def read_json(path, maximum=262144):
    def pairs(items):
        result={}
        for key,value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key]=value
        return result
    def invalid(_):
        raise ValueError("nonfinite JSON value")
    with Path(path).open("rb") as f:
        raw=f.read(maximum+1)
    if len(raw)>maximum:
        raise ValueError("SDK JSON exceeds limit")
    return json.loads(raw.decode("utf-8"),object_pairs_hook=pairs,parse_constant=invalid)


def _factory_ref(ref):
    if not isinstance(ref,str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*",ref):
        raise ValueError("factory must be an installed module:callable")
    return ref.split(":")


def from_factory(ref):
    module,name=_factory_ref(ref)
    factory=getattr(import_module(module),name)
    if not callable(factory):
        raise ValueError("plugin factory must be callable")
    plugin=factory()
    if not isinstance(plugin,PluginSpec):
        raise ValueError("factory must return PluginSpec")
    return plugin


def describe(plugin, factory):
    _factory_ref(factory)
    if not isinstance(plugin,PluginSpec):
        raise ValueError("PluginSpec required")
    return {"version":1,"plugin_id":plugin.plugin_id,"plugin_version":plugin.version,
            "api_version":plugin.api_version,"factory":factory,"manifest_hash":plugin.manifest_hash}


def _validate_manifest(manifest):
    if (not isinstance(manifest,dict) or set(manifest)!={"version","plugin_id","plugin_version",
        "api_version","factory","manifest_hash"} or type(manifest["version"]) is not int or manifest["version"]!=1):
        raise ValueError("invalid plugin manifest")
    if manifest["api_version"]!=API_VERSION:
        raise ValueError("unsupported plugin API version")
    _name(manifest["plugin_id"])
    _version(manifest["plugin_version"])
    digest=manifest["manifest_hash"]
    if not isinstance(digest,str) or not re.fullmatch("[0-9a-f]{64}",digest):
        raise ValueError("invalid manifest hash")
    _factory_ref(manifest["factory"])
    return manifest


def load_plugin(path):
    manifest=_validate_manifest(read_json(path,65536))
    plugin=from_factory(manifest["factory"])
    if describe(plugin,manifest["factory"])!=manifest:
        raise ValueError("plugin manifest mismatch")
    return plugin


def verify_fixture(plugin, fixture):
    """Exercise real managed authorization, rejection, approval and replay offline."""
    if (not isinstance(fixture,dict) or set(fixture)!={"version","cases"}
        or type(fixture["version"]) is not int or fixture["version"]!=1
        or not isinstance(fixture["cases"],list) or not 1<=len(fixture["cases"])<=32):
        raise ValueError("invalid fixture")
    names=set()
    for case in fixture["cases"]:
        if not isinstance(case,dict) or set(case)!={"skill","context","tool","arguments","expected"}:
            raise ValueError("invalid fixture case")
        tool=plugin.tool(case["tool"])
        if tool is None or plugin.skill(case["skill"]) is None:
            raise ValueError("unknown fixture capability")
        tool.validate_arguments(case["arguments"])
        encode(case["expected"],MAX_RESULT_BYTES)
        names.add(tool.name)
    if names!={t.name for t in plugin.tools}:
        raise ValueError("fixture must cover every tool")

    def denied(fn):
        try:
            fn()
        except PermissionError:
            return
        raise ValueError("unapproved execution was not rejected")

    registry=PluginRegistry()
    registry.register(plugin)
    with tempfile.TemporaryDirectory() as tmp:
        plane=ControlPlane(registry,Path(tmp)/"contract.sqlite")
        plane.provision_tenant("fixture",max_calls=1,max_active_tasks=2)
        sessions={role:plane.session(plane.issue_principal("fixture",role,role,
            grants={(plugin.plugin_id,plugin.version):sorted(names)}))
            for role in ("requester","worker","reviewer","auditor")}
        request,worker,review=(sessions[r] for r in ("requester","worker","reviewer"))
        for case in fixture["cases"]:
            for approved in (False,True):
                task=request.create_task(plugin_id=plugin.plugin_id,version=plugin.version,
                    skill=case["skill"],context=case["context"],goal="Verify plugin contract",
                    allowed_tools=[case["tool"]],max_calls=1,worker="worker",reviewer="reviewer")
                worker.claim(task.id,"created")
                worker.context_summary(task)
                call=worker.prepare_call(task.id,"fixture-call",case["tool"],case["arguments"])
                def execute():
                    return worker.execute(task.id,call.call_id,case["tool"],case["arguments"])
                denied(execute)
                review.record_decision(call,approve=approved)
                if not approved:
                    denied(execute)
                    if request.get_task(task.id).calls_used!=0:
                        raise ValueError("rejected call consumed budget")
                    worker.finish(task.id,"failed")
                    request.cancel_task(task.id)
                else:
                    expected=encode(case["expected"],MAX_RESULT_BYTES)
                    result=execute()
                    worker.model_result(task.id,case["tool"],result)
                    if encode(result,MAX_RESULT_BYTES)!=expected or encode(execute(),MAX_RESULT_BYTES)!=expected:
                        raise ValueError("fixture result mismatch")
                    if request.get_task(task.id).calls_used!=1:
                        raise ValueError("fixture replay consumed extra budget")
                    worker.finish(task.id,"succeeded")
    return {"plugin_id":plugin.plugin_id,"tools_checked":len(names),
            "approved_calls":len(fixture["cases"]),"rejected_calls":0}


def scaffold(root, plugin_id):
    """Generate a separately installable minimal offline plugin, never overwrite."""
    _name(plugin_id)
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    package=plugin_id.replace("-","_")+"_plugin"
    tool=plugin_id.replace("-","_")+"_inspect"
    skill="Inspect the authorized snapshot only. Do not modify records.\n"
    target=root/package
    (target/"skills/inspect").mkdir(parents=True)
    (target/"skills/inspect/SKILL.md").write_text(skill,encoding="utf-8")
    description="Inspect an authorized snapshot"
    tool_description="Return a fixed offline result"
    source=f'''from importlib.resources import files
from harness_sdk import PluginSpec, ToolSpec, load_skill

def plugin():
    return PluginSpec({plugin_id!r}, "1.0.0", {description!r},
        tools=(ToolSpec({tool!r}, {tool_description!r}, lambda ctx, args: {{"ok": True}}),),
        skills=(load_skill(files(__package__).joinpath("skills/inspect/SKILL.md"),
            name="inspect",version="1.0.0"),))
'''
    (target/"__init__.py").write_text(source,encoding="utf-8")
    spec=PluginSpec(plugin_id,"1.0.0",description,tools=(ToolSpec(tool,tool_description,lambda c,a:{"ok":True}),),
        skills=(SkillSpec("inspect","1.0.0",skill),))
    path=root/"manifest.json"
    path.write_text(json.dumps(describe(spec,package+":plugin"),indent=2)+"\n",encoding="utf-8")
    (root/"fixture.json").write_text(json.dumps({"version":1,"cases":[{"skill":"inspect","context":{},
        "tool":tool,"arguments":{},"expected":{"ok":True}}]},indent=2)+"\n",encoding="utf-8")
    (root/"pyproject.toml").write_text(f'''[build-system]
requires = ["setuptools>=64"]
build-backend = "setuptools.build_meta"

[project]
name = "{plugin_id}-harness-plugin"
version = "1.0.0"
requires-python = ">=3.11"
dependencies = ["quant-harness>=1.0.0rc1,<2.0"]

[tool.setuptools.package-data]
"{package}" = ["skills/*/SKILL.md"]
''',encoding="utf-8")
    return path
