# H3b-10：通用 Harness 多进程运行验收（v0.19.0）

[文档首页](../README.md) · [本目录](README.md)

此阶段不增加量化交易特性。support、quant、knowledge 是同等的参考业务插件；审批、持久队列、预算和恢复仍由通用内核与控制平面负责。该阶段使用受管 schema v6，无新运行依赖；当前 v0.20 使用 v7，参见 [H4 升级指南](../plugins/controlled-actions.md)。

## 1. 参考部署拓扑

```text
               TLS gateway / ingress (由 Host 部署)
                          |
                   +------+------+
                   |             |
                 API A         API B
                   |             |
                   +------+------+
                          |
                PostgreSQL 共享 schema
                          |
                 +--------+--------+
                Worker A          Worker B ...
          (tenant A credential) (tenant B credential)
                          |
                  固定 Plugin / Model Route
```

所有副本必须使用相同已验证版本、配置、插件契约、路由和授权绑定；凭证通过权限受控文件提供。每进程的连接池都消耗数据库连接。仅在专用 schema 中使用遵守事务与 fencing 协议的进程；生产多主机部署选择 PostgreSQL，SQLite 仅用于同主机本地验证，不将 SQLite 文件共享到网络文件系统。

负载均衡、TLS、入口限流、数据库复制拓扑、网络隔离和进程编排由 Host 提供；本阶段没有创建这些生产基础设施。数据库断线或提交结果未知时，不盲目重放模型、工具或结算；任务提交可使用原始请求与原 idempotency key 重试。只允许已启用租约的受控 adapter 自动接管，不保证未知外部操作 exactly-once。不得混跑旧 schema 或未经兼容验收的版本。

## 2. 可复现运行门槛

在源码根目录执行：

```bash
# 一次性临时 SQLite 文件，不访问任何已有业务库
python -m examples.cluster_acceptance --rounds 5 --batch 24 \
  --workers-per-tenant 2 --max-p95-ms 60000 --min-tasks-per-second 1

# 仅使用明确隔离的 PostgreSQL 测试集群和测试账号
python -m examples.cluster_acceptance --postgres-dsn-file /secure/test.dsn \
  --confirmed-test-cluster --rounds 5 --batch 24 \
  --workers-per-tenant 2 --max-p95-ms 60000 --min-tasks-per-second 1
```

PG 模式在随机 `qh_accept_*` schema 初始化全部表，正常退出后删除该 schema；异常强杀验收程序后由测试 Host 确认并清理残留资源。DSN 不进入命令行参数或输出。请勿提供生产 DSN。任务批次是 6–96 且为 6 的倍数，轮次 1–1000，单租户 1–4 个独立 Worker 进程。每轮截止 10–300 秒；多轮测试适合逐步增加合成负载，但不是 24 小时连续生产 soak 的替代。

每次验收会：

1. 启动两个独立 API，向 A 提交任务，强制终止 A，通过 B 重放原 idempotency key 检查任务 ID 不变，再启动替代 API。
2. 独立进程领取该任务并被强制终止（调用模型之前）。Worker 等待真实数据库租约过期后自动接管；验证旧 generation 被拒绝。
3. 轮流向两 API 提交三业务、两租户任务，查看待审批项并通过另一 API 进行审批。批准与拒绝各半，所有任务终态成功，批准工具执行恰好一次，拒绝执行零次。
4. 核对每个租户完成数、模型持久尝试数以及故障租户恢复次数，输出脱敏 JSON。端到端任务延迟含排队、进程故障、自动审批和观察开销；吞吐含故障演练、不含 API 预启动和最终统计。p95 为本次任务样本的 nearest-rank，不是生产遥测 histogram。
5. 任何不变量违规或阈值未达标时退出非零；阈值是 Host 可配置的合成验收标准，不代表服务等级承诺。

### 研发环境实测

2026-12-29，单主机、每后端 5 轮 × 24 任务、两个 API、四个 Worker、离线 Structured Agent，包含 API 强杀与一次 lease 到期恢复：

