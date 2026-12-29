# RC2：通用 Harness 预生产演练

[文档首页](../README.md) · [本目录](README.md)

版本 1.0.0rc2 保持 schema v7、插件契约及默认禁用 Action；不要求修改业务插件。RC1 的发布门槛仍适用，另新增以下独立演练。正式 1.0.0/生产认证尚未发布。

## 1. PostgreSQL 同步主备故障切换（真实单机双实例）

在隔离 Linux 测试机上，以非 root 用户运行；安装匹配版本的 PostgreSQL 16 服务端工具（initdb、postgres、pg_ctl、pg_basebackup）和项目 postgres extra。清除 PG 开头的环境变量，不能指向公司或业务库。

```bash
python -m examples.postgres_failover \
  --pg-bin-dir "$(pg_config --bindir)" --confirmed-isolated-host
```

脚本仅在自己创建的临时目录初始化两个数据库，绑定随机 loopback 端口。临时 trust 认证仅用于专用测试机，不是生产认证方式；不要在有不可信本地用户的主机上运行。没有传入外部 DSN 或已有数据目录的接口。演练完成或异常时停止临时实例并清理目录。端口竞争、缺少二进制或权限不足会失败，不会借用现有数据库。

1. 启动主库、基础备份并启动流复制备用库，等到同步复制状态。
2. 通过固定多 host DSN（target_session_attrs=read-write）和连接池写入 support、quant 跨业务任务；批准一条并保留另一条待审。验证同步提交，等待备用库回放到主库已 flush 的 WAL。
3. 停止旧主库（immediate）且确认停止；旧连接及新连接均不得找到可写主库。
4. 手动提升备用库；同一 PostgresBackend 通过有界只读探测重新连接。不自动重试写事务、模型或外部调用。
5. 验证两条已提交任务、审批绑定、租户配额、route guard、模型和工具账本，并完成审批/拒绝分支。

JSON 输出仅含布尔验证与聚合计数、切换耗时。计时包括停止、无写主探测、提升及连接恢复，不是生产 RTO；仅证明演练中回放完成的已提交合成任务得以保留，不是普遍 RPO=0 承诺。未模拟网络分区、主库进程自动重启、节点级 STONITH、自动选主、跨主机 API/Worker、跨地域故障、复制延迟或 Action 外部副作用。生产必须由数据库 HA 管理系统与部署 Host 保证唯一写主、旧主不可重新接收写入；连接池不承担选主或 fencing。

## 2. 24h 持续负载工具（同一部署）

源码环境须安装完整依赖，预先准备专用测试数据库和 0600 DSN 文件。只在独立测试环境运行；脚本自动生成并清理随机测试 schema，从不删除传入的数据库。测试包含三种可拔插合成业务插件、两个租户、两个 API 和独立 Worker。模型为离线确定性参考实现，不需要真实模型凭证。

```bash
# 推荐在可靠的专用测试机上运行；不要用有 6 小时限制的托管 CI job。
mkdir -p reports/preproduction
python -m examples.cluster_acceptance \
  --postgres-dsn-file /secure/disposable-test.dsn --confirmed-test-cluster \
  --duration-seconds 86400 --round-interval-seconds 60 \
  --rounds 2000 --batch 6 --workers-per-tenant 2 \
  --round-timeout 90 --max-p95-ms 60000 \
  > reports/preproduction/soak-24h.json
```

- rounds 是最大轮次，不是最少轮次；持续时间基于单调时钟，在初始 API 重启及 Worker 启动后开始，每轮完成时检查。轮次上限先耗尽时 duration_met=false，退出非零；不能通过睡眠替代最终任务轮次。
- round_interval_seconds 是两轮开始的最小间隔；负载慢于间隔则不额外等待。间隔内监控子进程退出；每轮继续执行提交、审批/拒绝、终态和隔离验证。
- rounds×batch 不超过 100000；时长最大 172800 秒。长测期间数据和延迟样本累计，不切换数据库或重建部署。运营方监控磁盘、CPU、内存、连接、复制延迟及错误，记录资源曲线和告警；工具本身不采集完整资源曲线。
- 按输出的 workload_elapsed_seconds、duration_met、rounds_completed、completed、p95、各租户账本与 gate_passed 核对，保存退出状态。报告吞吐包含节奏等待，不能直接与饱和压测对比。中断或机器重启后须重新运行，不拼接多个短测冒充连续 24h。
- 短时演练（例如 30 秒）验证持续模式入口，不证明 24h 稳定性。

## 3. 正式 GA 必须另行验收

| 项目 | RC2 范围 |
|---|---|
| 单机 PostgreSQL 同步主备 | 独立真库、手工停主并提升 |
| 连续压测 | 支持 ≥24h；需要实际长测报告 |
| 多节点 HA | 生产拓扑、网络分区、唯一写主、故障切换窗口和恢复旧节点仍待验证 |
| 外部依赖 | 真实测试 IAM、模型、密钥、审计、告警及 Action 幂等 / 对账仍待联调 |
| 安全 | 独立审查、供应链与完整 OS/网络隔离仍待验收 |

参考 [RC1 灾备与隔离](release-candidate.md) 与 [运行验收](production-readiness.md)。数据库切换不等于 Action 恢复隔离；旧备份恢复仍需隔离旧执行器并按 RC1 指南执行 quarantine 与外部全量对账。量化插件与其他业务插件遵循相同通用契约，不连接真实资金。

## 4. 本次研发演练记录（2026-12-29）

隔离单机 Linux 测试环境实测：同步流复制、旧主停止、提升备用库、原连接池恢复连接通过；切换探测耗时约 0.24 秒，两个合成任务完成、审批绑定/额度/路由策略保持，模型账本 4→6 次。独立 PostgreSQL 持续模式实测目标 30 秒、实际 30.31 秒、7 轮、42 个任务、两个租户各 21 个、126 次模型尝试、端到端 p95 约 3247 ms；时长与延迟门槛通过。上述观察值仅对应本次测试拓扑，不是生产 SLO。24h 连续运行没有完成，不能据此签发 GA。
