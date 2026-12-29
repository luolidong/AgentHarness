# M1 — Deep Agents 研究 Runtime

目标：让模型动态选择研究工具，使用真正的 Deep Agents / LangGraph，而非固定研究流程。仅合成价格数据，不接券商、市场网络或交易凭据。

## 设计约束
- 业务数据库和 LangGraph checkpoint 数据库分开；仅授权的本地宿主调用生命周期和审批 API。
- Context 是不可变的价格快照 + SHA-256 + 版本化 Skill；模型不能修改价格数据。任务由宿主配置工具允许列表与预算，默认拒绝。
- M1 只允许一个确定性领域工具 `research_price_metrics`；模型可以选择何时调用。原生 LangGraph interrupt 需批准/拒绝，不允许修改参数。额外业务审批绑定 task ID、tool call ID 和不可变快照；不能由模型生成批准。
- SQLite 事务原子地检查权限、审批、预算、执行、写入结果；只用于无副作用、有限规模的纯计算。重复 call ID 返回缓存结果，不重复计费。受控失败计费，下一次不同 call ID 才能重试。
- 持久化工作状态及带序号审计；模型错误后显式 retry；进程异常停在 running，必须管理员确认旧 worker 已停止才 recover，不偷取进行中任务。LangGraph 与业务库并非分布式原子提交，恢复需要检查 graph 状态。
- StateBackend 仅虚拟文件，无 shell、真实文件系统或券商能力；默认子智能体改为只读文本分析、无领域工具。仍不是操作系统沙箱或多租户授权。
- 依赖用实测版本锁定。基础 M0 测试继续无依赖，真实 Deep Agents 集成 CI 用脚本化模型，无 API Key。真实服务模型需要宿主另外配置；本阶段不验证盈利。

## 实施
1. 先写 SQLite task/approval/guard/idempotency 单测，以及 Skill 校验测试；再实现，绿色后进入第 2 步。
2. 编写真实图集成测试：模型选择工具、原生暂停、另一个 Runtime 实例恢复、拒绝、调用预算、模型失败再恢复。模型响应脚本化，真实 agent、工具与 checkpoint。
3. 依赖/CI、文档、运行验收及 GitHub 提交。
