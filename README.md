# QuantHarness · General Agent Harness

**以通用企业级 Agent Harness 为产品，以量化研究为参考业务插件。** 框架不依赖量化领域；业务、模型与持久化实现通过明确的边界组合，不在 Runtime 内编写业务分支。

当前版本：`1.0.0rc2`（预生产演练候选：单机 PostgreSQL 同步主备切换与持续负载门槛）。企业级是建设目标，目前仍为可信 Host 管理的研发与集成框架，不是生产安全沙箱。

## 通用能力

- 独立 `harness_core`（标准库即可运行），版本化 Tool、Skill、Subagent 与 Plugin 契约。
- Host 显式注册和选择业务插件；任务固定插件版本、Manifest、上下文快照及工具允许列表。
- 默认拒绝；校验工具参数；人工审批与任务哈希、调用 ID、工具名称、参数绑定；调用预算、结果缓存和审计。
- 可替换的 TaskRepository 接口，SQLite 实现；真实 Deep Agents / LangGraph 可选适配器，持久 checkpoint、审批恢复、模型调用限制和受控子智能体。
- 业务上下文及结果摘要由插件显式定义，完整结果保留在 Host 侧；默认摘要为空。
- 量化研究、离线工单分析、知识目录三个插件共用同一 Runtime 与受管控制平面。
- H1 受管模式：持久化身份/租户、四类角色、版本和工具级授权、任务分配、独立审批、凭证过期/撤销、租户任务限额、身份审计。

## v1.0 RC2：预生产演练

- 独立临时 PostgreSQL 主备、真实 WAL 同步复制；停止并确认旧主后手动提升备用库，原连接池通过多主机 DSN 恢复，验证审批、额度、模型账本和两个业务任务。
- 持续负载模式在同一 API、Worker、数据库与租户内按节奏反复运行；时长不足、进程退出或指标超限均失败。支持 24 小时以上测试；短时演练不替代完整长测。
- 仍为 schema v7；不包含数据库自动提升或生产跨主机 fencing，不启用真实外部写入。

[RC2 预生产演练、24h 命令及 GA 验收边界](docs/preproduction.md)。

## v1.0 RC1：发布门槛与恢复隔离

- 独立 Wheel 构建、摘要校验、全新虚拟环境安装，脱离源码执行 SDK、API、Worker 与量化离线烟测；CI 留存候选 Wheel 和脱敏证据。
- 完整门槛要求真实 PostgreSQL 测试集群、全部可选回归无跳过、双后端各 120 个合成任务的多进程验收、双后端备份恢复及受控 Action 恢复隔离。
- 新 Host 命令 `action-restore-quarantine` 在旧快照恢复后原子禁用全部 Action policy，非终结的待审批、待派发和已领取记录转 uncertain；只读正向对账，不重派。
- **保留 schema v7**；RC1 是研发发布候选版本，并非生产认证或正式 1.0.0。生产 HA、24h+ soak、真实连接器及独立安全审查未完成。

~~~bash
python -m scripts.release_gate --profile package --artifacts-dir reports/rc
~~~

[RC1 构建、完整门槛、灾备隔离、候选包安装及上线条件](docs/release-candidate.md)。

## H4：受控 Action 插件与外部副作用

- Agent Tool 保持只读；新增独立 ActionSpec、ActionAdapter 与 ActionService，Host 精确授权、三个角色分离、所有风险级别需审批。
- 审批绑定业务版本、参数、租户与幂等键；事务 Outbox 原子领取、独立 Action Worker 派发、租约过期与结果不确定绝不自动重派。
- 只读对账正向收据、独立审批补偿、领取前取消、租户容量/暂停、审计 action_id 与 Prometheus 状态计数。
- 三业务仅离线合成：工单标签、知识归档、量化研究报告发布；不依赖或连接真实交易。
- **schema v7**：v1–v6 必须停全部旧进程、备份并离线升级；默认 Action 不启用。仅可信 Host factory，不支持签名 Action 或生产第三方连接器验收。

```bash
python -m examples.action_demo
```

[Action 插件开发、HTTP/CLI、故障恢复和 schema v7 升级](docs/controlled-actions.md)。H4 完成当前研发功能主线，不等于取得生产写入授权。

## H3b-10：多进程运行验收与运营指标

