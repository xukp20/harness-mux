# 本地多 Agent 消息总线（`mail` / `inbox` / `wait` / `gc`）

[English](../messaging.md) | **简体中文**

`harness-mux` 的第 2 层是一套对等、基于本地/共享文件系统的通用协作总线，供 Codex、Claude Code、Gemini/AGY、Pi、DSH 与 Shell 脚本平等使用，**完全不依赖 Codex 二进制或 App Server**。`cpr` 在 `v0.x` 中继续兼容。

它提供两个正交原语：

| 原语 | 投递模型 | 是否打断接收方 | 适用场景 |
| --- | --- | --- | --- |
| **`hmux mail`** | 纯拉取、按 scope 持久化邮箱 | 永不打断（零干扰） | 任务交接、需求说明、设计裁决、广播通知、按读者已读回执 |
| **`hmux inbox` + `wait --inbox`** | 接收方主动挂载的持久门铃通道 | 仅在接收方挂载 `wait` 时唤醒 | 实时阻塞上报、升级求助、里程碑通知、指向邮件的加急提醒 |

> 实时唤醒完全由接收方自己挂载的后台 `wait --inbox` 进程完成，`harness-mux` 绝不向 Claude、Gemini/AGY、Pi 或 DSH 内部服务注入消息。

<p align="center">
  <img src="../../assets/diagrams/zh-CN/wakeup-and-messaging.png" alt="底层通信流程：实时门铃唤醒与零打扰离线邮箱" width="100%" />
</p>

## 内置 3 个核心 Skill 分工

| Skill | 安装端 | 定位与核心能力 | 与其他 Skill 的区别 |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex、Claude、Gemini/AGY、DSH、Pi | **Layer 2 通用本地协作总线**：离线 `mail`、在线门铃 `inbox` + `wait --inbox`、`gc --bus-only` | **零 Codex 依赖**，严格限定在 `busDir` 内（沙箱安全） |
| **`codex-provider-external`** | Claude、Gemini/AGY、DSH、Pi | **Layer 1 外部直驱 Codex**：带 `--external --as <身份>` 查询、创建、分叉、发送、打断与多路监听 Codex 线程 | 专供**非 Codex 宿主调度 Codex**，写操作强制附带来源归属头 |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex 多 Provider 编排**：隔离额外 Provider 服务、单任务模型/推理强度/上下文窗口覆盖、`--reply-to` | 仅在需要显式 Provider 路由或单任务参数覆盖时使用；普通默认任务仍用 Codex 内置工具 |

## 对等身份、Scope 与总线目录

