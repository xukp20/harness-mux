# Gemini / Antigravity (AGY) 配置指南

[English](../../harnesses/gemini.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在 Gemini / AGY 安装或 `doctor` 排障时按需阅读。

Gemini CLI 与 Antigravity（AGY）通过 **第 2 层**（`agent-mailbox`）加入 `harness-mux`，并可通过 **第 1 层**（`codex-provider-external`）向本地或远端 Codex 线程派发带显式归属的任务。

## 1. 能力说明

- **安装的技能**：`agent-mailbox`、`hmux-sessions` 与 `codex-provider-external`。
- **默认目录**：`~/.gemini/config`（可通过 `GEMINI_CONFIG_DIR` 或 `--external-home` 覆盖）。
- **可执行文件发现**：`hmux harness doctor gemini` 优先检测 `gemini`，不存在时自动回退检测 `agy`。
- **实时唤醒**：以异步后台命令运行 `hmux wait --inbox ...`（或多目标 `hmux --external wait --thread ... --inbox ...`）；stdout 刷新退出后宿主立即自动唤醒。

## 2. 安装与验证

```bash
# 安装 harness-mux 到 ~/.gemini/config（或自定义 GEMINI_CONFIG_DIR）
python scripts/install.py \
  --target external \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# 检查可执行文件、技能软链与总线可写性
hmux harness doctor gemini --format text

# 可选：预览或修复 Gemini 技能软链
hmux harness setup gemini --format text
hmux harness setup gemini --apply
```

若同时使用多个 harness，执行 `--target all --external-home ~/.gemini/config` 可一次性同步全部 5 个目录。

## 3. Gemini / AGY 专项说明

- **单进程混合监听 Codex 线程与收件箱**：AGY 主控可以在同一个后台 `hmux --external wait` 进程里同时监听多个 Codex 工作线程（跨官方与第三方 provider）以及自己的 `inbox` 通道。
- **显式归属**：向 Codex 发送任务时使用 `--external --as Antigravity`（或 `--as Gemini`）加唯一 `--request-id`。
- **无内部服务注入**：其他 Agent 仅通过推送到已布防的 `inbox` 通道或发送离线 `mail` 与 AGY 协作。

## 4. 30 秒冒烟测试

```bash
# 1) 检查离线邮箱并确认总线路径
hmux mail check --as gemini-smoke --scope smoke --format text

# 2) 挂载异步后台监听
hmux wait --inbox coord --consumer gemini-smoke --timeout 120

# 3) 从另一终端或 Agent 按响门铃
hmux inbox push --as tester --channel coord \
  --kind milestone --summary "hello gemini" --request-id smoke-gemini-1
```

更多用法参见 [../messaging.md](../messaging.md)（`--wake-on-marker` 与 `--notify-inbox` 工作流）。
