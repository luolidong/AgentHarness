# H4：独立受控 Action 插件、事务 Outbox 与对账（v0.20.0）

[文档首页](../README.md) · [本目录](README.md)

H4 完成通用框架研发主线的受控写入切片，**不是生产写入授权**。Agent 的 `ToolSpec` 仍然只读；LLM 不获得 Action dispatch、Host CLI、凭证或外部系统写接口。默认部署不加载 Action catalog，也不开放 Action 路由。仅可信 Host 安装并明确启用的 Action adapter 可以执行，当前随仓库交付的 adapter 只操作独立临时合成数据。

## 1. 能力划分

| 发布/执行单元 | 责任 |
|---|---|
| Plugin | 某业务版本的可替换能力集合 |
| Skill | Agent 的任务方法、指令与工作流程 |
| Tool | Agent 可申请的只读类型化能力 |
| ActionSpec / ActionAdapter | 单独授权、审批、持久化、对外写入和对账的能力 |
| Host policy | 配置租户、精确 Action 版本、角色、未完成上限、租约时限 |
| ActionService | 统一审批状态机、事务 Outbox、幂等、防重复派发、补偿关联 |

ActionSpec 由 SDK 导出，固定 plugin ID、版本、action name、参数字段、风险、adapter revision 与可选 compensation 目标。Manifest hash pin 绑定契约与 Host 指定 revision，不是代码签名；更换 adapter 行为、目标或配置必须使用新版本或 revision（已有版本不可原地换 hash）。对于 `require_signed_plugins: true`，当前拒绝加载 Action factory；不绕过签名模式，签名 Action 制品仍待建设。

## 2. 执行状态机

```text
pending -- 独立 reviewer 批准 --> ready
   |                               |
拒绝/rejected                 原子领取、提交事务
   |                               |
取消/cancelled  <--- ready     dispatching -- 已确认收据 --> succeeded
                                  |
                          超时/崩溃/结果未知
                                  |
                               uncertain
                                  |
                       Host 确认旧执行器停止
                         只读 lookup 原收据
                          |             |
                    有可靠收据        无/未知
                          |             |
                      succeeded    保持 uncertain
```

- 提案、参数快照、幂等键、精确审批绑定与 outbox 同一持久行。提交键范围是租户 + requester；键重复且绑定相同返回原 Action ID，改变内容拒绝。绑定含键哈希、租户、角色、契约和参数，不能把同参数的其他提案审批移植过来。
- 每个风险级别都需要独立 reviewer 明确批准；三角色不同，授权与身份状态在提交、审批、领取及执行前检查。请求人或 reviewer 可在领取前取消；拒绝后不得派发。授权禁用仅阻止新提案与领取，**不能撤销已开始的远端请求**。
- 每租户 / Action 的 max_open 持久限制待审批、待领取、派发中及不确定状态数量。不确定状态消耗配额，提醒运营对账。取消和终态释放容量。
- 领取在租户锁事务中原子持久化 claim UUID 和数据库时间 deadline；由独立 Action Worker 在事务提交后执行。旧/过期 claim 不得结算。租约仅限制结算权限，不是外部强制中断或远端 fencing。
- 外部请求的稳定 idempotency key 是 Action UUID。每个 outbox 尝试最多一次派发，**绝不将 uncertain 重新设为 ready**；调用前崩溃也保守处理。标准 ActionAdapter 必须在外部系统验证 idempotency key、租户与目标，不能隐藏重试或忽略冲突。框架不能凭本地 DB 宣称远端 exactly-once。
- 外部写入返回非空有界 JSON receipt；持久化的是 receipt 的摘要，而非原始业务响应。异常/空响应按不确定处理，不记录原始异常。对账仅 lookup；没有可靠正向收据时保持 uncertain，不把“没找到”解释为未执行。

## 3. 补偿不是数据库回滚

