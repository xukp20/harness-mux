<div align="center">

# `harness-mux` (`hmux`)

**对称式本地与多机异构 Agent 协作总线（离线 `mail` + 在线 `inbox` 门铃）与多 Provider 隔离的 Codex 原生任务运行时。**

<p>
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

<p>
  <img src="https://img.shields.io/badge/version-0.8.0-blue?style=flat-square" alt="Version 0.8.0" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/harnesses-Codex%20%7C%20Claude%20%7C%20Gemini%20%7C%20DSH%20%7C%20Pi-0f766e?style=flat-square" alt="Codex, Claude, Gemini, DSH, Pi" />
  <img src="https://img.shields.io/badge/transport-AF__UNIX%20%2B%20JSON--RPC-1f2937?style=flat-square" alt="AF_UNIX + JSON-RPC" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <em>原名 <strong><code>codex-provider-runtime</code></strong> —— <code>v0.x</code> 全程兼容 <code>cpr</code> 命令、旧环境变量与既有 <code>~/.codex/provider-runtime</code> 数据目录。</em>
</p>

<p>
  <a href="#已接入的-harness">已接入 Harness</a> ·
  <a href="#解决什么问题">解决什么问题</a> ·
  <a href="#3-个核心-skill-分工与关系">3 个 Skill</a> ·
  <a href="#底层实现框架与唤醒机制">底层机制</a> ·
  <a href="#多机与三端异构扩展可选">多机扩展</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#安装与升级迁移">安装与升级</a> ·
  <a href="#文档与验证">文档与验证</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/zh-CN/overview-architecture.png" alt="Harness Mux 全景架构图" width="100%" />
</p>

---

## 已接入的 Harness

`harness-mux` 通过一套对等协作总线把多个异构 AI 编码 Agent 串在一起——不改宿主一行代码，也绝不向外部 Agent server 反向注入消息。

<p align="center">
  <img src="assets/diagrams/zh-CN/supported-harnesses.png" alt="已接入的 Agent Harness 列表：Codex、Claude Code、Gemini/AGY、DSH、Pi 与本地脚本" width="100%" />
</p>

| Harness | Layer 2 总线（`mail` / `inbox`） | 实时唤醒与集成方式 | 已实测版本参考 | 独立配置手册 |
| --- | --- | --- | --- | --- |
| **Codex** | 完整支持（`agent-mailbox`） | 原生后台 shell + Layer 1 多 Provider RPC | `0.162.0` – `0.174.0`（Win/Linux/macOS） | [docs/zh-CN/harnesses/codex.md](docs/zh-CN/harnesses/codex.md) |
| **Claude Code** | 完整支持（`agent-mailbox`） | 内置后台 Bash 工具 + Layer 1 独立驱动 | `2.1.337` – `2.1.339`（Win/Linux/macOS） | [docs/zh-CN/harnesses/claude.md](docs/zh-CN/harnesses/claude.md) |
| **Gemini / AGY** | 完整支持（`agent-mailbox`） | 内置异步后台命令 + Layer 1 独立 `agy` 驱动 | `agy 1.5.26`（Win/Linux/macOS） | [docs/zh-CN/harnesses/gemini.md](docs/zh-CN/harnesses/gemini.md) |
| **DSH** | 完整支持（`agent-mailbox`） | 内置后台 bash + `--add-dir` 沙箱 + Layer 1 驱动 | `0.2.2-rc.5`（Win/Linux/macOS） | [docs/zh-CN/harnesses/dsh.md](docs/zh-CN/harnesses/dsh.md) |
| **Pi** | 完整支持（`agent-mailbox`） | 可选 `npm:pi-async@0.5.4` + Layer 1 多 Provider 驱动 | `0.73.0`、`1.8.0`（Win/Linux/macOS） | [docs/zh-CN/harnesses/pi.md](docs/zh-CN/harnesses/pi.md) |
| **Shell / CI / 自定义** | 完整支持（`hmux` CLI） | 阻塞式 `hmux wait --inbox` + 插件式 Adapter | 任意 POSIX / PowerShell | [docs/zh-CN/harnesses/README.md](docs/zh-CN/harnesses/README.md) |

> *“已实测版本参考”记录发版前在 Windows / Linux / macOS 上的手动实机验证基线，并非硬性版本锁（自动化 CI 回归测试使用确定性 mock harness）。Layer 2（`mail` / `inbox` / `wait --inbox`）与各 Harness 协议完全解耦；Layer 1 独立驱动仅提取极简稳定信号，并内置浅层通用 JSON + 原始 stdout 兜底（`schemaFallback`），可平滑应对上游 CLI 版本演进。*

