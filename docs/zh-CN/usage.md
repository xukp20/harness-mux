# 使用指南

[English](../usage.md) | **简体中文**

使用已安装的 `hmux` 命令；在便携包或源码目录中也可通过带运行时依赖的 Python 执行 `python scripts/run.py`。全局选项放在子命令之前：

```text
hmux [-V|--version] [--config-file PATH] [--home PATH] [--state-dir PATH] [--bus-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND
```

`cpr` 命令与 `python -m codex_provider_runtime.cli` 在 `v0.x` 中全程兼容。可设置环境变量 `HMUX_NODE=<节点名>` 作为默认远端目标（显式传 `--node local` 强制回到本机；`config` / `tunnel` / `node` / `harness` 等本机管理命令自动忽略 `HMUX_NODE`）。第 2 层消息与存储详见 [消息总线指南](messaging.md) 与 [架构设计](architecture.md)；各 harness 的单独配置见 [Harness 配置指南](harnesses/README.md)。

在 Windows 上，`hmux` 会通过原生 `codex.exe` 的字节代理连接本地 socket，并在每次初始化时通过 Win32 原生 API 自动将托管 socket 目录收紧为仅当前用户可访问的受保护 DACL（自动原位修复旧目录残留的 `SYSTEM`/`Administrators` 显式权限）。`--home` 用于指定原生 `CODEX_HOME`（默认 `~/.codex`）；`--state-dir`（或 `HMUX_STATE_DIR`）覆盖节点本地状态目录；`--as`（或 `HMUX_AGENT`，别名 `--sender`）指定对等身份（同时传冲突值退出 `2`）。切勿将任何 API 凭据放入命令行参数或消息正文。

第 2 层命令（`mail`、`inbox`、`gc` 与纯 inbox `wait`）**完全不依赖 Codex 二进制**。在仅放行 `busDir` 的沙盒中请使用 `gc --bus-only`。

命令输出与运行时错误均为 JSON；参数解析帮助与用法错误输出标准文本。变更类命令支持 `--request-id` 去重，遇到不确定失败时请保留原 ID 先读后试，切勿换新 ID 盲目重放。

## 检查与连接

```bash
hmux doctor
hmux server status --provider PROVIDER_ID
hmux list --name "标题片段"
hmux find --name "精确或唯一标题" --provider PROVIDER_ID
hmux list --archived
hmux read --thread THREAD_ID
```

`list`、`find`、`read` 与 `wait` 均不触发推理。按标题查找时优先精确匹配，其次唯一不区分大小写子串匹配；存在歧义时会返回候选列表而不投递。后续操作建议优先使用解析出的线程 ID。

已有线程始终按其元数据记录的 `modelProvider` 路由，显式传入冲突 `--provider` 会在投递前失败。`create` 与 `fork` 可指定目标 provider，发送/创建/恢复时会自动确保对应托管服务就绪。

### 默认 Provider 路由模式（`defaultProviderMode`）

无论哪种模式，只要 `app-server-control.sock` 可达都会**优先复用**：

- **`managed`（默认）**：App 控制 socket 不可达时自动为默认 provider 拉起独立托管进程（仅在检测到另一个 `--listen unix://` 外部 daemon 占着目标控制 socket 却连不上时拦截防撞车）。适合 Windows 桌面端（Desktop 走私有 `stdio://`）、无头服务器与纯 CLI 环境。
- **`app-only`**：默认 provider 仅连接外部 Codex App 控制 socket；不可达时直接报错，绝不自启托管进程（适合 SSH 远端共享 daemon 场景）。

> 注：历史值 `auto` 在 `v0.x` 中仍作为 `managed` 的兼容别名接受。Windows 详细说明见 [Windows 平台指南](windows.md)。

```bash
hmux config set --default-provider-mode app-only
hmux config set --default-provider-mode managed
hmux config unset --default-provider-mode
```

也可通过 `HMUX_DEFAULT_PROVIDER_MODE`（兼 `CPR_DEFAULT_PROVIDER_MODE`）单次覆盖。若 App 恢复上线且同时存在托管默认 provider 服务，已有线程仍会精准路由回实际加载它的实例，`hmux doctor` 也会提示存在双进程以便确认无活跃任务后用 `hmux server stop` 清理。

