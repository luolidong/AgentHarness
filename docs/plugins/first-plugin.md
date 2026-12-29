# 开发第一个业务插件

[插件开发首页](README.md) · [快速开始](../getting-started/README.md)

本例增加库存业务 `inventory`，不修改 `harness_core`。使用离线工具验证完整的提交、审批、执行流程。

## 1. 生成并测试插件

先完成 [安装](../getting-started/README.md#1-安装)，在项目目录执行：

```bash
python -c "from pathlib import Path; Path('.qh').mkdir(exist_ok=True)"
python -m harness_sdk scaffold .qh/inventory --plugin-id inventory
python -m pip install -e .qh/inventory --no-deps
python -m harness_sdk check .qh/inventory/manifest.json --fixture .qh/inventory/fixture.json
```

脚手架生成：

```text
.qh/inventory/
  inventory_plugin/
    __init__.py              # PluginSpec、ToolSpec 和业务逻辑
    skills/inspect/SKILL.md  # 任务方法
  manifest.json              # 版本与能力契约
  fixture.json               # 离线验收数据
  pyproject.toml
```

默认 `inventory_inspect` 返回 `{"ok": true}`。修改业务逻辑和 Skill 后，更新契约及 fixture 并重新执行 check。不同业务应发布不同插件，而不是修改 Runtime。

## 2. 注册到服务

创建 `.qh/inventory-deployment.json`，内容如下。路径相对于部署 JSON；角色和授权由 Host 固定，不由客户端或模型指定。

```json
{
  "version": 1,
  "plugins": [{"manifest": "inventory/manifest.json"}],
  "routes": [{"route": "offline-demo-v1", "adapter": "structured",
              "factory": "harness_service.offline:offline_adapter"}],
  "profiles": [{"name": "inventory", "policy": {"route": "offline-demo-v1", "adapter": "structured"},
                "worker": "executor", "reviewer": "approver", "tenants": ["inventory-org"]}],
  "tenants": [{"tenant": "inventory-org", "max_calls": 3, "max_active_tasks": 20}],
  "principals": [
    {"tenant": "inventory-org", "actor": "author", "role": "requester",
     "grants": [{"plugin_id": "inventory", "version": "1.0.0", "tools": ["inventory_inspect"]}]},
    {"tenant": "inventory-org", "actor": "executor", "role": "worker",
     "grants": [{"plugin_id": "inventory", "version": "1.0.0", "tools": ["inventory_inspect"]}]},
    {"tenant": "inventory-org", "actor": "approver", "role": "reviewer",
     "grants": [{"plugin_id": "inventory", "version": "1.0.0", "tools": ["inventory_inspect"]}]},
    {"tenant": "inventory-org", "actor": "audits", "role": "auditor",
     "grants": [{"plugin_id": "inventory", "version": "1.0.0", "tools": ["inventory_inspect"]}]}
  ]
}
```

初始化一次：

```bash
python -m harness_service bootstrap --config .qh/inventory-deployment.json --data-dir .qh/inventory-service
python -m harness_service plugins --config .qh/inventory-deployment.json --db .qh/inventory-service/db/harness.sqlite
```

另开终端启动 API 和 Worker（都在项目目录、同一虚拟环境）：

```bash
# 终端 A
python -m harness_service serve --config .qh/inventory-deployment.json --db .qh/inventory-service/db/harness.sqlite --port 8081
# 终端 B
python -m harness_service worker --config .qh/inventory-deployment.json --db .qh/inventory-service/db/harness.sqlite --token-file .qh/inventory-service/credentials/inventory-org.executor.token
```

## 3. 提交并审批任务

向 `POST http://127.0.0.1:8081/v1/tasks` 发送以下 JSON：

```json
{
  "profile": "inventory", "plugin_id": "inventory", "version": "1.0.0",
  "skill": "inspect", "allowed_tools": ["inventory_inspect"],
  "goal": "Inspect inventory", "context": {}, "max_calls": 1
}
```

使用 `Authorization: Bearer <requester-token>`（读取 `inventory-org.author.token`）与唯一 `Idempotency-Key`。凭证位于 `.qh/inventory-service/credentials/`。

| 步骤 | 接口 | 身份 |
|---|---|---|
| 提交 | POST /v1/tasks | author |
| 等待审批状态 parked | GET /v1/tasks/{id} | author |
| 查看待审批请求 | GET /v1/tasks/{id}/pending | approver |
| 核对工具、参数后提交审批 | POST /v1/tasks/{id}/review | approver |
| 等待 done 并读取结果 | GET /v1/tasks/{id}/result/{call_id} | author |

审批 body 使用 pending 返回的 `call_id`、`binding` 和操作员决定的布尔值 `approve`。批准后工具结果为 `{"ok": true}`，拒绝则不执行工具。各角色保持独立，不在日志中打印凭证。

完整请求参数见 [HTTP API](../deployment/service-platform.md#3-api-契约)。

## 4. 实际业务如何扩展

- 只读数据访问及计算写入 Tool，操作方法写入 Skill。
- 模型与权限由部署 Host 配置，不能由插件或用户隐式改变。
- 发布新版本时重新生成 manifest、测试 fixture 并通过 Host 准入。
- 需要外部写入时使用独立 [Action](controlled-actions.md)，不得在 Tool 中直接执行写操作。

更多：[SDK 契约](plugin-sdk.md) · [签名插件](signed-plugins.md)。
