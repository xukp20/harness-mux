# 更新日志

[English](CHANGELOG.md) | **简体中文**

[Harness Mux](https://github.com/xukp20/harness-mux)（原名 `codex-provider-runtime`）的版本变更记录。

## [0.7.0] - 2026-12-07

### 新功能
- 新增 `defaultProviderMode` 配置项（`app-only` / `auto` / `managed`），支持 `hmux config set/unset --default-provider-mode` 与 `HMUX_DEFAULT_PROVIDER_MODE`（兼容 `CPR_DEFAULT_PROVIDER_MODE`）：默认保持 `app-only` 零破坏兼容，`auto` 模式在确认本机无外部 Codex App 进程时自动为默认 provider 启动托管服务，`managed` 模式显式允许在无控制 socket 的桌面 App 旁独立拉起托管服务。
- 已有线程改为按实际加载归属选路（`Runtime.endpoint_for_thread`），并让 `wait_multi` 按 `(provider, socket)` 分组：即使 Codex App 中途恢复上线，正在托管服务上运行的线程仍精准路由回托管实例，避免 `steer` 追问或读历史错路。
- `hmux server stop` 支持在严格身份校验与全分页 `thread/loaded/list` 活跃任务检查通过后，安全停止本工具托管的默认 provider 服务，同时保持双重锁死保护绝不误停外部 Codex App。
- `hmux doctor` 新增 `defaultProvider`、`configuredDefaultProvider`、`defaultProviderMode` 字段与同 provider 双进程并存告警。
- 新增对标上下双语规范的 `.github/RELEASE_TEMPLATE.md`、`CHANGELOG.zh-CN.md` 以及全套 `docs/zh-CN/` 中文对照文档。

## [0.6.1] - 2026-12-07

### 修复
- 将 Windows 上原有的 `icacls /inheritance:r /grant:r` 替换为 Win32 `SetNamedSecurityInfoW` 原子受保护 DACL（及 Owner）写入（`D:P(A;OICI;FA;;;<sid>)`），并按原生 Codex 校验谓词逐字段复验（单一普通 Allow ACE、`OI|CI`、`FILE_ALL_ACCESS`、拒绝 junction/reparse point），升级后自动原位修复已有 `cpr-*` 运行目录残留的显式 `NT AUTHORITY\SYSTEM` / `BUILTIN\Administrators` 权限，无需用户手动操作。
- 自动收紧 POSIX 上过宽或不可写的旧运行目录至 `0700`，统一本地与远端 SSH `hmux doctor` 诊断并输出 `runtimeDirectorySecurity`（遇到坏目录或缺失 `codex` 二进制时不崩溃），且让 `node doctor` 的 `ping` 与总线探测不再依赖托管 socket 目录。
- 修复 macOS/BSD 共享总线锁死锁（`flock` 与 `fcntl(F_SETLK)` 共用内核锁表，现改为仅 Linux 叠加双锁）。
- Windows `discover_binary()` 接入 `--home` 并穿透 npm `codex.cmd` 包装脚本定位官方 `vendor/*/bin/codex.exe`；读状态与 inbox 文件启用 `FILE_SHARE_DELETE`，替换改用 Win32 `FileRenameInfoEx` POSIX 语义原子替换；后台持续排空 `app-server proxy` 的 `stderr` 防止管道阻塞；修复 Windows 跨盘符 skill 软链与 PowerShell junction 创建、修复 `state.locked()` 连续双取消漏锁、保持 `trim_before(..., dry_run=True)` 零建锁文件，并在 `node doctor --bus` 中验证真实跨机持锁互斥。
- 新增 `ubuntu-latest` / `macos-latest` / `windows-latest` 三平台 GitHub Actions CI，并在发布工作流中作为 Release 打包上传的前置门禁。

## [0.6.0] - 2026-12-07

- 正式更名为 `harness-mux`，以 `hmux` 作为主 CLI，并在整个 `v0.x` 保留 `cpr` 入口与旧配置/环境变量兼容；原生 Codex 子代理模板独立拆至 [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)。
- 实现沙盒安全的第 2 层总线隔离（仅 `busDir` 可写即可收发消息，支持 `hmux gc --bus-only`）。
- 支持接收端在 `presence` 中声明 doorbell 唤醒通道，兼容旧版 Unix 数据报发送端与文件轮询自动兜底。
- 正式接入 DSH 与 Pi，提供便携安装目标与只读 `hmux harness list` / `doctor` 以及预览优先、带备份与 `--revert` 的 `hmux harness setup`。
- 基于 `v0.4.2` 的托管服务隔离与提交落盘加固，保持跨 PID 命名空间的旧监听兼容与 epoch 租约隔离。

## [0.5.0] - 2026-12-07

- 将包名、安装目录与主 CLI 更名为 `harness-mux`、`tool-sources/harness-mux` 与 `hmux`，保留 `cpr` 兼容与旧节点 SSH 自动回退。
- 新用户默认使用中立状态目录，老用户原位复用既有 `~/.codex/provider-runtime`，双目录同时有数据时显式报错拒绝猜测。
- 将 `codex-delegation` 拆分为独立技能，Codex 安装精简为 `agent-mailbox` 与 `codex-provider-tasks`。

## [0.4.2] - 2026-12-07

### 修复
- 按 `CODEX_HOME` 与 `stateDir` 隔离托管 Codex 服务，同时按共享 bus 保留 inbox doorbell 互通。
- 保留 GC 锁、拒绝非法保留天数，并支持截断 JSONL 日志行后的邮件/收件箱追加恢复。

## [0.4.1] - 2026-12-04

- 优化 `wait --as` 交互体验，补充 GitHub Release 离线包安装命令。

## [0.4.0] - 2026-12-03

- 新增零守护进程 SSH 多节点 RPC、跨操作系统互操作、共享总线与发布资产打包流水线。

## [0.3.1] - 2026-11-30

- 新增持久化中立 `stateDir` 配置与安装器 `--state-dir` 参数。

## [0.3.0] - 2026-11-26

- 新增对称离线邮件（`mail`）、状态垃圾回收（`gc`）、`agent-mailbox` 技能与中英双语 README。

## [0.2.0] - 2026-11-18

- 新增多目标 `wait`、语义标记唤醒（`--wake-on-marker`）与结构化 inbox 通道。

## [0.1.0] - 2026-11-07

- 首次发布，提供统一的本地 Codex 多 provider 运行时隔离与任务通信能力。
