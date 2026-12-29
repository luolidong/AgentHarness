# H3b-4：通用 Harness 运行基础与容量测试（v0.13.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

框架主线：保持业务插件、模型路由和持久化实现可替换。本阶段不增加金融/交易功能，也不支持外部副作用。没有新增依赖；并发控制、日志、基准均使用 Python 标准库，沿用既有 PostgreSQL psycopg 3.2.10 与可选 Agent 栈。

> v0.19 多进程验收和 Prometheus 端点见 [运行验收](../releases/production-readiness.md)。

## 1. 部署与兼容性

本页为 v0.13 历史设计及基准。历史 v0.14 曾升级到 schema v4，设计细节见 [资源治理历史指南](../architecture/resource-governance.md)；当前升级以本页顶部 v7 指南为准。下文 schema v3、单写锁与无集群配额描述仅适用于历史版本。

本地参考启动（已有 bootstrap，可以直接使用原数据路径）：

```bash
python -m harness_service serve --db .qh/service/db/harness.sqlite \
  --http-concurrency 32 --json-logs
python -m harness_service worker --db .qh/service/db/harness.sqlite \
  --token-file .qh/service/credentials/worker.token --concurrency 4 --json-logs
```

PostgreSQL CLI 将 `--db` 换成 `--postgres-dsn-file /secure/harness.dsn --postgres-schema harness --postgres-pool-size 8`。共享 schema 上的每个进程都维护自己的连接池，请依据数据库连接预算配置进程数量和池大小；不要因为提高并发而耗尽连接造成 heartbeat 超时。Docker Compose 可设置 `HARNESS_WORKER_CONCURRENCY`（默认 1）和 `HARNESS_HTTP_CONCURRENCY`（默认 32），数据和凭证挂载不变。

## 2. 容量保护和安全失败

| 控制 | 默认 / 范围 | 行为 |
|---|---|---|
| Worker 并行 lane | 1 / 1–16 每进程 | 每 lane 同时只执行一个 claim；各 worker 独立心跳；Host factory/模型必须线程安全或为每任务新建实例 |
| HTTP 连接 | 32 / 1–128 每进程 | 超出并发上限立即 503；保持原 socket 读写超时和请求体限制 |
| 领取扫描 | 64 候选 / 每次 claim | 保持先到先处理，错误授权/状态候选先阻断，后续轮询才继续；单次 run_once 无可领取结果不保证整个队列为空 |
| 租户限制 | 既有 H1 配额 | 任务创建配额和 H2 模型/工具预算仍由 DB 原子校验 |
| 存储故障 | 退避从 max(250ms, poll) 开始，上限 60s | 下一次正常 claim，不重放不确定的提交/结算/模型请求 |

并发限制是**单进程**限制，而非每租户或整个集群的 Worker 并发配额。现有任务/身份/审批/模型账本、Graph checkpoint 仍共享原事务锁与 fencing 校验。仅添加领取索引及候选上限，不使用未经安全证明的行锁替代 schema 事务锁。空轮询及指标查询仍有授权审计开销，较大历史库聚合会占用事务锁；建议先使用低频采集，观察延迟/租约过期，不作无证据吞吐承诺。

数据库不可用或 commit 结果不确定：SQLite OperationalError 与 PostgreSQL 错误统一为脱敏 StorageUnavailable。Worker 不重做同一结算，适配器收到直接存储异常不覆盖任务状态；停止当前 claim 的 heartbeat，后续根据原任务状态、lease deadline 和恢复上限接管。无租约任务仍须确认旧 Worker 停止后 Host 恢复。未结算模型预留不释放。没有对任意第三方 SDK 异常包装或外部副作用的 exactly-once 保证。

SIGTERM/SIGINT 到达后 Worker 停止发起新轮询，已经开始的领取/执行可以 drain；Compose Worker 停止宽限 60 秒。不能安全地强杀任意 Python 模型调用或线程，因此需要 Host 明确设置真实模型客户端超时/连接限制；若进程被强制终止仍依既有 lease/Host 恢复协议。本文的 HTTP server 是本机参考实现；生产应外置 TLS、WAF/入口鉴权、真实请求总时限和统一进程管理。

## 3. 运营观测：审计员授权

| 端点 | 权限 | 内容 |
|---|---|---|
| GET /livez | 无 | HTTP 进程可响应，不访问 DB |
| GET /readyz | 无 | 检查 schema v3 和队列表是否可达；存储失败 503 |
| GET /healthz | 无 | 保持兼容，等同 readiness |
| GET /v1/metrics | 本租户 auditor | 既有队列状态计数，不改变返回形状 |
| GET /v1/operations | 本租户 auditor | 同事务快照：队列、任务、阻断原因、租约状态、自动恢复次数、model attempt 状态及已结算延迟统计 |
| GET /v1/tasks/{id}/execution | 既有任务访问授权 | 每任务模型账本、请求哈希及用量 |

通过凭证文件读取 auditor token（仅在可信运维终端）：

