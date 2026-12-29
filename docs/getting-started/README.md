# 快速开始

[文档首页](../README.md) · [新业务接入](../plugins/first-plugin.md)

## 1. 安装

安装 Python 3.11+（推荐 3.12）。以下操作在项目根目录执行。

```bash
git clone https://github.com/luolidong/AgentHarness.git
cd AgentHarness
python -m venv .venv
# macOS / Linux
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e .
```

## 2. 体验一次任务

```bash
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin support --decision reject
```

预期均为 `succeeded`；批准后 `calls_used=1`，拒绝后 `calls_used=0`。示例使用合成数据和离线模型。

## 3. 运行完整服务

首次启动，初始化本机 SQLite 数据库和四类角色凭证：

```bash
python -m harness_service bootstrap --data-dir .qh/service
```

打开三个终端，在每个终端进入项目目录、激活虚拟环境：

```bash
# 终端 A：API（默认 127.0.0.1:8080）
python -m harness_service serve --db .qh/service/db/harness.sqlite
```

```bash
# 终端 B：Worker
python -m harness_service worker --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/worker.token
```

```bash
# 终端 C：提交任务并明确批准或拒绝
python -m examples.service_client --plugin support --decision approve
python -m examples.service_client --profile leased --plugin quant --decision reject
```

客户端依次提交、等待审批、使用独立 reviewer 身份确认、读取终态与结果。实际集成不得让模型自行审批。

停止 API / Worker 用 Ctrl+C；重启使用原数据库和凭证，不重新 bootstrap。凭证默认会过期，不能提交 Git 或传给模型。此部署仅适用于可信本机。

自定义客户端请参照 [HTTP API](../deployment/service-platform.md#3-api-契约)。

## 4. 根据需要扩展

| 我需要 | 操作 |
|---|---|
| 新增自己的业务 | [创建并运行第一个插件](../plugins/first-plugin.md) |
| Deep Agents / LangGraph | 安装 `python -m pip install -r requirements-agent.lock`，执行 `python -m examples.execution_demo --adapter deep-agents --plugin support --decision approve` |
| PostgreSQL | 安装 `python -m pip install '.[postgres]'`，按 [存储指南](../deployment/postgres-storage.md) 部署 |
| Docker、模型、身份认证 | [部署与运维](../deployment/README.md) |

## 5. 开发验证

```bash
python -m unittest discover -s tests -v
```

可选依赖或测试 PostgreSQL 不存在时，部分测试会跳过。无跳过的完整验收见 [发布门槛](../releases/README.md)。H0 可信兼容模式和旧量化入口见 [参考案例](../examples/README.md)，新业务请使用受管模式。
