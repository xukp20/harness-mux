<div align="center">

# `harness-mux` (`hmux`)

**对称式本地与多机异构 Agent 协作总线（离线 `mail` + 在线 `inbox` 门铃）与多 Provider 隔离的 Codex 原生任务运行时。**

<p>
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

<p>
  <img src="https://img.shields.io/badge/version-0.4.1-blue?style=flat-square" alt="Version 0.4.1" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/agents-Codex%20%7C%20Claude%20%7C%20Gemini-0f766e?style=flat-square" alt="Codex, Claude, Gemini" />
  <img src="https://img.shields.io/badge/transport-AF__UNIX%20%2B%20JSON--RPC-1f2937?style=flat-square" alt="AF_UNIX + JSON-RPC" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#解决什么问题">解决什么问题</a> ·
  <a href="#4-个-skill-分工与关系">4 个 Skill</a> ·
  <a href="#底层实现框架与唤醒机制">底层机制</a> ·
  <a href="#多机与三端异构扩展可选">多机扩展</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#安装与技能分布">安装</a> ·
  <a href="#安全红线">安全红线</a> ·
  <a href="#文档与验证">文档与验证</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/zh-CN/overview-architecture.png" alt="Harness Mux 架构图" width="100%" />
</p>

---

## 解决什么问题

在本地同时使用多个 AI 编码 Agent（例如 **Gemini 4 Neon / AGY**、**Claude Code / Opus**、**Codex Sol / Astra** 与自动化脚本）时，常见三大现实痛点：

1. **多模型原生协同调度**：Gemini 4 Neon 和 Claude Opus 擅长方案构思、全局规划与开放式创意，但在高自由度下自己写代码容易偏航或过于自信；Codex（Sol / Astra）在指令清晰时的精准执行、硬核细节审查以及科研/数学推演依然最稳。`hmux` 将 Codex App Server 的原生 JSON-RPC 协议封装为开箱即用的 Skill 脚本，让外部 Agent 或其他 Codex 会话绕过 Codex CLI 与桌面 UI 直接、自然地收发消息和等待回复。
2. **打破 Codex 单会话 / 单应用的单一 Provider 限制**：Codex 更新后每个会话绑定固定 Provider，且 CLI / 桌面 App 连接的 App Server 仅允许交互与当前 `config.toml` 匹配的 Provider 会话，导致无法在同一应用里混用官方订阅与第三方 Provider。借助 `hmux`，你可以在前台保留**官方订阅登录的 Codex CLI / 桌面 App** 享受全部原生功能，同时在后台按需拉起独立的**第三方 Provider 隔离 App Server**，让官方会话与第三方 Provider 会话互不干扰且能自由互通、派单、分叉与回传结果。
3. **跨 Agent 无侵入对等通信（实时唤醒 + 零打扰邮箱）**：把其他 Agent 纳入对等身份，同时支持**在线门铃**（宿主 Agent 只需挂起一条原生后台 bash 命令监听 `inbox`，收到事件即刻醒来处理，完全不改动 AGY / Claude 内部工作流，也绝不反向注入外部 server）和**离线拉取式邮箱 `mail`**（从不打断对方当前工作，按需读取与独立签收）。

<p align="center">
  <img src="assets/diagrams/zh-CN/multi-provider-isolation.png" alt="突破 Codex 单 Provider 绑定：官方订阅前台与第三方后台隔离互通" width="100%" />
</p>

---

## 4 个 Skill 分工与关系

仓库提供 **3 个 Skill**，共同使用同一套免 venv CLI 入口（`scripts/run.py` / `hmux`）、同一份中立共享状态目录及同一套 `--as` 身份与门铃游标机制：

