# QuantHarness

面向 AI + 量化金融的企业级 Agent Harness 研发项目。
采用 **AI 智能控制平面 + 确定性量化执行平面**，以可靠、可扩展、可追溯的研究与模拟交易为优先目标。

当前版本：`0.5.0`（M4 持续纸面模拟工程切片）。本项目尚未达到生产级或实盘可用标准。

## 已实现

- Python 模块化工程基础，量化领域逻辑不依赖 Agent 框架。
- 受信任工具注册、会话级允许列表、默认拒绝、调用预算及内存审计。
- 独立、确定性的价格序列收益和最大回撤计算。
- 无网络、LLM API Key 或第三方运行时依赖的合成数据演示。
- 单元测试和命令行集成测试。
- 真正的 Deep Agents / LangGraph 研究图、原生 Skill、模型调用限制和人工审批。
- SQLite 持久化任务、数据与 Skill 快照、图 checkpoint、业务审批、预算和审计；可显式恢复失败任务。

- 标准日线 OHLCV CSV 导入、数据质量校验、内容寻址历史快照。
- 买入持有/双均线策略、下一交易日线开盘模拟成交、费用/滑点、现金和成交量约束。
- 可复现实验 ID、逐笔成交与日权益曲线；回测接入 Deep Agents 审批、持久化和审计。

- 固定版本候选策略研究、walk-forward 样本外验证、三种压力测试与独立评估门槛。
- 原生研究假设分析与评估质疑子智能体（无领域执行工具），研究 ID、完整结果和失败记录的 SQLite 结构化记忆。

- 持久化单账户纸面交易、订单状态/部分成交、现金与持仓、独立风控预检及成交检查、回撤熔断。
- 原子有界批次、重启与重复事件处理、累计行情前缀校验、内部对账、轮询心跳和只读 Harness 监控。

尚未实现：在线行情供应商、真实模型协作质量验证、自动候选生成及跨任务语义记忆、生产级 RBAC、真实盘口撮合、多资产与交易所规则、30 天连续纸面运行验收、券商接入以及实盘交易。NautilusTrader 是待验证的执行引擎候选，不是当前依赖。

## 快速开始

Python 3.11 或更新版本；在已安装 Git 和 Python 的 macOS、Linux 或 Windows 上：

```bash
git clone https://github.com/luolidong/QuantHarness.git
cd QuantHarness
python -m quant_harness
python -m unittest discover -s tests -v
```

如系统将 Python 3 命名为 `python3`，替换以上命令即可。无需安装第三方库。CLI 以合成收盘价 [100, 120, 90, 110] 演示，总收益为 10%、最大回撤为 25%，同时输出工具调用审计。这些数值**不是投资策略收益，也不代表真实市场表现**。

## M1 研究 Harness（无 API Key 示例）

推荐 Python 3.12，在虚拟环境中安装锁定依赖：

```bash
python -m pip install -r requirements-agent.lock
python -m unittest discover -s tests -v
python -m examples.m1_demo --decision approve
python -m examples.m1_demo --decision reject
```

示例用脚本化模型驱动真实 Deep Agents / LangGraph，不调用真实 LLM API。批准前不会执行领域计算，拒绝不会消耗计算预算。参见 [M1 Runtime 运行与集成指南](docs/m1-runtime.md)。

## M2 历史行情与回测（无需 API Key）

```bash
python -m examples.m2_backtest
python -m examples.m2_backtest --strategy sma-cross --fast 2 --slow 3
```

默认使用虚构日线；支持从本机授权的未复权日线 CSV 导入。输出 JSON 报告、数据哈希、实验 ID、模拟成交、总收益、最大回撤和 Sharpe。详见 [M2 回测运行与集成指南](docs/m2-backtest.md)。

## M3 智能研究（无 API Key 示例）

```bash
python -m examples.m3_study
# 安装锁定 Agent 依赖后
python -m examples.m3_agent_demo --decision approve --workdir .qh/research
python -m examples.m3_agent_demo --decision reject --workdir .qh/research
```

真实 Deep Agents 图 + 脚本化模型，默认虚构数据；支持授权 CSV。研究门槛不等于发布批准。详见 [M3 研究运行与集成指南](docs/m3-study.md)。

## M4 纸面模拟（无需 API Key）

```bash
python -m examples.m4_paper demo
```

默认 35 条合成日线回放，验证重启、重复输入、独立风控、模拟成交与对账；实际 30 天运行尚未验证。支持 `init`、`enable`、`pause`、`sync`、`watch`、`status`、`reconcile` 持久化本机纸面账户。账户默认暂停、无实时行情或真实订单能力。详见 [M4 模拟运行与集成指南](docs/m4-paper.md)。

## 架构

```mermaid
flowchart TD
    U[研究目标] --> H[Harness 控制平面]
    H --> P[工具策略 / 权限 / 预算]
    P --> Q[确定性量化领域]
    Q --> R[回测 / Walk-forward / 压力测试]
    R --> E[独立评估门槛]
    E --> M[研究记忆 / 实验报告]
    U --> A[Host 显式启动纸面计划]
    A --> K[独立纸面风控]
    K --> X[订单生命周期 / 次日模拟成交]
    D --> X
    X --> S[SQLite 账户及对账]
    S --> O[只读 Harness 监控]
    D[授权历史 CSV / 快照] --> Q
    P --> L[调用审计]
```

未来将扩展为完整的 AI 研究与确定性交易双平面；真实交易必须经过独立硬风控、审批及审计，不由 LLM 直接执行。

## 工程结构

```text
quant_harness/
  harness/         # 工具注册、会话预算与审计
  quant/           # 独立量化领域
  __main__.py      # 离线研究演示
tests/             # 单元及命令行集成测试
docs/              # 项目设计和里程碑
.github/workflows/ # CI
```

## 文档

- [项目规格与架构设计](docs/superpowers/specs/2026-12-28-quantharness-design.md)
- [开发路线及验收](docs/roadmap.md)
- [M0 工程计划](docs/superpowers/plans/2026-12-28-bootstrap.md)
- [协作与安全约束](AGENTS.md)
- [M1 研究 Runtime 设计与计划](docs/superpowers/plans/2026-12-28-m1-research-runtime.md)

- [M2 行情与回测设计计划](docs/superpowers/plans/2026-12-28-m2-market-backtest.md)

- [M3 智能研究设计计划](docs/superpowers/plans/2026-12-28-m3-research.md)

- [M4 纸面模拟设计计划](docs/superpowers/plans/2026-12-28-m4-paper.md)

## 重要边界

M0 工具会话是单进程内存验证，M1 提供 SQLite 持久化研究运行时。M2/M3 沿用该运行时；M4 纸面执行账本与研究运行时隔离。它们均不是安全沙箱；系统不具备租户隔离和生产级操作者认证，不承诺盈利，不支持真实资金交易。不要把未经审核的外部代码注册为工具。项目目前公开，严禁在代码、配置、日志或测试中提交任何账户信息或密钥。
