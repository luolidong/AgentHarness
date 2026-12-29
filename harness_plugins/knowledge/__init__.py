"""Offline knowledge catalog example; no quant or model dependency."""
from collections import Counter
from importlib.resources import files
import re
from harness_sdk import Field, PluginSpec, SubagentSpec, ToolSpec, load_skill


def _validate(ctx):
    if set(ctx)!={"documents"} or not isinstance(ctx["documents"],list) or not 1<=len(ctx["documents"])<=10000:
        raise ValueError("bounded document metadata snapshot required")
    seen=set()
    for document in ctx["documents"]:
        if not isinstance(document,dict) or set(document)!={"id","category"}:
            raise ValueError("document ID and category only")
        identity,category=document["id"],document["category"]
        if (not isinstance(identity,str) or not re.fullmatch("[A-Z0-9-]{1,32}",identity)
            or identity in seen or not isinstance(category,str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}",category)):
            raise ValueError("invalid or duplicate document metadata")
        seen.add(identity)
    return ctx


def _counts(ctx,args):
    counts=Counter(d["category"] for d in ctx["documents"])
    return {"total":sum(counts.values()),"categories":dict(sorted(counts.items()))}


def _lookup(ctx,args):
    found=next((d for d in ctx["documents"] if d["id"]==args["document_id"]),None)
    return {"found":found is not None,"document":found}


def knowledge_plugin():
    return PluginSpec("knowledge","1.0.0","Inspect authorized offline knowledge catalog metadata",
        tools=(ToolSpec("knowledge_counts","Count documents by category",_counts,summarize=lambda r:r),
               ToolSpec("knowledge_lookup","Look up one document ID",_lookup,
                        fields=(Field("document_id","string"),),summarize=lambda r:{"found":r["found"]})),
        skills=(load_skill(files(__package__).joinpath("skills/inspect/SKILL.md"),name="inspect",version="1.0.0"),),
        subagents=(SubagentSpec("catalog-review","Review catalog evidence","Use only task-scoped authorized metadata."),),
        validate_context=_validate,summarize_context=lambda c:{"document_count":len(c["documents"])},
        instructions="Analyze the authorized offline metadata. Never modify records or fetch external documents.")
