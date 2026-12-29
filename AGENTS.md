# 通用 Harness 工程协作约束

- 通用内核不导入业务或 LLM SDK；SDK 只在可选 adapter 内。业务通过显式版本化 PluginSpec 注册，禁止在 Runtime 内添加业务分支。
- 新企业应用在 ControlPlane 受管模式内使用认证、租户和任务范围授权；不得将 H0 可信模式作为不可信客户端 API。审批角色和执行角色必须独立，撤权检查与工具记账处于同一事务。
- H2 任务固定执行器、模型路由与预算；每次模型调用先持久化预留、再调用、再记账，不能通过 H1 claim 绕过。未报告实际 token 的调用不得记作零成本已验证；禁止自动隐式模型摘要或其他绕过账本的调用。
- H3 API/Worker 只能使用 Host 注册的配置与固定策略；任务提交、审批和入队必须原子；不使用未经 fencing 的自动 claim 抢占，非租约/原生图任务恢复前确认旧 Worker 停止；不公开运维/凭证签发端点。
- H3b 存储后端必须在同一事务保留 H1/H2/H3 安全不变量；PostgreSQL 专用 schema 仅由遵守同一事务锁协议的受信进程操作；不暴露 DSN、不得假定数据库事务锁等于 Worker fencing。
- H3b-3 仅 Structured Agent 与 deep-agents-relational 可选择租约（后者必须启用），所有 worker task 操作及模型尝试必须同事务校验 task ID、claim、generation 和 DB deadline；schema v1/v2->v3 需停旧进程并确认后显式升级；图 checkpoint/pending writes 必须同事务校验 fence、任务与固定 adapter；禁止对未 fencing 的 checkpoint 自动接管或自动重放不确定的审批/工具结果。
- H3b-4 运行指标只允许 auditor 读取本租户聚合；Host 日志只允许固定字段/枚举与系统生成 ID，不含 payload/凭证/原始异常；Worker 并发仅为本进程上限，不替代持久租户配额或 fencing。存储结果不确定时不自动重放事务、模型或结算；使用有界退避后按正常 scheduler 获取任务。
- H3b-5 schema v4 需停旧进程后显式升级；PG 先取共享 schema advisory lock，再按认证租户行锁，Host 只取独占 schema 锁；禁止 scoped 事务切换租户、嵌套 Host 写入、热路径 DDL。领取限额同事务持久检查，全局上限启用时再取 singleton 行锁；预约限流与熔断按租户/固定 route，不重放、不改写已 pin 任务策略；软截止不等于中断模型传输。
- H3b-6 网络 Provider 只允许 Host 固定 endpoint/model/route；不把密钥、原始异常、提示或响应写入传输日志或 CLI argv；禁用重定向与隐式重试；进程级本地总截止/租约失效取消不保证上游已开始请求停止。恢复只在独立测试部署中验证，生产恢复前必须停止旧进程并隔离旧数据库和执行者。
- 业务插件使用统一 Tool/Skill/Task、权限审批与审计；必须有契约和非量化案例测试。Agent Tool 仅支持可信 Host 注册的有限只读能力；外部写入只能通过 H4 独立 Action 通道。
- 量化案例继续遵守双平面边界：quant 不导入 harness 或 LLM；模型不能直接访问交易凭据、真实订单接口或修改硬风控。
- 默认离线研究/模拟环境；不自动连接真实资金。
- 新行为先测试；执行 `python -m unittest discover -s tests -v` 和 `python -m quant_harness`。
- 行情与实验必须可追溯；不得使用未来数据。真实数据和凭据不得提交到仓库。
- 未验证的能力明确标注为规划；不得把回测/模拟表述成盈利保证。
- 有外部依赖时记录依赖版本、许可证及变更理由。
- 变更涉及策略发布、数据访问或权限边界时，补充安全测试与设计文档；不得放宽风控以使测试通过。

- H3b-7 schema v5 离线升级；插件版本状态由 Host 独占 schema 锁持久配置，新任务在同一 scoped 事务检查 enabled；draining 不阻断既有任务，disabled 不允许未完成任务，同版本 manifest 不得更改。仅可信已安装 Python，manifest hash 不等于代码签名或沙箱。

