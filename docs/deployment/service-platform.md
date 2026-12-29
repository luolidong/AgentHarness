# H3a 通用 Harness 服务平台（v0.9.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

v0.15.0 新增 [HTTP 模型传输与恢复演练](model-transport-recovery.md)。v0.14.0 新增 [资源治理及 schema v4](../architecture/resource-governance.md)。v0.13.0 新增 [生产运行基础、并发控制和租户观测](operations.md)。本文描述默认 SQLite 非租约参考部署；v0.10.0 新增 [PostgreSQL 可替换存储](postgres-storage.md)，v0.11.0 新增 [可选 Worker 租约与显式升级](../architecture/worker-leases.md)。

H3a 将 H1 控制平面与 H2 执行层组合为独立 HTTP API、持久队列和 Worker。量化和工单只是可替换示例。核心、队列和 HTTP 不依赖行业插件或 LLM SDK；业务和模型由可信部署清单装载。

## 1. 本机部署

需要 Python 3.11+。从项目根目录运行（不需要 API Key）：

```bash
python -m harness_service bootstrap --data-dir .qh/service
# 终端 A：HTTP API
python -m harness_service serve --db .qh/service/db/harness.sqlite
# 终端 B：独立 Worker
python -m harness_service worker --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/worker.token
# 终端 C：显式批准/拒绝离线示例
python -m examples.service_client --plugin support --decision approve
python -m examples.service_client --plugin quant --decision reject
```

同样命令适用于 Windows PowerShell（Python 命令视安装情况改为 `py -3`）。停止服务使用 Ctrl+C；Worker 在当前轮结束后停止。再次启动 API/Worker 使用原数据库，不重复 bootstrap。bootstrap 拒绝覆盖已有目录，随机生成四个角色的短期 token，默认 7 天，到期后不能继续操作。Unix token 文件权限 0600、目录 0700；Windows 需要由部署者另行设置 ACL。不要将 token 传给模型、提交 Git 或在日志中打印。示例客户端仅连接本机，`--decision` 是操作员显式选择，不是生产自动审批。

macOS/Linux Docker Compose（本机需安装 Docker 与 Compose）：

```bash
# 若尚未初始化
python -m harness_service bootstrap --data-dir .qh/service
export HARNESS_UID=$(id -u)
export HARNESS_GID=$(id -g)
docker compose up --build -d
python -m examples.service_client --plugin support --decision approve
python -m examples.service_client --plugin quant --decision reject
docker compose down
```

容器镜像默认非 root；Compose 用本机 UID/GID 访问同一 SQLite 挂载，不挂载 requester/reviewer/auditor 凭证给 API 或 Worker。API 端口仅映射至 127.0.0.1，Worker 没有外部端口。容器文件系统只读，数据目录可写。不要使用 root 用户运行参考部署；Windows Docker Desktop 的 UID/ACL 映射需要按实际环境检验。保留 `.qh/service/db` 和凭证目录，停止容器不删除数据库。参考镜像只包含无 SDK 离线执行器；真实模型/Deep Agents 部署需构建自己的受信镜像，安装锁定依赖并注册适配器工厂。

## 2. 通用业务插件及部署清单

`examples/deployment.support.json` 是只有工单业务的独立部署清单。换业务不修改队列或 API。清单 v1 固定以下六部分：

- plugins：可信安装包的 `module:factory`，返回 PluginSpec。
- routes：模型路由、Agent adapter 类型、适配器工厂 `factory(session, policy, task_id)`。
- profiles：执行预算与路由、指定 Worker 和 Reviewer、允许租户；客户端只能选择预定义 profile。
- tenants：租户任务数与工具预算上限。
- principals：角色、授权插件版本、工具及 token 有效期。
- version：清单格式版本。

```bash
python -m harness_service bootstrap --config examples/deployment.support.json --data-dir .qh/tickets
python -m harness_service serve --config examples/deployment.support.json --db .qh/tickets/db/harness.sqlite --port 8081
python -m harness_service worker --config examples/deployment.support.json --db .qh/tickets/db/harness.sqlite --token-file .qh/tickets/credentials/other-org.executor.token
```

在独立终端执行 serve/worker；提交任务时使用 profile `tickets` 和 `other-org.author.token`。该配置不装载量化模块。清单是 Host 授信代码配置，不接受 HTTP 用户上传；API 和 Worker 必须使用相同兼容清单与插件代码。已有任务保持持久化策略，不会因为修改 profile 而重新定价/提升预算。升级和插件版本退役需先停止并排空队列、备份数据库；本阶段还没有热更新、滚动升级或自动迁移系统。