| Skill | 安装端 | 定位与核心能力 | 与其他 Skill 的区别与配合 |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex、Claude、Gemini/AGY | **Layer 2 通用本地协作总线**：离线拉取式 `mail`（定向/多收件人/广播/按读者独立签收/回复链）、在线门铃 `inbox` + `wait --inbox`、`gc` 清理 | **零 Codex 依赖**；用于任意 Agent 之间的对等通信，**不控制 Codex 线程** |
| **`codex-provider-external`** | Claude、Gemini/AGY、Codex | **Layer 1 外部直驱 Codex**：通过 `--external --as <身份>` 查询、创建、分叉、发送、打断与多路监听本地 Codex 线程 | 专供**非 Codex Agent 调度本地 Codex**；所有写操作强制附带来源归属头 |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex 跨 Provider 任务编排**：拉起/连接额外 Provider 隔离服务、单任务自定义模型/推理强度/上下文窗口、`--reply-to` 自动回传 | 仅在需要**显式 Provider 路由、单任务参数或补齐内置工具缺失能力**时使用；默认单 Provider 普通任务仍用 Codex 内置工具 |

### 怎么选投递模式（10 秒对照）

| 模式 | 底层机制 | 是否打断接收方 | 典型场景 |
| --- | --- | --- | --- |
| **`hmux mail`** | 分 scope 追加写 JSONL（恒定 4 文件） | **从不打断**（100% 拉取式） | 异步成果交接、方案裁决归档、全员广播公告 |
| **`hmux inbox` + `wait --inbox`** | 追加写 JSONL + `AF_UNIX` 门铃 | **仅在接收方主动挂起 `wait` 时** | 实时阻塞告警、里程碑唤醒、阻塞信件桥接（`--notify-inbox`） |
| **`hmux send` / `wait --thread`** | 原生 Codex App Server JSON-RPC | 直接驱动目标 Codex 线程 | Gemini/Claude 调度 Codex 干活、官方与第三方 Provider 跨服务协同 |

### 全对称协作矩阵（绝不向 AGY / Claude 内部 server 注入消息）

