# H3b-6 · 可插拔模型传输与恢复演练（v0.15.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

目的：让受管 Structured Agent 可以通过同一账本调用受信 Host 选择的网络模型服务，为所有业务提供本地传输截止、取消和故障隔离，不在通用 Runtime 增加业务分支。默认离线 Provider、既有 LangChain/Deep Agents adapter、租户/执行策略、审批、Graph checkpoint 和 schema v4 保持兼容。v0.14 无需 schema 迁移；升级代码前建议停止、排空和备份，不混用不一致的 Host route 配置。v1/v2/v3 按 [v4 升级指南](../architecture/resource-governance.md) 显式升级。

## 1. 边界与接入

```mermaid
flowchart TD
  A[Structured Agent] --> B[ExecutionLedger reserve]
  B --> C[HTTPJsonProvider]
  C --> D[Isolated transport subprocess]
  D --> E[Fixed HTTPS model endpoint]
  E --> D
  D --> C
  C --> F[ExecutionLedger settle]
  F --> G[Agent action validation]
  H[Worker heartbeat fails] --> I[Job-local cancellation event]
  I --> C
```

- `harness_core/adapters/http_json_provider.py` 实现现有 ModelProvider 契约。只支持一个非流式 chat-completion 风格 JSON 文本响应，字段为 `choices[0].message.content`、`finish_reason="stop"`、可选 `usage.prompt_tokens/completion_tokens`。不接受 native tool calls、非 JSON action、重复 JSON key 或非有限数值。请求为固定 `model`、`stream=false`、`max_tokens` 和 system/user 两类消息。**这是已测试的最小协议子集，不承诺兼容每个厂商的任何模型或 API 版本。**
- 工具名、参数、审批及状态转换仍由原 Structured Agent/ControlPlane 验证；Provider 不能直接执行工具、选择租户、替换 endpoint 或越过账本。
- 连接/TLS、读写 idle timeout 与总截止由 Host 配置。每次调用在独立、可终止的标准库子进程内完成（不需要额外 SDK）；总截止覆盖本地子进程启动后的 HTTP 传输，包括慢速持续响应和 DNS 等阻塞。正常 OS 响应下会终止本地 helper；无法保证内核异常下绝对时间上限。
- 已丢失租约的 Worker 设置 job-local cancellation event，支持取消的 HTTP Provider 将退出本地传输。正常 SIGTERM 保持原 drain 语义；其他 SDK/旧 provider 不具有此硬传输截止保证。未租约任务不自动接管。
- HTTPS 使用系统信任链及主机名验证；可使用 Host 明确设置的 `SSL_CERT_FILE` / `SSL_CERT_DIR`。仅显式启用测试参数 `allow_insecure_loopback=true` 时允许 IP 字面量 127.0.0.1 或 ::1 上的明文 HTTP。禁止 URL userinfo、query、fragment、跳转、自动重试、gzip 响应和用户指定 URL。直接连接，不读取代理环境；生产出站网络限制仍由部署方提供。
- 子进程使用 stdin/有界 stdout IPC，不将密钥、提示、原始响应、异常文本写入日志或 argv。子进程读取本地受限 key 文件；不要让模型访问这些文件。凭证路径和 Host route 清单也不应允许不可信用户修改。调用失败统一由原 gateway 与 ledger 处理；无需新增 DB schema。
- 返回的有效 provider token usage 即使 action JSON 无效也记账；未知/中断调用保留预约并标记未报告用量，不能视为零成本。发生 fencing 丢失或不确定数据库提交时，仍保留原已预约状态，禁止重放。
- **终止本地传输不保证远端请求停止、退款或未执行。** 已提交请求可能继续运行和计费；不做自动重试、自动切换 route 或隐式调用。

## 2. Host 配置（可选）

参考配置为 [工单独立部署](../../examples/deployment.http-model.support.json) 与 [模型路由文件模板](../../examples/model-http.routes.example.json)。下载/复制到受限目录修改，本示例 endpoint 为保留域名占位，无法直接运行真实调用。必须选择自己有权限且兼容该 JSON wire contract 的模型服务。路由配置文件保存 endpoint/model/超时和 key **路径**，不保存实际 key；仅 Worker 需要模型配置及密钥文件。

```bash
mkdir -p .qh/http/secrets
chmod 700 .qh/http .qh/http/secrets
cp examples/model-http.routes.example.json .qh/http/routes.json
# 在受限目录里填写自己的 endpoint/model；独立文件 .qh/http/secrets/model.key 内写入自己的 API key
chmod 600 .qh/http/routes.json .qh/http/secrets/model.key
export HARNESS_HTTP_MODEL_CONFIG="$PWD/.qh/http/routes.json"
python -m harness_service bootstrap --config examples/deployment.http-model.support.json --data-dir .qh/http-service
# 独立终端 A
python -m harness_service serve --config examples/deployment.http-model.support.json --db .qh/http-service/db/harness.sqlite --port 8081
# 独立终端 B，需要配置环境变量与只读 key 文件
python -m harness_service worker --config examples/deployment.http-model.support.json --db .qh/http-service/db/harness.sqlite --token-file .qh/http-service/credentials/other-org.executor.token
```

提交使用 profile `tickets-leased`、`other-org.author.token`，独立审核仍使用 `other-org.approver.token`。参照 [服务 API 与角色操作](service-platform.md)。Windows 使用等效的 ACL 和 `$env:HARNESS_HTTP_MODEL_CONFIG`。已有部署不必启用该 Provider；可在原 Host manifest routes 中注册 `harness_service.http_model:http_structured_adapter`，在不同 profile/route 选取模型。任务固定的是 route 名和 RunPolicy；**Host 必须把 endpoint/model/协议变更注册成新的版本化 route 名**，不可让旧任务在相同 route 名下静默换模型。相同 route 可轮换密钥文件，但应由运维保证 Worker 配置一致。原有 SDK/provider 自身是否启用了重试需由各 Host factory 审核。