- **身份**：通过 `--as NAME` 或环境变量 `HMUX_AGENT=NAME` 指定（`--sender` 保持兼容，优先级 `--as` > `--sender` > `HMUX_AGENT` > `CPR_AGENT`，显式冲突退出 `2`）。
- **作用域（Scope）**：用 `--scope PROJECT`（或 `HMUX_SCOPE=PROJECT`，默认 `default`）按项目隔离邮箱。
- **总线目录（`busDir`）**：通过 `--bus-dir`、`HMUX_BUS_DIR` 或 `hmux config set --bus-dir DIR` 独立配置；沙盒 Agent 仅需对该单个目录拥有写权限即可收发消息。详见 [持久化配置](usage.md#持久化配置)。

```bash
hmux config show --format text
hmux config set --bus-dir ~/.local/share/agent-bus
hmux config unset --bus-dir
```

## 离线拉取式邮件（`hmux mail`）

每个 scope 对应 `<busDir>/mail/<scope>/` 下固定最多 **4 个文件**（与邮件条数和参与者人数无关）：

- `messages.jsonl`：只追加规范信件日志（`id: "m-<seq>"`，全局单调 `seq`，广播为 `["*"]`）
- `acks.jsonl`：只追加按读者已读回执（`id`、`seq`、`reader`、`ts`、可选 `note`）
- `readers.json`：已知参与者名单（在 `send`、`check`、`list`、`ack` 时自动登记）
- `.lock`：scope 级 `FileLock`（串行化写入与幂等检查）

### 发送邮件

```bash
# 点对点或多人投递（收件人首次出现在该 scope 时加 --new）
hmux mail send --as perf-data --scope lean \
  --to main --to algo-core --new \
  --priority normal \
  --subject "Perf Model V1 frozen" \
  --body "已冻结于 commit abc123，详见附件报告。" \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# 从 Markdown 文件快照正文（内容完整拷贝进记录，后续改文件不影响历史）
hmux mail send --as perf-data --scope lean --to main --subject "基准汇总" --body-file /abs/path/summary.md

# 向整个 scope 广播
hmux mail send --as main --scope lean --broadcast --subject "Infra V2 已上线" --body "请切至 SDK v2。"

# 回复原发件人（自动填充 "Re: <subject>"；加 --reply-all 回复全体）
hmux mail send --as algo-core --scope lean --in-reply-to m-1 --body "收到，正在接入。"

# 可选桥接实时门铃：先将邮件 fsync 落盘，再向 inbox 推送轻量指针事件
hmux mail send --as perf-data --scope lean --to main --priority blocking \
  --subject "需要 Schema 裁决" --body "卡在字段 X。" \
  --notify-inbox lean-coord --request-id ruling-1
```

核心保障：
- **防拼写错误**：未登记的 `--to` 收件人会以退出码 `2` 拦截并给出编辑距离拼写建议，除非显式传 `--new`。
- **严格幂等**：在 scope 锁内按 `(from, --request-id)` 原子去重；相同重试返回 `deduplicated: true` 且不重复按门铃，同 ID 换内容退出 `2`。
- **体量护栏**：`body` 上限 **64 KiB**（单条记录 **80 KiB**），大报告请落工作区文件并用 `--ref` 引用。

### 查收、列表、阅读与确认

```bash
hmux mail check --as perf-data --scope lean --format text
hmux mail list --as perf-data --scope lean --unread --format text
hmux mail list --as perf-data --scope lean --archived --limit 20
hmux mail read --id m-1 --scope lean --format md
hmux mail ack --as perf-data --scope lean --id m-1 --note "已在阶段 2 集成"
hmux mail ack --as perf-data --scope lean --through 14 --broadcast-only
```

> **广播保留机制**：新参与者首次检查 scope 时能看到已有历史广播作为未读，避免漏看公告；如需一键清旧广播，使用 `--through SEQ --broadcast-only`。

## 实时唤醒通道（`hmux inbox` + `wait --inbox`）

每个通道在 `<busDir>/inboxes/` 下占 3 个文件（`.jsonl`、`.meta.json`、`.lock`），接收方在 `<busDir>/presence/` 声明唤醒模式。

- `--doorbell auto`（默认）：POSIX 本地优先使用 `<busDir>/.sock/` 下的 Unix 数据报，Windows、共享网络总线或沙盒拒绝 bind 时自动回退到文件轮询。
- 可通过 `--doorbell poll|dgram`、`HMUX_SOCKET_DIR`、`hmux config set --socket-dir DIR` 与 `hmux config set --doorbell-mode poll` 精细控制。

```bash
hmux wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked --inbox-kind mail \
  --consumer agy-main --timeout 3600

hmux inbox push --as perf-data --channel lean-coord --kind milestone \
  --summary "阶段 2 已完成" --details-path /abs/path/report.md --request-id ev-1

hmux inbox list --channel lean-coord --consumer agy-main --unread-only --format text
hmux inbox ack --channel lean-coord --consumer agy-main --latest
```

## Pi 与 DSH 专项说明

完整安装与诊断步骤参见 [Harness 配置指南](harnesses/README.md)（[Pi 指南](harnesses/pi.md) / [DSH 指南](harnesses/dsh.md)）。

- **Pi 1.8.0**：推荐安装锁定版本 `npm:pi-async@0.5.4` 启用空闲后台唤醒（`hmux harness setup pi --with-async-ext --apply`）。
- **DSH 0.2.2-rc.5**：使用 `dsh --profile headless --permission-mode workspace-write --add-dir "$HMUX_BUS_DIR"` 放行单一总线目录即可安全工作；使用 DeepSeek API 时仅设 `DEEPSEEK_API_KEY`、不要导出 `DEEPSEEK_BASE_URL`。

## 状态清理（`hmux gc`）

```bash
# 预览可清理文件与空间（不落盘建锁文件）
hmux gc --dry-run --format text

# 仅清理总线目录内过期回执与提交令牌（适合沙盒环境）
hmux gc --bus-only

# 清理超过 14 天的已完成回执与已结束监听日志
hmux gc --max-age-days 14 --format text

# 顺带裁剪超过 7 天的旧 inbox 事件（严格保留高水位 lastSeq）
hmux gc --max-age-days 14 --trim-inbox-days 7 --format text
```
