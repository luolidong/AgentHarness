"""Run an offline, synthetic research demonstration."""

import json
from dataclasses import asdict
from uuid import uuid4

from quant_harness.harness.tools import ToolRegistry, ToolSession
from quant_harness.quant.metrics import summarize_prices


def main() -> None:
    registry = ToolRegistry()
    registry.register("summarize_prices", summarize_prices)
    session = ToolSession(
        registry, task_id=str(uuid4()), allowed_tools={"summarize_prices"},
        max_calls=1,
    )
    result = session.call("summarize_prices", prices=[100, 120, 90, 110])
    print(json.dumps({
        "mode": "research_only",
        "data_source": "synthetic",
        "metrics": asdict(result),
        "audit": [asdict(event) for event in session.audit],
    }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
