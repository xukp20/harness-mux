# 只读快照与终端面板

以下示例适用于完成 CLI 和 RPC 注册后的 v0.10 命令。观察模块也可以直接配合本地测试数据使用。

```sh
hmux snapshot --state active --format text
hmux --node all snapshot --harness all --limit 30 --format jsonl
hmux ui
hmux ui --state all
hmux --node lab-a ui --session codex:t-123
hmux --node all snapshot --events --format jsonl
```

## 选择视图

`snapshot` 默认以 JSON 输出本机快照。`ui` 默认展示本机和所有已配置节点。
全局 `--node` 优先于 `HMUX_NODE`，可用 `--node local` 强制查看本机。
两者都支持 `--harness`、`--provider`、每节点独立的 `--limit`（1–200，默认 50）
及以秒为单位的有限正数 `--timeout`（默认 4）。非交互终端只打印一次表格。
JSON 等待所有结果，JSONL 先输出各节点的 pending 帧，随后按完成顺序逐节点输出结果。
某个来源成功返回空集合时清空其记录，读取失败时保留旧记录并标明陈旧时间。
判断记录是否缺失前请检查 `partial`、`warnings` 和 `failedSources`。全部不可用时返回非零退出码。

两条命令均支持 `--state all|loaded|active`。交互式 `ui` 默认使用 `loaded`，隐藏原生状态或回合状态
为 `notLoaded` 的会话。`active` 只显示运行中、待审批或等待输入的会话。`snapshot` 与非交互式
`ui` 默认使用 `all`。筛选在每个节点应用 `--limit` 后进行。使用 `--events` 时只能省略状态选项或指定 `--state all`。

面板按完整的 `routeNode:harness:sessionId` 保持选中项。可用 `--session last`、
唯一 ID 前缀、完整限定地址或 `--name` 加精确标题，在首屏结果中定位。匹配不唯一时拒绝选择。
按更新时间跨机排序只作参考。快照含完整标识符及用于匹配的固定标题摘要，应按私有元数据处理。
简短或易猜的标题可能通过比对摘要被推断出来。

未显式指定 `--state` 时，若 `--session` 或 `--name` 定位到 `notLoaded` 会话，交互式面板会自动以
`all` 打开。筛选栏显示隐藏的会话数。切换筛选只使用当前缓存页，不增加 RPC。

| 按键 | 动作 |
| --- | --- |
| ↑ / ↓ 或 k / j | 移动并关闭旧观察 |
| PgUp / PgDn 或 Ctrl+u / Ctrl+d | 上下翻页 |
| Home / End 或 g / G | 跳到首条或末条会话 |
| f | 按 `loaded`、`active`、`all` 循环切换 |
| h / n | 依次切换缓存中的 Harness 或当前路由中的节点，再回到全部 |
| / | 边输入边匹配地址（含节点和 Harness）、provider 或显示状态，不区分大小写 |
| 输入时按 Backspace / Enter / Esc | 删除一个字符、保留筛选退出输入或清空关键词退出输入 |
| x | 恢复启动时指定的状态或默认状态，清空其他筛选 |
| Enter / Esc | 展开选中项或收起 |
| c | 通过本机剪贴板工具复制完整地址，工具不可用时显示地址 |
| o | 显示原生 ID 和可手动执行的普通读取命令 |
| q / Ctrl+C | 关闭观察或以 130 退出 |

仅展开项轮询可见的助手文本。面板清除控制序列、限制文本长度并标出缺口。
只有回合终态才能确认完成。PID 存活、线程空闲、观察断线均不能证明完成。
审批和输入请回到原客户端处理。关闭面板不影响底层任务运行。

## 数据与信任边界

- 观察不启动或修复服务，不改 ACL 或会话记录，不探测业务锁，不注册邮件读者，不刷新 presence，
  不签收消息，也不移动 wait 游标。邮件和收件箱只显示名称，未读数未知。
  汇总视图仅对明确同名的共享总线去重。JSONL 保留各节点独立帧。
- 仅检查已有且目录私有的 Unix 套接字。托管服务记录必须与路径、进程和 provider 一致。
  Windows 与强制代理模式仍显示已有本地元数据，并标记 Codex 不可用。索引读取要求实际握手
  确认受支持的 0.177.0 或更高版本服务端，并使用 `useStateDbOnly`。未知版本仍可能提供已加载线程的元数据。
  握手中出现冲突的 Codex 版本号时禁用索引读取。过滤 provider 或分页前先跨端点核对归属，
  跳过同时被多端加载的线程并标记 `doubleLoaded`。连接可能影响服务遥测、系统访问时间和日志。
  SSH 严格验证主机密钥，禁止更新密钥、转发和复用控制套接字。仅配置已知可安全 ping 的节点。
  观察时用 `ssh -G` 检查实际路由。若需 `ProxyJump` 或 `ProxyCommand`，因无法确保子连接遵守
  只读设置，观察端会报告 `proxyUnsupported`。普通 RPC 保持原有连接方式。
  对端没有所需能力时止于 ping。
- 最多并发观察六个节点，正常约五秒刷新一次。失败后带抖动退避，最长一分钟。
  新鲜度使用本机单调时钟。偏差估计取对端采样时间与本机收发墙钟中点之差，
  不确定度至少为往返时间的一半。本机墙钟跳变时该估计作废。
- `snapshot.get` 仅读取当前节点，可选游标用于原生索引续页。`snapshot.tail` 需要完整 ID
  和单个 harness，返回事件、缺口、模式、观察时间与可丢弃的 `nextPosition`。
  观察位置仅供同一目标下次 tail 使用，与原生分页游标、消费者游标各自独立。
  非 Codex 首次从最近四个日志段中最多读取 256 KiB。Codex 首次只取近期一页，追赶时最多三页。
  面板无法恢复缺失的历史。

## 仅输出变化

`--events --format jsonl` 在前台运行。各来源首屏静默。每次刷新在每个节点最多检查 16 个
已加载或刚转为空闲的 Codex 线程，优先检查上一帧活跃的线程。每次只读最新一轮，仅保留回合 ID
和状态。检查未能全部完成时显示 `incompleteCoverage`。单凭空闲状态不会推断成功。每条变化只含
`v`、`eventId`、`node`、`harness`、`shortId`、`kind`、`observedAt` 和 `locatorHint`。
类型限定为 `needs_input`、`approval`、`failed`、`completed`、`gap`。短 ID 使用摘要。
重连后重建基线。有界队列为慢读者合并变化，并用 gap 提示丢帧。去重仅在本次进程中有效。
没有网络通知服务、远程控制入口或自动转发。