```bash
printf 'header = "Authorization: Bearer %s"\n' "$(cat .qh/service/credentials/auditor.token)" | \
  curl --config - -fsS http://127.0.0.1:8080/v1/operations
```

`operations` 的值只覆盖该租户的 service jobs；没有租户/任务 ID、业务上下文或模型 prompt。计数是持久化历史快照，不是实时 QPS；`leases.expired_claims` 可能暂时未被扫描，`model_attempts.reserved` 包含正在进行与未知/中断的预留，不能全部解释为失败或零成本。`model_latency_ms` 提供有记录的 count、sum、min、max，可由外部系统计算均值；不伪造实时 histogram 或 p95。健康检查只证明基础可达性，不代表真实模型、每个 worker 或整个集群都健康。

## 4. Host JSON 事件

`--json-logs` 可选开启 stderr 事件；API stdout 保持启动信息，`worker --once` stdout 保持原返回。Compose 参考模式开启事件。HTTP 响应返回系统生成的 X-Request-ID，HTTP 事件记录固定 route 类别、方法、状态、耗时、请求 ID；过载含 busy 事件。Worker 事件记录领取、已提交结算、失败、租约丢失、退避，包含任务/claim UUID、代次及耗时等固定字段。通过任务 ID 与原有 execution trace/审计账本关联（HTTP 请求 ID 只用于 API 日志关联）。

不记录原始 URL、headers、token、DSN、租户/用户标签、prompt、工具输入/输出、异常 raw message。该日志面向可信 Host，不提供未授权的日志检索 API。JSON sink I/O 失败不改变任务事务，普通 stderr 可能阻塞或丢失，不是持久账本或不可篡改审计；外部 SDK 和代理日志另行保护。生产需接入可靠日志收集、轮转与访问控制。

## 5. 合成容量基准

```bash
# 独立临时 SQLite，不修改现有 Harness 文件
python -m examples.capacity_benchmark --tasks 64 --workers 1 --tenants 4
python -m examples.capacity_benchmark --tasks 64 --workers 4 --tenants 4
# 明确使用测试 DB；创建随机独立 qh_bench_* schema，结束后清理
python -m examples.capacity_benchmark --tasks 64 --workers 4 --tenants 4 \
  --postgres-dsn-file /secure/test.dsn --postgres-pool-size 4
```

任务数 1–1000、worker 1–16、租户 1–16（不得超过任务数）。合成 support 与 quant 业务、逐任务独立审批，部分批准、部分拒绝，真实 Structured Agent/关系库/账本，不调用真实模型或真实金融数据。将队列领取、任务执行、审批、模型预留与工具验证纳入实际流程。验证所有终态、每任务工具用量、租户完成数和模型尝试总数；失败即退出，不报告虚假成功。完成耗时包含提交、首轮执行、逐项审批、恢复执行，不含初始化和末端验证；p50/p95/max 是 **实际处理成功的 Worker run_once 耗时**（含领取与结算），不是端到端业务用户延迟或模型服务延迟。

本次研发环境实测（2026-12-28，SQLite / PostgreSQL 16.2，64 个任务、4 租户、PG pool=4，每组独立新库，单次运行）：

| 后端 | Worker | 完成任务 | 完成任务/秒 | Worker job p95（ms） |
|---|---:|---:|---:|---:|
| SQLite | 1 | 64/64 | 42.009 | 12.250 |
| SQLite | 4 | 64/64 | 35.194 | 239.268 |
| PostgreSQL | 1 | 64/64 | 15.519 | 42.499 |
| PostgreSQL | 4 | 64/64 | 13.229 | 161.744 |

每组批准/拒绝各 32，模型调用 192 次。该短任务合成负载下 4 worker 未提高吞吐，说明串行事务、排队/调度和连接争用的影响仍需评估；不能直接断言某一成本项的占比，亦不代表有真实长延迟模型的负载。后续先建立 DB 锁等待基准，再考虑安全的锁粒度优化。

本地基准不能代替长时间压测、真实模型延迟、集群故障恢复或生产容量承诺。建议先测 1/4 worker，再按 DB 锁等待、连接预算、模型延迟和 lease 过期调整；不能假设线程数量翻倍就有吞吐翻倍。

## 6. 验收与后续

- 双后端：审计聚合角色/租户隔离、有限领取扫描、并发 lane/drain、readiness/liveness、日志脱敏、存储失败保留 claim、Structured/真实 Deep Agents graph 的安全恢复。
- 真实 PostgreSQL：终止持有事务的测试数据库连接，验证回滚、连接丢弃、后续重连且无事务自动重放；真实 lease 和进程故障回归。
- 双业务多租户混合容量测试：完整审批、结果、预算、隔离验证；HTTP 真实连接过载返回 503。
- 尚未实现：跨进程动态容量配额、真实模型 route 级熔断与强制可取消超时、数据库细粒度并发、长期 soak/SLO 与高可用/灾备自动化、实际 OTel 采集器/Prometheus 服务联调（v0.19 已提供租户授权文本指标）、生产 IAM/密钥与沙箱隔离。
