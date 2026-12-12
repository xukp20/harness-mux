# 多节点与异构集群协作指南

[English](../multi-node.md) | **简体中文**

`harness-mux`（`hmux`）默认保持**单机零守护进程架构**；跨机器多节点协作完全按需启用，围绕三条核心原则设计：

1. **零常驻中继守护进程**：跨机流量直接复用现有安全的 OpenSSH 配置（`~/.ssh/config`、密钥、`ProxyJump` 或 Tailscale SSH），不开放任何监听端口，不自建认证层。
2. **对象归属 + 自动路由**：无需手工判断该走 SSH 还是共享文件系统。
3. **Windows / macOS / Linux 异构互通**：通信采用固定引导命令加 `stdin`/`stdout` 单行 UTF-8 JSON-RPC 封包，彻底规避不同 Shell 引号转义与 Windows 旧控制台编码坑。

<p align="center">
  <img src="../../assets/diagrams/zh-CN/multi-node-topology.png" alt="多机与三端异构拓扑：四层对象模型、零守护进程 SSH JSON-RPC 与可选共享 Bus" width="100%" />
</p>

## 1. 四层实体模型

| 层级 | 标识 | 作用域与归属 |
| --- | --- | --- |
| **1. 机器（Node）** | `node`（如 `local`、`cpu05`、`win-pc`） | 拥有算力、本地文件系统与 SSH 入口的物理机或虚拟机 |
| **2. Codex Provider 服务** | `provider`（如 `openai`、`my-provider`） | 绑定到特定 `node` 的本地 `codex app-server`（第 1 层） |
| **3. Agent Harness** | `harness`（`codex` / `claude` / `gemini` / `dsh` / `pi` / `script`） | 宿主机 Agent 运行时；`mail`/`inbox` 跨 harness 通用，原生线程控制面向 Codex |
| **4. 会话 vs 逻辑地址** | `threadId`/`instanceId` vs `agent@node`/`channel`/`scope` | 瞬态会话实例 vs 归属于某个 `bus` 的稳定第 2 层地址 |

接入每台宿主机前请先参考 [Harness 配置指南](harnesses/README.md)。若 NAT 后主机需要经由跳板机按需拉起反向 SSH 隧道，请参阅 [按需 SSH 反向隧道指南](tunnel.md)；如需本地或跨机驱动非 Codex CLI 会话（`--harness claude|pi|agy|dsh`），请参阅 [多 Harness 第 1 层驱动指南](drivers.md)。

## 2. 统一路由模型：Node 与 Bus

- **第 1 层对象**（Codex provider、线程、本地 `app-server` socket）始终归属特定 **`node`**——即使集群挂载了 CephFS 或 NFSv4，Unix socket 与 Codex 进程依然只在本机有效。
- **第 2 层对象**（`mail`、`inbox`、第 2 层消费者游标、`presence`）归属 **`bus`**（存储域）：
  - 无共享文件系统时，每个节点自成一个隐式总线（`bus == node`）；
  - 拥有可靠 POSIX 共享文件系统（CephFS 或支持跨机锁的 NFSv4）时，多个节点可声明相同的逻辑 `bus` 名与共享 `busDir`。
- **唯一路由规则**：
  - 目标与本机同属一个 **`bus`** -> 直接操作共享 `busDir`（文件轮询感知更新）；
  - 目标属于不同 **`bus`**，或目标为远端 **第 1 层 Codex 对象** -> 经由该节点的 SSH 通道转发 JSON-RPC 封包。

## 3. 快速配置

### 注册远端节点（SSH）

```bash
# 注册 Linux/macOS 节点
hmux node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py"

# 可选：指定远端独立的 CODEX_HOME
hmux node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py" \
  --codex-home /home/user/.codex-node5

# 注册 Windows 节点
hmux node add win-pc --ssh my-win \
  --remote-os windows \
  --remote-command "python C:/Users/alice/.codex/tool-sources/harness-mux/scripts/run.py"

# 检查连通性、协议握手、时钟偏差与远端状态
hmux node doctor cpu05
hmux node list --format text
```

### 可选：共享文件系统总线（仅限 CephFS / NFSv4）

保持 `stateDir` 位于**节点本地**，仅将 `busDir` 指向共享挂载点：

```bash
# 节点 1（确保各节点 node-id 唯一）
hmux config set --node-id cpu04 --bus cluster-a --bus-dir /cephfs/team/hmux-bus
# 节点 2
hmux config set --node-id cpu05 --bus cluster-a --bus-dir /cephfs/team/hmux-bus

# 登记对端相同 bus 名
hmux node add cpu05 --ssh cpu05.internal --bus cluster-a \
  --remote-command "python3 /abs/path/to/scripts/run.py"

# 验证双向可见性与真实跨机持锁互斥
hmux node doctor cpu05 --bus
```

> **重要**：`$CODEX_HOME` 必须保持每台主机本地独占，切勿多机共享并发写入；SMB/CIFS、普通 FUSE 或无跨机 POSIX 锁的 NFSv3 不适合作为共享 `busDir`，请直接走 SSH 传输。

