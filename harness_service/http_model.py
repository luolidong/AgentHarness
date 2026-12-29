"""Trusted route factory for the optional isolated HTTP provider."""
import json
import os
from pathlib import Path

from harness_core.adapters.http_json_provider import HTTPJsonProvider
from harness_core.adapters.structured import StructuredAgent
from harness_service.config import _pairs


def http_structured_adapter(session,policy,task_id):
    """Use an operator-owned local JSON file, never a task-provided URL/key."""
    try:
        path=Path(os.environ["HARNESS_HTTP_MODEL_CONFIG"])
        with path.open("rb") as file:
            raw=file.read(65537)
        if len(raw)>65536:
            raise ValueError
        doc=json.loads(raw,object_pairs_hook=_pairs)
        config=resolve_route_config(doc,path.parent,policy.route)
        provider=HTTPJsonProvider(route=policy.route,**config)
        return StructuredAgent(session,policy,provider)
    except (OSError,KeyError,TypeError,ValueError,AttributeError,RecursionError):
        raise ValueError("invalid Host HTTP model configuration") from None


def resolve_route_config(doc,root,route):
    if (not isinstance(doc,dict) or not {"version","routes"}<=set(doc)<={"version","routes","secrets"}
        or type(doc["version"]) is not int or doc["version"]!=1
        or not isinstance(doc["routes"],dict) or not 1<=len(doc["routes"])<=100):
        raise ValueError("invalid route configuration")
    catalog=doc.get("secrets",{})
    if not isinstance(catalog,dict) or len(catalog)>100 or any(not isinstance(k,str) or not isinstance(v,str) or not v for k,v in catalog.items()):
        raise ValueError("invalid secret catalog")
    route_config=doc["routes"].get(route)
    if not isinstance(route_config,dict):
        raise ValueError("unknown route")
    config=dict(route_config)
    if "api_key_ref" in config:
        ref=config.pop("api_key_ref")
        if "api_key_file" in config or not isinstance(ref,str) or ref not in catalog:
            raise ValueError("unknown or ambiguous secret reference")
        config["api_key_file"]=catalog[ref]
    if config.get("api_key_file") is not None:
        config["api_key_file"]=Path(root)/Path(config["api_key_file"])
    return config
