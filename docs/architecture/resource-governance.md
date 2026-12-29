# H3b-5 · 通用 Harness 资源治理（v0.14.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](../plugins/controlled-actions.md#6-schema-v7-离线升级)。

目标：在可信 Host 模型内，为任何 Agent/业务插件提供一致的跨租户并行、调度配额和模型路由保护。不改变插件接口、固定任务策略、审批绑定、执行 fencing 或业务风控。不需要真实模型服务、行情或交易账户。

## 1. 升级和兼容性

从 v0.13（schema v3）或历史受管 v1/v2 升级：

1. 停止所有旧 API、Worker、Host 和其他数据库访问进程，确认旧执行进程停止，备份完整数据库。当前 **不支持滚动混跑**；已经运行的旧程序不会因数据库 marker 变化自动终止。
2. 部署新代码，使用原有存储参数（自定义部署还须使用原 `--config`）：
   ```bash
   python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
   # PostgreSQL（仅在原有专用 schema 上操作）
   python -m harness_service upgrade --postgres-dsn-file /secure/harness.dsn --postgres-schema harness --confirmed-stopped
   ```
3. 预期返回 `{"status":"upgraded","storage_version":4}`。检查任务、审批、模型账本、租约记录与配置，启动新程序，确认 `/readyz`。对原有 unleased claim 继续执行原 Host 确认停止后恢复流程；leased claim 保留 generation 与过期恢复规则。升级不自动取消任务、重跑工具或变更任务策略。
4. 新数据库只需 bootstrap。旧二进制重新打开 v4 会拒绝。若回滚，先全部停止，整体恢复升级前同一时点的备份；不允许仅改 marker 或删除新表。

## 2. 并发控制

| 操作 | PG 事务锁协议 |
|---|---|
| 认证请求、任务、审批、模型预约/结算、图 checkpoint、调度 | 共享 schema advisory lock → 解析 token → 租户行 `FOR NO KEY UPDATE` → 重新鉴权 → 原子读写 |
| 全局 claim 上限开启时的新领取 | 上述租户锁 → 全局 admission 单例 `FOR UPDATE` → 查询 claimed 总数 → fence + claim |
| Host 管理、撤权、初始化/DDL、管理恢复 | 同一 schema advisory key 的独占锁，不升级 scoped 锁 |
| SQLite | 仍为 BEGIN IMMEDIATE；遵守单租户 scoped 语义 |

租户来自受管身份而非请求传入的租户字符串。同一个 scoped 事务禁止切换租户，不能嵌套 Host 配置操作。未授权请求不记录 foreign task ID。等待租户锁后重新检查身份有效期，DB 时钟在受管锁后采样。同租户仍保持串行；不同租户的正常操作可并发。没有在热路径执行 schema 检查 DDL。锁与 Worker lease 是不同的概念。外部模型调用在 DB 事务外；已开始的请求不会因为数据库锁释放而被取消。

独占 Host 行为包括正常启动时 schema 检查、撤权和就绪检查；会等待 scoped 事务，不是全局无锁。长事务、热点租户、池/锁超时、审计和聚合仍会影响容量。数据库角色仍在可信 Host 边界内，同一 schema 只允许本协议兼容程序写入；不是数据库 RLS 或 hostile plugin 沙箱。

## 3. 调度 admission

```bash
# 所有租户合计最多 8 个持久 claimed job
python -m harness_service admission --db .qh/service/db/harness.sqlite --max-claimed 8
# 单个租户最多 4 个
python -m harness_service admission --db .qh/service/db/harness.sqlite --tenant demo --max-claimed 4
# 0 = 不限制该范围；两层分别设置
python -m harness_service admission --db .qh/service/db/harness.sqlite --max-claimed 0
```

也支持 PostgreSQL 原 DSN/schema 和自定义 `--config` 参数。范围 0..10000，默认 0。Python 受信部署入口为 `queue.configure_admission(max_claimed, tenant=...)`（省略 tenant 表示全局）。管理命令不开放 HTTP；租户 auditor 的 `/v1/operations` 仅新增自己租户的 `admission.max_claimed`，不会获得全局活跃数、上限或其他租户配置。

- 统计持久 `state='claimed'`，不等于线程数、模型调用数或活跃 task 总数。ready、parked、blocked、done 不占此配额。
- 完成、正常 park、确认停止后 Host 恢复或 fenced 到期回收释放名额；尚未安全恢复的过期 claim、非租约 claim 继续计数，避免超额与无 fencing 接管。
- 限额降低至已领取量以下时只阻止新领取，等待原任务 drain，不杀 Worker。配置重开后仍存在。
- 两层上限均启用时均须满足；无全局上限时不获取全局单例锁。启用全局上限时，跨租户增加 claim 的事务序列化，其他状态转出不静默释放未确认的 claim。
- 无可用容量时 claim 返回 None；Worker 进入原有正常轮询，不自动重放失败/未知模型调用。不是公平队列；不同 Worker/租户的严格公平性和优先级未实现。