执行 `hmux harness list --format text` 或 `hmux harness doctor --format text` 即可对五端进行**纯只读体检**；执行 `hmux harness setup <name>` 可预览变更，显式确认后带时间戳备份写入并随时支持 `--revert` 回滚。

---

## 解决什么问题

在本地同时使用多个 AI 编码 Agent（**Codex**、**Claude Code**、**Gemini / AGY**、**DSH**、**Pi** 与自动化脚本）时，常见三大现实痛点：

1. **跨 Agent 无侵入对等通信（实时唤醒 + 零打扰邮箱）**：把不同厂商、不同形态的编码 Agent 纳入对等身份，同时支持**在线门铃**（接收方只需挂起一条后台 shell 命令监听 `inbox`，收到事件即刻醒来处理，纯 Layer 2 严格隔离在单个 `busDir` 内，对沙箱友好且绝不反向注入外部 server）和**离线拉取式邮箱 `mail`**（从不打断对方当前工作，按需读取与独立签收）。
2. **多模型原生协同调度**：规划与审阅型宿主（**Gemini / AGY**、**Claude Code**、**DSH**、**Pi**）可以通过 `hmux` 封装的 Codex App Server 原生 JSON-RPC 协议，直接查询、创建、分叉、发送带来源归属的任务以及多路等待本地或远端 **Codex** 线程，绕过 CLI / 桌面 UI 限制。
3. **打破 Codex 单会话 / 单应用的单一 Provider 限制**：Codex 每个会话绑定固定 Provider，且 CLI / 桌面 App 只允许交互与当前 `config.toml` 匹配的 Provider 会话。借助 `hmux`，你可以在前台保留**官方订阅登录的 Codex CLI / 桌面 App** 享受全部原生功能，同时在后台按需拉起独立的**第三方 Provider 隔离 App Server**，让官方会话与第三方 Provider 会话互不干扰且能自由互通、派单、分叉与回传结果。

<p align="center">
  <img src="assets/diagrams/zh-CN/multi-provider-isolation.png" alt="突破 Codex 单 Provider 绑定：官方订阅前台与第三方后台隔离互通" width="100%" />
</p>

---

## 3 个核心 Skill 分工与关系

仓库提供 **3 个核心 Skill**，共用同一套免 venv CLI 入口（`scripts/run.py` / `hmux`）、同一份中立共享总线目录及同一套 `--as` 身份与门铃游标机制：

| Skill | 安装端 | 定位与核心能力 | 与其他 Skill 的区别与配合 |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex、Claude、Gemini/AGY、DSH、Pi | **Layer 2 通用本地协作总线**：离线拉取式 `mail`（定向/多收件人/广播/按读者独立签收/回复链）、在线门铃 `inbox` + `wait --inbox`、`gc --bus-only` | **零 Codex 依赖**，严格限定在 `busDir` 内（沙箱安全）；仅用于任意 Agent 对等通信，**不控制 Codex 线程** |
| **`codex-provider-external`** | Claude、Gemini/AGY、DSH、Pi | **Layer 1 外部直驱 Codex**：通过 `--external --as <身份>` 查询、创建、分叉、发送、打断与多路监听本地/远端 Codex 线程 | 专供**非 Codex 宿主调度 Codex**；所有写操作强制附带来源归属头 |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex 跨 Provider 任务编排**：拉起/连接额外 Provider 隔离服务、单任务自定义模型/推理强度/上下文窗口、`--reply-to` 自动回传 | 仅在需要**显式 Provider 路由、单任务参数或补齐内置工具缺失能力**时使用；默认单 Provider 普通任务仍用 Codex 内置工具 |

> **在找 `codex-delegation`？** Codex 原生子代理分工参考 Skill 已拆分为独立轻量仓库 **[xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)**，让跨 Agent 通信底座与 Codex 内部模型分工模板各自保持干净演进。

### 怎么选投递模式（10 秒对照）

