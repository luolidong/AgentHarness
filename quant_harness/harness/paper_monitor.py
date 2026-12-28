"""Read-only Deep Agents monitoring graph, isolated from paper-account controls."""
import json

from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain.tools import tool

from quant_harness.quant.paper import PaperStore

PAPER_STATUS_TOOL = "paper_account_status"


def create_paper_monitor(store: PaperStore, model):
    """Freeze bounded host-selected state before exposing it to model tools."""
    if model is None or not isinstance(store, PaperStore):
        raise ValueError("explicit model and paper store required")
    report = store.report()
    # No filesystem path, source data, tool for modifying controls, or retained
    # live store reference in the tool closure. Snapshot is explicitly staleable.
    summary = {key: report[key] for key in (
        "plan_id", "mode", "halt_reason", "cash", "shares", "equity",
        "observations", "last_session", "total_fees", "total_slippage",
        "total_return", "max_drawdown", "last_poll",
    )}
    summary["reconciliation_ok"] = report["reconciliation"]["ok"]
    summary["reconciliation_problem_count"] = len(report["reconciliation"]["problems"])
    summary["order_counts"] = {status: sum(o["status"] == status for o in report["orders"])
        for status in ("pending", "filled", "partial_cancelled", "cancelled", "rejected")}
    summary["fill_count"] = len(report["fills"])
    # Remove heartbeat detail unrelated to this analysis; timestamps use UTC.
    if summary["last_poll"] is not None:
        summary["last_poll"] = {key: summary["last_poll"][key]
                                for key in ("event", "at", "session")}
    frozen = json.dumps(summary, allow_nan=False)

    @tool(PAPER_STATUS_TOOL)
    def paper_account_status() -> str:
        """Read a frozen paper account snapshot; no trading or account controls."""
        return frozen

    return create_deep_agent(
        model=model, tools=[paper_account_status], backend=StateBackend(),
        system_prompt=("You are a read-only paper trading monitor. State that the supplied snapshot "
            "may be stale. Report polling, reconciliation, rejection or halt issues honestly. "
            "Never place trades, change risk or suggest investment actions."),
        subagents=[{"name": "general-purpose", "description": "Qualitative monitoring critique only",
                    "system_prompt": "No paper or trading tools. Explain limitations.",
                    "tools": [], "interrupt_on": {},
                    "middleware": [ModelCallLimitMiddleware(run_limit=2, exit_behavior="error")]}],
        middleware=[ModelCallLimitMiddleware(run_limit=4, exit_behavior="error")],
    )