## 4. 日常跨节点用法

```bash
# 跨所有节点盘点 Codex 线程、provider、在线状态与通道
hmux node inventory --node all --format text
hmux --node all list --harness codex --limit 10 --format text

# 驱动远端 Codex 线程（同样强制 --external 与 --as 署名）
hmux --node cpu05 --external --as gemini list
hmux --node cpu05 --external --as gemini send --thread THREAD_ID \
  --message "运行基准测试" --request-id req-cpu05-1

# 向远端节点发离线邮件或实时门铃
hmux --node cpu05 mail send --as gemini --scope proj --to astra --new \
  --subject "阶段 1 就绪" --body "产物已放于 cpu04。"
hmux --node cpu05 inbox push --as gemini --channel coord \
  --kind milestone --summary "构建通过"

# 单进程跨节点混合等待
hmux wait --inbox lead --thread cpu05:THREAD_ID --inbox cpu05:coord \
  --consumer lead --timeout 3600
```

`--node local` 可覆盖 `HMUX_NODE`，强制在本机操作。`--node all list` 先在各节点取候选，再按更新时间全局限量。某台机器离线时仍展示其余结果和节点诊断。即使全部失败，聚合命令也退出 `0`，请逐项检查 `nodes[].ok`、`error` 和 `harnessWarnings`。

### 新旧节点互通

`models`、`archive`、`unarchive` 和 `compact` 一次只针对一个节点。可用 `hmux --node B models` 或 `hmux read --session B:codex:THREAD_ID --last`。新写命令须用 `--thread`、`--name` 或带明确 Codex 标识的 `--session`。外部写入加全局 `--external --sender NAME`，目标节点记录一次回执。跨节点查回信时沿用 [mail send 返回的地址和节点](mail.md)。

升级调用端和接收端至 v0.9.2+。发起端先向远端发送 `ping`，仅当相应 `capabilities` 字段为布尔值 `true` 才发送请求。缺少能力时退出 `2`，连接失败退出 `1`。上游 App Server 仍可能拒绝请求。普通全读和列表无需新能力，旧端列表可能全量扫描。

| 请求 | 所需能力 |
| --- | --- |
| Codex `read --limit N` / `--last` | `codexReadLimit` |
| 非 Codex `read --last` | `driverReadLast` |
| `models` | `codexModels` |
| `archive` | `codexArchive` |
| `unarchive` | `codexUnarchive` |
| `compact` | `codexCompact` |

### v0.10.0

新增的 `ping.capabilities` 键表示 hmux 协议支持。实际可用性还取决于目标适配器或 Codex 服务端。需要新 ACP 选项、Codex 入队、单轮档位或指定回合分叉的远端请求先检查能力，再以 `v1.strict` 发送原操作、参数及 `requires`。接收端分派前再次校验。

| 功能 | 能力键 |
| --- | --- |
| ACP 恢复、选项、权限与 MCP | `acpResumeV1`, `acpConfigOptionsV1`, `acpPolicyInfoV1`, `acpMcpProfileV1` |
| 只读快照与增量读取 | `readOnlySnapshotV1`, `readOnlyTailV1` |
| Codex 队列与投递核验 | `codexQueueAddV1`, `codexQueueListV1`, `codexQueueUpdateV1`, `codexQueueDeleteV1`, `codexQueueReorderV1`, `codexDeliveryCheckV1` |
| Codex 单轮档位与指定回合分叉 | `codexServiceTierForTurnV1`, `codexForkLastTurnV1` |
| 历史搜索、Codex 正文与匹配位置 | `historySearchV1`, `codexTextSearchV1`, `codexSearchOccurrencesV1` |
| 交接引用文档 | `handoffRefsV1` |

`handoff prepare` 和 `handoff verify` 仅在本机执行。通过 `mail` 或 `inbox` 发送交接单，文件另行提供。本版不支持 `handoff fetch`。`run_rpc_stdio` 的请求与响应各为一行 JSON，不传输二进制流。

## 5. 协议、投递语义与安全边界

- **两阶段远端 `wait`（`peek` + `commit`）**：远端先以 `peek` 返回事件与 `commitToken`，本地刷完 stdout 后再回调 `commit` 推进远端游标，确保至少一次投递且按事件 ID 去重。
- **断线即清理与 Epoch 租约**：远端 `wait` 监听 `stdin` EOF，SSH 断开立即释放门铃与租约；新 epoch 可抢占旧租约并隔离迟到重放请求。
- 投递结果未知时，CLI 返回 `delivery_unknown` 并退出 `7`。保留原 `requestId`，先核对目标状态与回执。若 `retryable=false`，不要自动重试。指定回合分叉丢失回执时始终不可自动重试。
- **安全选项白名单**：`sshOptions` 拒绝 `ProxyCommand`、`LocalCommand`、`PermitLocalCommand`、`StrictHostKeyChecking=no`、`UserKnownHostsFile=/dev/null`；用户载荷绝不拼接进远端命令行；跨跳 `--external` 写入自动附带 `@<originNode>` 署名。