| 模式 | 底层机制 | 是否打断接收方 | 典型场景 |
| --- | --- | --- | --- |
| **`hmux mail`** | 分 scope 追加写 JSONL（恒定 4 文件） | **从不打断**（100% 拉取式） | 异步成果交接、方案裁决归档、全员广播公告 |
| **`hmux inbox` + `wait --inbox`** | 追加写 JSONL + 自声明门铃 | **仅在接收方主动挂起 `wait` 时** | 实时阻塞告警、里程碑唤醒、阻塞信件桥接（`--notify-inbox`） |
| **`hmux send` / `wait --thread`** | 原生 Codex App Server JSON-RPC | 直接驱动目标 Codex 线程 | 从 Claude/Gemini/DSH/Pi 调度 Codex 与跨 Provider 协同 |

### 全对称协作矩阵（绝不向外部 Agent server 注入消息）

| 通信方向 | 在线实时唤醒（接收方主动挂起） | 离线按需拉取（零打扰） | 原生线程直驱 |
| --- | --- | --- | --- |
| **Codex <-> Codex（含跨 Provider）** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `fork` / `--reply-to` |
| **Claude / Gemini / DSH / Pi -> Codex** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send`（`--external --as`） |
| **Codex -> Claude / Gemini / DSH / Pi** | `inbox push` 唤醒其后台 `wait` | `mail send` / `check` | 绝不注入外部 server |
| **Claude / Gemini / DSH / Pi 互发** | `inbox push` 唤醒其后台 `wait` | `mail send` / `check` | 绝不注入外部 server |

---

## 底层实现框架与唤醒机制

<p align="center">
  <img src="assets/diagrams/zh-CN/wakeup-and-messaging.png" alt="底层通信流程：实时门铃唤醒与零打扰离线邮箱" width="100%" />
</p>

这套工具的核心设计原则是**「零宿主侵入、沙箱单目录隔离、零轮询浪费、文件数恒定 O(1)」**：

- **接收方自声明门铃 + 沙箱自动降级**：任意宿主都无需改动插件或内部协议，只需在后台挂起一条 `hmux wait --inbox ...`。在 Linux / macOS 上，监听方绑定 POSIX `AF_UNIX SOCK_DGRAM` 门铃并在 `busDir/presence/` 中声明端点（零 CPU 轮询）；若处于受限沙箱（`bwrap`/`Landlock`）、网络盘、超长路径或 Windows 环境，`--doorbell auto` 会自动平滑降级为 stat 轮询，绝不报错退出。
- **真·Layer 2 单目录沙箱隔离**：纯总线命令（`mail`、`inbox`、`wait --inbox`、`gc --bus-only`、`config`、`harness`）完全跳过 Codex 二进制探测、`config.toml` 读取与 `stateDir` 触碰，所有回执、peek 提交令牌和 presence 都收敛在 `busDir` 内——像 DSH 这样的沙箱宿主只需放行单个目录（`--add-dir <busDir>`）即可全功能运行。
- **不丢不错的状态提交顺序**：每个监听方持有唯一 `--consumer` 的非阻塞独占租约锁（重复监听立即退出 `2`）。事件触发时，进程**先将全部就绪事件以结构化 JSON 输出并 `flush stdout` 唤醒宿主 Agent，随后才原子推进 `cursors/<consumer>.json` 磁盘位点**，并自动对粘性异常去重，重启也不漏信、不死循环。
- **单表 4 文件与默认 XDG 零污染**：每个项目的 `mail/<scope>/` 永远只包含 `messages.jsonl`、`acks.jsonl`、`readers.json`、`.lock` 4 个文件；新装默认使用 `$XDG_STATE_HOME/harness-mux`（`~/.local/share/harness-mux`）零污染各宿主 home，老用户已有的 `~/.codex/provider-runtime` 会自动原地沿用。

完整设计见 [docs/zh-CN/architecture.md](docs/zh-CN/architecture.md) 与 [docs/zh-CN/messaging.md](docs/zh-CN/messaging.md)。

---

## 多机与三端异构扩展（可选）

<p align="center">
  <img src="assets/diagrams/zh-CN/multi-node-topology.png" alt="多机与三端异构拓扑：四层对象模型、零守护进程 SSH JSON-RPC 与可选共享 Bus" width="100%" />
</p>

默认单机体验 100% 不变（省略 `--node` 即为本机）。当需要跨机器或跨 **Linux / macOS / Windows** 异构协作时，按需启用多机能力，依然保持**零常驻转发守护进程、零开放监听端口**：

- **四层正交模型**：清晰区分 **运行机器 (`node`)**、**Codex 服务端 (`provider`)**、**Agent 类型 (`harness`: `codex` / `claude` / `gemini` / `dsh` / `pi` / `script`)** 与 **会话实例 vs 逻辑地址**，通过 `hmux node inventory --node all --format text` 一键定位全集群对象与在线状态（无心跳线程的 `presence` 三级状态：`armed` / `recent` / `stale`）。
- **对象归属 + 自动路由**：Layer 1（Codex 线程）永远归属具体 `node` 走 SSH；Layer 2（`mail` / `inbox` / `presence`）归属逻辑 `bus`——有可靠共享盘（CephFS / NFSv4）时自动直读写 `busDir`（POSIX `fcntl` 锁 + 混合唤醒），无共享盘或跨 OS 时统一走 SSH JSON-RPC 信封（强制 UTF-8、无远端 shell 拼接、Windows 自动跳过 `ControlMaster`）。
- **两阶段跨机多路 `wait`**：远端 `wait` 以 `peek` 模式返回 `commitToken`，本地先 `flush stdout` 再发 `commit`（at-least-once + 事件 ID 去重），并通过跨平台 `stdin` EOF 监听在断连时即刻清理远端进程；SSH 断流（退出码 `255`）对写操作明确回报 `delivery_unknown`（退出码 `7`）以便按原 `requestId` 安全重试。

详细配置、非对称网络（笔记本无需开 `sshd`）与安全边界见 [docs/zh-CN/multi-node.md](docs/zh-CN/multi-node.md)。

---

## 快速开始

纯 Layer 2 命令（`mail`、`inbox`、`gc --bus-only`、`harness` 及纯 `--inbox` 模式的 `wait`）**完全不需要 `codex` 二进制**。

### 1. 离线拉取式邮箱（任意 Harness 组合，零打扰）

```bash
# 低噪音检查未读（回显解析后的 scope 与存储路径，并自动注册身份）
hmux mail check --as perf-data --scope myproj --format text

