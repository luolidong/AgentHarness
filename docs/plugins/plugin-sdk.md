# H3b-7：通用 Plugin SDK（v0.16.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](controlled-actions.md#6-schema-v7-离线升级)。

> v0.17.0 新增可选 [Ed25519 签名与 Linux 独立进程执行](signed-plugins.md)，本文描述旧的可信进程内模式；schema 仍为 v5。

## 能力边界

| 扩展点 | 职责 | 归属 |
|---|---|---|
| Plugin | 业务发布、命名空间、版本、能力清单 | 业务包 |
| Skill | 有界任务方法与操作说明（SKILL.md） | 业务包 |
| Tool | 参数契约、只读执行逻辑与结果摘要 | 业务包 |
| Subagent | 在支持委派的 adapter 中使用受控专业角色 | 业务包 |
| Provider | 模型、存储等可替换实现 | Host 配置 |
| Policy | 身份、权限、审批、预算、生命周期 | Host 控制平面 |

Plugin 是发布边界而非另一套 Runtime。一个任务固定一个业务插件的精确版本及 manifest；
不能通过 Skill 或 Subagent 扩大已授权工具范围。跨插件任务编排属于后续工作。
SKILL.md 使用纯文本 UTF-8 指令，最大 8000 字符；不是通用第三方 Skill 格式兼容层。

## 独立开发与接入

在可信开发环境安装框架后：

```bash
python -m pip install -e .
python -m harness_sdk scaffold /tmp/inventory --plugin-id inventory
PYTHONPATH=/tmp/inventory:. python -m harness_sdk check /tmp/inventory/manifest.json --fixture /tmp/inventory/fixture.json
```

脚手架不会覆盖现有路径，生成可独立安装的 Python 包、SKILL.md、manifest.json、fixture.json 与 pyproject.toml。
使用 SDK 导入 Field、PluginSpec、SkillSpec、SubagentSpec、ToolSpec；自定义 context 校验及摘要，工具必须只读且输入和输出有界。
工具名需要业务命名空间，例如 inventory_inspect。升级行为或元数据必须新增版本，不覆盖原版本。
修改代码后更新版本并由开发者生成 manifest：

```bash
PYTHONPATH=/tmp/inventory:. python -m harness_sdk describe inventory_plugin:plugin
```

将输出写入新版本 manifest.json，调整 fixture 并重新验收。部署 Host 安装并审核包，配置
`"plugins": [{"manifest": "../inventory/manifest.json"}]`（相对于部署 JSON 文件）；
旧 `"plugins": ["installed.module:factory"]` 仍可使用。配置中为 requester、worker、reviewer、auditor 声明精确版本与工具授权，选择既有 route/profile。版本字段为 manifest 格式 1、API 版本 "1"、插件语义版本与 SHA-256 元数据摘要。不兼容 API 在调用工厂前被拒绝；身份和摘要与工厂返回契约不匹配则拒绝。

摘要只覆盖契约和 Skill 文本，不覆盖 Python handler 实现或依赖，不是签名。
工厂加载本身会执行 Python，因此不可信插件、模型指定 import 路径、下载即执行和公开安装 API 均不支持。
工具权限也不是任意 Python 代码的 OS 沙箱。

## 契约验收与三个案例

fixture 格式为 version=1，cases 列表，每项含 skill、context、tool、arguments、expected。
每个工具至少一个测试用例；框架启动隔离临时 SQLite 管理库，为独立角色签发 task-scoped 权限，
测试无审批拒绝、拒绝审批后不得执行、批准的精确结果、重复执行不额外记账、摘要边界。
仅对信任的离线测试代码执行；不是完整业务安全证明或商业验收。输出计数中 rejected_calls 表示被拒绝后实际执行的调用数，必须为 0。

```bash
python -m harness_sdk check harness_plugins/knowledge/manifest.json --fixture harness_plugins/knowledge/fixture.json
python -m harness_service bootstrap --data-dir .qh/knowledge --config examples/deployment.knowledge.json
python -m harness_service plugins --db .qh/knowledge/db/harness.sqlite --config examples/deployment.knowledge.json
```

知识目录案例仅处理授权快照的文档 ID 与分类元数据，不实现 RAG、联网或全文检索。
已有 quant、support 保持原接口；knowledge 使用相同受管审批、持久队列和 leased Worker。
独立进程测试证明知识目录部署不导入量化包。

## 生命周期与版本切换

| 状态 | 新任务 | 已存在任务 |
|---|---|---|
| enabled | 允许授权提交 | 按原权限运行 |
| draining | 拒绝 | 正常完成、审批、恢复或取消 |
| disabled | 拒绝 | 必须无未完成任务才可进入；历史结果可读 |

Host 运维操作与任务创建共享数据库锁协议，状态切换不能和 scoped 新任务提交竞态绕过。
failed 任务仍可重试，算未完成；已有幂等提交仍可返回原任务。
状态持久存储并跨重启保留；未加载版本在 inventory 标记 loaded=false。
不要卸载尚有存量任务的 Python 包。生命周期仅是准入控制，不终止已执行代码，不是紧急安全撤销。
回滚需保留旧安装版本和授权，必要时重新启用旧版本；无自动跨版本任务迁移。

```bash
python -m harness_service plugin-state --db .qh/knowledge/db/harness.sqlite --config examples/deployment.knowledge.json --plugin-id knowledge --version 1.0.0 --state draining
# 等待所有存量任务完成或按原授权取消，再执行 disabled
python -m harness_service plugin-state --db .qh/knowledge/db/harness.sqlite --config examples/deployment.knowledge.json --plugin-id knowledge --version 1.0.0 --state disabled
```

## schema v5 离线升级

1. 停止全部旧 API、Worker、Host 管理进程，确认所有执行者停止；备份数据库、部署配置及对应插件制品。
2. 使用新版本与原部署配置执行：

```bash
python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
# PostgreSQL 使用原 --postgres-dsn-file、--postgres-schema 和 --config 参数
```

升级输出 storage_version=5。新 bootstrap 无需升级。旧 v1–v4 必须显式升级，
不允许旧进程混跑；旧版不能识别生命周期状态。初次升级时已注册版本默认 enabled，
既有任务保留固定版本、审批和账本。使用原插件版本和配置升级；启用新版本前明确审核授权。
升级后检查 inventory、任务、审批及 /readyz，再启动 API 和 Worker。
生产回退必须停止新进程并从备份恢复，不可只更改 schema marker。

## 仍待建设

完整文件系统/网络/UID 隔离、可撤销安装信任、外部副作用协议、真实负载/HA、
企业 IAM 与外部审计。当前不提供不可信插件市场或热卸载；三个业务均为只读离线示例。
