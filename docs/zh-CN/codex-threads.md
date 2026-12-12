# Codex 第 1 层线程操作参考

[English](../codex-threads.md) | **简体中文**

本手册覆盖本地或远端 Codex App Server 线程的检查、创建、分叉、发送、回传与中断操作（跨官方与第三方 Provider）。

全局选项须放在子命令之前（`hmux [--home PATH] [--state-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND`）。Provider ID 与认证凭据全部来自原生 Codex 配置/环境变量，切勿把密钥写入参数或消息正文。

## 检查与连接

```bash
hmux doctor --format text
hmux server status --provider PROVIDER_ID
hmux list --name "标题片段" --limit 10 --format text
hmux find --name "精确或唯一标题" --provider PROVIDER_ID
hmux list --archived
hmux models --format text
hmux --node B models --provider PROVIDER_ID --format text
hmux status --thread THREAD_ID --format text
hmux read --thread THREAD_ID --limit 3 --format text
hmux read --thread THREAD_ID --last --format quiet
```

- `list`、`find`、`read` 与 `wait` 均不触发推理。按标题查找时优先精确匹配，其次唯一不区分大小写子串；存在歧义时返回候选列表且不投递。写入操作优先传解析出的线程 ID（或 `--thread last` / 唯一短前缀）。
- 已有线程始终按其元数据记录的 `modelProvider`（以及当前加载该线程的具体 App/托管实例）路由；传入冲突 `--provider` 会在投递前快速失败。
- 每个第三方本地 Provider 最多维护一个托管服务：
  ```bash
  hmux server ensure --provider PROVIDER_ID --request-id ENSURE_REQ
  hmux server stop --provider PROVIDER_ID --request-id STOP_REQ
  ```
- `server stop` 严格校验 PID、创建时间、精确 `--listen` 参数及无活跃 `inProgress` 回合，**绝不会停止外部 Codex App**。

### 模型目录与最近回合

`models` 通过 `model/list` 从一台可达的 App Server 读取非隐藏模型，不启动服务或推理。省略 `--provider` 时使用该端点的默认目录。指定的 Provider 是请求条件，旧服务的响应未必能证明已按此过滤。目录为空也可以使用自定义模型。文本列出默认模型、服务档位和推理强度，`[]`、`-`、`?` 分别表示空数组、null 和字段缺失。

`list --limit N` 按最近更新时间取匹配的 N 个线程。常规查询能提前止页，同秒并列、稀疏匹配或加载状态变化可能要求更多页。`read --limit N` 按时间正序返回最近 N 轮，包含进行中的回合。`0` 只取元数据，省略限制则读完整历史。`--last` 等于 `--limit 1`，不能与 `--limit` 或 `--cursor` 合用。`--last --format quiet` 仅在线程非活跃且末轮为 `completed` 时输出该轮最终答复。新轮刚启动、仅能看到上一轮时保持静默。旧服务不支持分页时，受限读取退出 `2`，请自行决定是否全读。

| `status` 字段 | 含义 |
| --- | --- |
| `threadStatus` | 原生线程状态。文本显示 `idle`、`notLoaded`、`systemError` 或 `active`。`active[approval,input]` 表示同时等待审批和用户输入。 |
| `turnStatus` / `status` | 末轮状态。无回合时前者为 null，兼容字段 `status` 为 `idle`。即使末轮已完成，线程也可能处于活动或错误状态。 |
| `latestTurnId` / `lastTurnId` | 同一末轮的 ID。`turnCount` 统计全部回合。 |
| `activeTurnId` | 仅当能识别 `inProgress` 回合时提供其 ID。 |

`list` 的 JSON 保留原始 `status`。定位目标用 `thread.id`，同一分支树可能共享原生 `sessionId`。

### 默认 Provider 路由模式（`defaultProviderMode`）

- **`managed`（默认）**：`app-server-control.sock` 可达时优先复用；不可达时（如 Windows Codex Desktop `stdio://` 或无头服务器）自动拉起隔离的托管默认服务（兼容旧值 `auto`）。
- **`app-only`**：严格只连外部 App 控制 socket，不可达直接失败。

```bash
hmux config set --default-provider-mode app-only
hmux config unset --default-provider-mode
```

Windows 字节代理、Win32 ACL 与 Desktop 共存详见 [windows.md](windows.md)。

## 创建、分叉与恢复

```bash
hmux create --provider PROVIDER_ID --title "Review" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --auto-compact-token-limit 80000 \
  --request-id CREATE_REQ
hmux fork --thread SOURCE_THREAD --provider TARGET_PROVIDER_ID --title "Experiment" --request-id FORK_REQ
hmux resume --session codex:THREAD_ID --service-tier fast --effort persistent --request-id RESUME_REQ
```

- 不带 `--message` 的 `create`/`fork` 只建线程不启动回合；追加 `--message "..." --wait` 立即执行并等待结果。
- 完全访问且无审批为固定任务设定；未知原生反向请求绝不自动批准，须如实报告等待中。
- Codex 的 `create`、`fork`、`send` 在联网或写回执前拒绝 `--permission-mode`（退出 `2`）。需要权限限制时请勿去掉参数后重试。
- 自定义上下文窗口与首轮前模型/强度独立持久化，冷恢复自动带回；修改已加载线程的上下文上限或切换 Provider 请使用 `fork`。原生子代理继承父线程 Provider。
- Codex 的 `create`、`fork`、`resume` 和空闲时的 `send` 支持 `--service-tier`，无需编辑 `config.toml`。用 `fast` 开启优先服务（返回 `priority`），用 `default` 将默认快速档切回标准速度。也可传 `priority`、`ultrafast`、`flex` 等，具体取决于模型支持。跨节点指定档位要求远端 harness-mux v0.9.1+。
- 省略档位时，恢复或发送沿用线程档位。普通分叉使用目标端新线程的默认配置，不继承父线程档位。
- `resume` 可热切换已加载线程的模型、推理强度和档位，包括 Desktop 中打开的线程。Codex 0.177.3+ 同步等待变更生效，较早版本（如 0.167.x）仅异步入队，立即读回的快照可能略有延迟。空线程暂时无法读回快照时，返回 `settingsUpdated: true` 确认已受理并省略档位。`--effort` 支持 `persistent` 及模型自定义的非空值。
- 有活跃回合时，`resume --message` 会在修改设置前拒绝模型、推理强度或档位覆盖。

