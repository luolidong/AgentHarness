# 部署与运维

[文档首页](../README.md) · [快速开始](../getting-started/README.md) · [版本与验收](../releases/README.md)

当前参考部署使用可信 Host、短期身份凭证、配置化插件、独立 API / Worker。生产使用仍需完成 GA 门槛。

## 部署顺序

1. [服务平台](service-platform.md)：本机、Docker Compose、部署清单及 JSON HTTP API。
2. [持久化部署](postgres-storage.md)：SQLite / PostgreSQL、DSN 文件、schema、首次初始化。
3. [企业身份和管理](enterprise-management.md)：静态公钥 access token、身份映射、审计导出与文件密钥引用。
4. [模型传输](model-transport-recovery.md)：固定路由、网络超时、取消边界与恢复演练。
5. [运行与可观测性](operations.md)：并发、探针、脱敏日志、租户指标、历史容量基准。
6. [运行验收](../releases/production-readiness.md) 和 [RC2 预生产门槛](../releases/preproduction.md)：多进程验收、主备手动提升、持续压测。

## 运维安全

- 旧 v1–v6 受管库：先停止全部旧 API、Worker、Action dispatcher 与管理写进程，备份，再按 [schema v7 升级](../plugins/controlled-actions.md#6-schema-v7-离线升级) 操作；禁止新旧版本滚动混跑。
- 旧快照恢复：[Action 恢复隔离](../releases/release-candidate.md#3-schema-与灾备安全) 是恢复带 Action 库的前置条件。旧执行器与旧主库必须隔离；未知副作用不能重派。
- 日常治理：[模型预算与路由保护](../architecture/resource-governance.md)、[租约 fencing](../architecture/worker-leases.md)。不要在日志、模型输入或 Git 中暴露凭证。
- 当前单机 PostgreSQL 手动提升演练不是跨主机自动 HA；生产唯一写主和外部对账由实际部署方保证。