Host 单独配置 compensation ActionSpec 的 `compensates`，必须是同一业务和版本下对应原 Action 名。成功的原 Action 可以由原 requester 申请一次补偿；补偿参数复制原提案并传递原 Action ID（parent），不得替换目标。补偿是独立 outbox、独立幂等键与审批、独立外部收据；不允许自动执行、嵌套补偿、不可靠原结果或跨租户补偿。补偿申请即占用唯一 parent，即使补偿被拒绝也不自动创建第二个补偿；错误决策需 Host 独立复核和外部运营处理。

原成功 Action 的历史保持不可变，补偿不会删除成功或审计记录。并非所有操作可逆，业务 adapter 必须有自己的补偿语义与目标状态校验。

## 4. 开发者接入

在已审查安装包中提供 factory(config) 返回 ActionSpec 序列。例：

```python
from harness_sdk import ActionSpec, Field

class MyAdapter:
    def execute(self, key, tenant, arguments, *, parent):
        # Host 实现有界、租户隔离、外部幂等写入及可靠收据。
        raise NotImplementedError

    def lookup(self, key, tenant, arguments, *, parent):
        # 仅权威只读查询：确认已执行时返回收据，否则 None。
        raise NotImplementedError

def action_factory(config):
    return [ActionSpec("inventory", "1.0.0", "reserve",
        (Field("sku", "string"),), "approved-release-1",
        MyAdapter(), risk="high")]
```

该骨架刻意不连接外部服务；开发者需实现超时、凭证文件、固定目标、具体幂等及查询，验证授权、远端状态和补偿语义。Action factory 配置是可信 Host 本地配置，不受 API caller 控制；不要写入明文凭证，不允许未经审核的第三方代码。SDK 的既有 read-only scaffold/check 仍适用于普通 Plugin；当前没有签名 Action bundle 或独立 Action SDK 自动验收命令。

### 部署配置（在既有 manifest 增加 actions）

下面是合成 fixture 配置片段，请把路径改为明确的临时目录绝对路径，目录仅由测试 Host 控制；完整无配置演示见下一节。已有 principals 仍需对应角色。

```json
{
  "actions": {
    "factories": [
      {
        "factory": "harness_plugins.action_fixture:fixture_actions",
        "config": {
          "fixture_db": "/tmp/harness-action-test/external-fixture.sqlite",
          "crash_after_knowledge_commit": false
        }
      }
    ],
    "policies": [
      {
        "tenant": "other-org",
        "action_key": "support@1.0.0:label",
        "requester": "author",
        "reviewer": "approver",
        "worker": "executor",
        "max_open": 20,
        "lease_seconds": 60
      }
    ]
  }
}
```

配置精确租户、精确能力和三个独立身份；普通 Tool grant 不授予 Action 权。Action policy 持久化并不可原地修改参与者、限额或契约，Host 可暂停或启用政策；修改需要审查新版本。默认同一 action key 的契约必须在所有租户一致。已持久策略不因从配置省略而自动撤销，必须显式禁用。所有副本保持相同部署配置、版本及可信 adapter。

## 5. HTTP / CLI 使用与隔离验证

| 接口 | 权限与用途 |
|---|---|
| POST /v1/actions | requester，Idempotency-Key + action_key + arguments |
| GET /v1/actions | 有效身份；最近最多 100 条本角色可见元数据，auditor 仅租户聚合范围内的元数据 |
| GET /v1/actions/{id} | 指定角色/租户的单笔状态，auditor 不见 arguments |
| POST /v1/actions/{id}/review | reviewer，binding + approve |
| POST /v1/actions/{id}/cancel | requester / reviewer，空 JSON，领取前 |
| POST /v1/actions/{id}/compensate | requester，Idempotency-Key + action_key |
| GET /v1/operations | auditor，actions 状态计数 |
| GET /v1/metrics/prometheus | auditor，固定枚举 harness_actions gauge |

