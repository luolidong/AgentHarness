# H2：通用 Agent 执行与模型网关（v0.8）

[文档首页](../README.md) · [本目录](README.md)

## 目标

不将业务绑定到特定 Agent 或供应商 SDK，在 H1 控制平面之上提供可替换执行契约、预算、Context Engineering、规划、记忆和可观测性。已有两个业务插件无需修改即可在两种执行器运行。

```mermaid
flowchart TD
    H[Trusted host: bind policy and model] --> A[AgentAdapter protocol]
    A --> N[Structured Agent]
    A --> D[Deep Agents graph]
    N --> G[ModelGateway]
    D --> G
    N --> C[H1 ControlPlane]
    D --> C
    G --> L[Durable reservation / trace]
    G --> M[Host-selected model invocation]
    C --> P[Authorized plugin tools]
    N --> S[Task plan / memory]
    D --> K[Graph checkpoint]
```

## 契约及安全边界

- `AgentAdapter`：`start(task_id)`、`retry(task_id)`、`pending(task_id)`、`decide(task_id, inspected_request, approve=...)`。Host 为每个任务选择执行器；同一任务配置一旦持久化，不可更换执行器、路由、预算或价格参数。添加新的可信 adapter ID 不需要修改 core，第三方适配器必须实际实现本契约与安全控制。
- `ModelProvider`：`route` + `generate(request, max_output_tokens=...)` 返回 `ModelReply(action, input_tokens, output_tokens)`；使用标准库，不依赖任何 SDK。
- `LangChainJsonProvider`：Host 注入支持 JSON text 和 `max_tokens` 的 LangChain chat model，使用独立 system 及 data 消息；不创建默认供应商、不读取 API Key。不兼容的模型应在 Host 侧实现其它 provider，而不是静默回退。
- `RunPolicy`：Host 配置 adapter ID、模型 route、最大 model calls、上下文和输出字节、每次输出 token 上限、总估算 token 预留、预算和估算价格（整数微美元 / 1000 token）。默认零费率仅适用于离线演示；真实模型必须配置已核实的价格。Route 名称不是模型对象的加密签名，Host 负责实际路由对应关系。
- `ExecutionLedger`：H1 同一个受管 SQLite 库内的附加表；任务绑定及领取原子验证，旧 H1 图无法领取已绑定 H2 的任务。继承 H1 租户、身份、授权、独立审批；任务结果、计划、记忆及 trace 都经同一范围授权。不能将内部 Python 对象、DB 或模型对象交给不可信用户。
- `ModelGateway`：模型请求先做字节预算校验，事务内确认任务运行、所有参与者有效、绑定与预算一致，持久化调用预留；模型调用在事务之外。完成后持久化状态、延迟、报告用量及估算费用。失败、超限或崩溃导致的未知预留不退回；已报告超限阻断后续模型调用。恢复由 Host 确认旧 worker 停止后执行。不会自动隐藏重试。

预算是 **Host 定义的保守计量估算，不是供应商计费保证**：输入预留为标准 JSON UTF-8 字节数加 256 framing 单位，输出预留为配置的最大 token 数；按配置价格计算预留费用上限。供应商报告 token 用量另行记录，未报告调用数显式统计；不以 0 宣称未知费用。模型输出只能在返回后检查，已发送的 API 调用仍可能收费。真实模型的格式、tokenizer、内部 SDK retry、输出参数和定价均需要适配实测；Host 应禁用未经过网关的内部重试。当前未调用真实模型 API。

## Structured Agent（默认，纯标准库）

1. 装载可信插件声明和选定 Skill，任务上下文使用插件显式摘要，而不是完整原始数据。传给模型的数据区明确不等于权限。
2. 首个动作规划：`{"kind":"plan","steps":["..."]}`，1–8 个有界步骤；每个步骤最多一次工具提案。
3. 模型提出 `{"kind":"tool","step":1,"tool":"support_counts","arguments":{}}`。检查 schema/授权，存储提案、等待独立 reviewer。Worker 只能按已记录的决定恢复；批准不来自模型。
4. 恢复时 claim、确认、只读工具执行、步骤状态、摘要记忆和 pending 清理处于同事务；拒绝/失败显式记录，不伪装成功。结果摘要失败不重跑已完成工具。
5. 重新构建 Context：必选目标、选定 Skill/插件声明、工具字段、上下文摘要、计划；按从新到旧顺序选任务内已审批结果摘要，超预算停止补充，报告遗漏数量。必须项太大直接拒绝，而非静默截断/调用廉价模型。
6. 模型提交 `{"kind":"final","answer":"..."}`，记录最终答案；不自动把未完成步骤标作成功，也不保证答案正确。Provider 失败任务标记 failed，保留已用模型预算与持久计划，显式 retry 继续。

## Budgeted Deep Agents（可选真实 SDK 图）

`BudgetedDeepHarnessAgent` 继承 H1 管控图，给主智能体和已声明定性子智能体均安装同一 H2 网关预算中间件。工具沿用 H1 原生 HITL。独立 Structured Agent 和 Deep Agents 均使用同样的 AgentAdapter 操作。图保留 native todo、Skill、文件与 checkpoint，不将原生 plan/记忆伪装成 Structured Agent 的统一计划表。对图请求在中间件边界序列化系统消息、消息历史与工具声明进行字节估算，并设置 max_tokens；SDK 的最终提示注入/序列化及真实 provider tokenizer 不等于这一估算。替换默认 SummarizationMiddleware，避免摘要与 context overflow 自动重试绕过网关；超预算停止而不是隐式压缩。真实模型上下文窗口需由 Host 正确配置，SDK 或供应商内部调用仍须集成验收。

## 追踪及用量

`ExecutionLedger(session).snapshot(task_id)` 返回固定 policy、任务 plan/memory/pending（Structured Agent）和授权可见 trace、使用量。Trace 只记录请求 SHA-256、预算、报告 token、费用估算、输出字节、延迟、状态、时间与任务 ID，不保存原始提示/回复、凭证或供应商异常文本；状态库和图 checkpoint 可能含任务数据，必须由可信部署负责文件保护和保留策略。当前不是外部不可篡改追踪系统、不具备 OpenTelemetry 导出。

## 本机验收

```bash
python -m examples.execution_demo --plugin support --decision approve
python -m examples.execution_demo --plugin quant --decision approve
python -m examples.execution_demo --plugin support --decision reject
python -m pip install -r requirements-agent.lock
python -m examples.execution_demo --adapter deep-agents --plugin quant --decision approve
python -m examples.execution_demo --adapter deep-agents --plugin support --decision reject
python -m unittest discover -s tests -v
```

演示使用虚构数据与脚本化模型。保留 H0/H1 的可信兼容入口，现有 DB 无需改变任务表；H2 按受管任务新增独立表，历史任务不自动配置 H2。当前没有跨任务语义记忆/向量检索、真实供应商网络测试、生产级 model fallback/密钥轮换、真实账单对账、分布式 worker、跨节点 fencing/取消或外部观测；后续逐步实现。
