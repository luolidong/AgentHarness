# H3b-8 · 签名制品与受限独立进程（v0.17.0）

[文档首页](../README.md) · [本目录](README.md)

> **版本说明：** 当前候选版本为 1.0.0rc2，受管 schema v7。本文保留相应里程碑的设计、契约与操作细节；旧 schema 升级命令仅供历史参考。升级已有 v1–v6 数据库请统一遵循 [schema v7 离线升级指南](controlled-actions.md#6-schema-v7-离线升级)。

后续 RC3 增加可选 [Linux 受限执行](restricted-execution.md)，本文原 process 模式保持兼容。

本阶段给通用 Harness 的 Plugin SDK 增加可验证交付和独立进程执行，不在核心增加任何领域分支。Plugin 仍是业务发布单元，Skill、Tool、Subagent 仍是能力描述。原有受管审批、工具预算、模型预算与任务持久化不变。

## 信任模型与依赖

- 只有可信发布者和经过代码审查的制品可运行。可信 Host 配置公钥、制品路径、资源上限、业务版本及权限。签名验证不是软件安全审计，也不是对插件副作用的证明。
- Linux 参考实现，Python 3.11+ 标准库、OpenSSL 3 的 Ed25519 CLI（Apache-2.0，测试环境 OpenSSL 3.5.10；无新增 Python 依赖）。Mac/Windows 签名执行请使用 Linux 环境。旧进程内模式跨平台保持原行为。
- 使用离线私钥签名，部署只需要公钥。文件路径、信任根和配置必须由运维保护；严禁将私钥提交到仓库或放入 Worker。默认本地 Docker 镜像是未签名参考部署，签名部署需要 Linux 镜像安装 OpenSSL 3（未单独验证签名容器部署）；不自动下载工具或制品。
- 不提供自动发现、在线市场、证书链、透明日志、签名撤销服务、在线密钥轮换或第三方依赖供应链扫描。

## 开发、打包、签名与验收

先安装 v0.17 框架，在受信 Linux 开发环境：

```bash
python -m harness_sdk scaffold /tmp/qh-inventory --plugin-id inventory
# 开发者完善代码并更新 manifest / fixture；以下是演示密钥，不用于生产。
umask 077
openssl genpkey -algorithm ED25519 -out /tmp/qh-inventory/publisher.pem
openssl pkey -in /tmp/qh-inventory/publisher.pem -pubout -out /tmp/qh-inventory/public.pem
python -m harness_sdk pack /tmp/qh-inventory/inventory_plugin /tmp/qh-inventory/manifest.json /tmp/qh-inventory/artifact.zip
python -m harness_sdk sign /tmp/qh-inventory/artifact.zip /tmp/qh-inventory/manifest.json /tmp/qh-inventory/publisher.pem /tmp/qh-inventory/descriptor.json /tmp/qh-inventory/signature.bin
python -m harness_sdk check-signed /tmp/qh-inventory/artifact.zip /tmp/qh-inventory/descriptor.json /tmp/qh-inventory/signature.bin /tmp/qh-inventory/public.pem --fixture /tmp/qh-inventory/fixture.json
```

pack 仅支持独立 `<plugin_id>_plugin` 包，允许 .py/.md/.json，拒绝符号链接、路径穿越、重复/加密/超限 ZIP 条目；最多 256 个文件、8 MiB ZIP、16 MiB 解压数据。输出路径不覆盖已有文件。无需提取到 Host 文件系统，子进程从已校验 ZIP 加载。签名格式为原始 64 字节 Ed25519；descriptor 包含 version=1、artifact_sha256 和 API manifest。OpenSSL 验证描述符原始字节，通过后才解析、比对制品和调用工厂。所有执行使用验证时的字节快照，不重新读取原 ZIP；Host 进程不会 import 制品代码。

描述符摘要（包含制品 SHA、工厂引用、插件契约）作为额外 artifact_hash 纳入 PluginSpec.manifest_hash，既有无签名插件的哈希不变。相同版本重新签名但修改 ZIP、工厂引用或元数据将改变 pin，必须发布新版本。相同内容可由重新授权的公钥签名；公钥信任由 Host 配置独立管理。

## 部署

在现有部署 JSON 中替换 plugins 项，配置与相对路径由 Host 管理：

```json
{
  "require_signed_plugins": true,
  "plugins": [
    {
      "signed_bundle": {
        "archive": "release/artifact.zip",
        "descriptor": "release/descriptor.json",
        "signature": "release/signature.bin",
        "public_key": "trust/public.pem",
        "limits": {"wall_seconds": 5, "cpu_seconds": 2, "memory_mb": 256}
      }
    }
  ]
}
```

这是部署 JSON 的片段，须保留原 version/routes/profiles/tenants/principals 字段，权限中声明 inventory@1.0.0 和 inventory_inspect 等能力。如为已存在的同版本进程内插件，切换到签名模式须新增版本，不能覆盖旧 pin。严格模式拒绝所有旧式 factory 与 manifest 项，不能自动降级。默认 false，支持可信遗留部署。所有部署进程需要一致配置和公钥；删除旧版本制品前应排空任务。

## 执行边界与故障行为

每次 factory describe、context validate/summary、tool handler、tool summary 使用新 Linux 进程。仅传入操作所需 JSON 和固定 manifest；不传数据库连接/凭证或模型 SDK。进程使用 -I -S -B、最小环境、私有临时工作目录、关闭不必要的 FD、无 plugin 日志继承。默认墙钟 5 秒（1–30）、CPU 2 秒（1–10）、虚拟地址空间 256 MiB（64–1024）、文件大小与协议有界、FD 64、不生成 core dump。异常、无效结果、超时或进程退出均失败；不会将原始错误及输出打印到 Host 日志。超时杀死该进程组并等待回收。调用仍由原受管审批及账本包裹，失败按一次调用记账，重复同一调用不会实际重试。同步工具执行仍占用既有事务，配置超时应小于租约及部署负载预算。限制为每进程，不是所有调用的全局 CPU、内存或磁盘配额。

**重要限制：不是恶意代码沙箱。** 同 UID 的签名代码仍可能读取可访问文件、访问网络、创建进程或绕过普通进程组；资源限制不等于 cgroup/独立 UID/完整文件系统与网络隔离。当前只允许运行审核过的可信只读代码。不要使用未审核签名插件、真实凭据或第三方不可信代码。生产环境必须另行实现并验证 OS/容器/微虚拟机隔离、资源计量与网络策略。代码签名不能防止发布者自己签署恶意代码。

## 版本回退

Host 同时注册旧版本与新版本，配置适当的权限，确保目标状态为 draining 或 disabled，当前版本为 enabled。以可信 CLI 执行：

```bash
python -m harness_service plugin-rollback --db .qh/service/db/harness.sqlite --config deployment.json --plugin-id inventory --from-version 2.0.0 --to-version 1.0.0
```

两状态在同一 Host 独占事务变更，当前改为 draining、目标改为 enabled，并写入全局审计。只是**准入切换**：新任务仍须明确指定目标版本且已获授权；旧任务、审批、结果和账本仍固定原版本；不自动取消/迁移既有任务，也不自动回滚数据库结构或业务数据。等待排空之后才能 disabled。当前支持显式版本切换，不推断版本优先级。SQLite 和 PostgreSQL 契约测试覆盖原子状态、任务 pin、拒绝 scoped Host 写入。

schema 保持 v5（旧 v1–v4 仍按 SDK 指南离线升级）；升级新二进制前停止/排空旧进程并备份配置、数据库及制品，不混跑不一致的 Host 信任策略。回退新二进制前确认无其无法识别的签名任务；不要更改任务摘要或强改 marker。
