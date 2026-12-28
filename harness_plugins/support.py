"""Non-financial reference plugin: offline support-ticket metadata analysis."""
from collections import Counter
import re

from harness_core import Field, PluginSpec, SkillSpec, ToolSpec


def _validate(ctx):
    if set(ctx) != {"tickets"} or not isinstance(ctx["tickets"], list) or not 1 <= len(ctx["tickets"]) <= 10000:
        raise ValueError("bounded ticket snapshot required")
    seen = set()
    for ticket in ctx["tickets"]:
        if not isinstance(ticket, dict) or set(ticket) != {"id", "category", "status"}:
            raise ValueError("only ticket ID, category, and status metadata is permitted")
        ticket_id, category, status = ticket["id"], ticket["category"], ticket["status"]
        if (not isinstance(ticket_id, str) or not re.fullmatch(r"[A-Z0-9-]{1,32}", ticket_id)
                or ticket_id in seen or not isinstance(category, str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", category)
                or status not in ("open", "closed", "pending")):
            raise ValueError("invalid or duplicate ticket metadata")
        seen.add(ticket_id)
    return ctx


def _counts(ctx, args):
    status = args.get("status")
    if status is not None and status not in ("open", "closed", "pending"):
        raise ValueError("unknown ticket status")
    counts = Counter(t["category"] for t in ctx["tickets"] if status is None or t["status"] == status)
    return {"total": sum(counts.values()), "categories": dict(sorted(counts.items()))}


def _lookup(ctx, args):
    found = next((t for t in ctx["tickets"] if t["id"] == args["ticket_id"]), None)
    return {"found": found is not None, "ticket": found}


def support_plugin():
    return PluginSpec("support", "1.0.0", "Analyze host-authorized offline support-ticket metadata",
        tools=(
            ToolSpec("support_counts", "Count tickets by category and optional status", _counts,
                     fields=(Field("status", "string", required=False),), summarize=lambda r: r),
            ToolSpec("support_lookup", "Read one fixed ticket by ID", _lookup,
                     fields=(Field("ticket_id", "string"),), summarize=lambda r: r),
        ),
        skills=(SkillSpec("triage", "1.0.0", "Summarize ticket metadata only; do not invent or modify tickets."),),
        validate_context=_validate, summarize_context=lambda ctx: {"ticket_count": len(ctx["tickets"])},
        instructions="Analyze the authorized offline ticket metadata. Never alter records or access a live system.")