| 通信方向 | 在线实时唤醒（接收方主动挂起） | 离线按需拉取（零打扰） | 原生线程直驱 |
| --- | --- | --- | --- |
| **Codex <-> Codex（含跨 Provider）** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `fork` / `--reply-to` |
| **Gemini (AGY) / Claude -> Codex** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send`（`--external --as`） |
| **Codex -> Gemini (AGY) / Claude** | `inbox push` 唤醒其后台 `wait` | `mail send` / `check` | 绝不注入外部 server |
| **Gemini <-> Gemini / Claude** | `inbox push` 唤醒其后台 `wait` | `mail send` / `check` | 绝不注入外部 server |

---

## 底层实现框架与唤醒机制

<p align="center">
  <img src="assets/diagrams/zh-CN/wakeup-and-messaging.png" alt="底层通信流程：实时门铃唤醒与零打扰离线邮箱" width="100%" />
</p>

这套工具的核心设计原则是**「零宿主侵入、零安全风险、零轮询浪费、文件数恒定 O(1)」**：

- **零侵入后台等待模型**：AGY、Claude 或 Codex 都不需要修改任何宿主插件或内部协议，只需用自己内置的后台 shell 工具挂起一条 `hmux wait ...` 命令。在 Linux / macOS 上由 POSIX `AF_UNIX SOCK_DGRAM` 门铃阻塞唤醒（零 CPU 轮询，Windows 自动降级 stat 轮询）；在 Codex 线程侧则直连 WebSocket JSON-RPC 事件流，并可把 **跨 Provider N 条线程 + 语义 marker（仅扫 `agentMessage` 且跳过代码块）+ 多个 inbox 频道** 合并进同一个后台进程。
- **不丢不错的状态提交顺序**：每个监听方持有唯一 `--consumer` 的非阻塞独占租约锁（重复监听立即退出 `2`）。事件触发时，进程**先将全部就绪事件以结构化 JSON 输出并 `flush stdout` 唤醒宿主 Agent，随后才原子推进 `cursors/<consumer>.json` 磁盘位点**，并自动对粘性异常去重，重启也不漏信、不死循环。
- **单表 4 文件与中立共享目录**：每个项目的 `mail/<scope>/` 永远只包含 `messages.jsonl`、`acks.jsonl`、`readers.json`、`.lock` 4 个文件；`mail` 正文限 64 KiB、`inbox` 事件限 16 KiB（大报告统一通过 `--ref` / `--details-path` 传路径）。通过 `hmux config set --state-dir` 可将状态收敛至任意中立目录，纯 Layer 2 使用**完全不创建或写入 `~/.codex`**。

完整设计见 [docs/architecture.md](docs/architecture.md) 与 [docs/messaging.md](docs/messaging.md)。

---

## 多机与三端异构扩展（可选）

<p align="center">
  <img src="assets/diagrams/zh-CN/multi-node-topology.png" alt="多机与三端异构拓扑：四层对象模型、零守护进程 SSH JSON-RPC 与可选共享 Bus" width="100%" />
</p>

默认单机体验 100% 不变（省略 `--node` 即为本机）。当需要跨机器或跨 **Linux / macOS / Windows** 异构协作时，按需启用多机能力，依然保持**零常驻转发守护进程、零开放监听端口**：

- **四层正交模型**：清晰区分 **运行机器 (`node`)**、**Codex 服务端 (`provider`)**、**Agent 类型 (`harness`)** 与 **会话实例 vs 逻辑地址**，通过 `hmux node inventory --node all --format text` 一键定位全集群对象与在线状态（无心跳线程的 `presence` 三级状态：`armed` / `recent` / `stale`）。
- **对象归属 + 自动路由**：Layer 1（Codex 线程）永远归属具体 `node` 走 SSH；Layer 2（`mail` / `inbox` / `presence`）归属逻辑 `bus`——有可靠共享盘（CephFS / NFSv4）时自动直读写 `busDir`（POSIX `fcntl` 锁 + 混合唤醒），无共享盘或跨 OS 时统一走 SSH JSON-RPC 信封（强制 UTF-8、无远端 shell 拼接、Windows 自动跳过 `ControlMaster`）。
- **两阶段跨机多路 `wait`**：远端 `wait` 以 `peek` 模式返回 `commitToken`，本地先 `flush stdout` 再发 `commit`（at-least-once + 事件 ID 去重），并通过跨平台 `stdin` EOF 监听在断连时即刻清理远端进程；SSH 断流（退出码 `255`）对写操作明确回报 `delivery_unknown`（退出码 `7`）以便按原 `requestId` 安全重试。

详细配置、非对称网络（笔记本无需开 `sshd`）与安全边界见 [docs/multi-node.md](docs/multi-node.md)。

---

## 快速开始

纯 Layer 2 命令（`mail`、`inbox`、`gc` 及纯 `--inbox` 模式的 `wait`）**完全不需要 `codex` 二进制**。

### 1. 离线拉取式邮箱（任意 Agent 组合，零打扰）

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
  --wake-on-marker "::cpr:escalate" --wake-on-marker "::cpr:done" \
  --consumer agy-main --timeout 0
```

### 3. 多 Provider Codex 隔离调度（官方前台 + 第三方后台互通）

```bash
# 检查版本、状态目录、邮箱 scope 与各 Provider 服务存活状态
hmux doctor

# 前台保留官方订阅的 Codex App，同时在后台第三方 Provider 上拉起隔离线程
hmux create --provider my-provider --title "Stage 2 Audit" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --request-id create-1

# 外部 Agent（Gemini / Claude）带来源归属发指令并等待终态回复
hmux --external --as Antigravity send --thread THREAD_ID \
  --message-file /abs/path/brief.txt --mode followup --wait --request-id send-1

# 跨 Provider 派单并在完成后自动把结果回传给官方 App 里的主控线程
hmux send --thread WORK_THREAD --message "请完成阶段 2 核验" \
  --reply-to OFFICIAL_LEAD_THREAD --request-id dispatch-1
```

### 4. 配置中立共享目录与定期瘦身

