# H3b-1：可替换关系型持久化（v0.10.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

历史 v0.14.0 的受管 v1/v2/v3 schema 曾须停旧 API/Worker/Host、备份并 [显式 upgrade 至 v4](../architecture/resource-governance.md)。

目的：让通用 Harness API、Worker、控制平面、模型预算、审计与任务队列可选择 SQLite 或 PostgreSQL，业务插件和 Agent adapter 使用原有契约。默认本地 SQLite 保留，无必装第三方依赖；PostgreSQL 是可选后端，而不是另一份 Harness 业务代码。

## 1. 设计与边界

```mermaid
flowchart TD
    A[Authenticated API] --> Q[RelationalTaskQueue]
    W[Independent Worker] --> Q
    Q --> C[ControlPlane / Scoped Runtime]
    C --> L[Execution Ledger / Tool Journal]
    L --> P[RelationalBackend transaction port]
    P --> S[SQLiteBackend]
    P --> G[PostgresBackend]
```

- `harness_core/storage.py`：事务端口及两种关系型实现。未选择 PostgreSQL 时不导入 psycopg。
- `RelationalTaskStore`：同时服务两种后端；保留 H0 的 SQLiteTaskStore 向后兼容入口。PostgreSQL 仅通过受管 ControlPlane 使用，不暴露 H0 绕过方式。
- `RelationalTaskQueue`：同一套提交、审批、领取、重试、恢复逻辑；保留 SQLiteTaskQueue 兼容别名。
- SQLite 维持 BEGIN IMMEDIATE；PG 16 使用 READ COMMITTED + 共享 schema advisory lock + 认证租户独占行锁；Host 事务仍独占 schema，启用全局领取限额时额外锁单例行。确保同租户配额检查+写入、授权+执行记账、审批+入队原子提交。模型调用仍在事务外。
- PostgreSQL 按专用 schema 使用顺序列，预算和费用支持 BIGINT；查询绑定值，不拼接用户字符串。数据库错误返回脱敏失败（HTTP 503），不输出 DSN、SQL 或请求数据。
- 连接超时 5 秒、锁等待 10 秒、SQL statement timeout 30 秒、事务空闲超时 60 秒。它们不是 Worker/模型的执行截止时间。不透明的提交失败不自动重放；原 idempotency key 可以查询/重试提交。
- 同一 schema 只允许同一版本的受信 Harness 代码及兼容配置访问，禁止外部应用绕过锁直接写表。数据库角色能读取该 schema 的完整数据，不是强租户隔离。跨主机要同步系统时钟，token 到期依据应用时间。

这是生产基础设施第一步：同租户事务与 Host 管理仍可能竞争；默认每事务建立连接，v0.12.0 提供可选有界连接池，v0.14.0 提供受管跨租户行级并行。Structured Agent 和新 relational graph adapter 提供 lease/fencing。未启用租约的 Worker claim 依然持久，只有确认原 Worker 已终止才允许 Host 恢复。已保留但未结算的模型调用不把账本清零。

## 2. 本机 SQLite 方式（原有用户无需迁移）

继续使用 [H3a 服务运行指南](service-platform.md) 中的命令。旧 SQLite 文件、任务与 token 继续兼容。SQLite 和 PostgreSQL 是不同的持久部署，不进行自动跨数据库数据迁移。

## 3. PostgreSQL 部署（受信环境）

准备一个 PostgreSQL 16 专用数据库和受限数据库角色（角色具备创建自己的专用 schema 及读写其表的权限）。不要对生产数据库运行测试，不使用管理员账号作为生产服务身份。生产远程连接应由部署方配置受验证的 TLS、网络访问约束、安全备份与凭证轮换。

```bash
python -m pip install '.[postgres]'
# 如需要 Deep Agents，同时安装原有锁定依赖
python -m pip install -r requirements-agent.lock '.[postgres]'
```

使用 Host 的密钥管理器或受限文件提供 DSN。例如在 git 已忽略的 `.qh/postgres.dsn` 文件内填写自己的连接配置（不是以下占位示例的密码）：