```bash
hmux server ensure --provider PROVIDER_ID --request-id ENSURE_REQUEST_ID
hmux server stop --provider PROVIDER_ID --request-id STOP_REQUEST_ID
```

`stop` 严格校验本工具记录的 PID、创建时间与精确 `--listen` 参数，并在全分页检查确认无活跃 `inProgress` 回合后才停止托管服务，**绝不会停止外部 Codex App**。

## 创建、分叉与恢复

```bash
hmux create --provider PROVIDER_ID --title "Review" --cwd /absolute/project --model gpt-6.2-sol --effort high --context-window 100000 --auto-compact-token-limit 80000 --request-id CREATE_REQUEST_ID
hmux fork --thread SOURCE_THREAD --provider TARGET_PROVIDER_ID --title "Experiment" --request-id FORK_REQUEST_ID
hmux resume --thread THREAD_ID --request-id RESUME_REQUEST_ID
```

不带 `--message` 的 `create` / `fork` 仅创建线程不启动回合；追加 `--message "任务说明" --wait` 可直接执行并等待结果。自定义上下文窗口上限会独立持久化在节点本地 `contexts/` 中，冷恢复时自动带回；修改已加载线程的上下文上限请使用 `fork`。

## 发送、等待与中断

```bash
hmux send --thread THREAD_ID --message "后续指令" --mode followup --request-id SEND_REQUEST_ID
hmux send --name "精确标题" --message-file /absolute/path/brief.txt --mode start --wait --request-id ANOTHER_REQUEST_ID
hmux wait --thread THREAD_ID --turn TURN_ID --timeout 3600
hmux interrupt --thread THREAD_ID --turn TURN_ID --request-id INTERRUPT_REQUEST_ID
```

`send` / `create` / `fork` / `resume` 均支持 `--message-file -` 从标准输入读取内容，并可与 `--message "补充指令"` 组合拼接（中间自动以空行分隔）；`mail send` 同样支持 `--body-file -` 管道输入。

| 模式 | 行为 |
| --- | --- |
| `followup`（默认） | 线程活跃时执行 `steer` 追问，空闲时启动新回合。 |
| `start` | 仅在空闲时启动新回合；若已有活跃回合则拒绝。 |
| `steer` | 要求存在活跃回合；追问期间不可修改模型或推理强度。 |
| `queue` | 提交原生队列输入；受理时不返回 `turnId`，不可配 `--wait` / `--reply-to`。 |

`wait` 进程退出码定义：

| 退出码 | 含义 |
| --- | --- |
| `0` | 单线程模式已完成/空闲；或多目标/inbox/标记模式已收到事件；其他命令正常成功。 |
| `1` | 运行时、传输层或原生 RPC 错误。 |
| `2` | 命令行参数错误或重复 `--consumer` 租约冲突。 |
| `3` | 目标回合失败（单线程 wait 模式）。 |
| `4` | 目标回合被中断（单线程 wait 模式）。 |
| `5` | 等待超时。 |
| `6` | 等待用户输入，含未响应的原生反向请求（单线程 wait 模式）。 |
| `130` | 本客户端被中断（远端原生任务可能仍在运行）。 |

## 顺手 CLI 优化与只读 `watch`（`v0.9.0+`）

```bash
# 版本查看、条数限制与面向人类的文本输出
hmux -V
hmux list --harness all --limit 10 --format text
hmux status --session last --format text
hmux doctor --format text

# 一次性用完即清会话，仅输出最终回复正文
hmux create --harness claude --ephemeral --wait --format quiet --message "总结本仓库结构"

# 管道传入 diff 并附带追问指令，支持 `--session last` 与唯一短前缀
git diff | hmux send --session last --message-file - --message "检查边界条件" --wait --format quiet
hmux read --session <短前缀> --format text

# 严格只读实时流（零租约、不推进游标、Ctrl+C 安全断开）
hmux watch --session last --format text
hmux read --session last   # 非 Codex 驱动返回不透明 `nextCursor`，可供 `read --cursor` / `watch --cursor` 复用（Codex 线程显式拒绝 `--cursor`）
```

## 多目标等待与结构化收件箱

