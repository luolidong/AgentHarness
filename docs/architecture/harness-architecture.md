# 通用企业级 Agent Harness：H0 架构与插件 SDK

[文档首页](../README.md) · [本目录](README.md)

> H1 v0.7 新增单机受管模式，参见 [控制平面](control-plane.md)。H2 v0.8 新增通用执行器、模型网关与预算，参见 [执行层](execution-layer.md)。下文描述 H0 内核及兼容可信模式；H1 独立授权，不自动迁移 H0 数据。

## 定位及依赖规则

企业级 Harness 是目标产品，业务仅是被治理的能力集合。框架统一负责任务、上下文、规划/适配、控制、持久化和审计；业务插件声明工具、技能、子智能体、输入和结果契约。不会根据业务 ID 在 Runtime 中执行 if/else。依赖方向为 Host → core、插件和适配器；插件 → core 及独立领域；适配器 → core 与 Agent SDK。core 导入不加载 quant、Deep Agents 或 LangChain。支持工单插件时，不需要导入任何量化代码。

## 接口

| 部件 | H0 已实现 |
|---|---|
| PluginSpec | 固定 API v1、业务 ID、语义版本、说明、工具、Skill、可选定性子智能体、上下文校验与摘要 |
| ToolSpec | 命名空间、字段类型与必填规则、只读 handler、结果摘要；拒绝未知字段、非法 JSON、非有限数字 |
| PluginRegistry | Host 显式注册；同 ID 多版本可共存；不自动加载网络或外部代码 |
| HarnessRuntime | 任务固定版本/Manifest/数据/Skill/允许列表/调用预算；执行前重新校验身份与批准 |
| TaskRepository | 存储协议，当前仅 SQLite；事务 claim、审批、调用状态、结果持久化、审计 |
| DeepHarnessAgent | 动态构建工具、原生 HITL、持久 checkpoint、任务状态恢复、只读虚拟 Skill、定性子智能体、模型调用限制 |

业务工具名必须以插件 ID（连字符改为下划线）加下划线开头，不得与适配器保留工具冲突，例如 `support_counts`。每个任务目前只绑定一个业务插件的一个版本。

## 接入一个新业务

示例：实现另一个只读插件。业务 Handler 接收 Host 固定的 JSON 上下文副本及校验后的参数，不接收 Runtime、凭证或网络客户端。

```python
from harness_core import (
    Field, ToolSpec, SkillSpec, PluginSpec, PluginRegistry,
    HarnessRuntime, SQLiteTaskStore,
)

def validate(context):
    if set(context) != {"records"} or not isinstance(context["records"], list):
        raise ValueError("records list required")
    if not all(isinstance(x, str) for x in context["records"]):
        raise ValueError("string records required")
    return context

plugin = PluginSpec(
    "records", "1.0.0", "Count records in a fixed snapshot",
    tools=(ToolSpec("records_count", "Count matching records",
        lambda ctx, args: {"count": ctx["records"].count(args["label"])},
        fields=(Field("label", "string"),), summarize=lambda result: result),),
    skills=(SkillSpec("review", "1.0.0", "Report the authorized count."),),
    validate_context=validate,
    summarize_context=lambda ctx: {"record_count": len(ctx["records"])},
)
registry = PluginRegistry()
registry.register(plugin)
runtime = HarnessRuntime(registry, SQLiteTaskStore("tasks.sqlite"))
task = runtime.create_task(plugin_id="records", version="1.0.0",
    goal="Count red records", context={"records": ["red", "blue", "red"]},
    skill="review", allowed_tools=["records_count"], max_calls=1)
runtime.claim(task.id, "created")
request = runtime.prepare_call(task.id, "call-1", "records_count", {"label": "red"})
# Host checks request before recording its decision; no decision = no execution.
runtime.record_decision(request, approve=True)
assert runtime.execute(task.id, "call-1", "records_count", {"label": "red"}) == {"count": 2}
runtime.finish(task.id, "succeeded", "Counted records")
```

实际宿主可选择 `DeepHarnessAgent(runtime, checkpoint_path, model)`，使用 `start(task.id)`、`pending(task.id)`、`decide(task.id, inspected_request, approve=True/False)` 完成图运行；批准必须返回所检查的完整请求。模型不决定批准。主机可查询 `get_result`、`audit`、`list_tasks`。可运行 `examples.general_harness` 比较 quant 与 support 两个插件，使用同一引擎和 CLI 参数。

## 运行与安全边界

- 默认无工具授权；插件版本、声明哈希、任务摘要、调用 ID、参数和值固定。审批不可跨任务、跨工具、跨参数复用。已完成调用重放不重复消耗预算；错误执行同样占用一次预算。
- SQLite 事务使本机只读计算结果及调用记账原子提交；不能将此能力误认为外部副作用 exactly-once。当前拒绝写操作及交易工具契约，长任务协作和外部副作用要另行设计幂等键、outbox、超时与补偿。
- 上下文 JSON 4 MiB，参数 8 KiB，完整结果 8 MiB，发送模型的摘要 16 KiB；默认空摘要。插件开发者必须验证摘要，不能将机密原样转发。Host 负责授权 context，不允许模型自行选择任意数据。
- 审计记录用于单机追踪，不是独立不可篡改审计服务。任务库和 checkpoint 必须由可信主机保护；哈希保护快照一致性，不抵御数据库管理员或已获任意代码执行的攻击者。
- 插件代码与模型对象均由可信部署提供；Manifest 哈希只覆盖声明而非代码，修改行为必须发布新版本。没有进程/容器沙箱、网络策略、租户隔离、生产认证与授权。真实模型服务及真实供应商负载未验收。
- 图中的子智能体仅用于定性分析，无业务工具；图一次只批准一个业务调用，拒绝并行批准，业务状态仍由 Runtime 强制。文件系统为图内虚拟状态，Skill 路径只读。
- M0–M4 的兼容研究库与量化纸面账本仍保留；旧研究 Runtime 不自动迁移到新表，共享图生命周期代码。新业务不得依赖旧 Runtime。量化模拟执行继续独立于模型，量化插件只有研究计算与冻结纸面监控快照，不能开关账户或下单。
- 当前仅一套 TaskRepository 实现与一套真实 Agent 适配器。接口可扩展，不表示其他数据库/Agent 框架已验证。后续按路线图增强 runtime、control plane、SDK/adapter 和 deployment。
