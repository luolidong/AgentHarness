# QuantHarness v1.0.0rc1 — 通用框架候选版本

[文档首页](../README.md) · [本目录](README.md)

本版本把 H0–H4 的研发切片形成可安装、可验收的候选包。核心仍无量化业务依赖；默认不加载 Action adapter、不运行真实交易。**这是 RC1，不是正式 1.0.0，不代表生产就绪。**

## 1. 候选包与安装验收

本项目支持 Python 3.11–3.13，base install 不要求模型或 PostgreSQL SDK；两者仍是可选 extra。CI 保留此前的三个 Python 版本、Agent、PostgreSQL、容器测试，并新增独立 Wheel 发布包验收。Wheel 使用 py3-none-any，不包含数据库、凭证、源码测试缓存或本地构建残留。CI artifact 内有 Wheel 和 release-evidence.json；不是 PyPI 发布、签名制品、正式 GitHub Release 或可自动升级的生产镜像。

源码环境需已经安装 build tools（CI 固定 setuptools 84.2.1 / wheel 0.48.0）。离线验收不从网络安装依赖。

~~~bash
python -m scripts.release_gate --profile package --artifacts-dir reports/rc
~~~

脚本从允许的源码包目录构建干净 Wheel，核对版本、命名、默认依赖、包内路径与 knowledge 资产；创建不继承当前依赖的独立 venv，离线安装 Wheel，执行 pip check、安装后的 SDK knowledge fixture、research-only demo，并通过安装后的 API 独立进程和 CLI Worker 完成一个批准和一个拒绝任务，同时验证默认 Action API 不开放。证据包含 Wheel SHA-256 与包源码摘要。不同构建时间/工具可能生成不同 Wheel 字节；不宣称 bit-for-bit reproducible 或供应链证明。

在可信测试机器下载 CI artifact，核对 SHA-256 后安装：

~~~bash
python -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --no-index --no-deps /path/to/quant_harness-1.0.0rc1-py3-none-any.whl
harness-service --help
harness-sdk --help
harness-service bootstrap --data-dir .qh/service
harness-service serve --db .qh/service/db/harness.sqlite
# 另一个终端使用独立 Worker：
harness-service worker --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/worker.token
~~~

harness-sdk 可为新业务生成 scaffold；RC1 生成的插件依赖 quant-harness>=1.0.0rc1,<2.0。这些命令只启动本地离线参考服务；不会启动真实模型或写入业务系统。依赖与制品完整性仍须由可信 Host 验证；项目许可证待项目所有者决定，不擅自赋予开源许可证。

## 2. 完整候选门槛

准备独立测试 PostgreSQL 16 集群、权限受控 DSN 文件（需创建临时 schema / database）、PG 客户端工具 pg_dump / pg_restore、OpenSSL 和完整可选模型依赖。不要指向任意业务库或依赖真实模型凭证。

~~~bash
# 在已安装 requirements-agent.lock 和 postgres extra 的测试环境内
python -m scripts.release_gate --profile full \
  --postgres-dsn-file /secure/disposable-test.dsn --confirmed-test-cluster \
  --artifacts-dir reports/rc-full
~~~

可传 --build-python /path/to/build/python 使用另一个已安装构建工具的解释器，--pg-bin-dir /path/to/pg/bin 指定客户端工具。artifact 目录必须不存在，以免覆盖已有证据。DSN 文件内容和测试输出不进入 JSON 报告、命令行或仓库。

| 门槛 | 检验 |
|---|---|
| Package | 独立 Wheel 安装及 SDK、API、Worker、离线量化烟测 |
| Full tests | SQLite / 实际 PG、真实 Agent/Graph 依赖、身份授权、审批、签名工具、Action 等；所有 unittest 必须运行，无跳过、失败或未知结果 |
| Cluster | SQLite、PG 各 5×24 任务，两个 API、四个 Worker、三业务；p95 不超过 60 秒、每秒不少于 1 任务 |
| DB restore | SQLite backup、实际 PG dump/restore，各恢复 2 个待审批任务；验证绑定、预算、账本 |
| Action restore | 恢复到外部写入之前的旧 SQLite 快照；独立外部账本一条效果，仅正向查询恢复成功，未确认行保持 uncertain |

完整门槛失败返回非零退出，报告只记录阶段名而不记录原始测试异常。gate_passed 指选择的 profile，只有 full 全部通过时 full_candidate_gate_passed=true；production_ready 始终为 false。package 门槛不能代替 full、正式发布签名、安全审查或生产连接器验收。CI 的 package job 留存 30 天；其它 CI jobs 执行各自测试组合。完整 gate 独立运行并保存证据；本地执行时安装包可留存供验证，不默认上传生产制品。

