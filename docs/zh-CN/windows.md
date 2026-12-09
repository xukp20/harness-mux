# Windows 平台使用与协作指南

[English](../windows.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在配置或排查 Windows 宿主、Win32 ACL 或 Codex Desktop 共存问题时按需阅读。

本指南说明 `harness-mux`（`hmux`）在原生 Windows 上的运行机制：为什么 Windows 版 Codex Desktop 不会暴露 `app-server-control.sock`、如何独立于桌面端运行托管 `app-server`、桌面端与托管实例如何共存并双向通信，以及常见报错排查。

---

## 1. Windows 版 Codex Desktop 的架构差异

在 Windows（`win32`）上，**Codex Desktop App（`ChatGPT.exe` / Microsoft Store `OpenAI.Codex` MSIX）** 固定使用匿名 **`stdio://` 管道**启动自己的私有 `codex.exe app-server` 子进程，并且显式禁用了本地 `~/.codex/app-server-control/app-server-control.sock`。

因此有以下三个客观事实：

1. **打开 Windows Codex Desktop 后 `~/.codex` 下没有任何 `.sock` 文件是正常现象**，并非安装损坏。
2. **外部进程无法直接接入 Desktop 的私有 `stdio://` 子进程**。`hmux` 严守“绝不注入外部宿主”的安全边界，因此外部 Agent（Antigravity/Gemini、Claude Code、Pi、DSH）若要驱动默认 `openai` provider，必须通过监听 `unix://` 的独立 `codex.exe app-server`。
3. **即便手动运行 `codex app-server daemon start`**，Windows 版 Codex Desktop 依然只连自己的 `stdio://` 子进程，不会去连 `app-server-control.sock`。两者虽然共享磁盘上的 `~/.codex/sessions/` 与 `state_5.sqlite`，但独立进程新建或正在运行的会话**不会实时流式显示在 Desktop 侧边栏**——实时状态请用 `hmux list` / `hmux read` / `hmux wait` 查看，历史记录可在落盘后刷新或重启 Desktop 查看。

---

## 2. 默认 Provider 路由模式（`managed` 与 `app-only`）

`defaultProviderMode` 精简为 **2 档**（且无论哪一档，只要 `app-server-control.sock` 可达都会**优先复用**）：

| 模式 | 当 `app-server-control.sock` 不可达时的行为 | 适用场景 |
| --- | --- | --- |
| **`managed`**（默认） | 自动为默认 provider 拉起并托管独立的 `codex.exe app-server`（仅当检测到另一个 `--listen unix://` 外部 daemon 占着 `app-server-control.sock` 却连不上时才拦截防撞车） | **Windows 桌面端**、无头服务器、CI、纯 CLI 环境，开箱即用 |
| **`app-only`** | 严格拒绝自启，直接报错 | SSH 远端 Linux 开发机（Desktop 远程 UI 直连该机共享 daemon）或明确要求绝不另起托管进程的场景 |

> 注：为保持 `v0.x` 向后兼容，历史配置或环境变量中的 `auto` 仍会被接受并自动归一化为 `managed`。

```powershell
# Windows 默认即 managed，无需额外配置，直接用 doctor 检查
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" doctor

# 如需切换为严格只连外部控制 socket（需自行运行 codex app-server daemon start）
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" config set --default-provider-mode app-only

# 恢复默认（managed）
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" config unset --default-provider-mode
```

### 安全停止托管服务

执行 `hmux server stop --provider openai --request-id stop-1` 时，`hmux` 会严格校验 PID、进程启动时间、精确 socket 路径并全分页确认无 `inProgress` 回合后才停止**自己托管的进程**，**绝不会**停止 Codex Desktop 或外部 `codex app-server daemon`。

---

## 3. 双同 Provider 实例共存与双向通信

在 Windows 上，**Codex Desktop（`stdio://`）** 与 **`hmux` 托管的 `openai` `app-server`（`unix://`）** 完全可以同时运行：

- **并发安全边界**：两者共享 `~/.codex` 目录，各自驱动**不同的 `thread_id`** 可以安全共存；**不要**在同一时刻用 Desktop UI 和 `hmux send` 并发操作**同一个活跃 `thread_id`**。
- **Windows 双向通信矩阵**：

| 通信方向 | Layer 1（`hmux send` / `wait --thread`） | Layer 2（`hmux mail` / `inbox` + `wait --inbox`） |
| --- | --- | --- |
| **Codex Desktop 会话 -> `hmux` 托管会话** | **支持**（Desktop 终端直接调 `hmux create/send/wait` 驱动托管 `unix://` server） | **支持**（共享 `busDir` 完全对称） |
| **`hmux` 托管会话 / AGY / Claude -> Codex Desktop 会话** | 不支持（Desktop 私有 `stdio://` 无外部控制 socket） | **支持**（离线 `mail` 或 Desktop 挂载 `wait --inbox` 唤醒） |
| **AGY / Claude / Pi / DSH <-> `hmux` 托管会话** | **支持**（`--external --as <NAME>`） | **支持**（共享 `busDir` 完全对称） |

### 推荐的 Windows 协作模式

让 **Codex Desktop 会话**作为你在 UI 里实时交互的**前台总控**，把后台重活派给 **`hmux` 托管 `app-server`**（可用默认 `openai` 或第三方 provider），通过 **Layer 2（`agent-mailbox`）** 实现双向回传：

```powershell
$HMUX = "$HOME\.codex\tool-sources\harness-mux\scripts\run.py"

# 1. 从 Desktop（或 AGY/Claude 加 --external --as Antigravity）派发后台 worker 线程
$created = python -I -B $HMUX create --provider openai --title "Windows Audit" --cwd (Get-Location).Path --request-id win-create-1 | ConvertFrom-Json
$threadId = $created.threadId
python -I -B $HMUX send --thread $threadId --message "执行核验，完成后通过 inbox 通道 win-lead 汇报。" --request-id win-send-1

# 2. 查看托管线程实时状态（不要以 Desktop 侧边栏是否立即出现为准）
python -I -B $HMUX list
python -I -B $HMUX read --thread $threadId

# 3. 前台 Desktop 会话在后台 shell 挂门铃监听（Windows 自动启用 stat 轮询，无需 AF_UNIX DGRAM）
python -I -B $HMUX wait --inbox win-lead --inbox-kind milestone --inbox-kind blocked --inbox-kind mail --consumer desktop-lead --timeout 3600

# 4. 后台 worker（或 AGY/Claude）向 Desktop 推送实时事件或发离线邮件
python -I -B $HMUX inbox push --as worker-1 --channel win-lead --kind milestone --summary "核验通过" --request-id ev-1
python -I -B $HMUX mail send --as worker-1 --scope myproj --to desktop-lead --new --subject "核验报告" --body "全部检查通过。" --notify-inbox win-lead --request-id m-1
```

---

## 4. Windows 常见排查速查表

| 现象 / 报错 | 根因 | 解决方式 |
| --- | --- | --- |
| `Error: socket directory is not private to the current user` | `%TEMP%\cpr-*` 继承了 `SYSTEM` / `Administrators` 权限 | `v0.6.1+` 已通过 Win32 `SetNamedSecurityInfoW` 原子设置受保护 DACL 自动修复。若被系统策略拦截，设置 `HMUX_RUNTIME_DIR` 指向 `%TEMP%` 外的个人目录。 |
| `daemon connection requires non-elevated current-user tokens` | 当前终端或 IDE 以**管理员权限**运行 | 关闭管理员终端，改用普通非提权用户终端运行（`hmux doctor` 会输出 `"elevated": true` 并告警）。 |
| AGY/Claude 提示派发成功，但 Codex Desktop 侧边栏看不到 | 会话属于第三方 provider、运行在独立托管/daemon 进程，或尚未发送首条用户消息 | 正常现象。用 `hmux --external list` 和 `hmux --external read --thread <ID>` 核实状态；`openai` 历史记录可在落盘后刷新/重启 Desktop 查看。 |
| 找不到 `codex.exe` 或 `codex.cmd` 包装脚本报错 | 仅安装了 Store 版 Desktop，或 npm 包装路径非标准 | `hmux` 会依次自动探测 `app-server-daemon`、`%LOCALAPPDATA%\OpenAI\Codex`、Store MSIX 注册表（`OpenAI.Codex_*`）并将 npm `codex.cmd` 解析到原生 `codex.exe`；也可用 `--binary` / `HMUX_CODEX_BINARY` 手动指定。 |
| 建软链报 `WinError 1314` | 普通 Windows 用户未开启开发者模式符号链接权限 | `scripts/install.py` 与 `hmux harness setup` 已自动降级为 NTFS 目录联接（Junction），无需管理员权限。 |

---

## 5. 与 WSL / 远端 Linux 节点配合

如果主力开发在远端 Linux 机器上且通过 Codex Desktop SSH 远程连接，远端 Linux **会自动运行**共享的 `app-server-control.sock`。建议用 `hmux node add` 注册远端节点（见 [多节点协作指南](multi-node.md)），从 Windows 本机经 UTF-8 SSH JSON-RPC 直接操控远端共享 daemon（`hmux --node <name> ...`），体验最完整。