```bash
# 一次持久化中立共享目录（写入 ~/.config/hmux/config.json，零污染各 Agent home）
hmux config set --state-dir ~/.local/share/agent-bus
hmux config show --format text

# 预览并清理过期回执/日志（自动跳过活跃锁与存活 PID，绝不触碰 mail/ 与 cursors/）
hmux gc --dry-run --format text
hmux gc --max-age-days 14 --format text
```

---

## 安装与技能分布

### 方式一：从 GitHub Release 直接下载便携包安装（推荐，无需 `git clone`）

从 [GitHub Releases](https://github.com/xukp20/codex-provider-runtime/releases) 下载对应的 tar.gz 或 zip，解压后在解压目录运行 `python scripts/install.py --target both`。Gemini/AGY 可以追加 `--external-home ~/.gemini/config`。仅需 CLI 时，下载 wheel 并执行 `python -m pip install <wheel-file>`。

### 方式二：从源码仓库安装

使用 [scripts/install.py](scripts/install.py) 一次性向多端安装自包含代码树、内置依赖（不依赖可编辑源码目录）及相对路径 Skill 软链，且**绝不改动 Codex 配置文件**：

```bash
# 一次同步安装到 Codex、Claude 与 Gemini/AGY 三端（可选 --state-dir 指定中立目录）
python scripts/install.py \
  --target both \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# 验收已安装版本与状态
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py doctor
```

---

## 安全红线

- **绝不向外部 Agent server 主动注入消息**：永不向 AGY/Gemini 或 Claude 内部 server 推送消息；在线唤醒只能由接收方主动挂起 `wait --inbox`，离线 `mail` 100% 拉取式零打扰。
- **绝不重启或替换默认 Codex App**：默认官方 App 不可达时直接报错，不会另起冲突进程。
- **绝不静默切换 Provider**：既有 Codex 线程严格按其记录的 Provider 路由，显式传入冲突 `--provider` 会在投递前拦截。
- **绝不自动审批未知原生请求**：未知 server-to-client 请求保持未应答并明确回报 `waitingForInput`。
- **`--external` 写操作强制来源归属**：外部写必须显式携带 `--as` 或 `--sender`，并在发往 Codex 的正文中附加来源头。
- **独占消费租约与先 flush 后提交**：重复 `--consumer` 监听立即退出 `2`；唤醒输出先刷新至 stdout 再推进磁盘位点。

---

## 文档与验证

### 详细文档

- [docs/architecture.md](docs/architecture.md)：双层架构、目录布局与安全边界
- [docs/messaging.md](docs/messaging.md)：Layer 2 完整指南（`mail`、`inbox`、`wait --inbox`、`gc`、`config`）
- [docs/usage.md](docs/usage.md)：Layer 1 + Layer 2 全量 CLI 手册（线程生命周期、发送模式、`--reply-to`、多路 `wait`）
- [docs/multi-node.md](docs/multi-node.md)：多机 SSH、三端异构（Windows / macOS / Linux）与可选共享 `busDir` 配置指南
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md)

### 本地测试与退出码

```bash
# 运行全部核心单测、离线邮箱、在线门铃、多路 wait、安装与多机测试
pytest -v tests/test_config.py tests/test_mail.py tests/test_inbox_and_multi_wait.py tests/test_tasks.py tests/test_transport.py tests/test_install.py tests/test_multi_node.py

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
- **向后兼容**：保留 `cpr` 入口、`--sender` 别名、单线 `wait` 返回结构与退出码。原生子代理分工使用独立安装的 `codex-delegation` 技能。

---

## 社区交流、反馈与许可

- **提交问题与建议**：欢迎通过 [GitHub Issues](https://github.com/xukp20/codex-provider-runtime/issues) 反馈 Bug 或讨论多 Agent 协作场景。
- **社区交流与认可**：感谢 [LINUX DO](https://linux.do/) 社区的交流与反馈，本项目已于社区 `#开源推广` 板块同步分享。

<p align="center">
  基于 <a href="LICENSE">MIT License</a> 开源发布。
</p>