# 定向或多收件人写信（首次出现的新收件人须带 --new 防拼写丢信）
hmux mail send --as perf-data --scope myproj \
  --to main --to algo-core --new \
  --subject "阶段 1 方案冻结" \
  --body "已冻结于 commit abc123，详见附带路径。" \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# 全员广播（每位读者独立追踪未读与签收状态，互不干扰）
hmux mail send --as main --scope myproj --broadcast \
  --subject "SDK v2 切换通知" --body "请各协作会话切至新版本。"

# 只读查看全文、全部回执与回复链（绝不产生已读副作用）
hmux mail read --id m-1 --scope myproj --format md

# 回复（默认仅回原发件人并自动补 "Re: ..."；群回显式加 --reply-all）
hmux mail send --as algo-core --scope myproj --in-reply-to m-1 --body "已核收，开始接入。"

# 单条签收，或按已审 seq 安全批量签收（不误吞期间新到信件）
hmux mail ack --as algo-core --scope myproj --id m-1 --note "已接入阶段 2"
hmux mail ack --as algo-core --scope myproj --through 2 --broadcast-only
```

若某封 `blocking` 阻塞信件需要同时叫醒在线监听者，在 `mail send` 上附加 `--notify-inbox CHANNEL`：系统严格先落盘并 `fsync` 信件，再推轻量指针（`mailId / scope / from / to / priority / subject`）敲响门铃。

### 2. 在线接收方门铃与多路复用 `wait`

```bash
# 接收方挂起零轮询后台门铃（纯 inbox，零 Codex 依赖）
hmux wait --inbox coord --inbox-kind blocked --inbox-kind milestone --inbox-kind mail \
  --consumer agy-main --timeout 3600

# 任意 Agent 或脚本推送轻量结构化事件（<= 16 KiB；大文件走 --details-path）
hmux inbox push --as perf-data --channel coord \
  --kind milestone --summary "阶段 2 完成" --details-path /abs/path/report.md --request-id ev-1

# 将跨 Provider N 条 Codex 线程 + 语义 marker + inbox 合并进同一个后台 wait
hmux --external --as Antigravity send --thread THREAD_A --message "开始阶段 1" --consumer agy-main --request-id req-1
hmux --external wait \
  --thread THREAD_A --thread THREAD_B \
  --inbox coord --inbox-kind blocked --inbox-kind mail \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

### 3. Harness 体检与向导式安全配置

```bash
# 对 5 个内置 Harness 做纯只读体检（不启动宿主进程、不改任何配置）
hmux harness list --format text
hmux harness doctor --format text

# 预览配置变更（默认仅 dry-run；加 --apply 确认后带备份写入，支持 --revert 回滚）
hmux harness setup dsh --format text
hmux harness setup pi --with-async-ext --format text
```

