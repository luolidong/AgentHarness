# QuantHarness · General Agent Harness

**面向不同业务的通用 Agent Harness 框架。** 用统一的任务执行、权限治理、持久化和恢复机制承载可插拔业务能力。量化研究只是参考插件之一；工单和知识目录使用完全相同的框架。

当前版本：`1.0.0rc2`（研发发布候选，schema v7）。已验证的范围是可信 Host 下的离线及集成环境，不是正式生产认证。

## 核心能力

| 模块 | 能力 |
|---|---|
| Runtime / Agent | 任务、上下文、结构化计划与任务记忆；Structured Agent 及可选 Deep Agents / LangGraph |
| Plugin | 版本化 Plugin、Skill、Tool、Subagent；开发 SDK、契约测试、生命周期及可信签名制品 |
| Control Plane | 多租户、角色与精确授权、独立人工审批、预算、模型账本、审计 |
| Service | 认证 HTTP API、持久队列、独立 Worker、租约与代次 fencing |
| Storage | SQLite / PostgreSQL、关系型 checkpoint、连接池、备份恢复 |
| Action | 默认禁用的独立外部写入通道；审批、outbox、未知结果隔离、对账和补偿 |
| Operations | 资源配额、路由保护、租户指标、容量测试及故障恢复演练 |

## 快速开始

Python 3.11+，无需 API Key。建议使用 Python 3.12 虚拟环境。

```bash
git clone https://github.com/luolidong/QuantHarness.git
cd QuantHarness
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin quant --decision reject
```

两个例子使用同一套受管执行机制，只替换业务插件。数据均为合成数据；拒绝审批不会执行业务工具。

启动完整 API / Worker、使用 Docker、安装可选依赖或创建自己的插件，请阅读 [快速开始](docs/getting-started/README.md)。

## 架构

```mermaid
flowchart TD
    Client[Client / Requester] --> API[HTTP API]
    API --> CP[Control Plane]
    Reviewer[Independent Reviewer] --> CP
    CP --> Queue[Durable Queue]
    Worker[Worker] --> Queue
    Worker --> Exec[Agent Adapter]
    Exec --> CP
    Exec --> Models[Model Gateway]
    CP --> Core[Harness Runtime]
    Core --> Registry[Plugin Registry]
    Registry --> Quant[Quant Research]
    Registry --> Support[Support Tickets]
    Registry --> Knowledge[Knowledge Catalog]
    CP --> Store[(SQLite / PostgreSQL)]
    Models --> Store
    Action[Approved Action Worker] --> Store
    Action --> External[Trusted External Connector]
```

业务能力不进入通用内核；模型和持久层亦通过独立契约接入。Agent Tool 只读，外部写入必须经独立 Action 通道，不能由 Agent 直接执行。

[完整架构与依赖方向](docs/architecture/README.md)

## 文档

| 阅读路线 | 入口 |
|---|---|
| 首次使用、运行示例 | [快速开始](docs/getting-started/README.md) |
| 系统设计、执行流程、安全不变量 | [架构设计](docs/architecture/README.md) |
| 新业务接入、Plugin / Skill / Tool / Action | [插件开发](docs/plugins/README.md) |
| API、部署、数据库、身份认证、日常运维 | [部署与运维](docs/deployment/README.md) |
| 当前版本、研发验收与 GA 路线 | [版本与验收](docs/releases/README.md) |
| 量化参考案例 | [业务案例](docs/examples/README.md) |
| Agent Harness 学习与面试 | [面试题库](docs/interview/README.md) |

[全部文档索引](docs/README.md) · [工程约束](AGENTS.md)

## 项目结构

```text
harness_core/       通用契约、控制平面、Runtime、执行与存储
harness_service/    HTTP API、配置化部署、队列与 Worker
harness_sdk/        插件脚手架与契约验收
harness_plugins/    可替换的参考业务插件
quant_harness/      独立量化领域与旧版兼容入口
examples/           可执行示例及验收演练
tests/              自动化测试
scripts/            发布验收工具
docs/               分层文档
```

## 发布状态与使用边界

RC2 已完成单机 PostgreSQL 同步主备手动提升、30 秒持续负载演练；完整候选门槛通过 316 项测试（零跳过）。跨主机自动 HA、实际连续 24 小时运行、真实 IAM / 模型 / Action 连接器联调及独立安全评审仍待验收。

- 只运行受信任的 Host 和插件；签名与进程资源限制不是完整 OS/网络安全沙箱。
- 默认离线；没有真实交易、券商连接或生产外部写入授权。
- 受管旧库必须停旧进程、备份并按 [schema v7 指南](docs/plugins/controlled-actions.md#6-schema-v7-离线升级) 显式升级；新部署不需要迁移。
- [路线图](docs/releases/roadmap.md) · [RC2 验收说明](docs/releases/preproduction.md)
