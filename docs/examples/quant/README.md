# 量化参考业务

[业务案例首页](../README.md) · [通用框架文档](../../README.md)

量化研究是可替换业务插件；`quant_harness` 保留旧独立 CLI 和领域模型。研究、回测及纸面账本不直接控制真实资金。以下为 M0–M4 历史能力说明。

| 阶段 | 内容 | 运行 |
|---|---|---|
| M0 | 独立兼容 CLI | `python -m quant_harness` |
| [M1 Runtime](m1-runtime.md) | Deep Agents 图、审批、研究能力 | `python -m examples.m1_demo --decision approve` |
| [M2 回测](m2-backtest.md) | 历史行情 CSV、版本策略、含成本模拟 | `python -m examples.m2_backtest` |
| [M3 研究](m3-study.md) | 候选预注册、walk-forward、压力测试 | `python -m examples.m3_study` |
| [M4 纸面模拟](m4-paper.md) | 模拟成交、账本、风控、重启及对账 | `python -m examples.m4_paper demo` |

全部使用合成或用户自行授权的数据，不要求真实交易权限。M1/M3 图示例需要 `requirements-agent.lock`。M4 仅验证了 35 条合成日线回放，实际 30 天持续运行尚未完成。不把回测或纸面结果当作盈利保证。

新业务开发请使用 [通用 Plugin SDK](../../plugins/plugin-sdk.md)，而不是扩展旧量化 Runtime。