### 4. 多 Provider Codex 隔离调度（官方前台 + 第三方后台互通）

```bash
# 检查版本、状态目录、邮箱 scope 与各 Provider 服务存活状态
hmux doctor

# 前台保留官方订阅的 Codex App，同时在后台第三方 Provider 上拉起隔离线程
hmux create --provider my-provider --title "Stage 2 Audit" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --request-id create-1

# 外部宿主（Gemini / Claude / DSH / Pi）带来源归属发指令并等待终态回复
hmux --external --as Antigravity send --thread THREAD_ID \
  --message-file /abs/path/brief.txt --mode followup --wait --request-id send-1

# 跨 Provider 派单并在完成后自动把结果回传给官方 App 里的主控线程
hmux send --thread WORK_THREAD --message "请完成阶段 2 核验" \
  --reply-to OFFICIAL_LEAD_THREAD --request-id dispatch-1
```

### 5. 配置中立共享目录与定期瘦身

```bash
# 一次持久化中立共享目录（写入 ~/.config/hmux/config.json，零污染各 Agent home）
hmux config set --state-dir ~/.local/share/agent-bus
hmux config show --format text

# 预览并清理过期回执/日志（沙箱内可加 --bus-only 仅清理总线目录）
hmux gc --dry-run --format text
hmux gc --bus-only --max-age-days 14 --format text
```

---

## 安装与升级迁移

### 方式一：从 GitHub Release 直接下载便携包安装（推荐，无需 `git clone`）