## 3. API 契约

除 health 外均要求 `Authorization: Bearer <role-token>`。POST 只接受 JSON object，submit 需要唯一 Idempotency-Key（同请求者/租户、相同 payload 返回同一任务；不同 payload 冲突）。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | /healthz | 数据库连通性（不代表 Worker 健康） |
| POST | /v1/tasks | 提交任务 |
| GET | /v1/tasks | 当前身份授权可见任务 |
| GET | /v1/tasks/{id} | 任务及队列状态 |
| GET | /v1/tasks/{id}/pending | 等待审批的调用 |
| POST | /v1/tasks/{id}/review | 指定 reviewer 批准或拒绝 |
| POST | /v1/tasks/{id}/cancel | 请求者取消未领取任务 |
| POST | /v1/tasks/{id}/retry | 请求者重试 blocked 任务 |
| GET | /v1/tasks/{id}/execution | H2 执行账本 |
| GET | /v1/tasks/{id}/result/{call_id} | 授权结果 |
| GET | /v1/metrics | 审计角色的租户队列计数 |

示例 POST /v1/tasks 请求体：

```json
{"profile":"demo","plugin_id":"support","version":"1.0.0","skill":"triage","allowed_tools":["support_counts"],"goal":"Analyze synthetic tickets","context":{"tickets":[{"id":"T-1","category":"login","status":"open"}]},"max_calls":1}
```

review 请求体仅包含 pending 返回的 `call_id`、`binding` 和布尔值 `approve`。取消和重试使用空对象。没有公开签发身份、Worker 领取、策略修改的 API。错误以 400/401/403/404/409/413/415/503 等状态返回，不暴露内部异常或凭证。HTTP 并发槽位 32，单请求体上限 1 MiB，socket 空闲超时 5 秒（不是完整执行截止时间）。

## 4. 队列和恢复模型

```mermaid
flowchart LR
  A[Requester API] --> B[Ready]
  B --> C[Claimed by one worker]
  C --> D[Parked: approval]
  D --> E[Independent review]
  E --> B
  C --> F[Done]
  C --> G[Blocked: failed]
  G -->|Explicit retry| B
  C -->|Confirmed old worker stopped| H[Host recovery]
  H --> B
  H --> G
```

提交、任务创建、H2 策略固定和入队同一事务；审批及再次入队同一事务。Worker 按租户和固定身份领取，claim ID 防止旧领取者结算。队列与模型预留持久化；H2 已预留但未结算的调用不当作零用量重置。审批阶段 Worker 可退出，另一 Worker 可继续处理。对已经进入 running 的崩溃任务，系统保留 claim；不会因超时自动抢占可能仍在执行的 Worker。先确认原 Worker 终止，再由 Host 执行：

```bash
python -m harness_service recover --db .qh/service/db/harness.sqlite --tenant demo --task-id TASK_UUID --confirmed-stopped
```

未启动的任务重新入队；已在运行的任务转为失败/blocked，需显式 retry；已进入审批的实际图可重新 inspect 持久 checkpoint，恢复审批而不额外调用模型。已撤销的参与者不能继续执行或审批。Host 撤销身份：

```bash
python -m harness_service revoke --db .qh/service/db/harness.sqlite --tenant demo --actor reviewer
```

自定义部署需使用相同 `--config` 参数。这里是受信 Host 运维操作，不能替代生产级故障检测和分布式 fencing。未实现凭证轮换服务；不要通过手工修改 SQLite 恢复权限或预算。

## 5. 安全边界及后续

参考服务只支持可信 Host、单机本地 SQLite 和受控只读工具；本机用户、容器 Worker、SQLite 文件持有者是可信边界内，不是隔离不可信 Python 代码的沙箱。Docker 配置不是独立租户隔离。标准库 HTTP 无 TLS/OIDC、限流/WAF、生产时间预算、分页扩展、外部审计、密钥轮换、HA 或灾备自动化（PostgreSQL 实现参阅新版指南）。跨任务语义记忆、真实模型运行成本和可靠性亦未验证。不能直接对公网或不可信租户开放。H3b 在独立安全和故障验收前不宣称生产级；H4 副作用工具另行设计。
