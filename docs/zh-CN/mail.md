# 离线拉取式邮件（`hmux mail`）

[English](../mail.md) | **简体中文**

`hmux mail` 为 Codex、Claude Code、Gemini/AGY、Pi、DSH 与 Shell 脚本提供零打扰、按 scope 持久化存储的离线协作邮箱。**完全不依赖 Codex 二进制**，所有写入严格限定在 `busDir` 内。

## 身份、Scope 与单表存储

- **身份**：通过 `--as NAME` 或环境变量 `HMUX_AGENT=NAME` 指定（`--sender` 保持兼容，优先级 `--as` > `--sender` > `HMUX_AGENT` > `CPR_AGENT`，显式冲突退出 `2`）。
- **作用域（Scope）**：通过 `--scope PROJECT`（或 `HMUX_SCOPE=PROJECT`，默认 `default`）按项目隔离邮箱；建议核对 `mail check` / `mail list` 回显的 `scope` 与 `storePath`。
- **单表目录结构**（`<busDir>/mail/<scope>/`，无论邮件条数和参与者人数多少，固定最多 4 个文件）：
  - `messages.jsonl`：只追加规范信件日志（`id: "m-<seq>"`，全局单调 `seq`，广播为 `["*"]`）
  - `acks.jsonl`：只追加按读者已读回执（`id`、`seq`、`reader`、`ts`、可选 `note`）
  - `readers.json`：已知参与者名单（在 `send`、`check`、`list`、`ack` 时自动登记）
  - `.lock`：scope 级 `FileLock`（串行化写入与幂等检查）

未读与已归档状态按读者从 `messages.jsonl` + `acks.jsonl` 实时推导，签收时不移动任何文件。

## 发送邮件

```bash
# 点对点或多人投递（收件人首次出现在该 scope 时加 --new）
hmux mail send --as perf-data --scope lean \
  --to main --to algo-core --new \
  --priority normal \
  --subject "Perf Model V1 frozen" \
  --body "已冻结于 commit abc123，详见附件报告。" \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# 从 Markdown 文件或标准输入（`-`）快照正文（后续改文件不影响历史记录）
hmux mail send --as perf-data --scope lean --to main --subject "基准汇总" --body-file /abs/path/summary.md
cat summary.md | hmux mail send --as perf-data --scope lean --to main --subject "基准汇总" --body-file -

# 向整个 scope 广播
hmux mail send --as main --scope lean --broadcast --subject "Infra V2 已上线" --body "请切至 SDK v2。"

# 回复原发件人（自动填充 "Re: <subject>"；加 --reply-all 回复全体）
hmux mail send --as algo-core --scope lean --in-reply-to m-1 --body "收到，正在接入。"
hmux mail send --as perf-data --scope lean --in-reply-to m-3 --reply-all --body "已解除阻塞。"

# 可选桥接实时门铃：先将邮件 fsync 落盘，再向 inbox 推送轻量指针事件
hmux mail send --as perf-data --scope lean --to main --priority blocking \
  --subject "需要 Schema 裁决" --body "卡在字段 X。" \
  --notify-inbox lean-coord --request-id ruling-1
```

核心保障：

- **防拼写错误**：未登记的 `--to` 收件人会以退出码 `2` 拦截并给出编辑距离拼写建议，除非显式传 `--new`。
- **严格幂等**：在 scope 锁内按 `(from, --request-id)` 原子去重；相同重试返回 `deduplicated: true` 且不重复按门铃，同 ID 换内容退出 `2`。
- **桥接安全**：`--notify-inbox` 严格在信件落盘 `fsync` 之后执行，只推送轻量指针，门铃失败仅返回 `warning` 而不影响邮件本身发送成功。
- **体量护栏**：`body` 上限 **64 KiB**（单条记录 **80 KiB**），大报告请落工作区文件并用可重复参数 `--ref` 引用。

### 跨节点回信

假设节点 A 和 B 使用独立总线。Alice 在 A 上发信，Bob 在 B 上回复。示例中的 `m-1`、`m-2` 请替换为实际信件 ID。

```bash
# A
hmux --node B mail send --as alice --scope demo --to bob --new --subject Review --body Ready --request-id review-1
# B
hmux --node local mail send --as bob --scope demo --in-reply-to m-1 --body Received --request-id reply-1
# A
hmux --node B mail check --scope demo --as alice@A
hmux --node B mail read --scope demo --id m-2 --format md
hmux --node B mail ack --scope demo --as alice@A --id m-2
```

查看 `mail send` 的 `replyAddress`、`replyNode` 和 `checkCommand`，沿用原配置、总线路径与 `scope`。节点别名可能与远端自报 ID 不同。`check/list/ack` 回显 `mailNode` 和 `effectiveReader`。精确匹配身份，`alice` 不能代 `alice@A` 查收或签收。若经本地或共享 `busDir` 直接投递，请按返回值使用 `--node local` 和原发件人（如 `alice`）。

## 查收、列表、阅读与确认

```bash
# 低噪音未读检查（同时回显 scope 与 storePath，并自动登记读者）
hmux mail check --as perf-data --scope lean --format text

# 按 seq 顺序查看未读、已归档或全部邮件
hmux mail list --as perf-data --scope lean --unread --format text
hmux mail list --as perf-data --scope lean --archived --limit 20
hmux mail list --as perf-data --scope lean --all --priority blocking

# 完整阅读信件 + 全部回执与回复（100% 只读，绝不自动标已读）
hmux mail read --id m-1 --scope lean --format md

# 单封签收（必须为收件人或广播，否则退出 2）
hmux mail ack --as perf-data --scope lean --id m-1 --note "已在阶段 2 集成"

# 无竞态批量追平至已审阅序号（绝不误吞后续新到达邮件）
hmux mail ack --as perf-data --scope lean --through 14 --broadcast-only
```

> **广播保留机制**：新参与者首次检查 scope 时会看到已有历史广播作为未读，避免漏看公告；如需清理旧广播，请显式执行 `--through SEQ --broadcast-only`。

实时门铃与多目标等待见 [inbox-wait.md](inbox-wait.md)；`busDir` 配置与 `gc --bus-only` 见 [ops-and-config.md](ops-and-config.md)。