- 两个独立 API、独立 Worker、两个租户和三个可替换业务插件的端到端离线验收；主动终止 API 与 claim owner，验证跨 API 幂等提交、真实租约到期接管及旧代次拒绝。
- `GET /v1/metrics/prometheus` 仅本租户 auditor 可读；持久队列、租约、模型尝试、已报告和未知用量及延迟快照，固定枚举标签、不暴露身份或业务数据。
- 可配置批数、并发与端到端 p95 / 吞吐验收门槛；不通过则命令非零退出。保持 schema v6，不新增外部依赖。

```bash
python -m examples.cluster_acceptance --rounds 5 --batch 24 --max-p95-ms 60000 --min-tasks-per-second 1
```

[运行验收、监控及灾备说明](docs/production-readiness.md)。该测试是单主机多进程、离线合成业务的研发验收，并非数据库自动故障转移、跨主机生产部署、真实模型账单或长期 SLO 的证明。

## H3b-9：企业身份与租户管理

- Host 固定 HTTPS issuer、audience、Ed25519 公钥，验证短期 access token；固定外部 subject 到本地租户/角色/精确工具授权。角色不来自 token，撤销立即生效。既有 opaque bearer 兼容。
- 只读 auditor 管理 API 及同源浏览器控制台 `/admin`：租户身份状态、已授权插件、任务运行计数、分页审计。Host 运维写操作仍使用独占事务 CLI。
- 模型路由支持命名文件密钥引用，审计可按游标导出到外部收集器；无密钥值进入配置或接口。
- **历史受管存储 schema v6**：当前 v7 升级请参见 H4 指南；v1–v6 必须停旧进程、备份并显式离线升级。无身份供应商时仍支持旧 local 模式。

[企业身份、密钥引用、管理控制台和 v6 升级指南](docs/enterprise-management.md)。当前是静态公钥 access-token 接入参考实现，不含浏览器 OIDC 授权码登录、自动 JWKS 轮换或生产外部 IAM/密钥服务联调；审计导出不等于不可篡改存储。

## H3b-8：签名插件与隔离执行

- 独立纯 Python 插件 ZIP、Ed25519 签名描述符，Host 固定可信公钥；签名、ZIP 摘要与契约不匹配时拒绝加载。
- 签名描述符摘要（包括制品 SHA-256、工厂引用和契约）参与任务版本 pin，旧任务不能静默替换同版本实现。
- 新 opt-in Linux 子进程适配器：工厂、上下文校验、工具与摘要均在新进程执行，限制 CPU、地址空间、文件输出、描述符与总运行时间，关闭继承的环境和 FD；异常不泄漏数据，失败工具预算不重复消费。
- Host 原子版本准入切换：把当前版本设为 draining、保留存量任务，同时启用目标版本，不自动迁移任务或授权。
- `require_signed_plugins: true` 可以拒绝旧的未签名工厂注册；兼容已有可信模式，该阶段 schema 为 v5，当前为 v7。

详见 [签名制品、独立进程及版本回退](docs/signed-plugins.md)。签名和进程边界不等于沙箱；签名模式仍只允许经审核的可信发布者，不提供文件系统/网络/UID 隔离、任意第三方代码运行或外部副作用。

## H3b-7：通用插件 SDK 与生命周期

- Plugin 是业务发布单元，Skill 是文件化任务方法，Tool 是类型化执行能力，Subagent 是受控专业角色；Provider/Policy 继续由 Host 独立配置。
- `harness_sdk` 提供独立脚手架、严格版本化 JSON manifest、SKILL.md 和离线契约验收；兼容旧 factory 注册方式。
- 第三个独立业务 `knowledge` 仅分析固定知识目录元数据，无需量化或模型 SDK。
- 按插件精确版本持久化 enabled/draining/disabled；停止新任务、保留存量审批与结果、不强制卸载 Python 代码。仅 Host CLI 可以改状态。
- **历史受管存储 schema v5**：当前 RC1 旧 v1–v6 必须停止所有旧进程、备份并显式离线升级；不可混跑。

```bash
python -m harness_sdk scaffold /tmp/inventory --plugin-id inventory
PYTHONPATH=/tmp/inventory:. python -m harness_sdk check /tmp/inventory/manifest.json --fixture /tmp/inventory/fixture.json
python -m harness_sdk check harness_plugins/knowledge/manifest.json --fixture harness_plugins/knowledge/fixture.json
```

[插件开发、安装、契约测试、生命周期及 v5 升级指南](docs/plugin-sdk.md)。Manifest hash 仅绑定契约元数据，不是代码签名；当前只允许可信 Host 安装的只读插件。