### RC1 研发环境实测（2026-12-29）

| 项目 | 结果 |
|---|---|
| 完整 gate | 通过，production_ready=false |
| 全量回归 | 312 项通过，0 跳过 |
| SQLite 多进程 | 120/120，17.061 任务/秒，P95 3435.236 ms |
| PostgreSQL 多进程 | 120/120，16.898 任务/秒，P95 3349.518 ms |
| 两后端备份恢复 | 各恢复 2 个待审批任务 |
| 旧 Action 快照隔离 | 2 个非终态隔离、1 次正向对账、1 条保持不确定、1 条外部效果且阻止重派 |
| 独立安装 | 65 个 Wheel 成员、2 个真实本地 HTTP 审批任务、知识 SDK fixture、默认 Action 关闭 |

短时单主机合成离线模型验收，不是生产容量、真实远端模型账单、生产 HA 或长期 SLO。

## 3. Schema 与灾备安全

保持 schema v7。v0.20.0 -> RC1 未引入结构迁移，但仍需停止旧 API、Worker 和 Action dispatcher、备份、测试并统一本次版本部署；v1–v6 必须执行显式 upgrade（参考 [H4](../plugins/controlled-actions.md)）。禁止在未验收的多个版本之间混跑。

恢复带有 Action 策略的旧快照时，旧快照中的 pending、ready 或 dispatching 行，可能在备份之后已经产生外部写入。外部系统和 Harness 数据库是两个独立事务边界。**恢复后不得直接启动 Action Worker 或 API。**

1. 停止并隔离所有原执行器与旧主库；确认恢复的是正确备份、副本已隔离，凭证不被旧进程使用。
2. 在恢复环境启动之前执行下列 Host-only 命令。该命令不加载部署 manifest、业务插件 factory 或 Action adapter，只操作既有 v7 数据库。
3. 所有已存在的 Action policy 被原子禁用；所有非终结 pending/ready/dispatching 行转 uncertain，原 ID、审批、参数、receipt 等字段不覆盖。已终结行保持，旧 claim 不再拥有结算权限。
4. 对 uncertain 的原 action ID 使用 H4 只读 reconciliation；只有查询到正向可验证收据才确认 succeeded。负向、缺失或错误永不自动重派。
5. 备份之后新增但未包含于快照的 action ID 无法由本地恢复自动发现，必须对照外部系统、独立审计/日志和备份时间窗口做全量对账。经 Host 审查与批准之后，方可逐能力启用新提案。**隔离后的旧行，即使 re-enable 也绝不重新 ready。**

~~~bash
# SQLite — 恢复出的数据库
harness-service action-restore-quarantine --db /secure/restored.sqlite \
  --confirmed-stopped --confirmed-restored

# PG — 已隔离的恢复 schema
harness-service action-restore-quarantine --postgres-dsn-file /secure/restored.dsn \
  --postgres-schema harness --confirmed-stopped --confirmed-restored
~~~

不接受 --config，不自动启用任何 policy，不自动发现恢复环境，不自动停止外部执行器。两个确认选项是 Host 对实际隔离及恢复的确认，不是框架对外部环境的证明。命令输出禁用政策数和隔离行数，tenant auditor 可在审计流中看到 action_restore_quarantine，无需提交原始 payload。重新执行不会再次隔离已进入 uncertain 或终态的 Action。外部系统仍需自身幂等与隔离；尤其快照缺失的 ID 被重新提交可能形成新 key，恢复后的全量对账不能省略。

## 4. 生产上线条件（本次尚未验收）

| 条件 | RC1 范围 |
|---|---|
| 安装、API/Worker、插件授权与恢复 | 自动化研发验收 |
| PostgreSQL 单主库、多进程 | 研发短负载和备份恢复 |
| 跨物理主机/数据库主从自动故障转移、网络分区、唯一写主 | 尚未搭建真实生产拓扑 |
| 24 小时以上持续负载、资源曲线、恢复点与恢复时间目标 | 尚无真实长期测试报告 |
| 真实模型、SSO、密钥服务、告警、审计收集和账单 | 无真实组织/服务凭证及验收环境 |
| 独立安全评审、供应链审计、签名 Action bundle、完整 OS/网络隔离 | 未完成；可信 Host 代码不是独立沙箱 |
| 外部 Action 真实幂等、账单/写入对账、业务级补偿 | 仅合成 adapter 验收 |
| 正式版本及发布签名、生产 SLA | 未签发正式 1.0.0 |

后续由部署 Host 提供专用预生产集群、真实但可安全测试的连接器、权限及验收 SLO，执行真实故障转移、24h+ soak 与独立安全评审。不在当前候选包中写死某个业务（含量化交易）。
