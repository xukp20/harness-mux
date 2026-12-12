# 按需 SSH 反向隧道指南（`hmux tunnel`）

[English](../tunnel.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在搭建或排查按需反向 SSH 隧道时按需阅读。

`hmux tunnel` 提供**按需拉起、仅绑定回环地址（loopback-only）的 OpenSSH `-R` 反向隧道管理**，让位于 NAT 后的 Windows、macOS 或 Linux 工作站经由跳板机（bridge）安全接入跨节点协作，全程不部署常驻公网中继守护进程，也不安装系统自启动服务。

## 设计原则与安全模型

1. **零常驻中继服务**：每条隧道都是标准 OpenSSH 客户端（`ssh -NT -R 127.0.0.1:<remote_port>:127.0.0.1:<local_port> <bridge>`），用时 `tunnel up`，用完 `tunnel down`。
2. **默认安全 + 给出具体修复指引 + 保留用户显式绕过开关**：
   - **默认尊重用户的 `~/.ssh/config`**：不强制覆盖你自定义的 `ProxyJump`、`IdentityFile` 与别名；若检测到继承的端口转发会发出告警；需要彻底隔绝用户配置时可显式加 `--isolated-ssh-config`（使用最小独立 `-F` 配置，绝不使用会连带清除命令行 `-R` 的 `ClearAllForwardings=yes`）。
   - **启动前策略探测 + 启动后 IPv4/IPv6 全端口复核**：启动前尝试通过桥接端 `sshd -T` 检查 `GatewayPorts` 与 `AllowTcpForwarding`。若确认 `GatewayPorts yes`，默认拦截并给出修复命令；若桥接账号为非 root 导致无法读取 `sshd -T`，则告警放行并在隧道建立后跨 IPv4/IPv6 核验监听地址（Linux `ss → netstat → /proc/net/tcp + /proc/net/tcp6`、macOS 合并 `lsof + netstat -anv -p tcp`、Windows PowerShell `Get-NetTCPConnection → netstat -ano`）。自定义拓扑可通过 `--allow-non-loopback` 或 `--skip-bridge-checks` 显式覆盖。
   - **正向 SSH 选项白名单**：`--ssh-option` 默认仅放行安全传输项（`ServerAliveInterval`、`ConnectTimeout`、`IdentityFile` 等），如需传递特殊选项可显式加 `--unsafe-ssh-options`。
3. **两条方向严格隔离的 SSH 密钥**：
   - **方向 1（`local -> bridge`）**：用于建立 `-R` 隧道的常规公钥，允许端口转发（可选 `permitlisten="127.0.0.1:<PORT>"`）。
   - **方向 2（`bridge/peer -> local`）**：对端回连本机时使用，自动附带 `restrict,pty,from="127.0.0.1,::1,::ffff:127.0.0.1"`。
4. **独立临时注册表**：`--register-as <name>` 仅写入桥接端 `<stateDir>/tunnels/registered-nodes.json`（只读合并进 `NodeRegistry`，绝不改写 `config.json` 或覆盖手工节点），需桥接端显式开启 `hmux config set --allow-tunnel-registration true`，且磁盘只存注册令牌的 SHA-256 哈希。

## 快速上手

### 1. 预览与自适应初始化

```bash
# 先执行只读预览，生成确定性 planHash
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --dry-run --format text

# 交互终端确认（[y/N]）
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345

# 非交互 / Agent 辅助执行（必须显式传入已核对的 planHash）
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 \
  --yes --accept-plan-hash <PLAN_HASH>

# 仅打印可复制的 SSH 配置片段，不改动 ~/.ssh/config
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --print-ssh-config --dry-run
```

> **Windows 管理员账户说明**：Windows OpenSSH Server 对属于 `BUILTIN\Administrators` 组的账户默认读取 `C:\ProgramData\ssh\administrators_authorized_keys`。若在非提权终端执行，`hmux tunnel setup` 会返回退出码 `4`（`incomplete`），并输出基于语言无关 SID（`*S-1-5-18` 与 `*S-1-5-32-544`）的管理员 PowerShell 配置片段。

### 2. 在桥接端按需开启临时隧道注册（可选）

在桥接机（v0.8.0+）执行：

```bash
hmux config set --allow-tunnel-registration true
```

### 3. 拉起、查看与关闭隧道

```bash
# 拉起反向隧道并自动在桥接端登记临时节点
hmux tunnel up win-laptop --register-as win-laptop --remote-os windows

# 附带轻量指数退避重连守护进程
hmux tunnel up win-laptop --reconnect

# 查看单条状态或列出所有隧道
hmux tunnel status win-laptop
hmux tunnel list --format text

# 关闭隧道并注销桥接端临时节点
hmux tunnel down win-laptop
hmux tunnel down --all
```

若执行 `tunnel down` 时桥接端暂时不可达，`hmux` 会立即终止本地隧道进程并记录 `deregister_pending` 墓碑（退出码 `1`），待网络恢复后可再次清理。对于注册阶段丢响应的记录，`hmux` 会按每个绑定独立保留在 `pending-register/<name>.json` 中；即使同名隧道已切换到其他桥接机/端口或桥接端后续关闭了新注册，仍可直接执行 `hmux tunnel down <name>` 或 `hmux tunnel down --all` 凭恢复凭证干净注销远端残留。

核对 `desired`、SSH 进程 `running`、守护进程 `supervisorRunning` 和 `lastError`。`tunnel status` 和 `tunnel list` 只检查状态，不会重启隧道。列表退出 `0`，请逐项核对。

| 状态 | 处理 |
| --- | --- |
| `failed` | 永久错误导致 SSH 退出且 `desired=stopped`。即使守护进程还在退出，单条查询仍返回 `3`。查看 `lastError` 和 `logTail`，核实认证、桥接策略与回环绑定后手动处理，切勿自动放宽安全设置。 |
| `running` / `reconnecting` | SSH 存活，或仅守护进程存活并尝试重连。历史错误本身不能证明永久失败。 |
| `stale` / `stopped` | 两个进程均不在。前者仍期望运行，后者已正常停止或没有记录。 |
| `deregister_pending` / `cleanup_pending` | 注销或清理待完成，单条查询退出 `1`。恢复连通后检查遗留记录。 |

### 4. 可选：开机/登录长期自动重连（`hmux tunnel autostart`）

`hmux tunnel` 默认保持纯按需模式（零开机自启服务）。如果你希望 macOS、Windows 或 Linux 工作站在登录后自动拉起回环反向隧道，并在合盖休眠唤醒、Wi-Fi 切换或桥接重启后自动重连（无需 root / 管理员权限），可显式启用 `hmux tunnel autostart`：

- **macOS**：用户级 `launchd` LaunchAgent（`~/Library/LaunchAgents/io.harness-mux.tunnel.<name>.plist`）
- **Windows**：用户级注册表自启项（`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\HarnessMuxTunnel-<name>`，无需管理员权限、`pythonw.exe` 零弹窗）
- **Linux**：用户级 `systemd --user` 服务（`~/.config/systemd/user/hmux-tunnel-<name>.service`）

> **跨 `stateDir` 冲突保护**：`hmux tunnel autostart install` 与 `uninstall` 会在当前用户范围内核验服务归属，避免两个不同 `--state-dir` 目录静默覆盖或误卸载彼此的操作系统自启服务。

```bash
# 先使用相同规格参数执行只读预览，检查生成的 plist / .reg / systemd 单元及 planHash
hmux tunnel autostart install win-laptop --register-as win-laptop --remote-os windows \
  --dry-run --format text

# 使用对应的 planHash 显式确认安装并立即启动
hmux tunnel autostart install win-laptop --register-as win-laptop --remote-os windows \
  --yes --accept-plan-hash <PLAN_HASH>

# 查看自启服务与底层隧道实时状态
hmux tunnel autostart list --format text
hmux tunnel autostart status win-laptop

# 一键彻底卸载：停服务、删系统配置、关隧道并注销桥接临时节点（零残留）
hmux tunnel autostart uninstall win-laptop
```

## 常用覆盖与排查参数

| 参数 | 适用场景 |
| :--- | :--- |
| `--allow-non-loopback` | 桥接端 `sshd` 允许非回环 `GatewayPorts` 时显式放行 |
| `--skip-bridge-checks` | 在受限桥接机上跳过启动前 `sshd -T` 与启动后端口核验 |
| `--isolated-ssh-config` | 使用最小独立 `-F` 配置启动 `ssh`，隔绝 `~/.ssh/config` 里的多余转发 |
| `--unsafe-ssh-options` | 放行默认安全白名单之外的 `-o` 参数 |
| `--require-register` | 桥接端 `tunnel.register` 失败或版本低于 v0.8.0 时直接拆隧道并报错 |
| `--allow-remote-mutations` | 显式允许 `tunnel setup` 更新桥接端 `~/.ssh/hmux-tunnels.conf` 与 `~/.ssh/hmux_known_hosts` |
