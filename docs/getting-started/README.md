# 快速开始

[文档首页](../README.md) · [架构](../architecture/README.md) · [插件开发](../plugins/README.md) · [部署与运维](../deployment/README.md)

本指南面向首次使用者，所有示例均在可信本机和合成数据下运行。新项目优先使用受管模式，不使用 H0 兼容 Runtime 作为不可信用户入口。

## 1. 环境准备

支持 Python 3.11+（推荐 3.12）。在项目根目录创建虚拟环境：

```bash
git clone https://github.com/luolidong/QuantHarness.git
cd QuantHarness
python -m venv .venv
# macOS / Linux
source .venv/bin/activate
# Windows PowerShell 则使用 .venv\Scripts\Activate.ps1
python -m pip install -e .
```

默认执行器只依赖标准库。可选依赖按实际需要安装：

```bash
# 真实 Deep Agents / LangGraph 适配器（示例仍采用脚本化模型）
python -m pip install -r requirements-agent.lock
# PostgreSQL 驱动
python -m pip install '.[postgres]'
```

## 2. 运行同一 Harness 上的不同业务

```bash
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin quant --decision approve
python -m examples.execution_demo --plugin support --decision reject
```

审批由示例操作员显式作出；不需要真实模型密钥。可选使用真实 Agent 图：

```bash
python -m examples.execution_demo --adapter deep-agents --plugin quant --decision approve
```

[执行层与预算](../architecture/execution-layer.md)

## 3. 启动本机服务

首次初始化创建 SQLite 库及独立身份凭证：

```bash
python -m harness_service bootstrap --data-dir .qh/service
```

在不同终端（均位于项目目录并激活虚拟环境）执行：

```bash
# 终端 A：API
python -m harness_service serve --db .qh/service/db/harness.sqlite
# 终端 B：Worker
python -m harness_service worker --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/worker.token
# 终端 C：客户端
python -m examples.service_client --plugin support --decision approve
python -m examples.service_client --profile leased --plugin quant --decision reject
```

使用 Ctrl+C 停止 API 和 Worker。重启使用原库和凭证，不重复 bootstrap；凭证默认会过期，不得提交或传给模型。

Docker Compose、配置化业务注册、API 参数与独立部署见 [服务平台](../deployment/service-platform.md)。PostgreSQL 见 [存储部署](../deployment/postgres-storage.md)。

## 4. 创建自己的业务

```bash
python -m harness_sdk scaffold /tmp/inventory --plugin-id inventory
PYTHONPATH=/tmp/inventory:. python -m harness_sdk check /tmp/inventory/manifest.json --fixture /tmp/inventory/fixture.json
python -m harness_sdk check harness_plugins/knowledge/manifest.json --fixture harness_plugins/knowledge/fixture.json
```

以上路径和环境变量语法适用于 macOS/Linux；Windows 请使用本地工作目录及 PowerShell 的 PYTHONPATH 环境变量语法。SDK 产出的是业务能力插件，不需要修改 core。Host 显式注册并独立授权。

[插件开发完整指南](../plugins/README.md)

## 5. 测试及兼容示例

```bash
python -m unittest discover -s tests -v
python -m quant_harness
```

未安装可选依赖或未提供独立 PostgreSQL 测试库时，部分测试会跳过；这不是无跳过的完整候选验收。参见 [版本与验收](../releases/README.md)。

H0 / H1 示例仍保留：

```bash
python -m examples.general_harness --plugin support --decision approve
python -m examples.control_plane_demo --plugin support --decision reject
```

H0 仅供可信兼容场景；受管任务不向 H0 自动迁移。旧量化 CLI 和案例见 [量化示例](../examples/quant/README.md)。