不提供 HTTP 领取、结算、运维或对账写端点。请求/参数存储于受控 DB，不能在输入中传入 secrets；审计导出增加 action_id 用于关联状态转换，无 payload 或原始收据。沿用入口 TLS、权限受控凭据文件与脱敏日志要求。

```bash
# 无需配置，自动使用独立临时目录、本机 API、独立 CLI Worker：
python -m examples.action_demo

# 已部署可信 manifest，初始化时自动配置；已有部署显式安装新策略：
python -m harness_service action-configure --db /secure/harness.sqlite --config /secure/deployment.json

# 单次派发（Host 进程编排可定期发起；不会重派 uncertain）
python -m harness_service action-worker --db /secure/harness.sqlite \
  --config /secure/deployment.json --token-file /secure/worker.token

# 暂停该能力，不中止已发出的外部请求：
python -m harness_service action-state --db /secure/harness.sqlite --config /secure/deployment.json \
  --tenant other-org --action-key support@1.0.0:label --state disabled

# 仅 Host 在确认旧执行者停止、远端请求状况已核实后进行只读对账：
python -m harness_service action-reconcile --db /secure/harness.sqlite --config /secure/deployment.json \
  --tenant other-org --action-id ACTION_UUID --confirmed-stopped
```

PostgreSQL 使用既有 `--postgres-dsn-file`、`--postgres-schema`、`--postgres-pool-size` 参数代替 SQLite 路径。CLI 本身是单次派发，不建立全自动调度、消息中间件或多步 saga；Host 可自行部署有监控的有限轮询、操作频率与超时限制。

合成演示使用独立外部 SQLite 账本、工单标签/撤销、知识目录归档、量化**研究报告**发布。故意在归档外部事务完成后强制退出 Worker，等待真实 lease 到期，再启动 Worker（无重复派发），最后由 Host 以原 action ID 查到正向收据。全部数据为合成，绝不连接券商、行情或真资金。

## 6. Schema v7 离线升级

新增 action_policies、action_outbox 与索引。旧 v1–v6 必须停止全部旧 API / Worker / Host，完成备份，然后执行：

```bash
python -m harness_service upgrade --db /secure/harness.sqlite --confirmed-stopped
```

使用自定义 manifest 的部署同时传原 `--config`；PG 同理指定原 DSN 文件及 schema。返回 storage_version=7。旧二进制拒绝新 marker；禁止混跑、手动改 marker 或直接降级。新 bootstrap 自动创建 v7。普通任务、审批与模型账本不改变，默认未启用 Action。

**Action 数据库恢复不同于只读任务恢复**：旧备份可能丢失已派发的 outbox 状态，但外部操作不会回滚。RC1 新增 [恢复隔离命令](../releases/release-candidate.md)，在隔离全部旧 dispatcher 后、任何恢复环境启动之前执行 action-restore-quarantine，全量禁用政策并将旧非终态改为 uncertain，保留原 key；正向外部收据可对账，未知保持 uncertain。快照中缺失的 key 仍须外部全量核对；不能自动重放，也不得在未核对并得到 Host 授权前重新启用。未完成生产 RPO/RTO 验收。

## 7. 研发验收与未完成项

验收包含 SQLite / 真实 PostgreSQL 持久契约：审批不可伪造、重复请求、并发唯一领取、角色和租户隔离、撤权、容量/暂停、取消、版本 pin、旧 claim 拒绝、补偿与未知结果不重派、v6 原地离线升级；独立本地 HTTP/CLI 进程演练覆盖真实外部合成提交后崩溃及只读对账。

H4 是受控写入框架参考，不等于通用 exactly-once 消息投递、自动回滚、多步 saga、真人企业 IAM / 真实连接器验证、远端操作强制取消或外部审计不可篡改。生产需独立安全评审、签名 Action 制品、OS/网络/身份隔离、真实业务对账、数据库 HA、长期 soak、灾备及发布验收。没有自动真实交易功能。
