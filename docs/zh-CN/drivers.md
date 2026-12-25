# 多 Harness 第 1 层驱动指南（`--harness`）

[English](../drivers.md) | **简体中文**

`hmux` 将所有受支持的 CLI Agent 运行时（`codex`、`claude`、`pi`、`agy`、`dsh`、`opencode` 与通用 `acp`）统一为平等的第 1 层 `SessionDriver`，复用同一套 CLI 与 RPC 接口（`create`、`send`、`list`、`read`、`status`、`watch`、`interrupt`、`fork`、`wait`），同时保持 Codex `app-server` 与非 Codex 独立 CLI/ACP 会话完全解耦。

App 原生会话入口见 [Antigravity App Sidecar](harnesses/gemini.md#agy-app)。`agy` 可选 `--backend app` 或 `--backend cli`，下表列出 CLI 能力。

## 架构与单一事实源（SSOT）

- **`codex`（省略 `--harness` 时的默认行为）**：直接实时读取 `codex app-server`（hmux 的 `sessionId` 取自 `thread.id`）。Codex 专属参数见 [codex-threads.md](codex-threads.md)。
- **非 Codex 与 ACP 驱动（`claude`、`pi`、`agy`、`dsh`、`opencode`、`acp`）**：
  - 本地与跨机 SSH `driver.*` RPC 均**零 Codex 依赖**。
  - 每轮任务经独立 `_driver-run` 后台执行器运行（`0600` 临时 prompt 文件读后即删、二进制 UTF-8 LF `stdin`、独立 `stderr.log`）。
  - 节点本地 `<stateDir>/sessions/<harness>/<sessionId>/` 仅保存轻量运行态覆盖层（`session.json`、`events.jsonl`、`stderr.log`），原生历史由各 CLI 自身管理并通过 `nativeSessionId` 续接。
  - 双 PID 追踪配合 Windows Job Object / `taskkill /T /F` 与 POSIX `setsid` + `killpg`，`hmux interrupt` 可连根终止整个进程树。

## 驱动能力矩阵

| Harness | 传输方式 | `fork` | `--provider` | `--effort` | `--permission-mode` | 二进制环境变量 / 配置覆盖 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `codex` | `app-server`（SSOT） | 支持 | 支持 | 支持 | 不支持 | `--binary` / `drivers.codex.binary` |
| `claude` | 独立 CLI（`stream-json`） | 支持 | 不支持 | 不支持 | 支持 | `HMUX_CLAUDE_BINARY` / `drivers.claude.binary` |
| `pi` | 独立 CLI（`--mode json`） | 支持 | 支持 | 支持 | 不支持 | `HMUX_PI_BINARY` / `drivers.pi.binary` |
| `agy`（`gemini`） | 独立 CLI（`stream-json`） | 不支持 | 不支持 | 支持 | 支持 | `HMUX_AGY_BINARY` / `drivers.agy.binary` |
| `dsh` | 独立 CLI（`--json -`） | 不支持 | 不支持 | 不支持 | 支持 | `HMUX_DSH_BINARY` / `drivers.dsh.binary` |
| `opencode` | 独立 CLI（`run --format json`） | 不支持 | 不支持 | 不支持 | 不支持 | `HMUX_OPENCODE_BINARY` / `drivers.opencode.binary` |
| `acp` | 纯标准库 ACP stdio（`--agent <profile>`） | 不支持 | 不支持 | 不支持 | 支持 | `drivers.acp.profiles.<name>` |

- **严格流校验与抗漂移兜底**：`opencode` 要求原生会话 ID 与明确终态事件，响应 ID 不匹配时本轮标为失败且保留原绑定；其他独立驱动使用有界的通用 JSON/文本兜底（`schemaFallback: true`）。
- **快速失败**：目标二进制缺失（`HarnessNotInstalledError`）或调用不支持能力（`UnsupportedCapabilityError`，如对 `claude` 传 `--provider` 或对非 Codex 用 `--reply-to`）均退出 `2`。
- **归属规则**：直接运行 `hmux create --harness ...` 无需身份参数；若开启全局 `--external`，写入必须显式带 `--as <NAME>` 或 `--sender`（读取无需）。
- 所有 Harness 均支持[标题、标签与来源](session-organization.md)。Claude（非 `--resume`）和 Pi 首启透传 `--name`。ACP 仅在声明能力时对新会话发送 `session/set_title`。AGY、DSH 与 OpenCode 仅保存覆盖层标题。非 Codex 后续 `rename --session HARNESS:ID` 只改覆盖层。
- **省略分叉消息也可能产生费用。** Claude/Pi 会自动提交 `Continue from forked context.`，Codex 只建分支。检查 `firstTurnRequested`、`implicitPrompt` 和 `forkWarning`。请求首轮不代表已推理或扣费。旧回执中这些字段为 null 时请核查。无消息 `fork` 不能加 `--wait`。

## OpenCode

`opencode` 既可走原生 CLI 驱动，也保留 ACP profile。原生驱动通过 `stdin` 传递提示词并严格校验原生会话 ID（`--session`）。

```bash
hmux harness doctor opencode --format text
hmux create --harness opencode --message "检查测试覆盖率" --wait
```

## 日常用法与顺手快捷键

```bash
# 查看已安装的驱动与 ACP 适配器（零子进程拉起，100% 只读）
hmux harness doctor --format text

# 一次性用完即清会话，仅输出最终回复正文
hmux create --harness claude --ephemeral --wait --format quiet --message "总结本仓库结构"

# 管道传入 diff 并拼接追问指令，支持 `--session last` 与唯一短前缀
git diff | hmux send --session last --message-file - --message "检查边界条件" --request-id req-1 --wait --format quiet

# 多 provider Pi 会话；跨全部 harness 统一列表
hmux create --harness pi --provider openai --model gpt-5 --effort high --message "重构解析器"
hmux list --harness all --limit 10 --format text

# 查看状态、读取事件（返回不透明 nextCursor）、等待或中断
hmux status --session <ID> --format text
hmux read --session <ID> --limit 50 --format text
hmux wait --session <ID> --timeout 1800               # 多目标等待、租约与退出码见 inbox-wait.md
hmux interrupt --session <ID>

# 跨节点 SSH 远程执行（走 `driver.*` RPC）
hmux --node mac-local create --harness agy --message "运行 macOS 构建检查" --wait
```

多目标混合 `wait` 与标准退出码见 [inbox-wait.md](inbox-wait.md)；`config set --driver-*` 与 `gc` 维护见 [ops-and-config.md](ops-and-config.md)。

### 只查看最后一轮

```bash
hmux read --session claude:SESSION_ID --last --format text
hmux read --thread THREAD_ID --last --format quiet
```

| 目标 | `read --limit N` | `--limit 0` | `--last` |
| --- | --- | --- | --- |
| Codex | 最近 N 轮，按时间正序 | 仅元数据 | 末轮，含进行中的回合 |
| 非 Codex / ACP | 末 N 个事件。指定 `--cursor` 时取游标后前 N 个 | 不限事件数 | 当前或末轮的全部可用事件 |

`--last` 与 `--limit`、`--cursor` 互斥。Codex 拒绝游标。非 Codex 日志轮转可能留下 `gaps`，请沿用 `nextCursor`。`--last --format quiet` 仅在会话非活跃且末轮成功结束时输出该轮最终答复。ACP 要求 `stopReason=end_turn`。若终态事件只保留长答复的尾部，则从该轮留存的增量事件还原正文。

## 通用 ACP 协议驱动（`--harness acp --agent <profile>`）

纯 Python 标准库实现的 [Agent Client Protocol (ACP)](https://agentclientprotocol.com) stdio JSON-RPC 2.0 驱动，保持 `<node>:acp:<sessionId>` 三段寻址。除非配置了 `drivers.acp.defaultAgent`，调用时须指定 `--agent <profile>`。

### 内置与自定义 ACP Profile

内置 Profile 严格只解析本机二进制（绝不运行时 `npx` 联网下载）：

| Profile（`--agent`） | 默认本地命令 |
| :--- | :--- |
| `cursor` | `cursor-agent acp` |
| `opencode` | `opencode acp` |
| `copilot` | `copilot --acp --stdio` |
| `gemini-cli` | `gemini --acp` |
| `qwen` | `qwen --acp` |
| `droid` | `droid exec --output-format acp` |

可在 `~/.config/hmux/config.json` 中新增或覆盖自定义 Profile：

```json
{
  "drivers": {
    "acp": {
      "defaultAgent": "cursor",
      "initTimeout": 15,
      "profiles": {
        "my-agent": {
          "command": ["/abs/path/to/my-agent", "--acp"],
          "permissionPolicy": "deny",
          "initTimeout": 20
        }
      }
    }
  }
}
```

### ACP 驱动强制落地的 5 条生命周期护栏

1. **本地二进制**。不在运行时用 `npx` 下载。握手使用独立的 `initTimeout`，默认 15 秒。
2. **回放隔离**。恢复阶段只接收匹配的会话元数据，历史输出不会重复写入或唤醒 `wait`、`watch`。
3. **权限应答**。按命令行、已保存会话、配置档、驱动的顺序选择策略，默认拒绝。恢复阶段拒绝授权。
4. **[ACP v1 续接](acp-v1.md)**。优先用 `session/resume`，仅支持加载时用 `session/load`。两者均不支持时标记 `singleTurnOnly`，后续发送前重新探测。
5. **最小客户端面与优雅中断**：不向适配器暴露客户端 `fs`/`terminal` 能力（意外回调回 `-32601`）；`hmux interrupt` 先发 `session/cancel` 给宽限期，再按需连根清理整个进程树。

### ACP 停止原因

查看回合的 `stopReason`、`truncated` 和 `completionWarning`。会话中对应 `lastStopReason`、`lastTruncated`、`lastCompletionWarning`。`end_turn` 表示正常完成。`max_tokens` 和 `max_turn_requests` 表示达到上限（`truncated: true`）。未知、无效或缺失原因时 `truncated` 为 null。达到上限或无法判定原因时会发出警告，仍然退出 `0`，不会自动续跑。`cancelled` 为中断（`4`），`refusal` 为拒绝权限或失败（`3`）。

`create/send --wait`、`read` 和 `watch` 使用 `--format quiet` 时，stdout 只放正文。即使没有正文，stderr 仍会报告 `Warning: ACP stopReason=...`。独立 `wait` 的事件批次规则见 [inbox-wait.md](inbox-wait.md)。

## 只读实时流：`hmux watch` vs `hmux wait`

- **`hmux wait` 等结果（面向 Agent）**：获取独占 `CursorStore.lease`，推进消费游标，支持混合监听 Codex 线程、驱动会话与 `inbox` 通道。
- **`hmux watch` 看进度（面向人类 / UI）**：严格**只读**——零租约、绝不修改游标或签收状态、绝不触碰 `mail`/`inbox`，`Ctrl+C` 随时安全退出且绝不中断后台任务。

```bash
hmux watch --session last --format text
hmux --node mac-local watch --session acp:<SESSION_ID> --format json
```

Codex 的 `watch --format json` 每行输出一条记录。按 `(turnId, itemId)` 应用 `event.update`，`initial` 给出全文，`append` 仅追加后缀，`replace` 用新全文覆盖旧值。空占位不清空内容。结束时输出一条 `done`。文本模式用 `[replace itemId]` 标记改写。

`watch --format quiet` 从最新回合开始等待完成，每轮只输出一次最终答复。`--follow` 继续观察后续回合。超时（`5`）、失败（`3`）或中断（`4`）不会输出缓存中的半句。`Ctrl+C` 退出 `130`。
