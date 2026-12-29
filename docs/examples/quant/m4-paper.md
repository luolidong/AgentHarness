# M4：持续纸面模拟与独立风控（v0.5.0）

[文档首页](../../README.md) · [本目录](README.md)

本阶段实现本机 **paper-only** 执行切片。在可信 Host 上运行单账户、单标的、单币种、日线、整数股、现金多头模拟。没有券商适配器、真实委托、网络行情或账户凭证入口。M3 的研究通过不是发布授权；本阶段由 Host 显式选择固定候选进行纸面实验，不自动提升研究结果为交易策略。

## 1. 验证离线回放

Python 3.11+，不需安装第三方库或 API Key：

```bash
python -m examples.m4_paper demo
```

使用 35 条虚构日线、反复重新打开数据库、每次 7 条有界批次模拟重启并重放到无新记录。输出全部订单、成交、现金/股数、每日权益、费用、回撤和对账。它是 **35 条合成 session 回放，不是连续实时时间运行 35 天**，也不验证策略盈利。

## 2. 初始化本机持久化账户

创建本地目录（macOS/Linux: `mkdir -p .qh`，Windows PowerShell: `New-Item -ItemType Directory -Force .qh`）。以下金额和风险值为工程演示参数，不是经过校准的仓位或风险建议。

```bash
python -m examples.m4_paper init --db .qh/paper.sqlite --symbol DEMO --currency USD --source authorized-csv --cash 10000 --strategy sma-cross --fast 5 --slow 20 --target-pct 50 --max-order-notional 10000 --max-position-pct 75 --max-drawdown-pct 25 --commission-bps 5 --slippage-bps 5 --participation-pct 1
```

- `init` 默认暂停。计划 SHA-256 绑定标的、数据来源标签、策略版本、账户初始资金、目标仓位、费率、风险限额及模拟版本。已经建好的账户不可改参数；如需新实验，创建另一个数据库。资金仅为虚拟资金。
- 支持 `buy-hold` 或 `sma-cross`。标的与来源必须与后续 CSV 对应。参见 [M2 CSV 格式](m2-backtest.md)。请自行获得数据授权，按日线顺序保存完整、已最终结算的累计历史文件，切勿提交真实数据或本地数据库。
- `target-pct` 是目标权益仓位百分比；风险硬上限另行配置，目标不得超过硬上限。示例不绑定交易所整手、最小报价、税费、实际结算或行情时区规则。

先在 **暂停** 状态导入已知的历史数据，用来形成策略预热和已处理边界（每次批次最多 100 条，反复 sync 到 processed=0 即已追平）：

```bash
python -m examples.m4_paper sync --db .qh/paper.sqlite --csv data/history.csv
```

暂停期间允许记账盯市与预热，但不提交新订单。不要先启用再导入大量旧数据并误将其视为真正的前向模拟。

## 3. 显式启停和持续运行

```bash
python -m examples.m4_paper enable --db .qh/paper.sqlite
python -m examples.m4_paper watch --db .qh/paper.sqlite --csv data/history.csv --interval 60
```

操作者显式启用；随后 watch 在前台轮询本地累计 CSV，**不会主动从互联网拉行情**。由外部授权数据提供方原子发布新增最终日线，保留完整历史前缀。每次 poll 验证前缀、标的及来源，处理最多 100 条新 bar（可用 --limit 1..100），相同快照再次读取不会增加成交或持仓。默认拒绝 UTC 当日或未来的 session；离线测试可显式指定 `--as-of YYYY-MM-DD`（排他截止），不可用于伪造已结算实时数据。真实交易日历、数据完整性/延迟监控仍需后续接入。

- 默认持续到 Ctrl+C；测试可指定 `--cycles 2`。出现数据校验、对账、文件或数据库错误时停止并返回非零状态；可用时写入 poll_failed 心跳。不要忽略异常或绕过历史前缀检查。
- 中断进程或进程重启不改变账户的启用状态，挂单及已处理边界可恢复。停止产生新模拟委托需显式 pause（可另开终端）。
- pause 取消现有待处理订单，继续接收数据并盯市，不强平已有持仓。重新 enable 后须等下一次已收盘 bar 产生信号。
- 触发回撤熔断为 sticky halted，取消待处理订单且禁止新单/成交；仍可盯市，但不得自动解除，持仓不会自动平掉。停在模拟持仓并不代表真实风险已解除。

