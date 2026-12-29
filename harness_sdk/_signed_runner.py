"""Private Linux process entrypoint; never import artifact code in the Host."""
import json
import os
from pathlib import Path
import resource
import sys


def main():
    # Do not accept inherited PYTHONPATH, site packages or host credentials.
    # Bound file output before importing any plugin modules.
    sys.path.append(str(Path(__file__).resolve().parent.parent))
    from harness_core.contracts import encode, MAX_RESULT_BYTES, MAX_CONTEXT_BYTES, MAX_SUMMARY_BYTES
    from harness_sdk import describe, from_factory
    from harness_sdk.signed import MAX_WIRE
    request=json.loads(sys.stdin.buffer.read(MAX_WIRE+1))
    limits=request["limits"]
    cpu=limits["cpu_seconds"]
    memory=limits["memory_mb"]*1024*1024
    resource.setrlimit(resource.RLIMIT_CPU,(cpu,cpu))
    resource.setrlimit(resource.RLIMIT_AS,(memory,memory))
    resource.setrlimit(resource.RLIMIT_FSIZE,(MAX_WIRE,MAX_WIRE))
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    # Keep the result stream private from accidental plugin prints.
    result_fd=os.dup(sys.stdout.fileno())
    with open(os.devnull,"wb") as null:
        os.dup2(null.fileno(),sys.stdout.fileno())
    artifact=str(Path(sys.argv[1]).resolve())
    sys.path.insert(0,artifact)
    manifest=request["manifest"]
    plugin=from_factory(manifest["factory"])
    module=sys.modules[manifest["factory"].split(":")[0]]
    if not getattr(module,"__file__","").startswith(artifact+"/") or describe(plugin,manifest["factory"])!=manifest:
        raise ValueError("plugin factory origin or metadata mismatch")
    op,data=request["operation"],request["data"]
    if op=="describe":
        result={"plugin_id":plugin.plugin_id,"version":plugin.version,"api_version":plugin.api_version,
            "description":plugin.description,"instructions":plugin.instructions,
            "tools":[t.payload() for t in plugin.tools],"skills":[s.payload() for s in plugin.skills],
            "subagents":[s.payload() for s in plugin.subagents]}
        limit=MAX_CONTEXT_BYTES
    elif op=="validate":
        result=plugin.validate_context(data);limit=MAX_CONTEXT_BYTES
    elif op=="context_summary":
        result=plugin.summarize_context(data);limit=MAX_SUMMARY_BYTES
    elif op=="tool":
        tool=plugin.tool(data["name"])
        arguments=json.loads(tool.validate_arguments(data["arguments"]))
        result=tool.handler(data["context"],arguments);limit=MAX_RESULT_BYTES
    elif op=="summarize":
        result=plugin.tool(data["name"]).summarize(data["result"]);limit=MAX_SUMMARY_BYTES
    else:
        raise ValueError("invalid operation")
    with os.fdopen(result_fd,"wb") as out:
        out.write(encode(result,limit).encode("utf-8"))


if __name__=="__main__":
    try:
        main()
    except BaseException:
        # Do not expose plugin stdout, raw exceptions or data through diagnostics.
        os._exit(1)
