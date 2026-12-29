# M2 历史行情与确定性回测（0.3.0）

[文档首页](../../README.md) · [本目录](README.md)

## 运行

Python 3.11+，基础回测仅用标准库。以下合成数据示例不代表真实市场：

```bash
python -m examples.m2_backtest
python -m examples.m2_backtest --strategy sma-cross --fast 2 --slow 3
```

导入你有权使用的单标的未复权日线 CSV，按日期升序排列，列名与顺序必须是：

```csv
date,open,high,low,close,volume
2024-01-02,10,11,9,10,1000
2024-01-03,10,12,10,12,1100
```

上面两行是虚构数据，仅展示格式。CSV 需要 2–10,000 行正成交量日线；整型成交量单位为股，不是手。日期为实际交易 session（YYYY-MM-DD），OHLC 为同一货币的原始价格。不会自动排序、补齐缺失、识别复权、分红、拆股或交易日历。禁止混用不同价格口径。

```bash
python -m examples.m2_backtest --csv data/history.csv --symbol DEMO --currency USD --source authorized-csv --strategy sma-cross --fast 5 --slow 20 --cash 10000 --commission-bps 5 --slippage-bps 5 --participation-pct 1 --snapshot-dir .qh/snapshots
```

完整 JSON 写到标准输出，可将其重定向到本机文件。快照文件按 SHA-256 命名，读取时重新校验。必须拥有数据使用权限；不要把行情、报告、任务 SQLite 或密钥提交到公开仓库。

## 数据和执行契约

- `Instrument`、`Bar`、`MarketSnapshot`、`HistoricalBarProvider`：统一数据模型与接入协议；当前只有本地 CSV 适配器。拒绝重复日期、乱序、非正价格、与 OHLC 关系不符的记录、非法成交量。
- 策略请求：`buy-hold`（从第一条收盘信号开始持有目标）和 `sma-cross`（快线大于慢线才做多，否则空仓；慢线窗口预热）。参数由受信任主程序固定，不能被 Agent 修改。
- 截至第 t 条收盘数据计算目标；第 t+1 条提供的交易日线开盘才允许模拟成交。首条无成交；最后一条收盘信号不能成交。成交量约束只使用 t 日已知的成交量乘参与率。它是容量近似，不是实际开盘可成交量。
- 目标为 0 或 1；以整数股、仅多头、现金约束为前提，允许分日逐步达到目标。开仓/加仓使用剩余现金，减仓按已有持仓和容量上限执行。
- 滑点按开盘参考价向不利方向应用，手续费按成交额计提并向上取整至 0.01 货币单位。1 bps = 0.01%。使用 Decimal 处理金额和价格；无杠杆、无负现金、无做空。
- 每日收盘盯市，末日未平仓持仓按收盘价估值，不人为强平；没有保证实际成交、收益可复现到真实市场的含义。
- 报告包含逐笔模拟成交（信号日期、成交日期、方向、数量、价格、成本）、每日权益/现金/持仓与目标、总收益率、最大回撤、Sharpe（252 session 年化、无风险利率按 0、日收益样本标准差；波动为 0 时 null）。收益和回撤用小数表示，非百分数。
- 数据哈希包括来源标签、标的、价格口径、时间序列和 schema；实验 ID 绑定数据哈希、引擎版本、策略及其版本、配置。同一版本相同输入应返回相同报告。SHA-256 是内容一致性检查，不是真实来源或防篡改签名认证。

## 与 Harness 的集成

在安装 `requirements-agent.lock` 后可从受信任主程序调用：
```python
from examples.m2_backtest import demo_snapshot
from quant_harness.quant.backtest import BacktestRequest, BacktestConfig, StrategySpec
from quant_harness.harness.runtime import ResearchStore, BACKTEST_TOOL

store = ResearchStore("research.sqlite")
request = BacktestRequest(demo_snapshot(), StrategySpec("sma-cross", 2, 3), BacktestConfig())
task = store.create_backtest_task(
    "分析固定实验的历史表现和局限", request,
    allowed_tools=[BACKTEST_TOOL], max_calls=1,
)
```

将明确配置的 ChatModel 与任务库、独立 checkpoint 文件传给 `DeepResearchAgent`。使用 `start(task.id)`，等待 `pending(task.id)`，由受信任的操作者核对 call ID、数据哈希、实验 ID、配置、预算后，显式调用 `decide(task.id, pending.call_id, approve=True/False)`；不要由模型或自动流程代替审批。批准前不执行、拒绝不扣预算、重启可恢复，业务工具另行校验批准和权限。可通过 `store.get_result(task.id, pending.call_id)` 获取完整报告；模型只接收固定摘要，不接收完整日线/逐笔记录，也没有修改参数、读取主机路径或交易的工具。M1 任务数据库通过新增表兼容，旧指标工具保留。直接调用纯函数或 CLI 是主机研究入口，不是 Agent 的审批入口。

```bash
python -m unittest discover -s tests -v
```

依赖安装后测试真实 Deep Agents 图的暂停、审批、拒绝和恢复；模型响应全部脚本化，没有使用真实 LLM API。

## 仍待后续阶段

当前是单标的、单货币、日频研究 MVP，不是生产交易系统。暂无授权在线行情供应商、证券主数据和交易日历、停牌/缺失 bar 校验、公司行为、交易所规则/最小报价单位/整手、跨货币、空头/期权、真实订单簿或券商接口。样本外与 walk-forward、压力测试、策略选择偏差和独立评估属于 M3；纸面模拟与独立交易风控属于 M4；多租户、安全、运维和实盘适配属于后续阶段。
