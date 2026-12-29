# H3b-2：受 fencing 保护的自动恢复（v0.11.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

目标：在可信 Host 及已有 SQLite/PostgreSQL 事务边界内，允许多个独立 Structured Agent Worker 领取任务、按数据库时钟续租，并在 Worker 中断时有界地自动恢复。量化/工单插件共用这套执行机制，不修改业务工具。不是通用 exactly-once 外部副作用引擎。

## 1. 启用与升级

**历史 v0.11.0 发布说明**（v4 迁移历史见 [资源治理](resource-governance.md)；当前以本页顶部 v7 指南为准）。已有 v0.10.0 或更早受管数据库（control schema v1）：先停止所有旧版本 API 和 Worker，确认无旧进程仍在运行，备份数据库，再显式升级。新版本拒绝在未升级的 v1 数据库上直接 serve/worker；旧版本重新打开 v2 会拒绝。不可滚动混跑 v1/v2（二进制已经在运行的旧进程不会自动感知 schema 版本更新）。

SQLite：

```bash
python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
```

PostgreSQL：

```bash
python -m harness_service upgrade --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo --confirmed-stopped
```

自定义部署须同时提供原先的 `--config`。旧任务、身份、批准、预算、结果继续可读；不会把既有任务自动改为租约任务。尚未完成的旧 claim 仍需确认旧 Worker 停止后执行原 Host recover 操作。新部署 bootstrap 直接创建 v2，无须 upgrade。

参考部署默认保留 `demo`（人工恢复）profile，新增显式 `leased`（30 秒租约、最多 2 次自动恢复）profile。原启动命令不变，选择新 profile：

```bash
# API 和至少一个 Worker 已运行，可在多个终端启动相同 Worker 命令
python -m examples.service_client --profile leased --plugin support --decision approve
python -m examples.service_client --profile leased --plugin quant --decision reject
```

PostgreSQL 部署追加 `--data-dir .qh/pg-service` 给示例客户端。默认客户端显式批准/拒绝，不是生产自动审批。真正不同主机的 Worker 需要连接同一 PostgreSQL 数据库/schema，使用兼容配置、插件代码和该租户已分配的 worker 角色凭证；API 对外 TLS 等仍由部署方提供。Worker 运行中的租约对每次提交的任务固定，不因后来更改 profile 消失。

自定义清单的 profile 可添加：

```json
"lease": {"seconds":30,"max_recoveries":2}
```

参见 `examples/deployment.support.json` 的 `tickets-leased` profile。seconds 3..300，max_recoveries 0..10，0 表示过期后隔离旧 Worker 但不自动重试。仅接受 policy.adapter = structured；实际执行必须是已验证的 StructuredAgent 类型，模型 provider 仍可拔插。不支持在 graph 或任意自定义 adapter 上只改标签启用自动接管。

## 2. 执行 fence 与租约

```mermaid
flowchart TD
  A[Ready durable task] --> B[Claim + new generation + deadline]
  B --> C[Fenced Worker runtime]
  C -->|heartbeat while executing| B
  C -->|exact approval required| D[Parked]
  D -->|Independent reviewer| A
  C -->|finish + clear claim| E[Done]
  B -->|Database deadline expired| F[Invalidate old fence]
  F --> G{Durable task state}
  G -->|created, waiting, failed; budget allows| A
  G -->|running| H[Failed, preserve reservations]
  H -->|Recovery count allows| A
  H -->|Recovery limit| I[Blocked]
  G -->|already succeeded or cancelled| E
```