## 发送、中断与单线程 `wait`

```bash
hmux send --thread THREAD_ID --message "后续指令" --mode followup --request-id SEND_REQ
git diff | hmux send --thread THREAD_ID --message-file - --message "检查边界条件" --mode start --wait --format quiet --request-id SEND_REQ_2
hmux wait --thread THREAD_ID --turn TURN_ID --timeout 3600
hmux interrupt --thread THREAD_ID --turn TURN_ID --request-id INT_REQ
```

`send` / `create` / `fork` / `resume` 支持 `--message`、`--message-file <path|->` 或两者拼接（空行分隔）。Codex 线程显式拒绝 `read --cursor` / `watch --cursor`。

| `--mode` | 行为 |
| --- | --- |
| `followup`（默认） | 线程活跃时 `steer` 追问，空闲时启动新回合。 |
| `start` | 仅在空闲时启动新回合；已有活跃回合则拒绝。 |
| `steer` | 要求存在活跃回合。不可修改模型、推理强度或档位，活跃时的 `followup` 同样受限。 |
| `queue` | 提交原生队列输入，不返回 `turnId`。不可配 `--wait`、`--reply-to` 或模型、推理强度、档位覆盖。 |

- 投递受理不等于推理完成，有限超时也不代表远端回合已停止；重试前请保留原 `--request-id` 先读状态与回执。
- 多目标混合 `wait`（线程 + 会话 + inbox + 标记）及完整退出码表（`0`–`7`、`130`）见 [inbox-wait.md](inbox-wait.md)。

## 单线程归档、恢复与压缩

```bash
hmux --external --sender alice --node B archive --thread THREAD_ID --request-id arch-001
hmux --node B list --archived --provider P --format text
hmux --external --sender alice --node B unarchive --session codex:THREAD_ID --request-id restore-001
hmux --node B list --provider P --format text
```

- `archive` 和 `compact` 从普通目录定位线程，`unarchive` 仅查归档目录。推荐完整线程 ID。`--name` 只接受相应目录内唯一、区分大小写的精确匹配，重名时退出 `2`。目录信息不完整时须提供完整的 `--thread` ID，不能使用名称、唯一 ID 前缀或 `last`。指定 `--provider` 必须匹配。归档和压缩均拒绝活动中或出错的线程，不隐式启动服务或恢复会话。
- 每次独立写入使用不同的 `--request-id`。核对目标节点回执中的 `actor`、`external` 和 `threadId`。同 ID、目标、Provider、操作和归属重放成功回执时，`reusedReceipt: true` 表示没有再次操作。SSH 投递不明（退出 `7`）时先核对线程和回执。遇到冲突、待处理、失败或结果不确定的回执，先查清状态，切勿盲目换 ID 重发。

**压缩可能调用模型并产生费用。** 只接受已加载且空闲的线程。冷线程需要自行确认设置并显式 `resume`。执行前记下已有的回合与压缩项 ID。

```bash
hmux --node B status --thread THREAD_ID --format text
hmux --node B read --thread THREAD_ID --last
hmux --external --sender alice --node B compact --thread THREAD_ID --request-id compact-001
hmux --node B read --thread THREAD_ID --limit 3
```

退出 `0` 和 `accepted: true, completion: "unknown"` 仅确认受理。没有 `--wait` 或可用于跟踪的返回轮 ID。查找新增的 `contextCompaction` 项并核对所属回合终态，必要时扩大读取范围。旧项、恢复空闲或回执重放不能证明完成。若并发操作导致无法归因，保留“未核实”结论。

## 回传投递（`--reply-to` 与 `reply`）

```bash
hmux send --thread WORK_THREAD --message "任务说明" --reply-to DEST_THREAD --request-id WORK_REQ
hmux reply --thread DEST_THREAD --source WORK_THREAD --turn SOURCE_TURN --wait --request-id REPLY_REQ
```

- `--reply-to` 启动一次性守护进程，源回合结束后以 `followup` 将结果投递至目标线程并核验回读。
- `reply --wait` 等待的是**源回合**结束，而非目标线程推理完成；请分别检查 `sourceStatus`、`replyVerified` 与 `newTurnStarted`（`steer` 成功时 `newTurnStarted: false`）。
- 仅在人类明确授权向目标线程发消息时使用。

## 外部 Agent 调用（`--external`）

```bash
hmux --external find --name "任务标题"
hmux --external --as Claude send --thread THREAD_ID --message-file /abs/brief.txt --wait --request-id EXT_REQ
```

- 外部**只读**命令无需身份参数；外部**写入**命令必须显式提供全局 `--as <NAME>` 或 `--sender <NAME>`（仅设 `HMUX_AGENT` 不满足 `--external` 校验）。
- 身份标签仅记录来源归属，不赋予任何额外权限。