```text
postgresql://HARNESS_USER:YOUR_PASSWORD@DB_HOST:5432/HARNESS_DATABASE?sslmode=verify-full
```

请将权限设置为仅部署者可读（Unix `chmod 600 .qh/postgres.dsn`；Windows 需设 ACL）。不要把 DSN 填入部署清单、命令行参数值、Git 或日志；CLI 只接收文件路径。生产 API 与 Worker 仅应取得各自所需文件的读取权限。本示例数据库角色是受信 Host 边界内的应用角色，尚未做数据库角色最小权限分离。

启动一个新部署（schema 默认 harness，必须是专用 schema；不允许 public、系统 schema 或未授权命名）：

```bash
python -m harness_service bootstrap --data-dir .qh/pg-service --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo
# 终端 A
python -m harness_service serve --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo
# 终端 B
python -m harness_service worker --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo --token-file .qh/pg-service/credentials/worker.token
# 终端 C（合成数据，显式操作员批准/拒绝）
python -m examples.service_client --data-dir .qh/pg-service --plugin support --decision approve
python -m examples.service_client --data-dir .qh/pg-service --plugin quant --decision reject
```

首次 bootstrap 创建专用 schema 和受管数据表、四个短期角色 token；拒绝覆盖已有本地数据目录。后续 serve/worker 不会创建未知 schema，也不会静默转换旧库。可在不同机器上运行 Python API 和 Structured Agent Worker，但必须连接同一数据库/schema、使用兼容的插件/配置和凭证。HTTP 本身仍仅为本机参考入口；不要直接暴露公网。Deep Agents 默认 graph checkpoint 仍是单机 SQLite 文件，需要同一可信 checkpoint 文件才能恢复；v0.12.0 可选择新的 [relational graph adapter](../architecture/distributed-checkpoints.md) 共享数据库 checkpoint。

自定义部署清单同样支持上述参数，再加 `--config examples/deployment.support.json`（所有进程均使用同一清单）。库中 token 仅存摘要。自定义角色 worker 文件名为 `tenant.actor.token`，API 提交使用该清单声明的 profile。

### Host 运维

```bash
python -m harness_service recover --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo --tenant demo --task-id TASK_UUID --confirmed-stopped
python -m harness_service revoke --postgres-dsn-file .qh/postgres.dsn --postgres-schema harness_demo --tenant demo --actor reviewer
```

恢复之前必须确认旧 Worker 停止；不能用时间阈值假定旧 Worker 已死。数据库不可达返回 503/停止运维命令，在连接恢复后检查现有任务、账本与 claim，而不是手工重置计数或审批。

## 4. 验收

普通测试：`python -m unittest discover -s tests -v`。CI 新增 PostgreSQL 16 服务容器和独立进程测试。真实数据库测试仅在显式设置 `HARNESS_TEST_POSTGRES_DSN` 时运行；只允许专门的测试数据库/角色，测试会创建并清理随机前缀 schema。

- 并发同幂等键提交仅一个任务、不同 Worker 独占领取、旧 claim 不能结算。
- 任务创建失败回滚、嵌套事务回滚、租户隔离、独立审批、撤权检查。
- 量化和工单共用 PostgreSQL 队列、重启后的工具结果与费用账本、BIGINT 高额度、故障后保留模型预留。
- 独立 CLI/API/多个 Worker 进程重启测试；真实 Deep Agents 使用 PostgreSQL 执行账本与本地 graph checkpoint。
- SQLite 与原量化案例全量回归。

依赖说明：可选 `psycopg[binary]==3.2.10`（psycopg 与 psycopg-binary LGPLv3，包含平台二进制依赖的许可需在实际发行镜像中保留），用于 PostgreSQL 连接和参数绑定。默认 SQLite 无新增依赖。当前 Docker Compose 仍为 SQLite 离线参考镜像；PG 模式通过上述 Python CLI 部署，构建自用镜像时选装 postgres 依赖。PG 服务镜像仅在 CI 使用。正式生产仍需完善迁移管理、细粒度并发、容量测试、SSO/密钥服务以及灾备演练。
