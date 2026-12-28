"""Explicit reference composition root. Core/queue know nothing about plugins.

The demo route is deterministic, offline, and only calls an allowed tool
that requires no arguments. Other host deployments register their own models,
profiles, identities, and business plugins instead of this composition root.
"""
from harness_core import ControlPlane, PluginRegistry
from harness_core.execution import RunPolicy
from harness_core.fencing import LeasePolicy
from harness_service.offline import ROUTE, offline_adapter
from harness_plugins.quant import quant_plugin
from harness_plugins.support import support_plugin
from harness_service.queue import ServiceProfile, RelationalTaskQueue
from harness_service.worker import AdapterCatalog

TENANT = "demo"


def registry():
    result=PluginRegistry()
    result.register(quant_plugin())
    result.register(support_plugin())
    return result


def open_demo(db=None, *, backend=None, initialize=None, upgrade=False):
    plane=ControlPlane(registry(),db,backend=backend,initialize=initialize,upgrade=upgrade)
    profile=ServiceProfile("demo",RunPolicy(route=ROUTE,adapter="structured"),
                           "worker","reviewer",(TENANT,))
    leased=ServiceProfile("leased",profile.policy,profile.worker,profile.reviewer,profile.tenants,
                          lease=LeasePolicy())
    queue=RelationalTaskQueue(plane,[profile,leased])
    catalog=AdapterCatalog()
    catalog.register(ROUTE,"structured",offline_adapter)
    return plane,queue,catalog


def issue_demo_identities(plane):
    grants={("quant","1.0.0"):["quant_metrics"],("support","1.0.0"):["support_counts","support_lookup"]}
    with plane._store._tx():
        plane.provision_tenant(TENANT,max_calls=3,max_active_tasks=20)
        return {role:plane.issue_principal(TENANT,role,role,grants=grants,ttl_seconds=7*86400)
            for role in ("requester","reviewer","worker","auditor")}