## H3b-6：模型传输与恢复演练

- 可选 `HTTPJsonProvider`：标准库、Host 固定模型路由、HTTPS 证书校验、连接/读取超时、可终止本地子进程的总截止、响应大小约束；不隐式重试或跟随重定向。
- Structured Agent 的 leased Worker 在续租失败时取消支持取消的本地模型传输。远端已开始执行的请求可能仍计费；不保证远端取消，不把未知调用记成零成本。现有 Deep Agents adapter 继续使用其自身 SDK 网络语义。
- 将一次模型上下文读取合为同租户 scoped 事务，避免在执行热路径扫描完整模型 trace；预留和结算仍分别校验权限及 fencing。
- 在独立合成部署中使用 SQLite backup API 或 PostgreSQL `pg_dump` / `pg_restore` 恢复两个业务的审批、配额、执行账本。该阶段保持 schema v4；当前 RC1 使用 v7。

```bash
python -m examples.recovery_drill
```

[模型 Provider 配置、运行边界、压测和恢复演练指南](docs/model-transport-recovery.md)。默认仍为离线 Provider；只有 Host 显式配置可用的模型和受限密钥文件才会发送网络请求。

## H3b-5：跨租户并行与资源治理

- PostgreSQL 受管操作共享 schema advisory lock，并对认证身份所属租户取得独占行锁；Host 管理与迁移保留 schema 独占锁。同租户权限、审批、预算、租约、图状态仍原子。
- Host 持久化配置全局及单租户 active-claim 配额，跨 API/Worker 进程生效；降低限额只停止新领取，不撤销已领取任务。
- 按租户/模型路由持久化 60 秒模型预约限流、滑动失败窗口熔断及软完成截止时间；迟到响应不进入 Agent 状态，实际报告 token 仍记账。默认均关闭；不自动重放或切换路由。
- **历史 schema v4**：当前 RC1 的既有 v1–v6 部署必须停止全部旧 API/Worker/Host、备份并使用 `upgrade --confirmed-stopped`，不允许滚动混跑版本。

```bash
python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
python -m harness_service admission --db .qh/service/db/harness.sqlite --max-claimed 8
python -m harness_service admission --db .qh/service/db/harness.sqlite --tenant demo --max-claimed 4
```

详见 [资源治理、路由保护与 v4 升级](docs/resource-governance.md)。限流、熔断与软截止不替代真实模型 transport 超时、进程隔离或生产 SLA。

## H3b-4：生产运行基础与容量测试

- Worker `--concurrency 1..16`、API `--http-concurrency 1..128` 限制本进程并发；过载 HTTP 返回 503，领取任务每次最多检查 64 个候选。
- `/livez` 独立进程探针、`/readyz` 数据库就绪探针（兼容 `/healthz`）、auditor 可通过 `GET /v1/operations` 查询本租户队列、租约、阻断原因、模型账本与延迟聚合。
- 可选 `--json-logs` 输出脱敏 Host JSON 事件；HTTP 生成 `X-Request-ID`。模型/工具 payload 和凭证不会进入框架事件。
- 存储故障只退避后进入正常 scheduler，不重放不确定的事务；Worker 收到停止信号后正常 drain，已领取任务仍保留原有 fencing 保护。
- 使用全离线多租户、量化/工单混合基准验证吞吐和延迟，不依赖真实模型或金融账户。

```bash
python -m examples.capacity_benchmark --tasks 64 --workers 4 --tenants 4
```

历史 v0.13 基准参阅 [运行、可观测性与容量基准](docs/operations.md)；v0.14 起采用 v4 锁协议和资源治理，不能将合成性能数据当作生产 SLO。

## H3b-3：跨节点 Graph checkpoint

新增 `deep-agents-relational` 可选适配器，使用共享 SQLite/PostgreSQL 保存真实 Deep Agents 图和 pending writes，所有 checkpoint I/O 与权限、任务、租约代次同事务校验。独立 Worker 可在安全边界内从持久审批中断或图状态接管；不确定的工具结果阻断，不自动重复执行。原 `deep-agents` 本地 checkpoint 不变。

```bash
python -m pip install -r requirements-agent.lock
python -m examples.relational_graph_demo --plugin support --decision approve
python -m examples.relational_graph_demo --plugin quant --decision approve
```

PostgreSQL 可选 `--postgres-pool-size 4`（默认 0），旧 v1–v4 受管库须按 [v5 指南](docs/plugin-sdk.md) 离线升级。详见 [跨节点 graph checkpoint、连接池与升级指南](docs/distributed-checkpoints.md)。