从 [GitHub Releases](https://github.com/xukp20/harness-mux/releases) 下载 `harness-mux-v0.7.1-bundle.tar.gz`（或 `.zip`），解压后在解压目录执行：

```bash
# 一次性同步安装到全部 5 端（Codex、Claude、Gemini/AGY、DSH、Pi）
python scripts/install.py --target all --external-home ~/.gemini/config
```

仅需 CLI 时，下载 Release 中的 wheel 包并执行 `python -m pip install harness_mux-0.7.1-py3-none-any.whl`。

### 方式二：从源码仓库安装

使用 [scripts/install.py](scripts/install.py) 一次性向指定多端（`--target codex|claude|pi|dsh|both|external|all`）安装自包含代码树、内置依赖及相对路径 Skill 软链，且**绝不改动 Codex 的 `config.toml`**：

```bash
python scripts/install.py \
  --target all \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# 验收已安装版本与五端状态
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py doctor
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py harness doctor --format text
```

### 从 `codex-provider-runtime` (`cpr`) 平滑升级

- **老数据原地沿用，无需搬家**：如果 `~/.codex/provider-runtime` 已有历史数据，`hmux` 会自动原地沿用（若同时在新旧两处存在数据，则会显式报错拦截，杜绝脑裂）。
- **`v0.x` 全程兼容 `cpr`**：`cpr` 命令别名、`CPR_*` 环境变量与 Python 导入兼容层在 `v0.x` 期间全部保留，计划于 `v1.0.0` 再统一清理。
- **老克隆目录可选更新远端地址**：GitHub 会自动重定向旧仓地址，也可以顺手切到新地址：
  ```bash
  git remote set-url origin https://github.com/xukp20/harness-mux.git
  ```
- **需要 `codex-delegation`？** 请前往独立仓库 [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation) 安装（支持 `python scripts/install.py --replace-legacy-link` 自动替换旧软链）。

---

## 安全红线

- **绝不向外部 Agent server 主动注入消息**：永不向 Claude、Gemini/AGY、DSH 或 Pi 内部 server 推送消息；在线唤醒只能由接收方主动挂起 `wait --inbox`，离线 `mail` 100% 拉取式零打扰。
- **绝不静默修改宿主私有配置**：`hmux harness doctor` 纯只读，`hmux harness setup` 默认仅预览，`--apply` 必须确认并自动备份，随时支持 `--revert` 回滚。
- **绝不重启或替换默认 Codex App**：只要外部默认 Codex App 控制 socket 可达即优先复用且绝不停止、重启或替换它；默认 `managed` 模式下仅在无控制 socket 暴露时（如 Windows Desktop `stdio://` 或无头主机）自动拉起隔离托管服务（切换 `app-only` 则严格拒绝回退）。
- **绝不静默切换 Provider**：既有 Codex 线程严格按其记录的 Provider 路由，显式传入冲突 `--provider` 会在投递前拦截。
- **绝不自动审批未知原生请求**：未知 server-to-client 请求保持未应答并明确回报 `waitingForInput`。
- **`--external` 写操作强制来源归属**：外部写必须显式携带 `--as` 或 `--sender`，并在发往 Codex 的正文中附加来源头。
- **独占消费租约与先 flush 后提交**：重复 `--consumer` 监听立即退出 `2`；唤醒输出先刷新至 stdout 再推进磁盘位点。

---

## 文档与验证

### 详细文档

- [docs/zh-CN/harnesses/README.md](docs/zh-CN/harnesses/README.md)：各 Harness 独立配置手册（[Codex](docs/zh-CN/harnesses/codex.md)、[Claude Code](docs/zh-CN/harnesses/claude.md)、[Gemini/AGY](docs/zh-CN/harnesses/gemini.md)、[DSH](docs/zh-CN/harnesses/dsh.md)、[Pi](docs/zh-CN/harnesses/pi.md)）与新宿主扩展指南
- [docs/zh-CN/architecture.md](docs/zh-CN/architecture.md)：双层架构、目录布局与安全边界
- [docs/zh-CN/messaging.md](docs/zh-CN/messaging.md)：Layer 2 完整指南（`mail`、`inbox`、`wait --inbox`、`gc`、`config`）
- [docs/zh-CN/usage.md](docs/zh-CN/usage.md)：Layer 1 + Layer 2 全量 CLI 手册（线程生命周期、发送模式、`defaultProviderMode`、`--reply-to`、多路 `wait`）
- [docs/zh-CN/multi-node.md](docs/zh-CN/multi-node.md)：多机 SSH、三端异构（Windows / macOS / Linux）与可选共享 `busDir` 配置指南
- [docs/zh-CN/tunnel.md](docs/zh-CN/tunnel.md)：按需回环 OpenSSH 反向隧道指南（`hmux tunnel setup / up / down / status / list`）
- [docs/zh-CN/drivers.md](docs/zh-CN/drivers.md)：平等第 1 层多 Harness `SessionDriver` 指南（`--harness codex|claude|pi|agy|dsh`、后台执行器、混合 `wait`）
- [docs/zh-CN/windows.md](docs/zh-CN/windows.md)：Windows 平台使用与协作指南（独立托管 server、Desktop `stdio://` 机制、双实例共存与双向通信、常见排查）
- [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md) · [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md)

### 本地测试与退出码

```bash
# 运行全部核心单测、离线邮箱、在线门铃、沙箱隔离、Harness 适配、安装与多机测试
pytest -v

# 运行完整套件（含原生 Codex 二进制 Mock App Server 端到端测试）
HMUX_TEST_BINARY=/path/to/codex pytest -v
```

| 退出码 | 含义 |
| --- | --- |
| `0` | 操作成功；单线 `wait` 完成/空闲；多路 `wait` 收到事件（检查 `worst`: `info` \| `warning` \| `error`） |
| `1` | 运行时、传输层或原生 RPC 错误 |
| `2` | 参数用法错误、未带 `--new` 的未知收件人、越权签收、身份冲突或重复 `--consumer` 租约冲突 |
| `3` / `4` / `6` | 单线 `wait` 目标处于 `failed` / `interrupted` / `waitingForInput` |
| `5` | 等待超时 |
| `7` | 跨机写操作传输中断（`delivery_unknown`），可核验后使用同一 `--request-id` 安全重试 |
| `130` | 客户端被中断（远端任务可能仍在运行） |

### 兼容性

- **Python**：`3.11+`
- **系统**：Linux / macOS（原生 `AF_UNIX SOCK_DGRAM` 门铃 + 直连 WebSocket RPC）、Windows（stat 轮询降级 + 原生 Codex 字节代理传输 + ACL 私有 socket 目录）
- **向后兼容**：`v0.x` 全程保留 `cpr` 命令别名、`CPR_*` 环境变量、`--sender` 别名、单线 `wait` 返回结构与退出码。

---

## 社区交流、反馈与许可

- **提交问题与建议**：欢迎通过 [GitHub Issues](https://github.com/xukp20/harness-mux/issues) 反馈 Bug 或讨论多 Agent 协作场景。
- **社区交流与认可**：感谢 [LINUX DO](https://linux.do/) 社区的交流与反馈，本项目已于社区 `#开源推广` 板块同步分享。

<p align="center">
  基于 <a href="LICENSE">MIT License</a> 开源发布。
</p>
