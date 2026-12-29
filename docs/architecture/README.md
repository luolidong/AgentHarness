# 架构设计

[文档首页](../README.md) · [插件开发](../plugins/README.md) · [部署运维](../deployment/README.md)

## 分层与依赖

| 层 | 主要职责 | 不负责 |
|---|---|---|
| Host / Service | 可信部署清单、HTTP、身份接入、独立 Worker | 执行业务分支、允许用户指定任意 factory |
| Control Plane | 租户、身份、权限、审批、任务范围与预算 | 模型自行授权、默认信任客户端 |
| Runtime | 统一任务、工具契约、状态、结果与审计 | 领域计算、直接外部写入 |
| Agent Adapter / Model Gateway | 计划、任务级记忆、上下文、固定路由、模型账本 | 越过权限、绕开预算 |
| Plugin Registry | 版本化业务能力、声明哈希、生命周期 | 运行未知来源代码 |
| Storage / Queue | 持久任务、原子事务、租约、fencing、图 checkpoint | 外部系统 exactly-once |
| Action Service | 独立审批、派发、结果隔离、对账和补偿 | 自动重派未知结果、直接交易 |

```mermaid
flowchart LR
  Host[Trusted Host] --> CP[Control Plane]
  Host --> E[Agent Adapter]
  Host --> P[Plugin Registry]
  E --> CP
  CP --> R[Runtime]
  R --> P
  P --> B[Business Plugins]
  CP --> S[(Relational Storage)]
  E --> M[Model Gateway]
  M --> S
  A[Action Service] --> S
  A --> X[External Connector]
```

依赖方向：Host 明确组合 core、业务插件、适配器和存储；插件依赖通用契约与独立领域；可选 Agent 适配器依赖 Agent SDK。核心不能依赖量化或 LLM SDK。

## 一次受管任务的生命周期

1. Requester 通过已授权 profile、固定插件版本和幂等键提交任务，持久化任务策略。
2. Worker 领取任务；租约模式绑定 claim 和 generation，旧代次无权写入。
3. Agent Adapter 使用固定模型路由、预算及上下文构造计划；模型尝试先持久化预留再调用。
4. 工具参数校验；需要审批时任务停在持久等待状态，由独立 reviewer 审核绑定的请求。
5. Worker 按批准结果执行只读能力；结果、预算及状态持久化。拒绝不会执行工具。
6. 审计者仅能读取所属租户的授权聚合。外部副作用走独立 Action 流程，不在工具链中绕过审批。

## 专题设计

| 专题 | 文档 |
|---|---|
| 底层通用契约及 H0 可信兼容模式 | [通用 Runtime](harness-architecture.md) |
| 租户、角色、审批与授权 | [控制平面](control-plane.md) |
| Structured Agent / Deep Agents、模型账本 | [执行层](execution-layer.md) |
| 并发、配额、限流和熔断 | [资源治理](resource-governance.md) |
| 心跳、租约与旧代次隔离 | [Worker 租约](worker-leases.md) |
| 关系型图状态与连接池 | [分布式 checkpoint](distributed-checkpoints.md) |
| 外部写入状态机 | [受控 Action](../plugins/controlled-actions.md) |
| 业务能力如何接入 | [插件开发](../plugins/README.md) |

真正的独立安全沙箱、跨主机生产 HA、跨任务授权语义记忆及真实模型供应商验收不在当前已验证范围。详见 [GA 门槛](../releases/README.md)。