## H3b-2：Worker 租约与自动恢复

**现有受管数据库升级前必须停掉全部旧 API/Worker 并备份**，再执行 `python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped`（PostgreSQL 使用原 DSN/schema 参数）。新 bootstrap 无需升级。既有任务保持原手动恢复方式。

在运行中的参考部署中，显式选择租约 profile：

```bash
python -m examples.service_client --profile leased --plugin support --decision approve
python -m examples.service_client --profile leased --plugin quant --decision reject
```

每个 leased task 固定租约策略，独立 Worker 续租，过期后自动隔离旧执行代次，并由其他 Worker 有界接管；任务级模型预留与审批不被清零或绕过。Structured Agent 和新增 `deep-agents-relational` 支持自动接管；原本地 Deep Agents 图仍需确认旧 Worker 停止。详见 [租约、fencing、升级与运维指南](docs/worker-leases.md)。

## H3b-1：SQLite / PostgreSQL 可替换持久化

受管任务、身份、独立审批、模型预算、工具日志和任务队列共享同一关系型事务。保留原 SQLite 数据和默认启动方式；新部署可安装 `python -m pip install '.[postgres]'`，通过 `--postgres-dsn-file` 及 `--postgres-schema` 选择 PostgreSQL。DSN 不进入任务配置或日志；业务插件/Agent 适配器无需修改。

详见 [PostgreSQL 持久化部署及安全边界](docs/postgres-storage.md)。当前 PostgreSQL 使用共享 schema 锁与租户行锁，已实现可选 fenced 图 checkpoint 与有界连接池，仍需长期负载、HA 与灾备验收。

## 快速开始：H3a 通用 Harness 服务

Python 3.11+，在项目根目录的不同终端分别运行：

```bash
python -m harness_service bootstrap --data-dir .qh/service
# API 终端
python -m harness_service serve --db .qh/service/db/harness.sqlite
# Worker 终端
python -m harness_service worker --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/worker.token
# 示例客户端终端
python -m examples.service_client --plugin support --decision approve
python -m examples.service_client --plugin quant --decision reject
```

H3a 提供认证 API、持久任务队列、独立 Worker、原子幂等提交/审批入队、显式故障恢复和配置化可信插件装载。支持 Docker Compose 本机部署；`examples/deployment.support.json` 示范只启用工单业务，内核无需改动。详见 [H3a 服务平台运行、API 与部署指南](docs/service-platform.md)。

## H2 通用 Agent 执行层

```bash
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin quant --decision approve
python -m examples.execution_demo --plugin support --decision reject
# 可选真实 Deep Agents / LangGraph 图（脚本化模型）
python -m pip install -r requirements-agent.lock
python -m examples.execution_demo --adapter deep-agents --plugin quant --decision approve
```

两种执行后端共用 H1 控制平面与 H2 持久化模型预算、请求哈希、延迟和用量账本。Structured Agent 无 SDK 依赖，支持结构化计划、任务级记忆与有界上下文；Deep Agents 保留原生图和虚拟文件系统，主/子智能体共用账本，禁用未纳入预算的默认模型摘要。可通过 `LangChainJsonProvider` 注入 Host 选择的兼容聊天模型，不包含供应商凭证或真实 API 请求。模型路由、执行器、预算锁定到任务。价格由 Host 配置，字节量用于估算 token 预留，不是实际供应商账单。

详见 [H2 执行层与模型网关](docs/execution-layer.md)。

## H1 快速开始：企业控制平面

Python 3.11+，从项目根目录运行：

```bash
python -m examples.control_plane_demo --plugin support --decision approve
python -m examples.control_plane_demo --plugin quant --decision approve
python -m examples.control_plane_demo --plugin support --decision reject
```

默认虚构数据、新建临时受管数据库。示例演示请求者、工作者、审批者和审计者分权，以及跨租户访问拒绝。安装 `requirements-agent.lock` 后追加 `--agent` 使用真实 Deep Agents 图和脚本化模型。详见 [H1 控制平面指南](docs/control-plane.md)。

H0 本地可信模式继续保留，**不能用于不可信用户接入；受管任务库不能由 H0 Runtime 打开**。

## H0 兼容快速开始

Python 3.11+，macOS、Linux 或 Windows：

