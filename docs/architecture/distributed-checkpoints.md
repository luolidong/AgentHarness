# H3b-3：跨节点 Graph checkpoint 与有界 PostgreSQL 连接池（v0.12.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

目标是通用 Agent Harness 的共享执行基础设施，不绑定任何业务。Structured Agent 延续 H3b-2；新增受管、可租约接管的真实 Deep Agents / LangGraph 适配器 `deep-agents-relational`。原 `deep-agents` 本地 SQLite checkpoint 路线不变，不能开启自动接管。已有任务及 checkpoint **不会迁移、转换或重新绑定执行策略**。

**版本提示：** 下列 v3 升级流程仅供历史版本参考；历史 v0.14 部署曾遵照 [v4 升级指南](resource-governance.md)。

## 1. 兼容性与升级

已有 **control schema v1 或 v2** 的受管 SQLite / PostgreSQL 数据库，停掉所有旧 API、Worker 和其他 Host 进程并备份后，执行（自定义部署同时使用原 `--config`）：

```bash
python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
# 或 PostgreSQL
python -m harness_service upgrade --postgres-dsn-file /secure/harness.dsn --postgres-schema harness --confirmed-stopped
```

成功返回 `{"status":"upgraded","storage_version":3}`。新部署直接 bootstrap。旧二进制重新打开 v3 会拒绝；不要混跑旧进程。升级保留任务、审批、调用账本、租约及代次；v1 非租约任务仍非租约。备份恢复需停止所有进程并整体恢复同一时点的数据库；不支持在线降级。

## 2. 图持久化和安全边界

```mermaid
flowchart TD
    API[Independent approval API] --> DB[(Shared relational DB)]
    W1[Worker epoch 1] --> F[Task-scoped fence]
    W2[Worker epoch 2] --> F
    F --> R[ManagedRuntime / policy / participant check]
    R --> DB
    DB --- G[Graph checkpoints + pending writes]
    DB --- J[Task / tool journal / model ledger / queue]
```

- 新 `RelationalCheckpointSaver` 实现同步 LangGraph saver；持久化 checkpoint、父链、namespace 和 pending writes，支持按任务读取历史；不接受任意线程 ID。底层 SQLite/PostgreSQL 共用同一事务及数据库时钟校验。
- 每次 checkpoint 读/写都检查 worker 身份、任务分配、全部参与者、固定 adapter、claim ID、generation 与 deadline；写入要求任务 running。过期或被替换的 Worker 不得写 checkpoint、结算模型或执行业务工具。
- SDK 仅在可选 adapter 内导入；core 只定义关系表。序列化使用已固定依赖版本的 JsonPlus（禁用 pickle、严格 msgpack allowlist，通过图构建扩展可信类型），不保存任意 configurable 元数据或模型凭证。每个序列化值最多 2 MiB；每任务最多 4096 行、32 MiB 逻辑存储（含编码后的 payload、标识及 metadata，不含 DB 索引/页开销）。超过限额整次写事务回滚，任务失败。数据库仍是可信边界，需外部加密、备份和访问限制。
- 共享 DB 与模型请求并非同一事务。模型预算在调用前持久化预留，未确定用量保留，重试可能再次调用模型并计入预算。框架不保证外部模型 exactly-once。工具仍仅限可信、只读 Host 注册工具，并以精确审批及工具调用 ID 缓存结果。
- 崩溃后可接管持久化的审批中断、尚未执行的节点和最终答案，以原预算继续；恢复受租约次数限制。**如果尚有 native interrupt，但对应工具结果已持久化，阻断并保留账本，不自动重新审批或重放。** 运维需调查并终止/新建任务；不可强行修改 checkpoint 或扣回预算。非幂等外部副作用不受支持。
- 不支持 async saver、任意 graph/serializer、checkpoint 分叉/复制/删除 API 或跨版本模型图迁移。当前是共享数据库的跨进程接管机制，不是多地域高可用或对所有 LangGraph 功能的兼容承诺。

## 3. 使用方式

安装固定版本的可选 Agent 栈（默认 Structured Agent 不需要）：

```bash
python -m pip install -r requirements-agent.lock
python -m examples.relational_graph_demo --plugin support --decision approve
python -m examples.relational_graph_demo --plugin quant --decision approve
python -m examples.relational_graph_demo --plugin support --decision reject
```

示例走真实 Deep Agents 图、脚本化模型、两个独立 Worker 实例、同一关系库与独立审批。不使用真实金融数据、外部模型 API 或真实资金。Host 多节点部署时，用同一 PostgreSQL schema；Host 注册固定可信模型工厂：

```python
from harness_core import LeasePolicy
from harness_core.execution import RunPolicy
from harness_core.adapters.deep_agents import RelationalDeepHarnessAgent
from harness_service.queue import ServiceProfile
from harness_service.worker import AdapterCatalog

policy = RunPolicy(route="host-model-v1", adapter="deep-agents-relational")
profile = ServiceProfile("graph", policy, "worker", "reviewer", ("org",),
                         lease=LeasePolicy(seconds=30, max_recoveries=2))
catalog = AdapterCatalog()
catalog.register(policy.route, policy.adapter,
    lambda runtime, pinned_policy, task_id:
        RelationalDeepHarnessAgent(runtime, host_model, pinned_policy))
```

`host_model` 由 Host 提供，是已验证的兼容聊天模型对象。不要将模型凭证、DSN、任意 import 路径暴露给业务请求者。部署 manifest 参考 `examples/deployment.support.json`，将 adapter/route/factory 改为 Host 可信配置并配置 lease。现有默认 CLI demo profile 仍为 Structured Agent，避免无意引入 SDK 或真实模型调用。

## 4. PostgreSQL 连接池

Host 可以选择 `PostgresBackend(dsn, schema="harness", pool_size=4)`；CLI 对应 `--postgres-pool-size 4`，包括 bootstrap、serve、worker、upgrade、recover、revoke。0 默认禁用，范围 0–32。每进程独立惰性池，不跨 fork 共享；等待连接最多 10 秒，建连超时 5 秒。没有新增外部依赖：复用原 psycopg 3.2.10（LGPLv3），用标准库同步原语限制连接数。程序退出或 Host 显式 `backend.close()` 时释放空闲连接；活跃连接还回时关闭。异常事务回滚并丢弃连接，下一次操作可新建连接，但**不自动重试事务或不确定的 commit**。

连接池减少频繁连接建立；现有专用 schema advisory lock 仍串行化事务。并发 6 个访问者的连接数边界和 PID 复用已测试，不等价于容量压测、SLO 或 PostgreSQL 高可用。后续需针对真实负载、长时间运行、锁争用与连接预算进行基准/故障演练。

## 5. 验收

- SQLite + 真实 PostgreSQL 16：真实图审批中断后 Worker 重建；实际子进程被 kill 后恢复；旧代次读写拒绝；跨任务访问拒绝；撤权、无租约拒绝、quota 回滚；工具结果已提交但图未推进时阻断；审批拒绝不执行；预算不清零。
- v1/v2 显式离线升级，保留既有任务/审批/模型预留和 lease。旧本地 Deep Agents adapter 不自动接管。
- PostgreSQL 连接池事务回滚、连接复用、限制与关闭，旧非池模式保持。两个参考业务的离线真实图 smoke test；默认量化模拟回归。
- 仍需正式验收：真实模型限流/成本、跨任务授权记忆、长任务测试、容量与灾备、租户级密钥加密和生产 IAM、外部不可篡改审计、沙箱隔离与插件生命周期。
