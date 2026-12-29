# Linux 受限插件执行（RC3 第一步）

[插件开发首页](README.md) · [签名制品](signed-plugins.md)

受限模式是经过代码审查的可信签名插件的额外 OS 防护，不改变业务 Tool、Skill、审批、租户或预算契约。不将它作为运行任意第三方恶意 Python 的安全沙箱。

## 启用

需要非 root Linux、可用的 bubblewrap（/usr/bin/bwrap 或 /bin/bwrap）、libseccomp.so.2、OpenSSL 3 和可用用户/PID/mount/IPC/UTS namespace。测试环境使用 bubblewrap 0.12.0、libseccomp 2.6.0。两者分别为 LGPL-2.1-or-later（含 LGPL-2.0-or-later 文件）与 LGPL-2.1-only（使用系统安装，不重新分发）；无新增 Python 依赖。由 Host 管理依赖安装和系统策略；不要为了启用框架而放宽主机安全配置。

先按 [签名指南](signed-plugins.md) 生成 artifact、descriptor、signature 和公钥，再执行：

```bash
python -m harness_sdk check-signed /secure/artifact.zip /secure/descriptor.json \
  /secure/signature.bin /secure/public.pem --fixture /secure/fixture.json --restricted
```

在可信部署 JSON 中配置（保留 routes、profiles、tenants、principals 等原字段）：

```json
{
  "require_signed_plugins": true,
  "require_restricted_plugins": true,
  "plugins": [{
    "signed_bundle": {
      "archive": "release/artifact.zip",
      "descriptor": "release/descriptor.json",
      "signature": "release/signature.bin",
      "public_key": "trust/public.pem",
      "limits": {"sandbox": "restricted", "wall_seconds": 5, "cpu_seconds": 2, "memory_mb": 256}
    }
  }]
}
```

- `require_restricted_plugins` 要求所有制品显式选择 restricted，且必须启用 signed-only。校验全部注册项后才加载工厂；不允许未签名 Action factory。
- 默认原 `process` 模式兼容旧部署；restricted 不存在自动降级。缺少系统工具、namespace 或 seccomp 初始化失败时拒绝加载/执行。
- restricted-v1 安全配置纳入持久 artifact_hash，原 process 模式的哈希保持不变。将已有 process 插件切换为 restricted **必须发布新业务版本**，同版本不能静默替换执行边界；使用原有 drain/注册/授权流程。无 schema 或存量数据迁移。

## 隔离与限制

| 边界 | 实现 |
|---|---|
| 文件系统 | 独立 mount namespace；只读签名 ZIP、框架 Python 源码、Python 解释器与标准库、系统动态库，只读根目录与 16 MiB 私有 tmpfs；不挂载 Host 项目目录、数据库、凭证、/home、/etc、/run 或 /proc。系统库与标准库目录仍可读，不应存放机密。 |
| 网络 | seccomp 拒绝创建 TCP、UDP、Unix 等 socket/socketpair，也拒绝 io_uring；无继承网络 FD。未创建独立 network namespace。 |
| 进程 | 独立 PID、用户、IPC、UTS namespace，清除 capabilities，禁止 fork/clone 和新 namespace；继承原 CPU、内存、文件大小、FD、wall-clock 上限，关闭环境及额外 FD。 |
| 执行 | 在首次工厂和所有业务回调之前应用隔离，失败关闭；Host 仍执行原始权限、预算、审批及 fencing。 |

这不是完整 syscall allowlist、独立物理机/容器身份、独立 cgroup 配额或内核漏洞防护。系统软件目录、签名发布者、Host 配置与可访问的合法输入仍必须受信。防护不抵御插件通过授权的结果/摘要返回其收到的业务数据；Host 必须最小化输入。真实生产隔离需独立评审，不授权真实外部写入。

## 验证

在有上述前置条件的独立研发 Linux 上运行：

```bash
python -m examples.restricted_plugin_acceptance
```

仅创建临时合成签名插件、文件标记、数据库和凭证。实测 Host 文件不可读写、TCP/Unix socket 创建被拒绝、fork 被拒绝、/proc 不可见、根目录不可写而私有临时目录可写；批准的 Tool 持久记账一次，安全模式同版本降级拒绝。无需网络访问真实服务。普通 CI 运行失败关闭和配置边界回归；真实 namespace 验收须在支持的专用环境单独执行。完整 GA 仍要求生产级独立安全评审。
