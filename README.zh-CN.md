<div align="center">

# `harness-mux` (`hmux`)

**统一多 Harness Agent 调度运行时（`codex`、`claude`、`pi`、`agy`、`dsh`、`opencode` + 通用 `acp`）、零侵入对等协作总线（`mail` + `inbox`）与跨 Linux / macOS / Windows 按需反向 SSH 隧道管理器。**

<p>
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

<p>
  <img src="https://img.shields.io/badge/version-1.3.1-blue?style=flat-square" alt="Version 1.3.1" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/harnesses-Codex%20%7C%20Claude%20%7C%20Gemini%20%7C%20DSH%20%7C%20Pi%20%7C%20OpenCode%20%7C%20ACP-0f766e?style=flat-square" alt="Codex, Claude, Gemini, DSH, Pi, OpenCode, ACP" />
  <img src="https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-1f2937?style=flat-square" alt="Linux, macOS, Windows" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#核心能力">核心能力</a> ·
  <a href="#已接入的-harness">支持矩阵</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#安装">安装</a> ·
  <a href="#文档地图">文档地图</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/zh-CN/overview-architecture.png" alt="Harness Mux 全景架构图" width="100%" />
</p>

---

## v1.3.1 新功能

AGY App 现在会在核对长输入时读取同一会话对应行的完整记录，避免把截断文本误判为历史分叉。全文缺失或不一致时，仍会拒绝确认该轮。

## v1.3.0 新功能

