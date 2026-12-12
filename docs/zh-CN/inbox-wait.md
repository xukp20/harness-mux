# 实时唤醒通道与统一等待（`hmux inbox` / `hmux wait`）

[English](../inbox-wait.md) | **简体中文**

本文是接收方自挂载门铃通道（`inbox`）、单/多目标 `wait`（混合监听 Codex 线程、非 Codex/ACP 驱动会话与收件箱）、消费者游标租约、语义标记与标准退出码的**唯一权威参考**。

> 实时唤醒完全由接收方自己的后台 `hmux wait` 进程触发，`hmux` 绝不向 Claude、Gemini/AGY、Pi 或 DSH 内部服务注入消息。

## 高频主路径：`inbox push` -> `wait --inbox` -> `ack`

```bash
# 1. 接收方在后台挂载监听（持久化消费者游标，单主独占租约）
hmux wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked --inbox-kind mail \
  --consumer agy-main --timeout 3600

# 2. 发送方推送轻量事件（单条上限 16 KiB，长文档请用 --details-path 传路径）
hmux inbox push --as perf-data --channel lean-coord --kind milestone \
  --summary "阶段 2 已完成" --details-path /abs/path/report.md --request-id ev-1

# 3. 审计历史或手动推进游标（例如跳过积压）
hmux inbox list --channel lean-coord --consumer agy-main --unread-only --limit 20 --format text
hmux inbox ack --channel lean-coord --consumer agy-main --latest
```

- 纯 inbox `wait` 与 `inbox push|list|ack` **完全不依赖 Codex 二进制**，仅写入 `busDir`。
- 未订阅的事件类型（例如只监听 `--inbox-kind blocked` 时发来的 `progress` 心跳）仍会完整落盘供 `inbox list` 审计，不会打断监听方。
- 创建与已有通道名高度相似的新通道时会返回非致命 `warning` 防拼错；桥接阻塞邮件（`mail send --priority blocking --notify-inbox`）会以 `kind: "mail"`、`severity: "warning"` 唤醒。

## 进阶用法：多目标混合 `wait`

在单个后台 `wait` 进程中同时监听多条跨 provider 的 Codex 线程、驱动会话与 inbox 通道：

```bash
# 派发任务前先锚定消费者游标，彻底杜绝 send-to-wait 竞态
hmux --external --as Antigravity send --thread THREAD_A --message "Start phase 1" \
  --consumer agy-main --request-id REQ_1

# 单条命令混合监听 Codex 线程 + 非 Codex/ACP 会话 + inbox + 语义标记
hmux --external wait \
  --thread THREAD_A --thread mac-local:THREAD_B \
  --session claude:SESS_1 --session mac-local:acp:SESS_2 \
  --inbox agy-coord --inbox-kind blocked --inbox-kind done --inbox-kind mail \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

只要使用非 Codex `--session`、传入多于一个目标，或使用 `--inbox` / `--wake-on-marker` / `--consumer` / `--idle-timeout` / `--no-advance` 任一参数，就会自动进入统一事件批次模式（仅单个本地 Codex 等待——通过 `--thread`、`--name` 或 `--session codex:<id>` 且不含上述参数时，才使用单线程退出码 `3`/`4`/`6`）。

- **统一事件批次**：返回退出码 `0`，载荷包含 `status: "events"`、`worst`（`info` | `warning` | `error`）、`events`（全部就绪事件一次排空）、`threads`/`sessions` 快照与 `cursor`。**务必检查 `worst` 与每条 `event.kind`/`severity`**——多目标模式下，即使批次里包含失败事件，进程退出码仍是 `0`（方便主控统一处理整批事件）。
- **语义标记（`--wake-on-marker`）**：默认 `--marker-match line` 匹配 Markdown 代码块外的行首标记（兼容历史 `::cpr:escalate`）；`--marker-match substring` 匹配任意子串并自动对流式增量与终态去重。配置标记后普通完成保持静默，`failed`/`interrupted`/`waitingForInput`/持续断连异常始终唤醒。
- ACP 的 `session_turn_completed` 含 `completionWarning` 时，即使未匹配 `--wake-on-marker` 也会唤醒。批次仍退出 `0`。检查 `severity: "warning"`、`stopReason` 与 `truncated`，再决定是否追问。独立 `wait` 返回 JSON。仅查看实时答复请用 [`watch --format quiet`](drivers.md)。
- **消费者租约、`--no-advance` 与两阶段提交**：游标保存在 `<busDir>/cursors/`，重复 `--consumer` 租约退出 `2`。输出先刷到 stdout 再推进游标；只读查看用 `--no-advance`，两阶段提交用 `--peek` + `hmux commit --token TOKEN`。
- **空闲看门狗（`--idle-timeout SECONDS`）**：监听线程持续空闲超过阈值时发出 `thread_idle_timeout`。
- **门铃模式（`--doorbell`）**：每个通道占 3 个文件（`.jsonl` / `.meta.json` / `.lock`）与 `<busDir>/presence/`。默认 `--doorbell auto` 在 POSIX 本地优先用 `<busDir>/.sock/` Unix 数据报，Windows、共享网络总线或受限沙盒下自动回退为文件轮询；可用 `--doorbell poll|dgram`、`HMUX_SOCKET_DIR` 或 `hmux config set --doorbell-mode poll` 显式控制。

## 标准 `wait` 退出码表

| 退出码 | 单个本地 Codex 线程 `wait`（`--thread`、`--name` 或 `--session codex:<id>`，无多目标选项） | 非 Codex 驱动会话（`--session`）/ 多目标 / `--inbox` / `--consumer` / 标记模式 |
| --- | --- | --- |
| `0` | 已完成或空闲（其他命令为正常成功） | 已收到事件批次——**务必检查 `worst` 与 `events[*].severity`**（驱动会话失败退出 `0` 并携带 `worst: "error"` / `session_turn_failed`；中断退出 `0` 并携带 `worst: "warning"` / `session_turn_interrupted`） |
| `1` | 运行时、传输层或原生 RPC 错误 | 运行时、传输层或原生 RPC 错误 |
| `2` | 命令行参数错误 | 参数错误或重复 `--consumer` 租约冲突 |
| `3` | 目标 Codex 回合失败 | *（作为事件在 `events` 中返回，退出码为 `0`）* |
| `4` | 目标 Codex 回合被中断 | *（作为事件在 `events` 中返回，退出码为 `0`）* |
| `5` | 等待超时（不代表远端回合已停止） | 等待超时 |
| `6` | 等待用户输入 / 未响应的原生反向请求 | *（作为事件在 `events` 中返回，退出码为 `0`）* |
| `7` | 回执状态不明（`delivery_unknown`） | 回执状态不明（`delivery_unknown`） |
| `130` | 本客户端被中断（`Ctrl+C`，远端任务可能仍在运行） | 本客户端被中断（`Ctrl+C`） |

> 若仅需人类/UI 只读观看实时进度（零租约、不推游标），请使用 `hmux watch`（见 [drivers.md](drivers.md)）。清理过期回执与 peek 令牌见 [ops-and-config.md](ops-and-config.md)。
