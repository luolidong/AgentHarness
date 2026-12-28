# QuantHarness Bootstrap Implementation Plan

**目标:** 建立项目规格、最小研究工具边界及离线运行验证。
**架构:** 领域计算独立于工具调度，业务工具通过显式允许列表调用。Deep Agents 作为下一阶段的可替换适配器。
**技术栈:** Python 3.11+ 标准库、unittest、GitHub Actions。
**规格:** [设计](../specs/2026-12-28-quantharness-design.md)

## 任务与接口

- [x] 任务 1：`quant_harness/quant/metrics.py`，`summarize_prices(prices)` 返回总收益、最大回撤和观测数；测试正收益、峰谷、单点/非正/非有限/无效值拒绝。
- [x] 任务 2：`quant_harness/harness/tools.py`，`ToolRegistry.register(name, handler)`、`ToolSession.call(name, **arguments)`；调用前授权、计数，所有结果记审计状态；测试成功、拒绝、预算、工具异常、重复注册。
- [x] 任务 3：`quant_harness/__main__.py`，运行模块输出合成序列的 JSON 研究结果和审计；端到端测试。
- [x] 任务 4：README、项目元数据、AGENTS.md、CI、路线图，核对 `python -m unittest discover -s tests -v` 以及 `python -m quant_harness`。

每个行为先写失败用例，后实现，最后执行完整测试。未知工具、权限、预算、输入错误和浮点溢出均须有清晰失败。框架初版不接入真实市场或 LLM，不声称盈利或企业级安全。
