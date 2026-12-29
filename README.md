# AgentHarness

面向不同业务的通用 Agent Harness 框架，提供任务执行、工具权限、人工审批、模型预算、持久化与恢复。通过插件替换业务，不修改核心代码。量化研究只是一个案例。

**当前版本：1.0.0rc2**（研发发布候选，尚未完成生产认证）。

## 1. 快速体验

需要 Python 3.11+（推荐 3.12），无需 API Key 或数据库服务。

```bash
git clone https://github.com/luolidong/AgentHarness.git
cd AgentHarness
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin quant --decision reject
```

第一个任务执行获批的工单工具；第二个任务拒绝量化工具，不产生工具调用。两者共用同一框架。

## 2. 选择使用方式

| 我想做什么 | 操作指南 |
|---|---|
| 启动本地 API 和 Worker、提交任务 | [快速开始](docs/getting-started/README.md) |
| 将自己的业务接入框架 | [开发第一个插件](docs/plugins/first-plugin.md) |
| 接入模型、PostgreSQL、身份认证、Docker | [部署与运维](docs/deployment/README.md) |
| 查看 API 请求与审批参数 | [HTTP API](docs/deployment/service-platform.md#3-api-契约) |
| 了解核心结构与设计 | [架构](docs/architecture/README.md) |
| 查看支持的业务和示例 | [参考案例](docs/examples/README.md) |

## 3. 工作方式

```mermaid
flowchart LR
    A[Client] --> B[API / Queue]
    B --> C[Worker / Agent]
    C --> D[Control Plane]
    D --> E[Plugin / Tool / Skill]
    D --> F[(SQLite / PostgreSQL)]
    R[Independent Reviewer] --> D
    C --> M[Model Gateway]
```

- **Plugin** 是业务发布单元，包含 Skill、Tool、Subagent。
- **Host** 配置模型与业务插件、权限、执行策略；工具只能在授权和审批范围内只读执行。
- 可选 [Linux 受限插件执行](docs/plugins/restricted-execution.md)，只运行可信签名插件。
- 外部写入须走独立 [Action 通道](docs/plugins/controlled-actions.md)，默认禁用。

## 4. 其他资料

[全部文档](docs/README.md) · [版本与验收](docs/releases/README.md) · [路线图](docs/releases/roadmap.md) · [面试题库](docs/interview/README.md)

项目原名 QuantHarness。Python 发行包 `quant-harness`、导入模块与 CLI 暂保持兼容；受管数据库仍为 schema v7。真实外部连接器、生产级沙箱、跨主机 HA、24 小时持续运行与独立安全评审尚待验收。旧库升级见 [迁移指南](docs/plugins/controlled-actions.md#6-schema-v7-离线升级)。
