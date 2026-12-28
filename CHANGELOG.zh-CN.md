# 更新日志

[English](CHANGELOG.md) | **简体中文**

[Harness Mux](https://github.com/xukp20/harness-mux)（原名 `codex-provider-runtime`）的版本变更记录。

## [1.3.1] - 2026-12-28

- AGY App 现在会在核对长输入时读取同一会话对应行的完整记录，避免把截断文本误判为历史分叉。全文缺失或不一致时，仍会拒绝确认该轮。

## [1.3.0] - 2026-12-28

- **[原生 OpenCode 驱动](docs/zh-CN/drivers.md#opencode)** 支持 `--harness opencode`，校验会话 ID 和结束事件，保留 ACP 接入方式。
- **[Codex 批量通知](docs/zh-CN/codex-queue.md)** 支持通过 `queue publish` 合并普通任务回执，用 `queue batches` 查看积压、`queue inbox` 读取批次、`queue ack` 逐条确认。远端需支持 `codexQueueBatchesV1`。已有 `send --mode queue` 行为不变。
- **队列与等待** 修复高并发时回执写入阻塞、长会话投递核对超时，以及中断信息不完整时过早唤醒等待者的问题。
- **跨平台兼容性** 改进可执行文件和配置目录查找，修复 Windows 写入时换行符被转换的问题。
- **会话接管** 为 Antigravity App 同一会话的并发接管增加互斥和冲突检查。
- **发布流程** 合入 `main` 前检查 `dev` 对应提交的三平台推送测试和合并请求检查。详见[贡献指南](CONTRIBUTING.zh-CN.md)。

## [1.2.0] - 2026-12-19

- **Antigravity App 多项目 Sidecar、轻通知与接管已有会话**：保持默认 `hmux` sidecar 项目隔离不变，新增 `hmux agy-app projects|attach|detach` 按需挂载其他已有 App 项目，并在 `create --app-project` 或 `config set --agy-app-project` 指定目标项目；新增 `hmux agy-app notify`（不带 `--as-user`、不校验历史与 `Stop` 的同项目轻通知）与 `hmux agy-app adopt`（用户显式授权接管同项目空闲手工会话并保留完整历史）。
- **超长回复全文自动恢复**：当 Antigravity App 精简日志 `transcript.jsonl` 截断超长答复时，自动按行号从 `transcript_full.jsonl` 回读完整正文，不可用时显式标记 `truncated: true` 与 `completionWarning`；同时包含前台结束与原生后台任务唤醒分离修复。
- **按轮次精准等待/回读、四态恢复与增量摘要**：非 Codex 驱动新增 `wait --turn`、`wait --request-id`、`wait --from-now` 与 `read --turn` / `read --request-id`；新增只读四态核查 `hmux recover --request-id`（明确区分 `accepted` / `delivered` / `completed` / `failed` / `delivery_unknown`，并在 runner 异常退出时自动对照 App 原生日志修正状态）及增量汇总 `hmux digest --consumer`（仅输出状态变化、阻塞与未读紧急邮件）。
- **跨节点 `--node` RPC 能力协商**：`create --app-project`、`read/wait --turn|--request-id|--from-now`、`recover`、`digest` 与 `agy-app notify` 均支持跨节点调用与能力协商（老节点明确提示升级，不静默丢参数）。

## [1.1.0] - 2026-12-16

- Antigravity App 通过官方 Sidecar 接入 `agy`，统一创建、续聊、列表、状态、读回、等待和观察。现有 CLI 会话仍绑定 CLI。
- 可在创建时选择后端，或设置新会话默认值。远端选择需目标节点支持。App 会话沿用原项目并核对输入历史、真实结束信号和模型。
- 新增配置检查、请求回执恢复及并发保护。App 不提供原生中断、分叉和逐轮权限切换。见[启用与限制](docs/zh-CN/harnesses/gemini.md#agy-app)。
- 同步更新异步收件箱与离线邮件说明。保留 1.0 的 Codex 兼容修复。

## [1.0.0] - 2026-12-12

**0.8–0.10.2 的 wheel 用户直接用 pip 升级会绕过护栏，安装器无法拦截。请先升至 0.10.3。**

### 破坏性变更（Breaking Changes）

- 唯一命令入口为 `hmux`，Python 包为 `harness_mux`。移除 `cpr`、`codex_provider_runtime`、`CPR_*` 回退、旧配置自动读取、`--remote-cpr` 和 SSH 旧命令重试。安装器遇到旧源码树或 Skill 链接冲突会停止并提示迁移。
- `--external` 仍须显式署名，默认原样投递正文。可选 `--message-prefix minimal` 或自定义模板。新版外部回执绑定原始请求、身份、显式前缀和回传目标。旧外部回执拒绝盲重放，退出 `2`。

### 会话组织与恢复

- 六种 Harness 支持标签、来源和完整 ID 改名。`list`、`snapshot`、`ui`、`search` 先筛选再截断。面板新增 `r` 和 `t`。Claude、Pi 和支持标题的 ACP 适配器可接收原生标题。
- Codex 新增 `section list/create/move`，默认关闭自动归区。创建后先保存线程 ID，再命名和移动。`cleanup` 默认只读预览，跳过人工接管、置顶和子树状态不明的线程，`--apply` 归档后可用 `unarchive --manifest` 撤销。
- `create`、`fork`、`resume` 的 Codex 首条消息可入队。跨节点协商新能力，旧节点拒绝不支持的新参数。投递结果未知时保留可用的批次恢复信息。

### 0.10.3 → 1.0.0

1. 在各节点运行 `hmux upgrade --version 1.0.0 --check`。按[迁移指南](docs/zh-CN/session-organization.md#升级与降级)更新启动器、环境变量与配置。同值 `remoteCpr` 读取告警，下次写配置自动清除。
2. 排空在途写入，核查未决回执，再运行 `hmux upgrade --version 1.0.0 --accept-breaking`。本机和远端均需确认，`--force` 不能替代。既有邮箱、游标、回执、会话和安装锁路径保持不变。
3. 降级前再次排空写入并核实结果。0.10.x 忽略独立的 Codex 组织索引，外部回执不保证跨主版本互相重放。

## [0.10.3] - 2026-12-12

- 本机与远端跨主版本升级须显式传入 `--accept-breaking`，`--force` 不能替代确认。升级前可在目标机运行 `hmux upgrade --check` 或 `--dry-run`，检查旧配置、`CPR_*` 变量名、`cpr` 入口和未决外部回执。

## [0.10.2] - 2026-12-12

- `hmux ui` 合并连续导航按键，逐行覆盖画面，减少长按后的延迟与清屏闪烁。新增翻页和首尾跳转快捷键。
- 交互式 `ui` 默认隐藏 `notLoaded` 会话，可按状态、Harness、节点和关键词实时筛选缓存。`snapshot` 与 `ui` 均支持 `--state all|loaded|active`，快照和管道输出仍默认保留全部状态。

## [0.10.1] - 2026-12-12

- 修复 POSIX 上只读端点发现（`snapshot`、`ui`、`search`、`queue`）误拒官方 Codex `app-server-control.sock` 符号链接的问题：当控制目录与解析后的目标守护目录均归当前用户私有（`0700`）且目标为当前用户的 Unix Socket 时允许接入，仍拒绝任何非私有目录或非 Socket 目标。
- 修复本机尚未启动托管 provider 运行目录时产生多余 `unsafeEndpoint` 告警的问题。

## [0.10.0] - 2026-12-12

- ACP v1 优先用 `session/resume` 恢复会话，隔离 `session/load` 的历史回放，并标明仅支持单轮的适配器。发送提示前校验模型、模式、推理强度与速度，展示生效的权限策略，支持逐轮选择目标端预设的 stdio MCP 配置。
- 新增跨节点只读 `snapshot`、终端 `ui` 和 `snapshot --events --format jsonl`，报告数据缺口与覆盖范围，不启动服务或推进等待游标。仅索引读取、单轮档位和指定回合分叉均按实际连接的 Codex 服务端握手判断支持情况。
- Codex `send --mode queue` 在支持时使用原生队列。新增 `queue list/check/update/delete/reorder`，编辑时校验队列修订值。空闲线程可用 `send --mode start --service-tier-for-turn` 指定单轮档位。退出码 `7` 表示 `delivery_unknown`，请先按原请求 ID 核验。
- Codex 写入统一由 `Tasks.mutate` 记录回执，保留旧请求指纹。需要新 ACP 选项、队列投递、单轮档位或指定回合分叉的远端写入先核对能力，再通过 `v1.strict` 发送，缺少支持时不会静默丢弃字段。
- `search` 支持标题、正文、单线程 `--occurrences` 定位与逐节点续页。标题搜索耗尽 32 页预算后，续页仍可补查实时线程。Codex `fork --last-turn` 保留指定的已完成回合，核验子线程后才允许发送。改名回执丢失时保留子线程 ID，重放仍阻止首条消息。分叉结果未知时返回 `retryable=false`。
- 本机 `handoff prepare` 和 `handoff verify` 配合 `mail` 或 `inbox` 传递文件引用与 SHA-256 摘要。文件需另行提供，本版没有 `handoff fetch`。RPC 请求和响应各占一行 JSON。
- 安装包收录五组中英文专题文档，四个 Skill 增加相关命令与文档入口。

## [0.9.2] - 2026-12-12

- Codex 在连接和写回执前拒绝 `--permission-mode`（退出 `2`）。既有任务的权限默认值和请求摘要保持不变。
- 新增只读 `models` 与单线程 `archive`、`unarchive`、`compact`。后三项按请求 ID 记录回执，使用 `--name` 时要求唯一精确匹配。压缩可能收费，成功只确认受理。跨节点使用新命令或受限读取前，请将调用端与接收端都升级至 v0.9.2+。
- `read --last` 返回末轮，Codex 的 `--limit N` 按轮分页。`watch` 区分追加与改写，静默模式每轮仅输出一次最终答复。`status` 分开显示线程和末轮状态。
- Codex 的 `list --limit` 在能确定排名时提前停止翻页。跨节点列表保留有效线程、告警与离线错误。
- ACP 保留 `stopReason` 并提示截断。隧道永久失败在进程退出后仍显示 `failed`。邮件回显回信地址与查收命令。Claude/Pi 无消息分叉会提示隐式首轮和费用风险。

## [0.9.1] - 2026-12-12

- Codex 的 `create`、`fork`、`resume` 和空闲时的 `send` 支持 `--service-tier`、`--effort persistent` 及自定义推理强度。跨节点指定档位时先检查远端能力，未指定时兼容 v0.9.0 回执。
- 按 Codex 0.177.3 协议更新已加载线程的设置，修复 `resume --session codex:<id>` 路由。有活跃回合时，`resume --message` 在修改设置前拒绝覆盖。Codex 驱动发送时遵循 `--mode`。

## [0.9.0] - 2026-12-09

### 新功能
- **通用 ACP 协议驱动（`--harness acp --agent <profile>`）**：纯 Python 标准库实现 [Agent Client Protocol (ACP)](https://agentclientprotocol.com) JSON-RPC 2.0 over stdio，直接复用后台 `_driver-run` 执行器、轻量 `SessionOverlayStore`、三态崩溃安全回执与跨机 SSH `driver.*` RPC，并保持 `<node>:acp:<sessionId>` 三段地址格式零冲突。
  - 内置 6 款本地二进制 Profile（`cursor`、`opencode`、`copilot`、`gemini-cli`、`qwen`、`droid`），并支持在 `config.json` 中自定义 `drivers.acp.profiles` / `defaultAgent` / `initTimeout`；`hmux harness doctor`、`ping` 与 `node inventory` 纯文件系统探测可用性（绝不拉起子进程）。
  - 强制落实 5 条生命周期护栏：零运行时 `npx` 下载且握手超时 `initTimeout` 独立控制；多轮 `session/load` 期间严格丢弃历史回放推送（绝不重复写日志或触发 `wait`/`watch` 误唤醒）；非阻塞应答 `session/request_permission`（默认保守拒绝 `deny` 并记入 `events.jsonl`）；创建时即缓存 `loadSession` 能力并在不支持多轮时标明 `singleTurnOnly`（后续 `send` 直接返回退出码 `2`）；零客户端 `fs`/`terminal` 回调，中断时先发 `session/cancel` 再清理整个进程树（POSIX `killpg` / Windows Job Object）。
- **严格只读实时流（`hmux watch`）**：面向人类/UI 的实时会话流查看（支持 `--format text|json|quiet`、`--cursor`、`--timeout`、`--follow` 及跨 SSH `driver.read` 长轮询），与面向 Agent 的 `hmux wait` 彻底解耦——零 `CursorStore.lease`、绝不修改任何游标或签收状态、绝不触碰 `mail`/`inbox`，`Ctrl+C`（退出码 `130`）安全断开且绝不中断后台运行中的任务。
- **高频 CLI 顺手优化（100% 保持默认向后兼容）**：
  - 顶层 `-V` / `--version`。
  - `list --limit N`（本地、远端 SSH `list`/`driver.list` 与 `--node all` 聚合全支持）。
  - `HMUX_NODE` 环境变量指定默认远端节点（显式 `--node` 与 `--node local` 优先；本机管理命令自动忽略）。
  - `--session last` / `--thread last` 与唯一短前缀解析（覆盖 `read`、`status`、`send`、`fork`、`interrupt`、`wait`、`watch`；前缀歧义返回退出码 `2` 与候选列表）。
  - `create --ephemeral` 一次性会话：在 `--wait` 到达终态后自动清理覆盖层状态（非 `--wait` 临时会话亦由 `hmux gc` 回收）。
  - `--format {json,text,quiet}`（覆盖 `list`、`read`、`status`、`doctor`、`create`、`send`，默认仍为 `json`；`quiet` 仅输出最终回复正文）。
  - 标准输入管道（`--message-file -` 与 `mail send --body-file -`），并支持与 `--message` / `--body` 组合空行拼接；`read` 新增返回不透明 `nextCursor` 与 `--cursor` 增量读取。

- **4-Skill 正交分工与 3 层按需披露文档体系重构**（基于 `tiktoken` 0.12.0 `o200k_base` / `cl100k_base` 实测）：
  - 新增第 4 个内置技能 **`hmux-sessions`**（全平台安装至 Codex、Claude、Gemini/AGY、Pi、DSH 与外部宿主），作为非 Codex CLI 与 ACP 会话调度（`--harness`）、`--ephemeral`、只读 `watch` 及跨节点 `--node` 执行的一等入口，并统一跨宿主安全的互斥边界措辞（`codex-provider-*`）。
  - 全部 4 份 `SKILL.md` 瘦身为轻量路由卡（每份 `608–788` `o200k_base` tokens，含高频速查命令与显式按需阅读表）；将原本冗长的 `docs/usage.md`（4,319 tok）与 `docs/messaging.md`（3,078 tok）拆分为单主题中英文卡片（`docs/mail.md`、作为 `inbox`+`wait` 单一权威源的 `docs/inbox-wait.md`、`docs/codex-threads.md` 以及纯运维向的 `docs/ops-and-config.md`），同时保留 `usage.md` / `messaging.md` 作为向后兼容的轻索引与旧锚点跳转页。
  - **实测 Agent Token 节省幅度（`o200k_base` / `cl100k_base`）**：
    - 离线 `mail` 收发：`4,595` -> `2,046`（读 `mail.md` **-55.5%**），仅用 Skill 速查路径 `749`（**-83.7%**）。
    - 在线 `inbox` 门铃 + 多目标 `wait`：`8,914` -> `2,403`（读 `inbox-wait.md` **-73.0%**），仅用 Skill 速查 `749`（**-91.6%**）。
    - 外部 Agent 驱动 Codex 线程：`5,207` -> `2,127`（读 `codex-threads.md` **-59.2%**），仅用 Skill 速查 `701`（**-86.5%**）。
    - Codex 内部多 Provider 编排：`5,106` -> `2,034`（读 `codex-threads.md` **-60.2%**），仅用 Skill 速查 `608`（**-88.1%**）。
    - 非 Codex / ACP 会话调度：`3,366` -> `2,741`（读 `drivers.md` **-18.6%**），仅用 Skill 速查 `788`（**-76.6%**），且彻底解决此前入口“隐身”问题。

### 文档
- 同步更新中英文 `README.md` / `README.zh-CN.md`、纯矢量重绘中英文 `assets/diagrams/{en,zh-CN}/supported-harnesses.png`（5 原生驱动并列第 6 支柱 ACP 及下方 ACP 桥接扩展工具展示）、全部 5 份中英文宿主指南（`docs/harnesses/*`）、第 3 层运维文档顶栏提示，并在 README 新增 [`openclaw/acpx`](https://github.com/openclaw/acpx) 与 [ACP](https://agentclientprotocol.com) 参考链接。

## [0.8.2] - 2026-12-09

### 修复
- **修复 Windows OpenSSH `sshd` 会话遍历用户 NTFS Junction 触发 `WinError 448`（`ERROR_UNTRUSTED_MOUNT_POINT`）的问题**：在 `harness_mux.harnesses.base` 新增共享辅助函数 `resolve_link_target()`，当 Windows 11 阻止提权 SSH 会话通过 `Path.resolve()` 遍历普通用户创建的 skill 目录联接时，自动回退到 `os.readlink()`（规范剥离 `\\?\` / `\??\` 设备前缀并兼容 UNC 路径）直接核对目标目录。同步修复远端推送升级 Windows（`hmux --node <win> upgrade` -> `scripts/install.py`）与远端 `hmux harness doctor` / `setup` 把有效 skill 联接误报为 `unrelated` 的问题。

## [0.8.1] - 2026-12-09

### 新功能
- **显式触发、强制 SHA-256 校验的一键升级命令（`hmux upgrade` 与独立 `scripts/upgrade.py`）**：严格按需手动触发（绝不做后台静默自更新），避免打断长周期会话、后台服务或离线 GPU 节点。
  - `hmux upgrade --check` 只读查询最新 GitHub Release 并与本地（或 `--node <name>` 远端节点）版本对比，零副作用。
  - `hmux upgrade [--version vX.Y.Z]` 自动下载 `SHA256SUMS.txt` 及对应版本的便携包/wheel，强制校验 SHA-256 并拦截压缩包路径穿越/软链，自动识别本机已安装的 `tool-sources` 目录与 venv/wheel `hmux` 入口（`--mode auto|tool-sources|wheel|both`），复用 `scripts/install.py` 的 `.before-*` 备份机制便于回滚，并在 wheel 升级后校验依赖版本区间（防范 `websockets >= 17` 等依赖冲突）。
  - 支持内网/离线升级 `--from-file <本地 bundle/wheel/目录>`（支持 `--sha256` 或自动核验同目录 `SHA256SUMS.txt`），以及通过 `hmux --node <name> upgrade` 从本机校验后经 OpenSSH 推送升级远端节点（远端无需直连 GitHub）。
  - `scripts/run.py` 为本地 `upgrade` 增加纯标准库快路径，跳过 `psutil` 等 C 扩展导入，避免 Windows 自升级时因 `.pyd` 占用导致目录替换失败。

## [0.8.0] - 2026-12-09

### 新功能
- **按需回环 SSH 反向隧道管理（`hmux tunnel`）**：新增 `tunnel setup / up / down / status / list`、轻量独立 `_tunnel-watch` 指数退避重连守护进程及桥接端窄权限 `tunnel.register` / `tunnel.deregister` RPC，零常驻公网中继守护进程、零系统自启服务。
  - 贯彻「默认安全 + 具体修复指引 + 显式用户覆盖开关」原则：默认尊重用户 `~/.ssh/config`（可选 `--isolated-ssh-config` 生成最小 `-F` 配置，绝不使用会清除命令行 `-R` 的 `ClearAllForwardings=yes`）；启动前检查桥接 `sshd -T`（`GatewayPorts` / `AllowTcpForwarding`）并在启动后跨 IPv4/IPv6 复核回环绑定（Linux `ss → netstat → /proc/net/tcp + /proc/net/tcp6`、macOS `lsof → netstat`、Windows `Get-NetTCPConnection → netstat`）；`--ssh-option` 默认正向白名单配 `--unsafe-ssh-options`，并提供 `--allow-non-loopback` / `--skip-bridge-checks` 显式放行。
  - 自适应 `tunnel setup` 支持只读 `--dry-run`、确定性 `planHash` 审批门禁（非交互模式必须 `--yes --accept-plan-hash <hash>`，远端变更另需 `--allow-remote-mutations`）、方向 1 与方向 2 双密钥严格隔离、以及 Windows `administrators_authorized_keys` 识别与语言无关 SID `icacls`（`*S-1-5-18`、`*S-1-5-32-544`）指引（非提权返回退出码 `4` `incomplete`）。
  - 桥接端独立临时注册表（`<stateDir>/tunnels/registered-nodes.json`，只读合入 `NodeRegistry`，绝不改写 `config.json` 或覆盖手工节点），默认关闭需显式开启 `hmux config set --allow-tunnel-registration true`，磁盘仅存令牌 SHA-256 哈希，支持 `(requestId, epoch, recoverySecret)` 多条目丢包恢复与断联拆除 `deregister_pending` 墓碑。
  - 可选用户级开机/登录自动重连（`hmux tunnel autostart install / uninstall / status / list` + `_tunnel-service` 前景重连守护器）：先预览（`--dry-run` + `planHash`）、无需 root/管理员权限——支持 macOS `launchd` LaunchAgent、Windows `HKCU\...\Run`（`pythonw.exe` 零弹窗）与 Linux `systemd --user`，并支持一键无残留卸载。
- **平等的第 1 层多 Harness `SessionDriver` 架构（`codex`、`claude`、`pi`、`agy`、`dsh`）**：
  - 统一 `(command, harness)` 路由，全面支持 `create`、`send`、`list`（含 `list --harness all`）、`read`、`status`、`interrupt`、`fork`、`wait`；Codex 继续以 `app-server` 作为单一事实源（`sessionId == threadId`，零镜像目录）并 100% 兼容旧版 RPC。
  - 非 Codex 驱动本地及跨机 SSH `driver.*` RPC（`driver.create/send/list/read/status/interrupt/fork/wait_peek/wait_commit`）完全脱离 `codex` 二进制依赖；`ping` 新增广播 `capabilities: {harnesses, driverOps, tunnelOps}`。
  - 独立托管 `_driver-run` 执行器支持 `0600` 临时 prompt 文件读取即删、二进制 UTF-8 LF `stdin`、`stderr.log` 严格隔离、`(harness, nativeStorageRoot, nativeSessionId)` 独占锁、双 PID 生命周期 + Windows Job Object（`KILL_ON_JOB_CLOSE`）/ POSIX `setsid` + `killpg` 连根中断、`--permission-mode`（区分 `permission_denied` 与 `waitingForInput`），以及由 `hmux gc` 保护的三态崩溃安全回执。
  - 单租约混合 `hmux wait`：在单个 `CursorStore.lease` 下复用等待 Codex 线程、非 Codex 会话（`CursorStore.sessions`）与 inbox 通道，支持 `--wake-on-marker`（`line` / `substring`）与参数化远端 `SshTransport.call_wait(op=...)`。
  - 协议漂移抗性与实测版本矩阵：非 Codex 驱动仅依赖 4 项最小信号并内置浅层通用 JSON + 有界原始 stdout 兜底（`schemaFallback: true`、`nativeSessionIdSource: "native" | "fallback"`），记录 Codex（`0.162.0`–`0.174.0`）、Claude Code（`2.1.337`–`2.1.339`）、Pi（`0.73.0`、`1.8.0`）、Agy（`1.5.26`）与 DSH（`0.2.2-rc.5`）三平台实测基线。
  - 缺失 harness 独立隔离报告与快速失败（`HarnessNotInstalledError` / `UnsupportedCapabilityError` 返回退出码 `2`），并将 `agy` 二进制发现与 Google `gemini` CLI 彻底解耦。

### 修复
- **隧道就绪校验、恢复与 SSH 配置加固**：启用 OpenSSH `LogLevel=DEBUG1` 精确同行 `listen` 端口确认与 Windows PowerShell `-EncodedCommand` 回退；新增多条目 `pending-register` 恢复与基于恢复凭证的 `tunnel.deregister`（每条目独立重建隔离 `-F` 配置），丢响应后即使切换桥接机/端口/隔离配置或关闭注册策略，仍可通过 `tunnel down` / `down --all` 干净清理；无损兼容 OpenSSH `Host=` / `Host =` / `Match=` / 缩进块；新增跨 `stateDir` 自启服务冲突保护与原子隧道归属校验。
- **驱动等待、日志轮转与发送幂等加固**：增量事件读取绑定 `(readSegment, readOffset, readGeneration)`，消除日志轮转跳事件或误报 `session_cursor_gap`；为 `create --wait --consumer` 与 `send --request-id --consumer` 持久化发送前 `preSeq` / `preLogGeneration` 水位，重放不漏消费；`substring` 模式按消息作用域（`pendingMarkerMsgIndex`）原地去重（O(1) 不自驱逐、空行行号一致、Pi `message_update` + `message_end` 不重复唤醒）；支持共享总线多节点扇出 `CursorStore.lease`。
- **源码包完整性**：补齐 `MANIFEST.in`，确保 `sdist` 完整包含 `tests/`、`docs/`、`assets/`、`skills/` 与 `scripts/`。

### 文档
- 新增中英双语独立参考文档 [docs/tunnel.md](docs/tunnel.md) / [docs/zh-CN/tunnel.md](docs/zh-CN/tunnel.md) 与 [docs/drivers.md](docs/drivers.md) / [docs/zh-CN/drivers.md](docs/zh-CN/drivers.md)，大幅精简双语 `README` 并将底层架构图、消息拓扑图与细节说明迁入对应专题文档，日常 `SKILL.md` 保持正交精简仅在末尾附 1 行按需链接，并同步纳入 `pyproject.toml` 与 `scripts/install.py` 双发行清单。

## [0.7.1] - 2026-12-08

### 变更
- 将 `defaultProviderMode` 精简为两档规范模式——`managed`（**新默认**）与 `app-only`（严格仅接外部控制 socket），并在 `v0.x` 保留 `auto` 作为向后兼容别名（自动归一化为 `managed`）。`managed` 模式下只要 `app-server-control.sock` 可达仍优先复用，无控制 socket 时自动拉起隔离托管默认服务（让使用私有 `stdio://` 子进程的 Windows Codex Desktop 与无头主机开箱即用），仅在检测到不可达的同路径外部 `unix://` daemon 冲突时拦截。

### 修复
- 封堵 `app-only` 的两处路由绕过（外部 App 正在服务其他 provider 时显式请求默认 provider，以及已有线程在 App 不可达时回退到旧托管服务），并在 `endpoint_for_thread` 中独立探测 App 与托管端，避免卡死的旧托管实例阻断健康 App 上的线程。
- 加固同路径 `unix-daemon` 冲突检测：改用 `realpath` 规范路径比较并按进程自身 `CODEX_HOME` 推导默认 socket（同时消除隔离 `--home` 误拦截与跨 home 显式同路径 `--listen unix://` 漏拦截），并在托管启动/回滚路径增加与 `server stop` 一致的保护，严禁删除指向 `app_socket` 的路径。
- 加固 Windows 二进制发现与诊断体验：通过 `winreg` 免提权发现 Microsoft Store MSIX `OpenAI.Codex_*` 内置 `codex.exe`，排除 `%LOCALAPPDATA%\OpenAI\Codex\Codex.exe` 桌面 GUI 可执行文件并修复 `LOCALAPPDATA=""` 回退当前目录问题，统一显式 `--binary` Windows 脚本包装器的校验，接入 Win32 `GetTokenInformation(TokenElevation)` 管理员提权检测并在 `doctor` / `app-only` / proxy / 启动早退错误中给出非管理员终端指引，`package_version()` 支持解析 `.cmd`/`.bat`/`.ps1` npm/pnpm shim，Windows 子进程补充 `CREATE_NO_WINDOW`，并修复非管理员 Windows 下的 `WinError 1314` 测试失败。

### 文档
- 新增中英双语 [Windows 平台指南](docs/zh-CN/windows.md) / [Windows Platform Guide](docs/windows.md)，完整说明 Desktop `stdio://` 架构差异、独立托管服务、双同 provider 实例共存与 Layer 2 双向通信，以及常见报错排查。
- 统一更新 `README.md`、`README.zh-CN.md`、`docs/`、`docs/zh-CN/`、`skills/codex-provider-external/SKILL.md`，并将 `docs/zh-CN/` 中文文档镜像一并纳入便携包与 wheel 发行清单。

## [0.7.0] - 2026-12-07

### 新功能
- 新增 `defaultProviderMode` 配置项（`app-only` / `auto` / `managed`），支持 `hmux config set/unset --default-provider-mode` 与 `HMUX_DEFAULT_PROVIDER_MODE`（兼容 `CPR_DEFAULT_PROVIDER_MODE`）：默认保持 `app-only` 零破坏兼容，`auto` 模式在确认本机无外部 Codex App 进程时自动为默认 provider 启动托管服务，`managed` 模式显式允许在无控制 socket 的桌面 App 旁独立拉起托管服务。
- 已有线程改为按实际加载归属选路（`Runtime.endpoint_for_thread`），并让 `wait_multi` 按 `(provider, socket)` 分组：即使 Codex App 中途恢复上线，正在托管服务上运行的线程仍精准路由回托管实例，避免 `steer` 追问或读历史错路。
- `hmux server stop` 支持在严格身份校验与全分页 `thread/loaded/list` 活跃任务检查通过后，安全停止本工具托管的默认 provider 服务，同时保持双重锁死保护绝不误停外部 Codex App。
- `hmux doctor` 新增 `defaultProvider`、`configuredDefaultProvider`、`defaultProviderMode` 字段与同 provider 双进程并存告警。
- 新增对标上下双语规范的 `.github/RELEASE_TEMPLATE.md`、`CHANGELOG.zh-CN.md` 以及全套 `docs/zh-CN/` 中文对照文档。

## [0.6.1] - 2026-12-07

### 修复
- 将 Windows 上原有的 `icacls /inheritance:r /grant:r` 替换为 Win32 `SetNamedSecurityInfoW` 原子受保护 DACL（及 Owner）写入（`D:P(A;OICI;FA;;;<sid>)`），并按原生 Codex 校验谓词逐字段复验（单一普通 Allow ACE、`OI|CI`、`FILE_ALL_ACCESS`、拒绝 junction/reparse point），升级后自动原位修复已有 `cpr-*` 运行目录残留的显式 `NT AUTHORITY\SYSTEM` / `BUILTIN\Administrators` 权限，无需用户手动操作。
- 自动收紧 POSIX 上过宽或不可写的旧运行目录至 `0700`，统一本地与远端 SSH `hmux doctor` 诊断并输出 `runtimeDirectorySecurity`（遇到坏目录或缺失 `codex` 二进制时不崩溃），且让 `node doctor` 的 `ping` 与总线探测不再依赖托管 socket 目录。
- 修复 macOS/BSD 共享总线锁死锁（`flock` 与 `fcntl(F_SETLK)` 共用内核锁表，现改为仅 Linux 叠加双锁）。
- Windows `discover_binary()` 接入 `--home` 并穿透 npm `codex.cmd` 包装脚本定位官方 `vendor/*/bin/codex.exe`；读状态与 inbox 文件启用 `FILE_SHARE_DELETE`，替换改用 Win32 `FileRenameInfoEx` POSIX 语义原子替换；后台持续排空 `app-server proxy` 的 `stderr` 防止管道阻塞；修复 Windows 跨盘符 skill 软链与 PowerShell junction 创建、修复 `state.locked()` 连续双取消漏锁、保持 `trim_before(..., dry_run=True)` 零建锁文件，并在 `node doctor --bus` 中验证真实跨机持锁互斥。
- 新增 `ubuntu-latest` / `macos-latest` / `windows-latest` 三平台 GitHub Actions CI，并在发布工作流中作为 Release 打包上传的前置门禁。

## [0.6.0] - 2026-12-07

- 正式更名为 `harness-mux`，以 `hmux` 作为主 CLI，并在整个 `v0.x` 保留 `cpr` 入口与旧配置/环境变量兼容；原生 Codex 子代理模板独立拆至 [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)。
- 实现沙盒安全的第 2 层总线隔离（仅 `busDir` 可写即可收发消息，支持 `hmux gc --bus-only`）。
- 支持接收端在 `presence` 中声明 doorbell 唤醒通道，兼容旧版 Unix 数据报发送端与文件轮询自动兜底。
- 正式接入 DSH 与 Pi，提供便携安装目标与只读 `hmux harness list` / `doctor` 以及预览优先、带备份与 `--revert` 的 `hmux harness setup`。
- 基于 `v0.4.2` 的托管服务隔离与提交落盘加固，保持跨 PID 命名空间的旧监听兼容与 epoch 租约隔离。

## [0.5.0] - 2026-12-07

- 将包名、安装目录与主 CLI 更名为 `harness-mux`、`tool-sources/harness-mux` 与 `hmux`，保留 `cpr` 兼容与旧节点 SSH 自动回退。
- 新用户默认使用中立状态目录，老用户原位复用既有 `~/.codex/provider-runtime`，双目录同时有数据时显式报错拒绝猜测。
- 将 `codex-delegation` 拆分为独立技能，Codex 安装精简为 `agent-mailbox` 与 `codex-provider-tasks`。

## [0.4.2] - 2026-12-07

### 修复
- 按 `CODEX_HOME` 与 `stateDir` 隔离托管 Codex 服务，同时按共享 bus 保留 inbox doorbell 互通。
- 保留 GC 锁、拒绝非法保留天数，并支持截断 JSONL 日志行后的邮件/收件箱追加恢复。

## [0.4.1] - 2026-12-04

- 优化 `wait --as` 交互体验，补充 GitHub Release 离线包安装命令。

## [0.4.0] - 2026-12-03

- 新增零守护进程 SSH 多节点 RPC、跨操作系统互操作、共享总线与发布资产打包流水线。

## [0.3.1] - 2026-11-30

- 新增持久化中立 `stateDir` 配置与安装器 `--state-dir` 参数。

## [0.3.0] - 2026-11-26

- 新增对称离线邮件（`mail`）、状态垃圾回收（`gc`）、`agent-mailbox` 技能与中英双语 README。

## [0.2.0] - 2026-11-18

- 新增多目标 `wait`、语义标记唤醒（`--wake-on-marker`）与结构化 inbox 通道。

## [0.1.0] - 2026-11-07

- 首次发布，提供统一的本地 Codex 多 provider 运行时隔离与任务通信能力。
