# H3b-9 · 企业身份、运营与审计（v0.18.0）

[文档首页](../README.md) · [本目录](README.md)

本阶段将外部身份认证与既有 Harness 权限体系结合。业务插件不接触身份供应商或密钥服务。核心仍由 Host 签发租户身份、固定业务版本/工具授权、独立 reviewer/worker，认证与权限检查在受管事务内执行。

## 身份接入

可信 Host 配置固定 HTTPS issuer、唯一 API audience、最多 16 个 Ed25519 公钥 PEM 文件（按 kid 索引，启动时快照读取）。OpenSSL 3 Ed25519 验证（Apache-2.0；复用 v0.17 OpenSSL 依赖，无新 Python 包）。只接受 compact JWS access token，header 精确为 typ=at+jwt、alg=EdDSA、kid；拒绝 ID token、未知 key/算法、重复字段、错误 issuer/audience、未生效/过期 token、超过 15 分钟有效期。aud 必须为配置的单一字符串（非数组），iat/exp/可选 nbf 为整数秒。公钥不是从 token URL 或网络动态获取。所有输入有界，认证失败不泄漏原始 token/异常。标准库+OpenSSL 参考实现，不声称覆盖所有 OIDC/OAuth provider。

在现有部署 JSON（version、plugins、routes、profiles、tenants、principals 保留）新增：

```json
{
  "identity_provider": {
    "issuer": "https://id.example.test",
    "audience": "qh-api",
    "keys": {"key-1": "trust/public.pem"}
  }
}
```

在已有 principal 对象增加 `"external_subject": "user-id-from-provider"`，仅 requester/reviewer/auditor 支持外部绑定；worker 继续使用独立本地 opaque bearer。bootstrap 不为外部 principal 输出本地凭证。Host 可以对已建 principal 执行：

```bash
python -m harness_service bind-identity --db .qh/service/db/harness.sqlite --config deployment.json --tenant demo --actor auditor --subject user-id-from-provider
```

绑定唯一 (issuer,subject) 到 (tenant,actor)，不可重新绑定，旧本地 bearer 失效。token 中自报 tenant、role、groups、grants 全部无效，权限来源仅本地持久 grants。每次操作重新校验签名、时效及吊销；等待租户锁后重新检查过期。主体本身仍受 bootstrap ttl_seconds（最长 30 天）约束，撤销由既有 Host revoke 命令完成；任务中参与者被撤销同样触发原有控制机制。

公钥更新须由 Host 审核配置并停止/重启所有 API/Worker/Host，不能混用信任策略。无在线 discovery/JWKS 刷新、令牌内省、浏览器授权码/PKCE、SSO 重定向、IdP 会话注销、自动续期、实时 IdP 撤权同步；真实供应商联调未完成。外部 access token 只能由已配置可信供应商签发，不要直接使用 ID token。生产前需要外部认证服务及独立安全验收。

## 管理控制台与 API

```bash
python -m harness_service serve --db .qh/service/db/harness.sqlite
```

浏览器打开 http://127.0.0.1:8080/admin，使用已授权 auditor 的 bearer（本地 token 或已获外部 access token）。同源纯 HTML/CSS/JS，无外部资产，无 cookie/localStorage；凭证只暂存在页面内存，清除或关闭即可丢弃，不等于服务器撤销。内置 CSP、no-store；TLS 由可信入口提供，勿公开暴露参考 HTTP server。

| 接口 | 权限/内容 |
|---|---|
| GET /admin | 静态界面，无业务数据 |
| GET /v1/admin/overview | auditor：本租户最多 1000 个身份状态、自己的插件授权及准入状态 |
| GET /v1/admin/audit/0 | auditor：本租户最多 100 个审计事件 |
| GET /v1/admin/audit/{cursor} | 从上次 next_cursor 继续 |
| GET /v1/operations | auditor：原有队列、资源、模型运行统计 |

页面只读；任务审批、取消仍由既有 scoped API 执行。租户创建、凭证绑定/撤销、插件启用/回退等敏感 Host 写操作继续使用 CLI，禁止公开特权运维 API。

## 审计导出

审计分页根据全局递增 sequence，但查询固定身份所属租户；其他租户事件和全局 Host 事件不返回。包括租户范围的 actor、role、action、outcome、task_id、时间和 sequence；不含 token、外部 subject、原始参数、结果、审批 binding 或原始异常。审计属于 tenant auditor 的租户级元数据（不等同于所有任务内容可读）。成功分页读取不追加 audit_page 事件，防止导出自增无限循环；拒绝仍审计，未认证事件属于 Host 范围。

```bash
python -m harness_service audit-export --db .qh/service/db/harness.sqlite --token-file .qh/service/credentials/auditor.token --after 0 --limit 100
```

结果为 JSON 对象 events 与 next_cursor。外部收集器在持久保存成功后推进 cursor，按 sequence 去重；空页意味着已读至本次查询末尾。外部不可篡改存储、保留期限和自动收集器待独立部署验收。不要将导出作为密码或完整任务内容备份。

## 文件密钥引用

Host 模型配置（HARNESS_HTTP_MODEL_CONFIG）可增设 secrets 字典，route 使用 api_key_ref：

```json
{"version":1,"secrets":{"llm-primary":"secrets/model.key"},"routes":{"offline-demo-v1":{"endpoint":"https://model.example.test/v1/chat/completions","model":"example-model","api_key_ref":"llm-primary"}}}
```

路径相对模型配置文件，未知引用或同时指定 api_key_file 拒绝。兼容旧 api_key_file。仅固定路由在 HTTP 传输子进程读取本地密钥文件，API、任务、插件、管理视图不接收密钥值。Host 负责权限和轮换（原子替换文件）；不是 Vault/KMS、动态密钥、自动轮换或秘密沙箱。同 UID 的可信插件仍可能访问其文件权限内的文件，生产部署需独立 OS 隔离。

## schema v6 升级（历史）

> 当前 1.0.0rc2 使用 schema v7，请按 [H4 离线升级指南](../plugins/controlled-actions.md) 执行。下文为 v0.18 历史说明。

1. 停止全部旧 API、Worker、Host 管理进程，确认执行者停止，备份数据库、配置和插件版本。
2. 使用原部署配置和新二进制运行：

```bash
python -m harness_service upgrade --db .qh/service/db/harness.sqlite --confirmed-stopped
```

PostgreSQL 使用原 --postgres-dsn-file、--postgres-schema、--config。返回 storage_version=6，新 bootstrap 无需升级。v1–v5 不可与 v6 混跑，已有任务、审批、配额、插件状态与本地身份不变。离线升级后按需绑定外部身份；旧二进制回退需停止并从备份恢复，不可改 marker。

## 验收边界

合成签名令牌、错误签名/issuer/audience/时间、未绑定主体、撤销、原凭证失效、角色与租户隔离、管理 HTTP、分页与数据库升级。既有离线模型/三业务保持兼容。未开展真实 IdP 登录、外部密钥/审计服务、UI 浏览器 E2E 或生产安全认证。
