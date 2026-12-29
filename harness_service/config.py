"""Trusted, versioned deployment manifest.

Only a deployment operator may provide this local file. Python factories
execute trusted installed code; API clients never select import paths.
"""
from dataclasses import dataclass
from importlib import import_module
import json
from pathlib import Path
import re

from harness_core import ControlPlane, PluginRegistry
from harness_core.control import _id, _bounded_int, ROLES
from harness_core.execution import RunPolicy
from harness_core.fencing import LeasePolicy
from harness_service.queue import ServiceProfile, RelationalTaskQueue
from harness_service.worker import AdapterCatalog


def _keys(obj, required, optional=frozenset()):
    if not isinstance(obj, dict) or not required <= set(obj) <= required | optional:
        raise ValueError("invalid deployment fields")
    return obj


def _pairs(pairs):
    result = {}
    for key,value in pairs:
        if key in result:
            raise ValueError("duplicate deployment key")
        result[key]=value
    return result


def _factory(ref):
    if not isinstance(ref,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*",ref):
        raise ValueError("factory requires installed module:callable")
    module,name=ref.split(":")
    value=getattr(import_module(module),name)
    if not callable(value):
        raise ValueError("factory is not callable")
    return value


def _list(value, limit=100):
    if not isinstance(value,list) or not 1 <= len(value) <= limit:
        raise ValueError("invalid deployment collection")
    return value


@dataclass(frozen=True)
class Deployment:
    registry: PluginRegistry
    catalog: AdapterCatalog
    profiles: tuple
    tenants: tuple
    principals: tuple
    identity_verifier: object = None
    action_specs: tuple = ()
    action_policies: tuple = ()

    def open(self, db=None, *, backend=None, initialize=None, upgrade=False):
        plane=ControlPlane(self.registry,db,backend=backend,initialize=initialize,upgrade=upgrade,identity_verifier=self.identity_verifier)
        queue=RelationalTaskQueue(plane,self.profiles)
        if self.action_specs:
            from harness_core.actions import ActionService
            queue.actions=ActionService(plane,self.action_specs)
        return plane,queue,self.catalog

    def configure_actions(self,plane):
        from harness_core.actions import ActionService
        service=ActionService(plane,self.action_specs)
        with plane._store._tx(require_exclusive=True):
            for policy in self.action_policies:
                service.configure(
                    policy["tenant"],policy["action_key"],**{k:v for k,v in policy.items() if k not in ("tenant","action_key")})


    def provision(self,plane):
        tokens={}
        # Bootstrap atomically; publishing raw tokens is a separate trusted
        # host operation and they never enter the config or database.
        with plane._store._tx():
            for tenant in self.tenants:
                plane.provision_tenant(**tenant)
            for principal in self.principals:
                fields=dict(principal)
                external=fields.pop("external_subject",None)
                token=plane.issue_principal(**fields)
                if external is not None:
                    plane.bind_external_identity(fields["tenant"],fields["actor"],external)
                else:
                    tokens[fields["tenant"]+"."+fields["actor"]]=token
            self.configure_actions(plane)
        return tokens


def load_deployment(path):
    with Path(path).open("rb") as f:
        raw=f.read(262145)
    if len(raw)>262144:
        raise ValueError("deployment exceeds size limit")
    def invalid_constant(_):
        raise ValueError("nonfinite deployment value")
    doc=json.loads(raw.decode("utf-8"),object_pairs_hook=_pairs,parse_constant=invalid_constant)
    _keys(doc,{"version","plugins","routes","profiles","tenants","principals"},{"require_signed_plugins","require_restricted_plugins","identity_provider","actions"})
    if type(doc["version"]) is not int or doc["version"]!=1:
        raise ValueError("unsupported deployment version")
    verifier=None
    if "identity_provider" in doc:
        from harness_service.identity import AccessTokenVerifier
        idp=_keys(doc["identity_provider"],{"issuer","audience","keys"})
        if not isinstance(idp["keys"],dict) or any(not isinstance(v,str) or not v for v in idp["keys"].values()):
            raise ValueError("identity public key paths required")
        verifier=AccessTokenVerifier(idp["issuer"],idp["audience"],{k:Path(path).parent/v for k,v in idp["keys"].items()})
    registry=PluginRegistry()
    refs=_list(doc["plugins"])
    strict=doc.get("require_signed_plugins",False)
    if type(strict) is not bool:
        raise ValueError("require_signed_plugins must be boolean")
    restricted=doc.get("require_restricted_plugins",False)
    if type(restricted) is not bool or restricted and not strict:
        raise ValueError("restricted plugins require signed-only deployment")
    if restricted:
        for ref in refs:
            if (not isinstance(ref,dict) or set(ref)!={"signed_bundle"}
                    or not isinstance(ref["signed_bundle"],dict)
                    or not isinstance(ref["signed_bundle"].get("limits"),dict)
                    or ref["signed_bundle"]["limits"].get("sandbox")!="restricted"):
                raise ValueError("restricted plugin execution required")
    if strict and "actions" in doc:
        raise ValueError("signed-only deploy cannot load trusted local action factories")
    if strict and any(not isinstance(ref,dict) or set(ref)!={"signed_bundle"} for ref in refs):
        raise ValueError("signed plugins required")
    for ref in refs:
        if isinstance(ref,dict) and set(ref)=={"signed_bundle"}:
            from harness_sdk.signed import ExecutionLimits,load_signed_plugin
            bundle=_keys(ref["signed_bundle"],{"archive","descriptor","signature","public_key"},{"limits"})
            paths=[]
            for key in ("archive","descriptor","signature","public_key"):
                if not isinstance(bundle[key],str) or not bundle[key]:
                    raise ValueError("signed bundle path required")
                paths.append(Path(path).parent/bundle[key])
            limits=bundle.get("limits",{})
            _keys(limits,set(),{"wall_seconds","cpu_seconds","memory_mb","sandbox"})
            registry.register(load_signed_plugin(*paths,limits=ExecutionLimits(**limits)))
        elif isinstance(ref,dict):
            from harness_sdk import load_plugin
            value=_keys(ref,{"manifest"})["manifest"]
            if not isinstance(value,str) or not value:
                raise ValueError("manifest path required")
            registry.register(load_plugin(Path(path).parent/value))
        else:
            registry.register(_factory(ref)())
    catalog=AdapterCatalog()
    routes=set()
    for value in _list(doc["routes"]):
        r=_keys(value,{"route","adapter","factory"})
        # Validate names with the same policy contract as actual tasks.
        policy=RunPolicy(route=r["route"],adapter=r["adapter"])
        catalog.register(policy.route,policy.adapter,_factory(r["factory"]))
        routes.add((policy.route,policy.adapter))
    tenants=[]
    tenant_names=set()
    for value in _list(doc["tenants"]):
        t=_keys(value,{"tenant","max_calls","max_active_tasks"})
        name=_id(t["tenant"])
        _bounded_int(t["max_calls"],0,100)
        _bounded_int(t["max_active_tasks"],1,10000)
        if name in tenant_names:
            raise ValueError("duplicate tenant")
        tenant_names.add(name)
        tenants.append(dict(t))
    principals=[]
    roles={}
    for value in _list(doc["principals"],1000):
        p=_keys(value,{"tenant","actor","role","grants"},{"ttl_seconds","external_subject"})
        tenant,actor=_id(p["tenant"]),_id(p["actor"])
        role=p["role"]
        if tenant not in tenant_names or actor=="host" or role not in ROLES or (tenant,actor) in roles:
            raise ValueError("invalid/duplicate deployment principal")
        roles[tenant,actor]=role
        ttl=p.get("ttl_seconds",7*86400)
        _bounded_int(ttl,1,30*86400)
        grants={}
        for value in _list(p["grants"]):
            g=_keys(value,{"plugin_id","version","tools"})
            key=(g["plugin_id"],g["version"])
            plugin=registry.resolve(*key)
            tools=g["tools"]
            if not isinstance(tools,list) or any(type(t) is not str or plugin.tool(t) is None for t in tools) or key in grants:
                raise ValueError("invalid grant")
            grants[key]=tools
        principal=dict(tenant=tenant,actor=actor,role=role,grants=grants,ttl_seconds=ttl)
        if "external_subject" in p:
            from harness_service.identity import subject
            if verifier is None or role=="worker":
                raise ValueError("external identity requires provider and human role")
            principal["external_subject"]=subject(p["external_subject"])
        principals.append(principal)
    profiles=[]
    names=set()
    for value in _list(doc["profiles"]):
        p=_keys(value,{"name","policy","worker","reviewer","tenants"},{"lease"})
        if not isinstance(p["policy"],dict) or not isinstance(p["tenants"],list):
            raise ValueError("invalid profile")
        policy=RunPolicy(**p["policy"])
        lease=None
        if p.get("lease") is not None:
            value=_keys(p["lease"],{"seconds"},{"max_recoveries"})
            lease=LeasePolicy(**value)
        profile=ServiceProfile(p["name"],policy,p["worker"],p["reviewer"],tuple(p["tenants"]),lease=lease)
        if profile.name in names or (policy.route,policy.adapter) not in routes:
            raise ValueError("duplicate profile or unavailable route")
        for tenant in profile.tenants:
            if roles.get((tenant,profile.worker))!="worker" or roles.get((tenant,profile.reviewer))!="reviewer":
                raise ValueError("profile requires assigned worker and reviewer identities")
        names.add(profile.name)
        profiles.append(profile)
    specs=[];policies=[]
    if "actions" in doc:
        from harness_core.actions import ActionSpec
        action_doc=_keys(doc["actions"],{"factories","policies"})
        keys=set()
        for ref in _list(action_doc["factories"]):
            f=_keys(ref,{"factory","config"})
            if not isinstance(f["config"],dict):
                raise ValueError("action factory requires Host configuration object")
            from harness_core.contracts import encode
            config=json.loads(encode(f["config"],16384))
            built=_factory(f["factory"])(config)
            if not isinstance(built,(list,tuple)) or not 1<=len(built)<=32:
                raise ValueError("action factory must return bounded ActionSpec sequence")
            for spec in built:
                if not isinstance(spec,ActionSpec) or spec.key in keys:
                    raise ValueError("invalid/duplicate action spec")
                specs.append(spec);keys.add(spec.key)
        if len(specs)>100: raise ValueError("action catalog too large")
        seen=set()
        for value in _list(action_doc["policies"],1000):
            p=_keys(value,{"tenant","action_key","requester","reviewer","worker"},{"max_open","lease_seconds"})
            if (p["tenant"] not in tenant_names or p["action_key"] not in keys
                or (p["tenant"],p["action_key"]) in seen):
                raise ValueError("invalid action policy")
            for role in ("requester","reviewer","worker"):
                if roles.get((p["tenant"],p[role]))!=role:
                    raise ValueError("action requires assigned participant roles")
            _bounded_int(p.get("max_open",20),1,1000);_bounded_int(p.get("lease_seconds",60),3,3600)
            seen.add((p["tenant"],p["action_key"]));policies.append(dict(p))
    return Deployment(registry,catalog,tuple(profiles),tuple(tenants),tuple(principals),verifier,tuple(specs),tuple(policies))
