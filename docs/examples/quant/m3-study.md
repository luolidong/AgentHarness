# M3：受控智能研究系统（v0.4.0）

[文档首页](../../README.md) · [本目录](README.md)

本阶段在 M2 单标的日线回测基础上增加可重复的候选策略研究、walk-forward、压力测试、确定性评估和持久化研究日志。**通过研究门槛并不意味着可以发布策略、盈利或开展实盘。**

## 快速运行

基础研究（Python 3.11+，仅标准库）：

```bash
python -m examples.m3_study
```

默认使用虚构的 12 条日线，生成两轮实验；输出全部候选训练成绩、每轮选中策略、样本外完整成交/权益、压力测试和评估门槛。演示不是有效的投资研究样本。

本地授权未复权日线 CSV（格式见 [M2 指南](m2-backtest.md)）示例：

```bash
python -m examples.m3_study --csv data/history.csv --symbol DEMO --currency USD --source authorized-csv --strategy buy-hold --strategy sma-cross:5:20 --train-bars 60 --test-bars 30 --cash 10000 --commission-bps 5 --slippage-bps 5 --participation-pct 1
```

根据你的实际数据长度选择窗口：每窗 3–500 条完整 bar，须有 2–12 个完整测试窗，候选 1–16 个，SMA 慢线窗口必须小于训练及测试窗口。不会自动截断超过上限的完整折数，尾部不足一个测试窗的 bar 明确报告而不参与评估。研究门槛参数 `--min-return`、`--max-drawdown`、`--max-stress-drawdown` 均为小数，`--min-fills` 为正整数；参数示例不是投资建议或经过校准的标准。

### 实际 Harness 演示（无 LLM API）

```bash
python -m pip install -r requirements-agent.lock
python -m examples.m3_agent_demo --decision approve --workdir .qh/research
python -m examples.m3_agent_demo --decision reject --workdir .qh/research
```

脚本化模型驱动真实 Deep Agents/LangGraph，以固定候选为研究假设，调用原生 task 子智能体进行定性分析，然后申请主 Agent 研究工具审批。操作者通过显式命令行参数控制演示批准/拒绝，默认不保存到仓库；带 `--workdir` 时本地保留业务 SQLite 和 checkpoint。未提供目录时用临时数据库。真实模型服务尚未接入验证。

## 研究协议

1. Host 创建 `StudyRequest`，冻结数据、候选、策略/引擎版本、训练/测试窗口、成本和预先定义的 `EvaluationGate`。候选为现有 `StrategySpec` 的唯一、有限、版本化登记集合，不允许 Agent 动态执行生成的策略代码。
2. 每轮训练窗口只评估注册候选，以训练收益最大、回撤较小、声明顺序较早的依次优先规则选择。不能读取本轮 test 的收益决定赢家。
3. 下一段测试窗严格在训练末日之后，非重叠，每轮从初始现金、空仓且无训练期预热启动，慢线需重新预热；上一轮测试可以作为后来已知的训练数据。只使用下一条日线开盘成交；不在折之间转移现金、不强制清算，不能把收益简单拼接成真实组合收益。
4. 用同一已选策略对测试窗执行三个独立的反事实情景，不重新选择候选：手续费和滑点各增加 10 bps；观察成交量缩至 1/10（最少 1 股）；从测试窗中点开始原始 OHLC 统一下调 10%，以 8 位小数舍入。固定合成情景不是现实概率预测；不等同于真实开盘流动性、停牌、熔断或极端尾部事件。
5. 独立纯函数评估：各测试窗收益的算术均值至少达到门槛、最差单窗最大回撤及最差压力窗回撤不超过门槛、所有基线测试窗总成交次数达到门槛。收益率/回撤均为小数；检查和原值全部记录。该门槛不检验统计显著性，不是资金风控或批准发布。失败结果也保留。
6. SHA-256 study ID 绑定原始数据哈希、候选及其顺序、窗口、成本、门槛、研究与回测版本。相同版本相同请求生成相同报告；子实验 ID / 数据哈希独立。变更参数后必须创建新研究，不得把反复试验后的样本外称为从未被观察的最终留出集。

## Harness / 研究记忆接口

```python
from examples.m3_study import demo_request
from quant_harness.harness.runtime import ResearchStore, STUDY_TOOL

store = ResearchStore("research.sqlite")
task = store.create_study_task("评估固定候选策略的样本外表现", demo_request(),
                               allowed_tools=[STUDY_TOOL], max_calls=1)
```

与 M1/M2 相同：受信任 Host 配置 `DeepResearchAgent`、独立 checkpoint 库及授权模型；调用 `start`、`pending`，操作者核对研究 ID（ApprovalRequest.experiment_id）、数据哈希、门槛和候选后使用 `decide`。单个研究任务最多执行一次，拒绝不扣预算，重放同一已批准 call ID 不重复执行；完整报告通过 `store.get_result(task.id, call_id)` 获取。主 Agent 仅收到经过限制的 fold 指标和门槛摘要，不接收整段日线和成交账本。候选假设和定性评价角色可调用原生子智能体，但子智能体没有领域执行工具，没有审批权；无构建/执行任意策略程序的工具。

```python
# Host-only: 查询研究日志（包含门槛不通过、计算失败、拒绝审批）
entries = store.study_memory(dataset_hash=task.dataset_hash, limit=20)
```

按 study_id 和/或 dataset_hash 检索，返回按审计序号倒序的结构化结果、任务状态、时间和失败信息。计算成功但评估失败的记录明确保留 `evaluation.passed=false`。记忆为 Host 可查询的 SQLite 记录，不包含模型可写指令，不自动跨任务注入模型或影响训练集选择。运行时故障仍可通过任务状态和 audit 查询。数据库为本地受信任主机文件，不是防篡改或多租户隔离边界。

## 尚未实现

真实 LLM 多角色研究质量验证、Agent 自动提交候选和自动研究循环、策略代码沙箱、自动跨任务语义记忆、独立最终留出集、显著性/多重检验、组合多资产和同步交易日历、实时/授权在线数据、企业级独立风控及纸面撮合，均不在本阶段实现范围。M3 不自动进入真实交易；M4 将实现持续纸面模拟基础设施、订单状态机与独立风险控制。
