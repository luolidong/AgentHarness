# AgentHarness 文档中心

AgentHarness 原名 QuantHarness，历史里程碑、代码模块和学习资料中的旧名称仍指同一个项目。

版本基线：**1.0.0rc2 / schema v7**。项目以可替换业务的企业级 Agent Harness 为目标，量化不是核心依赖。

## 按角色阅读

| 角色 | 建议顺序 |
|---|---|
| 初次使用者 | [快速开始](getting-started/README.md) → [业务案例](examples/README.md) |
| 架构师 / 后端开发 | [架构概览](architecture/README.md) → [执行层](architecture/execution-layer.md) → [控制平面](architecture/control-plane.md) |
| 业务开发者 | [第一个业务插件](plugins/first-plugin.md) → [SDK](plugins/plugin-sdk.md) → [受控 Action](plugins/controlled-actions.md) |
| 运维 / SRE | [部署运维](deployment/README.md) → [运行验收](releases/production-readiness.md) → [预生产演练](releases/preproduction.md) |
| 项目负责人 | [版本与验收](releases/README.md) → [路线图](releases/roadmap.md) |
| 学习 / 面试 | [独立题库](interview/README.md) |

## 文档层次

```text
docs/
  getting-started/  安装、快速体验
  architecture/     核心设计、运行机制、安全不变量
  plugins/          业务能力契约、SDK、签名、Action
  deployment/       API、存储、模型接入、身份、运维
  releases/         版本记录、验收及路线图
  examples/         可替换业务案例
    quant/          历史量化研究和纸面模拟
  interview/        独立学习与面试资料
  archive/          早期开发计划及设计草案
```

## 阅读及维护约定

- README 和各目录 README 是入口；操作步骤、设计细节仅在对应主题页维护。
- 当前版本基线见 [版本与验收](releases/README.md)，旧版 H0–H4 文档保留当时的设计及契约，用历史版本号标识。不得将旧 schema 升级命令当作当前命令。
- 当前 schema v7 升级和恢复分别以 [H4 升级](plugins/controlled-actions.md#6-schema-v7-离线升级) 和 [RC1 恢复隔离](releases/release-candidate.md#3-schema-与灾备安全) 为准。
- 已验证、计划及尚待外部环境验收的能力应分开说明；不把离线成功当作生产认证。
- 原来平铺在 docs/ 的专题已移动到上表对应目录，文件名保持不变；旧链接请从本页的阅读路线进入。面试题文件路径保持不变。
- 新版本变化写入 [版本路线图](releases/roadmap.md) 与相应专题；不再向根 README 堆叠逐阶段日志。

[返回项目首页](../README.md) · [历史开发计划](archive/README.md)
