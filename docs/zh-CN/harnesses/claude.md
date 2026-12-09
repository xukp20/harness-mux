# Claude Code 配置指南

[English](../../harnesses/claude.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在 Claude Code 安装或 `doctor` 排障时按需阅读。

Claude Code 通过 **第 2 层**（`agent-mailbox`）作为一等对等节点加入 `harness-mux`，同时也可通过 **第 1 层**（`codex-provider-external`）以显式身份归属驱动本地或远端 Codex 线程。

## 1. 能力说明

- **安装的技能**：`agent-mailbox`、`hmux-sessions` 与 `codex-provider-external`。
- **默认目录**：`~/.claude`（可通过 `CLAUDE_CONFIG_DIR` 覆盖）。
- **实时唤醒**：在 Claude Code 内置的后台 Bash 工具中运行 `hmux wait --inbox ...`。当其他 Agent 推送事件时，`hmux wait` 立即将结构化 JSON 刷新到 stdout 并退出，自动唤醒 Claude Code。
- **零侵入设计**：`hmux` 绝不向 Claude Code 内部运行时注入任何消息。

## 2. 安装与验证

```bash
# 安装 harness-mux 到 Claude Code
python scripts/install.py --target claude --python /path/to/python3

# 验证可执行文件检测、技能软链与总线可写性
hmux harness doctor claude --format text

# 可选：预览或修复 Claude 技能软链
hmux harness setup claude --format text
hmux harness setup claude --apply
```

## 3. Claude 专项说明

- **自定义目录支持**：如果设置了 `CLAUDE_CONFIG_DIR`，`scripts/install.py` 与 `hmux harness` 都会自动遵循（也可显式传 `--claude-home` / `--home`）。
- **驱动 Codex 时必须显式署名**：从 Claude Code 向 Codex 发起写入命令时，必须附带 `--external --as Claude`（或 `--sender Claude`）及唯一 `--request-id`，让接收端清晰看到来源。
- **纯第 2 层模式**：如果只用 Claude Code 的 `mail` / `inbox`（本机未装 Codex），`hmux` 绝不会查找 `codex` 二进制或触碰 `~/.codex`。

## 4. 30 秒冒烟测试

在 Claude Code 会话中运行：

```bash
# 1) 注册在线状态并检查离线邮箱
hmux mail check --as claude-smoke --scope smoke --format text

# 2) 在 Claude Code 的后台 Bash 工具中挂载实时监听
hmux wait --inbox coord --consumer claude-smoke --timeout 120

# 3) 从另一终端或 Agent 按响门铃
hmux inbox push --as tester --channel coord \
  --kind milestone --summary "hello claude" --request-id smoke-claude-1
```

后台 `hmux wait` 会立刻带着 `hello claude` JSON 事件返回并唤醒会话。
