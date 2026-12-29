# H1：受管 Agent Harness 控制平面（v0.7）

[文档首页](../README.md) · [本目录](README.md)

## 范围

在 H0 插件化 Runtime 上新增独立的控制层。控制平面不导入业务或 Agent SDK，所有插件共用统一身份与政策。量化和工单仅为验证用例。H1 是 **单机、可信部署** 的安全工程切片，不是互联网多租户生产服务。

```mermaid
flowchart LR
  Host[Trusted deployment host] --> P[ControlPlane: identity and policy]
  U[Requester] --> P
  A[Reviewer] --> P
  W[Worker / Managed Deep Agents] --> P
  O[Auditor] --> P
  P --> R[HarnessRuntime]
  R --> G[Versioned plugin registry]
  G --> B[Any trusted read-only plugin]
  P --> S[Managed SQLite transaction]
  R --> S
  W --> K[Protected graph checkpoint]
```

## 身份及授权

部署 Host 创建租户、签发凭证、撤销身份、明确停止工作者后恢复异常任务。Host 管理方法不属于租户客户端 API。租户 ID 从凭证对应身份派生，不能由客户端会话自行指定。不接受自声明身份、角色或其他租户参数。

| 角色 | 权限 |
|---|---|
| requester | 创建受自己控制的任务、指定本租户已授权 worker/reviewer、查询自己的任务/结果/任务审计、取消未运行任务 |
| worker | 仅领取被分配任务、提交精确工具提案、确认已有审批、运行工具、记录状态、恢复已停止任务 |
| reviewer | 仅查看被分配任务及提案、独立批准或拒绝，不能执行工具 |
| auditor | 本租户且授予业务范围内的任务只读查询；本租户安全审计 |

每个身份仅一个角色；同租户 ID 不重复创建或复用。凭证为随机 256 bit bearer token，数据库只保存 SHA-256，最长有效期 30 天；每次操作检查有效期、撤销状态、租户、任务分配和精确插件 ID/版本/工具授权。没有通配符和默认授权。不同身份的 credential 由可信 Host 保管，绝不传入模型消息、工具参数或日志。当前没有 OIDC、SSO、MFA、密码体系、自动续签或轮换，撤销后不允许原 ID 重新注册；任务重新分配暂未支持。部署 Host/服务边界负责保护凭证。

发起任务时三个参与身份必须分别拥有任务的全部工具授权；即使同租户的其他同角色也不能访问任务。审计员只读任务须具备业务授权，安全审计员可阅读同租户控制事件。所有身份任务数据访问途径均在应用层执行检查，但可信 Python 调用方、进程文件系统和 DB 管理员不在该边界内。不能把 Python 内部对象、plugin handler、checkpoint 或底层数据库暴露给不可信用户。

## 运行流程

1. requester 创建任务并固定 worker/reviewer、业务 Manifest、上下文、工具列表、调用预算。租户设置每任务最大调用预算和最大未完成任务数（失败也计入，取消/成功释放）。
2. worker claim，使用 `prepare_call` 持久化任务、调用 ID、工具、参数绑定的提案。reviewer 用 `pending_request(task_id, call_id)` 查看请求，由 Host 安全通道传递标识；不能对未提出的调用审批。
3. reviewer `record_decision(request, approve=True/False)` 只能决定自己被分配的提案；决定不可更改；记录身份、任务和绑定 SHA-256。
4. worker 的 `confirm_decision` 确认已经记录的决定，不是授权动作。执行时再次在同一 SQLite 写事务内验证身份、授权、所有参与者状态、独立审核、参数、预算，才调用 H0 只读 handler；重复调用只返回缓存，失败也消耗一次预算。拒绝没有计算预算消耗。
5. Deep Agents 使用 `ManagedDeepHarnessAgent(worker_session, checkpoint_path, model)`；`start` 生成等待审批状态；独立 reviewer 读提案并提交决定；worker `decide(task_id, inspected_request, approve=...)` 在 claim 前、确认时和实际执行时重新检查。重新打开数据库仍能完成流程。

允许/拒绝/失败的安全事件持久化，包含租户、身份、角色、动作、时间，成功的授权动作关联任务，独立决定记录请求绑定；不记录原始 token、工具参数或外国租户任务 ID。身份无效事件无租户归属，保留在可信 Host 的数据库中。审计是普通 SQLite 账本，不是不可篡改外部审计或合规认证。

## 体验

```bash
python -m examples.control_plane_demo --plugin quant --decision approve
python -m examples.control_plane_demo --plugin support --decision approve
python -m examples.control_plane_demo --plugin support --decision reject
python -m pip install -r requirements-agent.lock
python -m examples.control_plane_demo --plugin support --decision approve --agent
```

演示不含用户数据，不联网，不输出凭证。真实 Agent 图使用脚本化模型。

## SDK 集成

```python
from harness_core import ControlPlane, PluginRegistry
from harness_plugins.support import support_plugin

registry = PluginRegistry()
registry.register(support_plugin())
plane = ControlPlane(registry, "managed.sqlite")
plane.provision_tenant("company", max_calls=3, max_active_tasks=20)
grants = {("support", "1.0.0"): ["support_counts"]}
# In production bootstrap, secure token distribution/storage is the Host's responsibility.
requester = plane.session(plane.issue_principal("company", "alice", "requester", grants=grants))
worker = plane.session(plane.issue_principal("company", "worker-1", "worker", grants=grants))
reviewer = plane.session(plane.issue_principal("company", "bob", "reviewer", grants=grants))
task = requester.create_task(plugin_id="support", version="1.0.0", goal="Count open tickets",
    context={"tickets": [{"id":"A-1","category":"login","status":"open"}]},
    skill="triage", allowed_tools=["support_counts"], max_calls=1,
    worker="worker-1", reviewer="bob")
worker.claim(task.id, "created")
worker.prepare_call(task.id, "call-1", "support_counts", {"status":"open"})
request = reviewer.pending_request(task.id, "call-1")
reviewer.record_decision(request, approve=True)
assert worker.execute(task.id, "call-1", "support_counts", {"status":"open"}) == {
    "total": 1, "categories": {"login": 1}}
worker.finish(task.id, "succeeded", "One open ticket")
```

新建受管数据库，不自动迁移 H0/H1 前的任务或权限；H0 SQLiteTaskStore 拒绝打开受管库。保留原有量化及 H0 兼容入口。数据库与 checkpoint 应设部署文件权限/加密备份。已开始的模型调用不会因撤销立即被物理终止；下一次受管操作拒绝，并且领域工具执行事务重新校验。已提交或正在持有事务的调用不回溯撤销。任务卡在 running 时 Host 必须先确认旧 worker 停止，再 `recover_task(tenant, task_id, confirmed_stopped=True)`，将任务变为 failed，之后 requester 可取消；不提供自动 worker fencing、租约、调度器或取消正在执行的 handler。

## 剩余生产建设

租户独立进程/密钥/数据库（必要时）、网络服务认证和 TLS、外部 IAM/角色管理、凭证轮换和恢复、通用策略 DSL、审批时限/任务转派、租户总速率及 CPU/内存配额、外部防篡改审计、真实负载下安全检验。当前仅控制逻辑资源预算与应用层访问，不是物理资源或不可信代码隔离；外部副作用仍禁止。