外部协调者（如 AGY、Claude Code）或长任务主控可在单个后台 `wait` 进程中同时监听多条跨 provider 的 Codex 线程与结构化 inbox 通道：

```bash
# 派发任务前先锚定消费者游标，避免 send-to-wait 竞态
hmux --external --as Antigravity send --thread THREAD_A --message "Start phase 1" --consumer agy-main --request-id REQ_1

# 单条命令同时监听多条线程 + inbox 通道 + 语义标记
hmux --external wait \
  --thread THREAD_A --thread THREAD_B \
  --inbox agy-coord --inbox-kind blocked --inbox-kind decision --inbox-kind done \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

只要指定了多于一条线程或任意使用 `--inbox`、`--wake-on-marker`、`--consumer`、`--idle-timeout`、`--no-advance`，即自动进入多目标模式（先刷出 JSON 到 stdout 再推进游标）。

```bash
# 推送结构化事件
hmux inbox push --as worker-1 --channel agy-coord --kind blocked --summary "Stage 2 构建失败" --thread THREAD_A --phase B --details-path /abs/path/report.md --request-id PUSH_1

# 查看通道历史或未读事件
hmux inbox list --channel agy-coord --consumer agy-main --unread-only --limit 20 --format text

# 手动推进消费者游标
hmux inbox ack --channel agy-coord --consumer agy-main --latest
```

## 持久化配置

使用 `hmux config show`、`hmux config set` 与 `hmux config unset` 管理用户级配置（POSIX 默认 `~/.config/hmux/config.json`，Windows 默认 `%APPDATA%\hmux\config.json`，可用 `--config-file` 或 `HMUX_CONFIG_FILE` 覆盖）。

若主配置文件不存在且未显式覆盖，自动只读回退到旧路径 `cpr/config.json`，首次编辑时复制到新路径。所有 `HMUX_*` 环境变量均优先于旧 `CPR_*` 别名。

新用户的默认状态目录为 `$XDG_STATE_HOME/harness-mux`（POSIX）或 `%LOCALAPPDATA%\harness-mux`（Windows）；若仅旧目录 `$CODEX_HOME/provider-runtime` 有数据则自动原位复用；若两处同时有数据会明确报错要求显式指定。

完整 `hmux mail` 与 `hmux gc` 用法见 [消息总线指南](messaging.md)。

## 回复投递与外部 Agent

```bash
hmux send --thread WORK_THREAD --message "任务说明" --reply-to DESTINATION_THREAD --request-id WORK_REQUEST_ID
hmux reply --thread DESTINATION_THREAD --source WORK_THREAD --turn SOURCE_TURN --wait --request-id REPLY_REQUEST_ID

hmux --external find --name "任务标题"
hmux --external --as Claude send --thread THREAD_ID --message-file /absolute/path/brief.txt --wait --request-id EXTERNAL_REQUEST_ID
```

外部只读查询无需署名；外部写入必须带 `--external` 及 `--as` / `--sender`。

## 显式升级（`hmux upgrade`）

`hmux` 绝不做后台静默自动更新；需要升级时手动显式触发：

```bash
# 只读检查最新 GitHub Release 与本地版本对比（零副作用）
hmux upgrade --check --format text

# 仅预览升级计划，不修改任何文件
hmux upgrade --dry-run --format text

# 下载并强制校验 SHA256SUMS.txt，自动按当前安装方式升级 tool-sources 与/或 venv wheel
hmux upgrade --format text
hmux upgrade --version v0.8.1 --format text

# 离线/内网机器直接从本地便携包或 wheel 升级
hmux upgrade --from-file ./harness-mux-v0.8.1-bundle.tar.gz --format text

# 从本机检查或推送升级已登记的远端 SSH 节点（远端无需直连 GitHub）
hmux --node mac-local upgrade --check --format text
hmux --node win-y9000p upgrade --version v0.8.1 --format text
```

升级过程会复用 `scripts/install.py` 的 `.before-*` 备份机制便于回滚，且不会自动重启正在运行的 `app-server` 或反向隧道进程。

## 原生子代理分工

Codex 原生子代理分工模板已独立维护于 [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)，可按需单独安装并读取 `$CODEX_HOME/codex-delegation/division.md`。