- H3b-8 签名模式只允许经 Host 信任的 Ed25519 公钥和有界纯 Python ZIP，签名及摘要校验先于工厂；签名描述符摘要进入任务 manifest hash，不能同版本替换工厂或制品。所有业务回调均在限额 Linux 子进程，禁止隐式降级到进程内。进程资源限制不是文件/网络/UID 沙箱；不运行不可信制品。Host 版本准入回退必须同一独占事务，既有任务和授权不迁移。

- H3b-9 schema v6 离线升级。外部访问令牌仅以 Host 固定 issuer/audience/Ed25519 公钥和本地持久 subject 绑定认证；不得信任 token role/tenant/grants，禁止外部 worker 绑定与公开签发/Host 管理写接口。撤权、身份到期与 scoped 操作同事务校验。管理视图和审计仅 tenant auditor 可读；不暴露 subject、凭证、密钥、原始数据。命名密钥仅可信 Host route 文件引用；不等于恶意插件沙箱。

- H3b-10 运行验收只允许独立临时 SQLite 或显式确认的 PostgreSQL 测试集群随机 schema；禁止对业务数据库注入故障。监控仅本租户 auditor、固定枚举标签和聚合值；不把未知用量当作已核实零费用、不伪造 histogram 或生产 SLO。API/Worker 进程故障接管不等于数据库 HA 或跨主机验收。


- H4 schema v7 停旧进程显式离线升级；默认 Action 不启用。Action policy 精确版本且持久不可变、独立 requester/reviewer/worker，全部风险级别须审批。事务 outbox 先持久领取再调用；租约过期/不确定外部结果绝不重新 ready，禁止 adapter 隐式重试；Host 停旧执行器后只读查原 key 正向收据，未知不解封。补偿独立审批、复制原参数、绑定 parent，不允许自动回滚或真实交易。Action factory 仅可信 Host，签名专用部署拒绝未签名 Action；不宣称 exactly-once 或远端强制取消。恢复旧备份前隔离旧执行器，Action 保持禁用并先完成外部对账。

- RC1 保留 schema v7，不混淆候选包与正式生产认证。任何从旧备份恢复的 Action 部署必须在所有旧执行器和旧主库隔离、恢复环境未启动时，用 Host-only action-restore-quarantine 原子禁用已有政策并将旧非终态置 uncertain（不加载业务 factory 和 adapter）；正向收据仅确认原 key，未知永不重派。快照缺失的外部 key 无法自动回收，重新启用前必须全量独立对账。发布门槛必须真实构建并在独立环境安装，完整 gate 禁止跳过测试；报告只含脱敏证据，不宣称生产就绪。

- RC2 演练仅允许自行新建的两个 loopback PG 实例，不接受已有数据目录/DSN；确认旧主真正停止才允许手动提升；仅对只读健康探测重试，不重放写事务。单机同步复制不构成生产 HA 证明。连续验收使用同一部署、单调时钟与真实任务轮次，时长不足或子进程退出不得判为通过；短测不得宣称 24h 通过。

- 文档按用途维护：根 README 仅保留产品定位、快速入口、架构概览和版本边界；专题分别进入 docs/architecture、plugins、deployment、releases、examples。历史开发计划进入 archive，面试学习独立保留在 interview。新增或移动文档更新 docs/README 和对应目录索引，验证仓库内相对链接；版本变更同步版本入口、路线图与当前 schema 提示，不在 README 重复各阶段开发日志。

- RC3 第一步：restricted 签名插件仅非 root Linux Host，bubblewrap + libseccomp 先于所有制品回调启用；不挂载部署数据或凭证、禁止新 socket 与派生进程、禁止隐式回退。require_restricted_plugins 必须同时要求 signed-only 且在任何工厂之前验证全部注册项；restricted-v1 进入持久 artifact_hash，同版本禁止模式替换。仍仅可信发布者，不宣称任意不可信代码安全或完整 OS 沙箱。
