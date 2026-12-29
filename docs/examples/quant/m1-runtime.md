# M1 · Quantitative Research Harness v0.2.0

[文档首页](../../README.md) · [本目录](README.md)

## 实现与边界

真实 Deep Agents + LangGraph 编排。主智能体选择工具与原生计划/虚拟文件操作；领域工具是一个确定性、无副作用的价格描述统计。所有任务输入由可信宿主设定，不由模型自由修改。没有接入行情供应商、真实订单、交易账户或自动下单。

| 模块 | 实现 |
|---|---|
| Agent Runtime | `DeepResearchAgent.start / pending / decide / retry`，显式任务状态 |
| Skill Registry | `SkillRegistry`，技能名和版本，任务内保存指令快照，加载原生 SKILL.md |
| Context Management | 不可变任务价格快照、SHA-256、由宿主提供（本阶段约定仅合成数据，未验证来源） |
| Middleware | Deep Agents 原生计划/技能/文件/审批 + 模型调用限制、图递归限制 |
| Checkpoint | LangGraph SQLite saver；另设业务 SQLite 任务/审批/预算/结果/审计 |
| Tool control | 允许列表默认拒绝，原生中断后由宿主批准具体 call ID；领域工具再次验证审批并检查持久化预算 |
| 子智能体 | 默认 general-purpose 替换为文本分析角色，无领域工具；尚未扩展研究团队 |
| Failure recovery | 模型失败显式 retry，重开数据库恢复图与研究记录；异常中断需管理员确认旧 worker 已停止 |

```mermaid
flowchart TD
  U[可信宿主: 创建任务] --> T[(Task SQLite: 快照/Skill/预算)]
  U --> A[Deep Agents / LangGraph]
  A --> C[(Graph SQLite checkpoint)]
  A --> I[原生中断: 等待人工审批]
  I -->|批准| P[业务权限/审批/持久化预算]
  I -->|拒绝| A
  P --> Q[确定性量化指标]
  Q --> T
  Q --> A
  A --> U
```

### 本地运行（无 API Key）

Python 3.12 是集成 CI 目标，Linux 上依赖锁定为实测组合。Python 3.11–3.13 无依赖基础测试仍保留。Windows/macOS 建议使用 Python 3.12 虚拟环境；如果完整锁文件在该平台不可装，按 `pip install -e ".[agent]"` 解析直接依赖并自行运行全部集成测试。

```bash
python -m venv .venv
# macOS/Linux: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-agent.lock
python -m pip check
python -m unittest discover -s tests -v
python -m examples.m1_demo --decision approve
python -m examples.m1_demo --decision reject
```

示例用脚本化测试模型（不是调用真实 LLM）驱动真正的 Deep Agents、LangGraph 与 SQLite。批准时产生结果，拒绝时调用次数为 0。收盘价 [100,120,90,110] 的总收益 10%、最大回撤 25% 是描述性计算，不是交易策略收益。示例使用临时数据库；集成测试重新构造 Runtime/数据库连接验证恢复。

### 宿主 API

```python
from quant_harness.harness.deep_agent import DeepResearchAgent
from quant_harness.harness.runtime import ResearchStore, METRICS_TOOL

# model 是宿主配置的、支持工具调用的 LangChain BaseChatModel。
# 也可使用 provider:model 字符串（须安装对应 provider 并配置凭据）。
# 下面是调用流程示意，不会自行申请真实 API Key。
def start_study(model):
    store = ResearchStore("research.sqlite")
    agent = DeepResearchAgent(store, "graph.sqlite", model)
    task = store.create_task("分析合成价格", [100, 120, 90, 110],
                             allowed_tools=(METRICS_TOOL,), max_calls=1)
    state = agent.start(task.id)
    if state.status == "waiting_approval":
        print(agent.pending(task.id))  # 展示给真实操作者；不要自动批准
    return task.id, state.status

def decide_study(model, task_id, expected_call_id, operator_approval):
    store = ResearchStore("research.sqlite")
    agent = DeepResearchAgent(store, "graph.sqlite", model)
    # operator_approval 必须来自真实、可信的操作人员。
    return agent.decide(task_id, expected_call_id, approve=operator_approval)
```

宿主必须保管 API Key、任务/Graph DB 和审批 API，不要将 `ResearchStore.record_decision` 暴露给模型、外部用户或通用工具。只接受单个无业务参数的价格指标审批；并行/不识别的中断失败关闭。拒绝不消耗业务计算预算，已批准并执行的同一 call ID 返回缓存，避免重复计算。完成后可用 `get_result(task_id, call_id)` 和 `audit(task_id)` 获取事实证据；模型生成的文字不是独立验证证据。

### 依赖决策与许可证

核心直接依赖固定于实测的 deepagents 0.7.58、langchain 1.7.1、langchain-core 1.9.7、langgraph 1.3.6、langgraph-checkpoint-sqlite 3.2.0，包元数据显示 MIT。完整 Linux Python 3.12 依赖版本见 requirements-agent.lock。第三方传递依赖的完整许可证和漏洞审计仍需正式上线前完成。接口依据 [Deep Agents reference](https://reference.langchain.com/python/deepagents/graph/create_deep_agent)。

### 安全与可恢复性的限制

- 宿主进程受信任；本地 SQLite checkpoint 含输入、模型输出与虚拟文件，未加密、无跨租户隔离，不得放入凭据或真实账户数据。业务 audit 不包含价格原始参数；graph checkpoint 可包含研究资料。
- 业务 DB 与 graph checkpoint 不是跨数据库原子事务。明确停止旧 worker 后，`store.recover_abandoned(task_id, confirmed_stopped=True)` 将卡住的任务转 failed，随后 `agent.retry(task_id)` 检查 checkpoint 并恢复。已执行指标的结果和预算由 SQLite 原子存储；不能将本机制用于任何外部副作用、真实订单等。
- 审批宿主 API 尚无用户身份、RBAC 或 HTTP 服务；并发 claim 使用 SQLite CAS，不是带租约的分布式调度。审批只限该任务、工具调用 ID 和固定数据，未实现跨租户认证。
- StateBackend 仅虚拟文件，非操作系统级沙箱；模型路由、真实模型服务、网络故障、生产级 token/成本预算与持久化长期记忆尚未验证。模型调用限制不是金融风险引擎。
- 原生任务委派目前仅文本分析；复杂研究子智能体、真实回测、行情接入、独立风控等留给后续里程碑。