配置允许 connect/read/total_timeout 各 0.05..600s；max_response_bytes 1024..1048576 bytes。凭证可选（只在已授权无认证服务中使用），API key 文件相对于模型配置文件目录。Response size、task byte/token/cost/route 限制各自独立，均不能由模型绕过。无外部新增依赖。

## 3. 执行热路径

模型请求准备合并为 `ExecutionLedger.model_context` 的一笔鉴权租户事务，读取固定任务、计划、插件与经插件显式缩减的上下文，不生成包含全部历史 trace 的审计快照。每次模型预约、结算和业务 action/审批仍重新验证对应角色、固定策略、独立参与者（预约和应用时）以及执行 fence。用户及 auditor 的原有完整账本接口不变。网络调用不在数据库事务内。

## 4. 隔离恢复演练（不在生产运行）

```bash
python -m examples.recovery_drill
python -m examples.recovery_drill --postgres-dsn-file /secure/test.dsn \
  --pg-bin-dir /path/to/postgres/bin --confirmed-test-cluster
```

SQLite 在临时目录创建源和恢复库，使用 SQLite backup API 和 integrity_check。PG 需要专用测试集群（DSN 明确提供 host、port、user、database；账号有 CREATE DATABASE 权限），客户端 pg_dump/pg_restore 版本与服务端兼容。脚本**仅创建、导出、恢复和删除本次新建的两个随机数据库**，不读取或复制原输入 DB 的任务。凭证通过临时 0600 service file 提供，命令不打印原始输出或 DSN。

演练在备份前创建两个独立业务的 leased task，各执行两次模型调用并 park，批准一项，另一项保持等待审批。恢复后检查原身份、任务和审批绑定、模型记录、route 配置、领取配额，然后精确恢复已批准的任务、拒绝另一项；两项均完成、批准工具只执行一次、两项总模型次数为 6。

生产恢复须由有权限的数据库运维执行：先停止并隔离所有旧 API/Worker/Host，确保旧模型调用与外部副作用已处理，使用同一时点的完整备份、配置和密钥，恢复到独立隔离环境进行测试，确认权限、队列、租约、账本、审计及数据完整性后，方可切换入口。不得在原活动库同时运行旧、新副本或直接覆盖数据库。此演练尚不含持续归档/PITR、跨区域复制、RPO/RTO SLA、PostgreSQL HA 或真实资金/外部副作用恢复。

## 5. 验收

- 真实本地 HTTP/HTTPS 流量，验证 TLS 信任与主机名匹配、读取超时、持续慢速响应的总截止、取消、响应上限、拒绝重定向和非法原生 tool calls。
- 独立插件实际 HTTP Provider 执行、审批批准与拒绝；SQLite/PG 统一账本、模型调用失败记账、熔断、旧执行代次保留未知预约及拒绝提交。
- 全量历史回归、容量对照、合成双后端恢复演练。未连接真实厂商的付费服务；不宣称厂商账单实测、长时间生产稳定性或生产安全认证。

### 本轮实测（2026-12-28）

Python 3.12、真实 PostgreSQL 16.2、锁定 Agent 依赖。全量 `python -m unittest discover -s tests -v` 共 **257 项全通过（无 skip）**，`python -m quant_harness` 冒烟通过。双后端独立恢复演练结果均为 2 个恢复任务、备份前 4 / 恢复结束后 6 次模型尝试，审批绑定、配额及 route guard 均保留。SQLite 合成演练总时间 0.056 秒、PG 0.369 秒（含准备和验证；不是生产 RTO/RPO）。

同一测试服务器、PG pool=4、64 个任务 / 4 个租户，默认 route/admission 限制关闭。对照实际 v0.14.0 源码与 v0.15.0 使用相同原基准脚本，每组一次运行：

| Worker lanes | v0.14 吞吐 (任务/s) | v0.15 吞吐 (任务/s) | v0.14 job p95 (ms) | v0.15 job p95 (ms) |
|---:|---:|---:|---:|---:|
| 1 | 17.475 | 16.499 | 41.522 | 36.726 |
| 4 | 14.045 | 16.050 | 175.628 | 158.599 |

四 lane 吞吐较本轮对照提升约 14.3%，p95 降低约 9.7%；单 lane 吞吐下降约 5.6%，p95 降低约 11.6%。单次合成样本不是统计性能保证，不能据此将变化全部归因于单项优化。

额外压力测试（仍为确定性离线 provider）：

```bash
python -m examples.capacity_benchmark --tasks 1000 --tenants 16 --workers 4 \
  --postgres-dsn-file /secure/test.dsn --postgres-pool-size 4
```

| 工作负载 | 完成任务 | 模型尝试 | 时间 | 吞吐 | job p95 |
|---|---:|---:|---:|---:|---:|
| 256 任务 / 8 租户 / 4 lanes | 256/256 | 768 | 15.236s | 16.802/s | 147.718ms |
| 1000 任务 / 16 租户 / 4 lanes | 1000/1000 | 3000 | 58.017s | 17.236/s | 140.216ms |

千任务样本批准/拒绝各 500 次，基准验证所有任务、调用账本和审核结果。不存在真实模型网络延迟或厂商账单；尚未完成小时级/天级生产负载、真实 provider SLA、HA 或 PITR 验收。传输失败原因目前为 Provider 内固定枚举，受管账本仍保存原通用 failed/overrun 和 usage 能力，不持久化细分网络错误原因。