- `control_fences` 为显式启用租约的任务存储固定策略、generation、随机 claim ID、截止时间及恢复次数。领取任务与生成新 fence 原子完成；generation 严格递增。租约不等同于员工/用户的认证凭证；没有公开领取或续租端点。
- Worker 在独立线程每约 lease/3 秒续租。续租认证、参与者授权、claim ID、generation、数据库时间检查同一事务，过期不能复活。心跳故障停止续租；最终由数据库状态决定是否能继续变更。
- Worker runtime 绑定 task ID 和 fence；在控制平面的每次 worker task 操作（读、claim、finish、prepare、execute、review confirmation、模型预留及结算、计划和记忆等）中，被同一关系数据库事务检查。原始 worker token 不具备执行已启用租约的任务的权限。
- SQLite BEGIN IMMEDIATE 或 PostgreSQL schema advisory lock 仍是当前短事务串行化基础。事务获取锁后读取数据库时钟；嵌套操作在同一事务使用同一时钟快照，允许已经授权且持有锁的原子事务完成。过期后的下一事务必须重新检查；接管事务无法与受保护的工具事务并行提交。数据库时钟跳变可能影响过期时间，仍以共享数据库的当前时间与持久 epoch 为准。
- 领取时在该 worker 角色所属租户及任务范围内扫描最多 100 个已过期 claim。作废旧 fence 与修改任务状态、队列及记录审计原子完成。运行中变为 failed 后按有界策略 retry；等待批准的任务从持久 Structured Agent 状态重新 inspect，保留原 proposal/call ID/binding；已完成但尚未来得及结算队列的任务只标记 done，不再次执行。授权撤销会阻止自动执行。达到上限转 blocked，需请求者显式 retry，恢复次数不清零。
- 结算模型调用还要求其创建时的 generation 匹配。前一代预留（包含故障时未知结果/费用）不会被新代复用或清零。旧 Worker 的晚到响应不能修改账本、计划或结果。

## 3. 可观测状态

认证 GET task 返回 `lease`：null（未启用）或包含 seconds、generation、expires_ms（数据库 epoch 毫秒，释放后 null）、recoveries、max_recoveries。不会返回随机 claim ID 或 worker token。原队列计数保持兼容。审计包含 service_lease_expired，subject 为新队列状态；续租有认证审计记录。当前仅任务级心跳，不是独立的空闲节点注册/健康服务。

当 worker 崩溃，另一 Worker 的正常 claim/poll 会接管，不需要人工运行 scheduler。恢复后原独立审批、调用缓存、配额仍有效。Host recover 仍可使用，但必须先确认旧 Worker 停止；非 lease / graph 任务不会被自动扫描。

## 4. 安全及未完成边界

当前只允许受信 Host 注册的只读、有限、确定性工具。未实现不可信代码 sandbox，也不保证外部模型网络请求绝对只调用一次：旧 Worker 在租约到期前已持久预留的请求可能仍在网络中或晚返回，费用仍可能发生，但过期的 session 无权结算或使用该响应，预留保留。禁止将此机制用于真实交易、外部副作用、未经授权的外部系统写入。此类工具需独立的幂等/outbox、外部 fencing 和对账协议。

原 Deep Agents / LangGraph checkpoint 仍为本地 SQLite 文件，拒绝在该 adapter 上启用 lease。v0.12.0 新增 [独立 relational graph adapter 与连接池](distributed-checkpoints.md)。细粒度行锁及高吞吐调优、独立节点健康注册、SSO/密钥服务与外部可观测平台是后续里程碑。当前不是 HA 数据库或多地域容灾实现。

## 5. 验收

- 两种关系数据库均验证：过期 claim 不可续租，原始 worker session 和旧 epoch 无法改状态、执行工具或结算；新 epoch 无法结算旧代模型 attempt。
- 模拟处于审批时失效，保留精确 proposal、拒绝/批准机制，工具调用仅记账一次。
- 真实子进程获取租约、开始任务并预留模型调用后被杀死，第二个 Worker 在数据库截止时间后接手，未知预留保留。
- 长时间模型调用时的心跳续租，四个并发 Worker 处理八个任务并校验结果及调用次数。
- v1 到 v2 的显式离线升级及未启用租约的旧任务兼容，实际 PostgreSQL HTTP/API/Worker 进程测试与 SQLite 容器示例。
- 真实 PostgreSQL 测试仅在显式配置独立的测试 DSN 时运行，使用随机测试 schema 并清理，不在真实业务数据库运行。
