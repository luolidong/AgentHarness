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
        if (not isinstance(doc,dict) or set(doc)!={"version","routes"}
                or type(doc["version"]) is not int or doc["version"]!=1
                or not isinstance(doc["routes"],dict) or not 1<=len(doc["routes"])<=100):
            raise ValueError
        route=doc["routes"][policy.route]
        if not isinstance(route,dict):
            raise ValueError
        config=dict(route)
        if "api_key_file" in config and config["api_key_file"] is not None:
            config["api_key_file"]=path.parent/Path(config["api_key_file"])
        provider=HTTPJsonProvider(route=policy.route,**config)
        return StructuredAgent(session,policy,provider)
    except (OSError,KeyError,TypeError,ValueError,AttributeError,RecursionError):
        raise ValueError("invalid Host HTTP model configuration") from None
