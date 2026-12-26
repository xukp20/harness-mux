# Codex 队列与投递核对

[English](../codex-queue.md)

使用明确的 Codex 目标，例如 `--thread T`、`--session codex:T` 或 `--session lab-a:codex:T`。使用裸 `--session T` 时还需指定 `--harness codex`。

## 发送与核对

```sh
hmux --node lab-a send --thread T --mode queue --request-id R --message-file -
hmux --node lab-a queue list --thread T --limit 20
hmux --node lab-a queue check --thread T --request-id R
```

指定单节点和完整线程 ID。可加 `--provider` 核实归属。外部写入须传全局 `--external --as NAME` 或 `--external --sender NAME`。正文默认原样投递，`send` 与 `queue update` 均支持指定[外部消息前缀](session-organization.md)。

可用 `send --mode queue` 入队，也可在 Codex `create`、`fork`、`resume` 附带首条消息时用 `--mode queue`，不能同时传 `--last-turn`。发送可能恢复冷线程，空闲线程可能立即消费。followup 仍按忙闲选择 steer 或 start。queue 与 wait、reply-to、model、effort 及两种服务档位互斥。发送时显式指定 consumer 可锚定游标，列表和核对不会锚定、恢复线程或启动回合。

保留发送请求 ID **R**。复合操作的首条消息使用原请求 ID 加 `:send`。原生确认另给出队列项 ID **Q**，供编辑使用。add 回包只证明当时已接收，后续 list 可以确认当前是否在队。断线时即使 Codex 已执行，回执仍可能停在 pending 或 uncertain。请在同一目标节点和状态目录核对 R，不自动重发。

| 核对状态 | 证据 | 退出码 |
| --- | --- | --- |
| `queued` | 列表中唯一匹配 `clientUserMessageId=R`。`inputChanged` 表示当前输入是否改变。 | 0 |
| `started` | 已有可信回合绑定，或某回合内唯一的用户消息带有 `clientId=R`。 | 0 |
| `completed` | 已绑定回合进入终态。查看 `outcome` 区分完成、失败和中断。 | 0、3 或 4 |
| `unknown` | 查看 `lastConfirmed`、`reason`、`checkedAt`。队列项消失、ID 重复、关联缺失、历史不全或端点离线都可能导致无法确认。 | 7 |

核对只读取原回执、队列和完整回合项，不修复回执。相同正文、时间接近、item ID 和 client turn ID 均不能证明投递。删除单列 disposition，不能证明执行已取消。去重依赖同一状态目录中保留的回执。回执清理后或切换状态目录后无法保证去重。

## 管理队列

```sh
hmux queue list --thread T
hmux queue update --thread T --id Q --message-file - --request-id E --if-revision REV
hmux queue delete --thread T --id Q --request-id D --if-revision REV
hmux queue reorder --thread T --id Q2 --id Q1 --request-id O --if-revision REV
```

以上是独立示例。每次改动前都从完整列表获取最新 **REV**。有限列表还有后续页时，或用 `--cursor` 续页时，不提供 revision。原样传递游标。序号只在当前页有效，预览最多显示 120 个字符并省略元数据。编辑使用队列项 ID。重排须列出所有当前 ID，每个恰好一次。

仅当输入为单条纯文本且与预览完全相同，`previewIsFullInput` 才为真。含附件、文本标注、截断或替换控制字符时均为假。修改已知消息前仍需核对两个 ID 和完整列表版本。追溯历史投递时使用 `queue check`。轮次摘要可能遗漏同轮后续用户消息，所以长会话需要逐页读取完整记录。取证失败会报告出错阶段，如 `evidenceUnavailable:timeout:history`。

revision 对有序的队列项 ID、客户端 ID 和输入摘要计算哈希。写前重读全页并检查版本，写后重新核对。每次扫描最多 50 页，每页最多 100 项。检查与写入之间仍可能有原生客户端抢先修改。若 `verified` 为假，请核查返回的实际顺序并重新列出队列。`deleted` 为假表示项目已消失或变化。管理写入丢包时，先检查队列和该次编辑回执再决定后续操作。

每种远端操作都要求节点独立声明对应能力。旧 hmux 节点会被拒绝。仅当可信旧版原生连接明确返回 `thread/queue/add` 方法不存在、确认未分派时，才允许调用原有 CLI。队列关闭、权限错误、畸形回包和超时均不能回退。旧 CLI 的正文在 argv 中可见，受命令行长度限制，无法进行原生关联。

## 单轮档位

```sh
hmux send --thread T --mode start --service-tier-for-turn fast --message "检查差异"
hmux send --thread T --mode start --service-tier-for-turn default --message "使用标准速度"
```

仅支持空闲 Codex 线程显式 start。省略时继承持久档位，非空白自定义档位原样传递。不能与 `--service-tier`、followup、steer 或 queue 搭配。当前连接的握手须能无歧义地识别 Codex 正式版，最低版本为 0.177.0。结果记录 `requestedServiceTierForTurn`，不保证实际速度。并发启动可能并入已有回合，结果未确认时请核对投递。

## 远端兼容性

队列发送和单轮覆盖先检查远端能力，再使用 `v1.strict`。普通发送沿用原协议。能力缺失或降级会阻止写入。确认回包丢失时返回退出码 7、请求 ID 和只读核对命令。常规清理会保留 pending 和 uncertain 回执。

列表与核对只使用已有可信端点。仅能通过代理连接时（含 Windows 代理模式）无法使用该读取路径。端点不可用时投递状态保持待核实。

Codex 0.177.3 协议参考包括[原生队列类型](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/thread.rs)和 [turn/start 参数](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/turn.rs)。
