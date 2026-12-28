# Harness 接入配置指南

[English](../../harnesses/README.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在宿主安装、`doctor` 诊断或沙盒权限排障时按需阅读。

`harness-mux`（`hmux`）通过统一、零侵入的协作总线（**第 2 层**）连接异构编程 Agent，同时保持原生 Codex 多 provider 控制（**第 1 层**）严格按需启用。

所有已接入的 harness 共用同一套 CLI、同一个中立总线目录，以及同一套无破坏性的 `hmux harness` 诊断与配置助手。

<p align="center">
  <img src="../../../assets/diagrams/zh-CN/supported-harnesses.png" alt="已接入的 Agent Harness 列表：Codex、Claude Code、Gemini/AGY、DSH、Pi 与本地脚本" width="100%" />
</p>

## 已支持 Harness 一览

| Harness | 默认目录 / 覆盖变量 | 离线邮件与实时门铃 | 异步唤醒机制 | 详细指南 |
| --- | --- | --- | --- | --- |
| **Codex** | `~/.codex`（`CODEX_HOME`） | 支持（`agent-mailbox`） | 原生后台 Shell + 第 1 层 RPC | [codex.md](codex.md) |
| **Claude Code** | `~/.claude`（`CLAUDE_CONFIG_DIR`） | 支持（`agent-mailbox`） | 内置后台 Bash 工具 | [claude.md](claude.md) |
| **Gemini / AGY** | `~/.gemini/config`（`GEMINI_CONFIG_DIR`） | 支持（`agent-mailbox`） | 内置异步后台命令 | [gemini.md](gemini.md) |
| **DSH** | `~/.dsh`（`DSH_HOME`） | 支持（`agent-mailbox`） | 内置 `bash(run_in_background=true)` + `--add-dir` | [dsh.md](dsh.md) |
| **Pi** | `~/.pi/agent`（`PI_CODING_AGENT_DIR`） | 支持（`agent-mailbox`） | 可选 `npm:pi-async@0.5.4` 扩展 | [pi.md](pi.md) |
| **OpenCode** | `$XDG_DATA_HOME/opencode`（默认 `~/.local/share/opencode`） | 支持（`hmux` CLI） | 外部脚本运行 `hmux wait --inbox` | [原生驱动](../drivers.md#opencode) |
| **Shell / CI 脚本** | 任意目录 | 支持（`hmux mail` / `inbox`） | 阻塞式 `hmux wait --inbox` | [../messaging.md](../messaging.md) |

## 通用安装与诊断

### 1. 安装运行时与技能

在 Release 离线包或克隆后的仓库根目录中执行：

```bash
# 一次性同步安装到全部 5 个支持的 harness
python scripts/install.py \
  --target all \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# 或仅安装到单个 harness（codex | claude | pi | dsh | external）
python scripts/install.py --target dsh --python /path/to/python3
```

如需将总线目录独立放在各 Agent 目录之外，可额外追加 `--state-dir /path/to/shared-bus`。

### 2. 检查已安装的 Harness（严格只读）

```bash
# 列出所有内置 harness 适配器及检测状态
hmux harness list --format text

# 诊断全部 harness（或指定单个：codex | claude | gemini | dsh | pi | opencode）
hmux harness doctor --format text
hmux harness doctor dsh --format text
```

`hmux harness list` 与 `hmux harness doctor` **100% 只读**：仅检查可执行路径、技能软链、静态配置文件与总线目录可写性，不会启动任何 harness 子进程或改动宿主机配置。

### 3. 带备份与回滚的安全引导配置

```bash
# 1) 预览拟议变更（默认干跑，不落盘）
hmux harness setup <name> --format text

# 2) 交互确认后执行（脚本中可加 --yes）
hmux harness setup <name> --apply

# 3) 随时预览并回滚到最近一次备份
hmux harness setup <name> --revert --format text
hmux harness setup <name> --revert --apply
```

`hmux harness setup` 的安全保障：
- **预览优先**：未显式传入 `--apply` 并确认（或提供 `--yes`）前绝不写入磁盘。
- **备份与回滚**：每次写入前都会把受影响路径快照保存至 `<home>/.hmux-backups/<name>-<UTC时间戳>-<id>/manifest.json`（由 `<home>/.hmux-backups/setup.lock` 串行保护）。
- **零静默宿主修改**：若目标 harness 目录尚未安装本地自包含的 `tool-sources/harness-mux`，`setup` 会直接打印安装提示，绝不跨无关目录乱建链接。

## 接入新的 Harness 适配器

所有 harness 均以轻量、自包含的适配器注册在 `src/harness_mux/harnesses/` 下：

1. 在 `src/harness_mux/harnesses/<name>.py` 中实现适配器（提供检测、只读诊断与配置计划）；
2. 在 `src/harness_mux/harnesses/registry.py` 中注册；
3. 在 `src/harness_mux/presence.py` 中补充基于环境变量的会话识别（严禁错误继承其他 harness 的会话 ID）；
4. 在 `tests/test_harnesses.py` 中补齐静态诊断、预览/应用/回滚与沙盒隔离测试。

详见 [../architecture.md](../architecture.md)（第 1 层 / 第 2 层边界）与 [../messaging.md](../messaging.md)（完整 `mail` / `inbox` 命令参考）。