## 4. 固定模型路由保护

```bash
python -m harness_service route-guard --db .qh/service/db/harness.sqlite \
  --tenant demo --route offline-demo-v1 --max-calls-per-minute 30 \
  --failure-threshold 3 --cooldown-seconds 60 --max-latency-ms 10000
```

`offline-demo-v1` 是默认离线参考部署 route，自定义部署须使用 profile 的真实固定 route。也支持原 PostgreSQL 参数、`--config`，或 `plane.configure_route_guard(tenant, route, ...)`。一次配置完整替换这一 tenant/route 的限额，省略某个限额即设为 0；cooldown 默认 60 秒。0 关闭对应限额。新 v4 预约即使未配置也记录时间，使后来启用的策略能看到 v4 内最近调用；历史 v1-v3 模型尝试不补造时间或结果。

| 控制 | 语义 |
|---|---|
| 预约速率 | 最近 60 秒同租户/固定 route 的预约数（包括失败、未知及已成功），0..10000；预留前检查，不增加受拒任务预算 |
| 故障熔断 | 最近 cooldown 秒（1..3600）的失败/overrun 结算次数达到阈值（0..10000）则拒绝新预约；事件离开滑动窗口后恢复。不是连续失败计数，也不是半开单探针。 |
| 软完成截止 | 0..600000ms；预约固定该次上限。gateway 通过单调时钟测量调用与响应验证，迟到的成功响应记为 failed、不交付 Agent、保留已报告 token/费用。不会中断底层 transport。 |

速率和熔断查询与调用预算检查、模型预约、执行代次校验在同一租户事务。真实 provider 请求仍通过已有 gateway；模型不能选择替代 route、跳过账本或访问其他租户。失败/未知调用不清零、不自动重试、也不自动换路。此机制**无法保证已发送 HTTP 请求的硬截止或取消**：生产 provider 需另行设置连接/读取/总超时和取消语义。流程里的失败任务遵循原显式重试机制。v4 事件为持久安全账本关联记录，目前不自动清理历史，需监控数据库增长。数据库墙钟稳定是窗口准确性的前提。

## 5. 验收与后续

双后端新增契约测试包括真实 PG 跨租户并行、同租户互斥及 Host 撤权锁，嵌套事务拒绝，跨独立 repository 的持久并发配额、降限 drain、租约到期名额恢复、v3 离线升级、route 速率隔离、滑动熔断、迟到记账与配置变更不重置预算。既有全量测试覆盖审批、fencing、图 checkpoint、两个独立业务、存储断连和旧版升级。

v0.15 新增 [HTTP 传输、本地取消及隔离恢复演练](../deployment/model-transport-recovery.md)。本阶段不宣称已完成生产安全认证、真实模型端到端 SLA、数据库 HA/failover、跨区域、长时间压测或灾备演练。下一阶段优先实际 provider transport 超时/取消、长期故障压力验证和灾备；继续保持 core 与业务插件独立。

### 本轮实测（2026-12-28）

Python 3.12、真实 PostgreSQL 16.2、锁定 Agent 依赖；独立临时测试数据库、专用 schema。命令：

```bash
HARNESS_TEST_POSTGRES_DSN=... python -m unittest discover -s tests -v
python -m quant_harness
python -m examples.capacity_benchmark --tasks 64 --tenants 4 --workers 1 \
  --postgres-dsn-file /secure/test.dsn --postgres-pool-size 4
# 将 --workers 改为 4 再执行，使用专用测试库
```

全量 **237 tests passed**（无 skip），量化冒烟及 Host bootstrap/admission/route-guard/upgrade CLI 冒烟通过。两个版本在同一环境分别运行原基准脚本，64 个任务全部完成、每任务 3 次模型账本尝试、各租户隔离、32 次批准及 32 次拒绝；全局/租户新配额与 route 限制均为默认关闭。新版本仍记录模型预约时间。

| Worker lanes | v0.13 吞吐 (任务/s) | v0.14 吞吐 (任务/s) | v0.13 job p95 (ms) | v0.14 job p95 (ms) |
|---:|---:|---:|---:|---:|
| 1 | 16.396 | 18.339 | 37.696 | 32.744 |
| 4 | 14.877 | 13.620 | 160.829 | 182.237 |

这是一次同环境、小规模离线样本而非统计性能承诺；跨租户事务可并行已由独立锁测试证实，但四 lane 合成吞吐仍较 v0.13 低约 8.4%，p95 上升约 13.3%，尚未通过多 lane 容量提升目标。新 route 事件写入、数据库与解释器并发竞争等均可能影响实测，未单独归因或证明瓶颈比例。下一阶段需按不同租户数、任务规模、provider I/O 时间和数据库资源测量，避免为了吞吐绕开授权/fencing/预算。