```bash
python -m examples.m4_paper status --db .qh/paper.sqlite
python -m examples.m4_paper reconcile --db .qh/paper.sqlite
python -m examples.m4_paper pause --db .qh/paper.sqlite
```

## 4. 核心执行契约

| 环节 | 实现 |
|---|---|
| Signal | M2 固定策略只见截至本日收盘的最多 1000 条 bar；按目标权益百分比与整数股计算调仓差额，单个订单至多 10^12 股 |
| Order | 每个观察 session 的收盘最多一个订单 ID（计划哈希+日期）；信号时按收盘参考价预检风险及可用现金 |
| Fill | 仅下一条已提供 bar 的开盘执行；使用上一条 bar 的已知成交量参与率设定上限，重新按开盘价、现金和风险限额检查 |
| Costs | 不利方向滑点、佣金按成交额向上取至 0.01 货币单位；Decimal 金额，禁止负现金及空头 |
| Status | pending、filled、partial_cancelled（余量当日到期）、cancelled、rejected，持久化拒绝原因 |
| Risk | 独立的 order notional/持仓百分比/现金和持仓约束；减仓不要求一次恢复整个持仓限额。开盘跳空或收盘权益达到回撤阈值熔断，基准为前一个收盘高水位（含初始现金） |
| Accounting | 每条日线收盘盯市，现金、股份、费用、权益及回撤；无强制期末平仓，市场跳空可造成巨额损失或头寸超过限额 |
| Recovery | SQLite BEGIN IMMEDIATE 有界批次，行情、订单、成交、权益和事件同一事务。重复累计快照幂等；历史修订/缺失、旧截断快照拒绝；失败批次完全回滚 |
| Reconciliation | 根据初始资金、逐笔成交及行情重算现金/股份/权益/费用与订单关联、成交日期及容量。账户不一致时阻止后续 sync/enable。不是外部券商对账或防恶意数据库管理员篡改 |

成交价滑点和 prior-volume 容量都是保守简化代理，不是盘口撮合或实际开盘流动性；取消部分订单的余量不会跨日保留（可由新信号产生新订单）。无交易日历、停牌/缺失日线推断、T+1 结算、分红拆股、A 股整手、期权与保证金支持；默认单资产累计历史最多 10000 条 bar，长期滚动归档待 M5。

## 5. Harness 监控与权限隔离

安装锁定 Agent 依赖后，受信任 Host 可通过 `quant_harness.harness.paper_monitor.create_paper_monitor(store, model)` 构建 Deep Agents 只读监控图。其唯一纸面领域工具 `paper_account_status` 返回 Host 预先冻结的有限账户摘要（非实时视图）；图内虚拟文件不含 Host 数据库路径或执行入口。需要新数据时由 Host 创建新监控图；不能由模型启停、修改限额、撮合下单或执行真正交易。纸面策略本身由确定性引擎驱动，不让 LLM 生成订单。监控测试使用真实图和脚本化模型，不验证真实 LLM 监控质量。操作者身份认证和统一审批后台属于 M5，本地 CLI 控制仅为受信任主机入口。

## 6. 运行验收

```bash
python -m unittest discover -s tests -v
python -m examples.m4_paper demo
```

自动化覆盖 35 条合成 bar 回放、重复和并发输入、跨进程 CLI 重启、事务故障回滚、风控开盘重检与熔断、坏行情拒绝、余额/账本对账及 Agent 越权测试。不等价于真实日历连续运行。

**M4 工程切片已实现，30 天连续前向纸面观测尚待执行。** 使用用户自己的授权日线生产流程，在实际持续运行期间定期保存 status/reconcile 输出、poll 心跳、进程故障及恢复记录；至少满 30 个实际日历日再评估运行稳定性，不能用快速回放替代。M5 可并行开发运维能力，但不能宣称 M4 真实运行验收已通过。