- **原生 OpenCode 驱动**。用 `hmux create --harness opencode --message "检查测试覆盖率" --wait` 直接启动会话。原有 ACP 接入方式继续可用。[接入指南](docs/zh-CN/drivers.md#opencode)
- **合并普通任务回执**。发送方使用 `hmux queue publish` 时，同一来源、不同主题的结果可共用一条仍在排队的通知。接收方可分批读取、逐条确认。`send --mode queue` 的行为保持不变。[队列指南](docs/zh-CN/codex-queue.md)
- **本地任务失败提醒**。从 Codex 派发本机非 Codex 任务时，在带消息的 `create`、`send` 或 `fork` 上添加 `--notify-failure "$CODEX_THREAD_ID"`。执行器记录 `failed`、`permission_denied` 或 `delivery_unknown` 后，按本轮 ID 向本机 Codex 队列发送一次失败事件，仅包含驱动、会话、轮次与状态。成功、主动中断和等待输入保持静默。仅本轮生效。投递未确认时可用 `hmux read` 查看警告。执行器自身被强杀时需用 `hmux status` 核查。

## 核心能力

`harness-mux` 将单机或跨 Linux / macOS / Windows 的异构 AI 编码 Agent 串成一个协作网络——**不修改宿主一行代码，也无需部署常驻公网中继守护进程**：

1. **平等的第 1 层多 Harness 调度 + 通用 ACP（`--harness`）**：通过同一套 CLI（`create`、`send`、`list --harness all`、`read`、`status`、`watch`、`interrupt`、`fork`、`wait`）在本地或跨 SSH 驱动 6 款零适配器原生驱动（`codex`、`claude`、`pi`、`agy`、`dsh`、`opencode`），以及任意兼容 [Agent Client Protocol (ACP)](https://agentclientprotocol.com) 的工具（`--harness acp --agent <profile>`）。非 Codex 驱动**完全不依赖 `codex` 二进制**；Codex 继续直连原生 `app-server` 单一事实源，并允许官方订阅 Codex App 与后台第三方 Provider 隔离共存互通。
2. **零侵入的第 2 层对等协作总线（`mail` + `inbox`）**：任意 Agent 组合皆可使用**离线拉取式邮箱 `mail`**（从不打断，单 scope 恒定 4 文件）或**接收方自声明 `inbox` 门铃唤醒**（POSIX `AF_UNIX` 数据报零轮询，Windows / 沙箱自动平滑降级；单目录 `busDir` 沙箱隔离；绝不向外部 Agent server 反向注入）。
3. **零守护进程跨机互通 + 按需反向隧道（`hmux node` / `hmux tunnel`）**：直接复用现有 OpenSSH 配置（`~/.ssh/config`、密钥、`ProxyJump`）跨三端通信。处于 NAT 后的工作站或笔记本可通过 `hmux tunnel up` 按需建立纯回环反向隧道（还支持免 root/管理员权限的 `hmux tunnel autostart` 登录自动重连）。
4. **默认安全与版本抗漂移**：只读体检（`doctor`、`harness doctor`）、预览审批门禁（`--dry-run` + 确定性 `planHash`）、独占消费租约锁，以及浅层通用 JSON/文本兜底（`schemaFallback`），从容应对上游 CLI 格式升级。

---

## 已接入的 Harness

<p align="center">
  <img src="assets/diagrams/zh-CN/supported-harnesses.png" alt="已接入的 Agent Harness 列表" width="100%" />
</p>

| Harness | Layer 1 驱动（`--harness`） | Layer 2 总线（`mail` / `inbox`） | 已实测版本 / 内置 Profile | 独立配置手册 |
| --- | --- | --- | --- | --- |
| **Codex** | 原生 `app-server` 单一事实源 + 多 Provider 隔离 | 完整支持（`agent-mailbox`） | `0.162.0` – `0.174.0`（三平台历史验证）<br>`0.177.3`（Linux 本机协议核对与隔离测试） | [docs/zh-CN/harnesses/codex.md](docs/zh-CN/harnesses/codex.md) |
| **Claude Code** | 原生后台 CLI（`stream-json`、`fork`、`--permission-mode`） | 完整支持（`agent-mailbox`） | `2.1.337` – `2.1.339`（Win/Linux/macOS） | [docs/zh-CN/harnesses/claude.md](docs/zh-CN/harnesses/claude.md) |
| **Gemini / AGY** | App Sidecar 或后台 CLI（`agy` `stream-json`、`--effort`、`--permission-mode`） | 完整支持（`agent-mailbox`） | `agy 1.5.26`（Win/Linux/macOS） | [docs/zh-CN/harnesses/gemini.md](docs/zh-CN/harnesses/gemini.md) |
| **DSH** | 原生后台 CLI（`--profile headless --json`、`--permission-mode`） | 完整支持（`agent-mailbox`） | `0.2.2-rc.5`（Win/Linux/macOS） | [docs/zh-CN/harnesses/dsh.md](docs/zh-CN/harnesses/dsh.md) |
| **Pi** | 原生后台 CLI（`--mode json`、`--provider`、`--effort`、`fork`） | 完整支持（`agent-mailbox`） | `0.73.0`、`1.8.0`（Win/Linux/macOS） | [docs/zh-CN/harnesses/pi.md](docs/zh-CN/harnesses/pi.md) |
| **OpenCode** | 原生后台 CLI（`run --format json`） | 完整支持（`hmux` CLI） | 驱动模拟测试 | [OpenCode 指南](docs/zh-CN/drivers.md#opencode) |
| **ACP（通用协议）** | 纯标准库 ACP JSON-RPC 2.0 over stdio（`--harness acp --agent <profile>`） | 完整支持（`hmux` CLI） | 内置 `cursor`、`opencode`、`copilot`、`gemini-cli`、`qwen`、`droid` + 自定义 `config.json` | [docs/zh-CN/drivers.md](docs/zh-CN/drivers.md) |
| **Shell / CI** | — | 完整支持（`hmux` CLI） | 任意 POSIX / PowerShell | [docs/zh-CN/harnesses/README.md](docs/zh-CN/harnesses/README.md) |

> 运行 `hmux harness doctor --format text` 可只读检查六款原生驱动和本机 ACP 配置。OpenCode 直接使用 CLI，无需安装技能。其他支持技能的宿主可用 `hmux harness setup <name>` 预览变更，并用 `--revert` 恢复备份。表中版本仅供参考。

---

## 快速开始

### 1. 本地或跨机驱动任意 Harness（Layer 1）

```bash
# 拉起后台 Claude 或 Pi 会话（无需安装 codex）
hmux create --harness claude --cwd /abs/repo --permission-mode accept-edits \
  --message "审查鉴权改动，并在完成后输出 READY。" --consumer lead --wait

# 幂等追问并按文本标记唤醒（支持 line / substring 匹配）
hmux send --session <SESSION_ID> --message "补充单元测试。" --request-id req-2 --consumer lead
hmux wait --session claude:<SESSION_ID> --wake-on-marker READY --marker-match substring --consumer lead

# 统一盘点所有 Harness 会话、只读实时看进度、或直接调用 ACP 生态工具
hmux list --harness all --limit 10 --format text
hmux watch --session last --format text
hmux create --harness acp --agent cursor --cwd /abs/repo --message "审查本次 diff" --wait --format quiet
git diff | hmux send --session last --message-file - --message "检查边界条件" --wait --format quiet
hmux create --harness claude --ephemeral --wait --format quiet --message "总结 README.md"
hmux --node mac-mini create --harness pi --provider openai --model gpt-5 --message "运行检查" --wait
```

### 2. 对等通信：离线邮箱与在线门铃（Layer 2）

```bash
# 离线拉取式邮箱（零打扰；首次写给新收件人需加 --new 防拼写错误）
hmux mail send --as worker-a --scope myproj --to lead --new --subject "阶段 1 就绪" --body "详见 report.md"
hmux mail check --as lead --scope myproj --format text
hmux mail read --id m-1 --scope myproj --format md
hmux mail ack --as lead --scope myproj --id m-1

# 接收方自声明实时门铃（POSIX 零轮询，Windows/沙箱自动降级）
hmux wait --inbox coord --inbox-kind blocked --inbox-kind milestone --consumer lead --timeout 3600
hmux inbox push --as worker-a --channel coord --kind milestone --summary "测试全部通过" --request-id ev-1
```

### 3. 按需回环 SSH 反向隧道（NAT 后工作站）

```bash
# 预览自适应配置，随后向跳板机拉起纯回环反向隧道
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --dry-run --format text
hmux tunnel up win-laptop --register-as win-laptop --remote-os windows --reconnect
hmux tunnel status win-laptop
hmux tunnel down win-laptop
```

### 4. Codex 多 Provider 隔离协同

```bash
# 前台保留官方订阅 Codex App，同时后台第三方 Provider 独立跑任务并自动回传
hmux create --provider my-provider --title "深度审查" --cwd /abs/repo --model gpt-6.2-sol --effort high
hmux send --thread <WORK_THREAD> --message "核验边界条件" --reply-to <OFFICIAL_LEAD_THREAD>
hmux models --provider my-provider --format text
hmux read --thread <WORK_THREAD> --last --format quiet
```

若指定 `--permission-mode`，Codex 命令会拒绝执行并退出 `2`。默认任务具有完全访问权限且不请求审批。单线程归档、恢复和可能产生费用的异步压缩见 [Codex 线程操作参考](docs/zh-CN/codex-threads.md)。

---

## 安装

### 方式一：GitHub Release 便携包（推荐，含全部 Skill，安装时拉取依赖）

从 [GitHub Releases](https://github.com/xukp20/harness-mux/releases) 下载 `harness-mux-v1.3.1-bundle.tar.gz`（或 `.zip`），解压后执行：

```bash
python scripts/install.py --target all --external-home ~/.gemini/config
```

### 方式二：仅安装 CLI Wheel

```bash
python -m pip install harness_mux-1.3.1-py3-none-any.whl
hmux doctor
```

### 显式一键升级（绝不做后台静默自更新）

```bash
hmux upgrade --check --format text          # 只读检查最新 GitHub Release（零副作用）
hmux upgrade --format text                  # 强制校验 SHA256SUMS.txt 后自动升级 tool-sources 与 wheel
hmux upgrade --from-file ./bundle.tar.gz    # 内网/离线主机从本地包升级
hmux --node mac-local upgrade --format text # 本机校验后经 SSH 推送升级远端已登记节点
```

> **从 0.x 升级请先安装 0.10.3。** 排空在途写入，按[迁移指南](docs/zh-CN/session-organization.md#升级与降级)更新旧命令和配置，再执行 `hmux upgrade --version 1.0.0 --accept-breaking`。直接用 pip 安装 wheel 会绕过护栏。

---

## 文档地图

| 专题文档 | 核心内容 |
| --- | --- |
| [会话组织与外部归属](docs/zh-CN/session-organization.md) | 标签、来源、标题、正文前缀、Codex 分区与可撤销归档 |
| [多 Harness 驱动指南](docs/zh-CN/drivers.md) | Layer 1 `--harness codex\|claude\|pi\|agy\|dsh\|opencode\|acp`、ACP 协议配置与红线、能力矩阵、`watch` 与 `wait`、`schemaFallback` |
| [Codex 队列与批量回执](docs/zh-CN/codex-queue.md) | 合并普通任务回执，逐项确认，保留人工消息顺序 |
| [Codex 第 1 层线程参考](docs/zh-CN/codex-threads.md) | Codex `doctor`、`server`、`create/fork/resume`、`send --mode`、`--reply-to`、`defaultProviderMode`、`--external` 署名 |
| [离线邮箱指南](docs/zh-CN/mail.md) | Layer 2 零打扰拉取式 `hmux mail`（`send/check/list/read/ack`）、`--scope`、`--broadcast`、`--notify-inbox`、64 KiB 护栏 |
| [实时门铃与统一 `wait`](docs/zh-CN/inbox-wait.md) | `hmux inbox`、单/多目标 `wait`、`--consumer` 租约、`--wake-on-marker`、`--doorbell`、标准退出码（`0`–`130`） |
| [消息总线与 4-Skill 总览](docs/zh-CN/messaging.md) | Layer 2 总览、Mail vs Inbox 对比、4 个正交 Skill 分工（`agent-mailbox`、`hmux-sessions`、`codex-provider-external`、`codex-provider-tasks`） |
| [多节点与三端异构指南](docs/zh-CN/multi-node.md) | 零守护进程 SSH JSON-RPC、四层实体模型（`node`/`provider`/`harness`/`session`）、可选共享 `busDir` |
| [按需反向 SSH 隧道指南](docs/zh-CN/tunnel.md) | `hmux tunnel setup / up / down / status / list`、回环核验、桥接临时注册、用户级 `tunnel autostart` |
| [运维、配置、清理与升级](docs/zh-CN/ops-and-config.md) | 持久化 `config`、1.0 迁移、`hmux gc`、显式 `hmux upgrade`、独立 `codex-delegation` |
| [CLI 使用索引](docs/zh-CN/usage.md) | 全局选项速查与各单主题参考卡片直达入口 |
| [架构与安全边界](docs/zh-CN/architecture.md) | 目录布局、Codex 多 Provider 隔离、门铃机制与安全红线 |
| [Windows 平台指南](docs/zh-CN/windows.md) | Codex Desktop `stdio://` 共存、Win32 ACL 私有目录、PowerShell / OpenSSH 排查 |
| [各 Harness 接入指南](docs/zh-CN/harnesses/README.md) | [Codex](docs/zh-CN/harnesses/codex.md)、[Claude Code](docs/zh-CN/harnesses/claude.md)、[Gemini/AGY](docs/zh-CN/harnesses/gemini.md)、[DSH](docs/zh-CN/harnesses/dsh.md)、[Pi](docs/zh-CN/harnesses/pi.md) 独立手册 |

更多参考：[CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md) · [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md)

---

## 参考项目与致谢

- **[Agent Client Protocol (ACP)](https://agentclientprotocol.com)** — 开放的 stdio JSON-RPC Agent 协议标准，现已由 `hmux --harness acp --agent <profile>` 原生支持。
- **[`openclaw/acpx`](https://github.com/openclaw/acpx)** — 无头 ACP CLI 客户端，其在静默输出（`--format quiet`）、标准输入管道拼接、只读会话流以及 ACP 生命周期边界处理方面的设计为 `v0.9.0` 提供了很好的启发。
- **[`xukp20/codex-delegation`](https://github.com/xukp20/codex-delegation)** — Codex 原生子代理分工提示词参考仓。

---

## 验证、兼容性与开源许可

- **运行测试**：`pytest -v`（传入 `HMUX_TEST_BINARY=/path/to/codex pytest -v` 可同时跑原生 Codex App Server 集成测试）。
- **环境要求**：Python `3.11+`，支持 Linux、macOS 与 Windows。
- **社区与反馈**：欢迎在 [GitHub Issues](https://github.com/xukp20/harness-mux/issues) 提建议或反馈问题；感谢 [LINUX DO](https://linux.do/) 社区的交流与支持。

<p align="center">
  基于 <a href="LICENSE">MIT License</a> 开源发布。
</p>