| 后端 | 完成任务 | 吞吐（任务/秒） | 端到端 p95（ms） | API 切换 / 租约接管 | 门槛 |
|---|---:|---:|---:|---:|---|
| SQLite | 120/120 | 17.248 | 3404.651 | 1 / 1 | 通过 |
| PostgreSQL | 120/120 | 16.493 | 3332.145 | 1 / 1 | 通过 |

两组均为每租户 60 个任务、批准及拒绝各 60、360 次离线模型尝试（均无实际 token 报告），旧 fence 拒绝及跨 API 幂等重放通过。双后端备份恢复演练分别恢复 2 个待审批任务，保留审批绑定、配额、route guard 及模型账本。全量回归 295 项通过（包括真实 PostgreSQL 与 Deep Agents）。这是短时单次合成负载结果，不代表生产容量或账单。

## 3. 租户运营指标与告警

`GET /v1/operations` 新增 `model_usage`。新 `GET /v1/metrics/prometheus` 使用 Prometheus text exposition 0.0.4。两个接口均只允许本租户 auditor 短期凭证读取，身份撤销仍即时生效。没有全局匿名 metrics。

```bash
printf 'header = "Authorization: Bearer %s"\n' "$(cat /secure/auditor.token)" | \
  curl --config - -fsS http://127.0.0.1:8080/v1/metrics/prometheus
```

仅限可信本地终端；跨主机必须走经验证 TLS。采集器应为每个租户独立配置凭证和目标标签，避免把同一租户共享数据库快照的多个副本相加。指标不包含租户、任务、route 名、原始 prompt 或身份标签。所有指标均为 gauge，因为恢复可能回滚持久计数。

| 指标族 | 含义与建议检查 |
|---|---|
| `harness_queue_jobs` / `harness_tasks` | 固定状态枚举计数；持续 ready/blocked 堆积触发检查 |
| `harness_leases_*` | 当前 claim、过期、缺 fence、累计恢复；缺 fence 或持续过期需排查 |
| `harness_model_attempts` | reserved/succeeded/failed/overrun 状态计数 |
| `harness_model_usage_*` | 预留 token/估算费用、已报告 token/费用及缺报告次数 |
| `harness_model_latency_ms_*` | 记录的 count/sum/min/max；无样本时省略 min/max |

`reported_attempts` 仅表示输入与输出 token 均有报告；缺任何一项则归入 `unreported_attempts`，包括未结算预留。已报告部分的费用汇总不是供应商账单，未知用量不能推断为零成本。费用单位与既有模型账本一致（micros，按 Host 配置费率估算）。采集频率应基于聚合查询与数据库锁等待实测决定。可以给 Prometheus 或 OpenTelemetry Prometheus receiver 提供该端点，但实际采集器、告警路由、分布式 trace、长期保留及安全配置尚需部署验证。

## 4. 灾备与上线验收

沿用 [模型传输与恢复演练](../deployment/model-transport-recovery.md)；备份恢复命令只允许隔离测试部署。生产恢复必须先隔离旧数据库、进程和凭证，确定唯一可写主库，并验证恢复点之后未决操作；恢复数据库快照之前须考虑外部调用/账单对账。

| 项目 | 当前验收范围 |
|---|---|
| API/Worker 故障接管 | 单主机独立进程强杀、真实 lease 到期、旧代次拒绝 |
| 存储 | SQLite、真实 PostgreSQL 单主数据库；备份/恢复合成演练 |
| 业务 | 三个离线只读插件；无需真实模型、行情或资金 |
| 未完成 | 跨主机、数据库主从故障转移/分区/恢复点及恢复时间目标；24h+ soak；真实模型账单和供应商 SLA；外部 IAM/密钥/告警联调；独立安全评审及完整 OS 沙箱 |

以上未验收项目是上线前置条件，不因 H3b-10 完成而自动满足。H4 已提供 [受控 Action 研发切片](../plugins/controlled-actions.md)，仍不授权真实外部生产写入。后续 RC1、RC2 已增加候选包和单机主备演练；当前状态见 [版本与验收](README.md)。
