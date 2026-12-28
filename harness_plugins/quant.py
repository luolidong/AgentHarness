"""Quantitative reference plugin. Dependency direction: plugin -> core and quant."""
from dataclasses import asdict

from harness_core import PluginSpec, SkillSpec, SubagentSpec, ToolSpec
from harness_core.contracts import encode
from quant_harness.quant.metrics import summarize_prices
from quant_harness.quant.backtest import BacktestRequest, run_backtest
from quant_harness.quant.study import StudyRequest, run_study, study_summary
from quant_harness.quant.paper import PaperStore

PAPER_FIELDS = ("plan_id", "mode", "halt_reason", "cash", "shares", "equity", "observations",
                "last_session", "total_fees", "total_slippage", "total_return", "max_drawdown")


def paper_context(store: PaperStore):
    """Host-selected frozen paper summary. No live account methods in the plugin."""
    report = store.report()
    summary = {key: report[key] for key in PAPER_FIELDS}
    summary["reconciliation_ok"] = report["reconciliation"]["ok"]
    summary["fill_count"] = len(report["fills"])
    summary["order_counts"] = {status: sum(o["status"] == status for o in report["orders"])
        for status in ("pending", "filled", "partial_cancelled", "cancelled", "rejected")}
    return {"kind": "paper", "payload": summary}


def _validate(ctx):
    if set(ctx) != {"kind", "payload"}:
        raise ValueError("quant context requires a kind and immutable payload")
    kind, payload = ctx["kind"], ctx["payload"]
    if kind == "prices":
        if not isinstance(payload, list) or not 2 <= len(payload) <= 20000:
            raise ValueError("invalid price observations")
        summarize_prices(payload)
        return {"kind": kind, "payload": [float(x) for x in payload]}
    if kind == "backtest":
        return {"kind": kind, "payload": BacktestRequest.from_payload(payload).payload()}
    if kind == "study":
        return {"kind": kind, "payload": StudyRequest.from_payload(payload).payload()}
    if kind == "paper":
        expected = set(PAPER_FIELDS) | {"reconciliation_ok", "fill_count", "order_counts"}
        if not isinstance(payload, dict) or set(payload) != expected:
            raise ValueError("use the host-created paper context")
        encode(payload, 8192)
        return ctx
    raise ValueError("unknown quant task context kind")


def _payload(ctx, kind):
    if ctx["kind"] != kind:
        raise ValueError("tool does not match fixed quant context kind")
    return ctx["payload"]


def _metrics(ctx, _):
    return asdict(summarize_prices(_payload(ctx, "prices")))


def _backtest(ctx, _):
    return run_backtest(BacktestRequest.from_payload(_payload(ctx, "backtest"))).payload()


def _study(ctx, _):
    return run_study(StudyRequest.from_payload(_payload(ctx, "study")))


def _paper(ctx, _):
    return _payload(ctx, "paper")


def _backtest_summary(report):
    return {k: v for k, v in report.items() if k not in {"trades", "equity_curve"}}


def _context_summary(ctx):
    kind, payload = ctx["kind"], ctx["payload"]
    if kind == "prices":
        return {"kind": kind, "observations": len(payload)}
    if kind == "backtest":
        req = BacktestRequest.from_payload(payload)
        return {"kind": kind, "experiment_id": req.experiment_id, "strategy": req.strategy.payload(),
                "config": req.config.payload(), "observations": len(req.snapshot.bars)}
    if kind == "study":
        req = StudyRequest.from_payload(payload)
        return {"kind": kind, "study_id": req.study_id, "fold_count": req.fold_count,
                "gate": req.gate.payload(), "candidates": [s.payload() for s in req.candidates]}
    return {"kind": kind, "plan_id": payload["plan_id"], "observations": payload["observations"]}


def quant_plugin():
    return PluginSpec("quant", "1.0.0", "Authorized offline quantitative research and paper monitoring",
        tools=(
            ToolSpec("quant_metrics", "Describe the fixed price snapshot", _metrics, summarize=lambda r: r),
            ToolSpec("quant_backtest", "Execute the fixed backtest request", _backtest, summarize=_backtest_summary),
            ToolSpec("quant_study", "Evaluate the predeclared walk-forward research plan", _study,
                     summarize=study_summary),
            ToolSpec("quant_paper_status", "Read the frozen paper account; no account controls", _paper,
                     summarize=lambda r: r),
        ),
        skills=(SkillSpec("research", "1.0.0", "Explain results, costs, uncertainty and research limitations."),),
        validate_context=_validate, summarize_context=_context_summary,
        subagents=(SubagentSpec("evaluation-critic", "Qualitative critique of research evidence",
                               "Look for leakage, missing market constraints and selection bias."),),
        instructions="Research only. No real trading, investment recommendations, or strategy release.")