```bash
git clone https://github.com/luolidong/QuantHarness.git
cd QuantHarness
python -m examples.general_harness --plugin support --decision approve
python -m examples.general_harness --plugin quant --decision approve
python -m examples.general_harness --plugin support --decision reject
python -m unittest discover -s tests -v
```

三个命令共用 Runtime，无网络、API Key 或第三方依赖；仅切换插件及任务配置。数据均为虚构。拒绝审批时不执行业务工具、不消耗工具调用预算。

使用真实 Deep Agents 图（脚本化模型，无外部 API），推荐 Python 3.12：

```bash
python -m pip install -r requirements-agent.lock
python -m examples.general_harness --plugin support --decision approve --agent
python -m examples.general_harness --plugin quant --decision approve --agent
python -m examples.general_harness --plugin support --decision reject --agent
python -m unittest discover -s tests -v
```

使用 `--workdir .qh/general` 保留任务库和 checkpoint（Host 管理）。不指定则使用临时目录。

## 架构

```mermaid
flowchart TD
    API[HTTP API] --> Queue[Durable task queue]
    W[Independent Worker] --> Queue
    Queue --> CP
    W --> E
    H[Trusted Host / Scoped Session API] --> CP[ControlPlane: identity / tenancy / review]
    CP --> R[Generic Harness Runtime]
    E[Structured Agent / Deep Agents adapter] --> MG[Model Gateway / durable budget]
    E --> CP
    MG --> S
    MG --> M[Host-selected model]
    R --> P[Task policy / approval / budget]
    R --> G[Versioned plugin registry]
    R --> S[TaskRepository / SQLite]
    G --> Q[Quant research plugin]
    G --> T[Support ticket plugin]
    G --> B[Future business plugins]
    Q --> D[Deterministic quant domain]
    E --> C[Graph checkpoint / task-local memory]
```

```text
harness_core/
  execution.py       # H2 model gateway, adapter protocol, usage ledger
  control.py         # H1 tenant, identity, policy, independent review
  contracts.py       # Tool / Skill / Subagent / Plugin / Task
  registry.py        # Host-controlled version selection
  runtime.py         # Domain-neutral orchestration and enforcement
  store.py           # Shared relational task journal / SQLite H0 API
  storage.py         # SQLite / PostgreSQL transaction backends
  fencing.py         # Durable execution lease / epoch validation
  adapters/          # Optional Deep Agents graph adapter
harness_service/
  queue.py           # Durable queue, claims and recovery
  http.py            # Scoped HTTP API
  worker.py          # Independent adapter runner
  config.py          # Trusted deployment manifest
harness_plugins/
  quant.py           # Existing quant capabilities behind PluginSpec
  support.py         # Non-financial reference plugin
quant_harness/       # Retained legacy API and deterministic quant domain
examples/            # Common and legacy demos
tests/               # Contract, plugin, integration and regression tests
docs/                # Framework documentation and historical milestones
```

- [通用 Harness 架构、业务插件开发与安全边界](docs/harness-architecture.md)
- [新版框架路线图与验收门槛](docs/roadmap.md)
- [协作与安全约束](AGENTS.md)

## 量化参考业务（兼容旧入口）

量化是可独立运行、可替换的参考业务，不是内核的一部分。M0–M4 原有 CLI、历史 SQLite 数据和安全约束保留；以下是旧版独立业务演示。新插件开发使用 `harness_core`。没有自动迁移旧任务到通用任务表。

```bash
python -m quant_harness
```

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

## 边界及未完成项

H3b-1 的 PostgreSQL 后端支持独立 API/Worker 连接同一关系型数据库；HTTP 仍是可信环境参考入口，具备可选 Structured Agent 执行接管，尚无 TLS/OIDC 或跨节点图接管，必须限制在可信环境。当前仅支持可信 Host 注册的只读、确定性、有限执行插件，不加载不可信代码。H1 提供单机应用层身份、授权、租户与审批隔离；尚无 OIDC/SSO、独立租户数据库、进程隔离、凭证服务、外部副作用工具、通用外部副作用接管或高可用，不是生产安全边界。插件 Manifest 哈希固定声明，不代替代码签名。H2 已验证真实 Deep Agents 图及独立 Structured Agent；LangChain JSON 模型桥接使用脚本化模型验证，未验证任何真实模型供应商的可靠性、延迟与实际 token/费用。当前记忆只在任务内持久化，未实现跨任务语义检索。量化案例无真实资金和券商能力，30 天连续纸面运行尚未完成，不作为通用框架交付门槛。详见新版路线图。
