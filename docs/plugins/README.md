# 插件开发

[文档首页](../README.md) · [快速开始](../getting-started/README.md) · [架构](../architecture/README.md)

## 能力如何组织

| 类型 | 用途 | 示例 |
|---|---|---|
| Plugin | 可安装、可独立发布的业务能力集合 | 工单、量化、知识目录 |
| Skill | 版本化的任务方法和说明，可文件化 | 工单分析步骤 |
| Tool | 类型化参数、结果与摘要的有限只读能力 | 查询冻结工单快照 |
| Subagent | 专业角色及定性分析 | 工单分类建议 |
| Action | 独立审批且持久化派发的受控外部写入 | 已批准的工单标签 |
| Provider / Adapter | Host 配置的模型或执行实现，不随业务能力隐式加载 | Structured Agent、Deep Agents |

建议不同业务以 **Plugin** 为发布边界；Skill、Tool、Subagent 作为内部能力，外部写入则使用独立 Action。模型路由、租户权限和资源预算由可信 Host 控制。禁止在 Runtime 写业务 ID 分支。

[从零开发第一个业务插件（可运行示例）](first-plugin.md)

## 开发流程

1. 使用 SDK scaffold 创建包、manifest 和 SKILL.md。
2. 定义业务上下文校验、只读工具、最小摘要及合成 fixture。
3. 执行契约测试，检查审批、参数、预算与拒绝流程。
4. 发布明确版本；Host 安装、注册、分租户授权及固定 profile。
5. 如需签名制品，按可信发布者和 Linux 子进程执行规范操作。
6. 外部写入必须另定义 ActionSpec 和可信 adapter；未知结果保持 uncertain，不自动重派。

## 开发文档

- [Plugin SDK：脚手架、Manifest、契约测试、版本生命周期](plugin-sdk.md)
- [签名制品、独立进程执行及版本回退](signed-plugins.md)
- [Linux 受限执行（RC3）](restricted-execution.md)
- [受控 Action：审批、Outbox、对账、补偿、schema v7 升级](controlled-actions.md)
- [部署清单和业务独立装载](../deployment/service-platform.md)
- [三类参考业务](../examples/README.md)

可信签名与子进程限制不是任意不可信 Python 的安全沙箱。Action 目前默认禁用，签名 Action 制品和真实外部连接器仍需验收。
