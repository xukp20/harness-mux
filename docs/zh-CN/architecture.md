# 架构与存储设计

[English](../architecture.md) | **简体中文**

`harness-mux`（`hmux`）由「多 provider 隔离的 Codex 任务运行时（第 1 层）」与「文件型通用协作总线（第 2 层）」组成。总线目录默认复用 `stateDir`；独立配置 `busDir` 后，沙盒化 Agent 仅需对该单个目录拥有写权限即可完成消息收发。

<p align="center">
  <img src="../../assets/diagrams/zh-CN/multi-provider-isolation.png" alt="突破 Codex 单 Provider 绑定：官方订阅前台与第三方后台隔离互通" width="100%" />
</p>

```text
+-----------------------------------------------------------------------+
|  第 2 层：通用本地 Agent 协作总线（零 Codex 依赖）                      |
|  Codex、Claude Code、Gemini/AGY、DSH、Pi 与 Shell 脚本                 |
|  - 对等身份：--as / --sender / HMUX_AGENT                              |
|  - 离线邮件：hmux mail（按 scope 单表 JSONL + 按读者 ack 回执）         |
|  - 实时唤醒：hmux inbox + hmux wait --inbox（门铃数据报 + 轮询兜底）    |
|  - 总线维护：hmux gc --bus-only                                        |
+-----------------------------------+-----------------------------------+
                                    | 共用门铃、游标与身份标识
+-----------------------------------v-----------------------------------+
|  第 1 层：多 Provider 隔离的 Codex 任务运行时                          |
|  - 默认 Codex App 路由（优先复用控制 socket，支持 managed / app-only）|
|  - 每个额外 provider ID 最多托管一个独立本地 App Server                 |
|  - 线程生命周期：list/find/create/fork/resume/send/read/interrupt      |
|  - 多路复用等待：跨 provider 的 N 条线程 + 语义标记 + inbox             |
|  - 外部写入护栏：--external 写入强制要求显式身份归属                    |
+-----------------------------------------------------------------------+
```

## 协作矩阵

已正式接入的外部 harness 包括 Claude Code、Gemini/AGY、DSH 与 Pi。配置与诊断指南见 [Harness 配置指南](harnesses/README.md)。

| 方向 | 实时唤醒（接收端挂载） | 离线拉取式邮件 | 原生线程控制 |
| --- | --- | --- | --- |
| Codex <-> Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `--reply-to` |
| 外部 harness -> Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send`（`--external --as`） |
| Codex -> 外部 harness | `inbox push` + `wait --inbox` | `mail send` / `check` | — |
| 外部 harness <-> 外部 harness | `inbox push` + `wait --inbox` | `mail send` / `check` | — |

## 存储与备份目录布局

全新安装默认使用 [中立状态目录](usage.md#持久化配置)；如果仅旧目录存在历史数据则原位复用；若两个默认目录同时有数据则显式报错要求通过 `hmux config set --state-dir <DIR>` 或 `install.py --state-dir <DIR>` 指定。`cpr` 在 `v0.x` 中全程保持兼容。

```text
<state_dir>/                       # 节点本地生效的 stateDir
├── contexts/                      # 持久化自定义上下文窗口上限（第 1 层，节点本地）
├── initial/                       # 首回合前的线程初始模型/推理强度配置（第 1 层，节点本地）
├── receipts/                      # 第 1 层任务变更回执
├── commits/                       # 含 Codex 线程的 peek 提交令牌
└── watches/                       # --reply-to 监听日志（可用 `hmux gc` 清理）

<bus_dir>/                         # 默认等同 stateDir；可在 CephFS/NFSv4 跨机共享
├── receipts/                      # Inbox 推送回执
├── commits/                       # 纯 inbox peek 提交令牌
├── mail/<scope>/                  # 每个项目 scope 固定 4 个文件
│   ├── messages.jsonl             #   只追加的规范信件日志（m-<seq>）
│   ├── acks.jsonl                 #   只追加的按读者已读回执
│   ├── readers.json               #   该 scope 已知参与者名单
│   └── .lock                      #   scope 级 FileLock（共享总线走 fcntl.lockf）
├── inboxes/                       # 每个通道固定 3 个文件
│   ├── <ch_hash>.jsonl            #   只追加事件日志（单条 <= 16 KiB）
│   ├── <ch_hash>.meta.json        #   单调递增高水位 lastSeq
│   └── <ch_hash>.lock             #   通道 FileLock
├── presence/                      # 无常驻守护进程的在线状态（armed/recent/stale）
│   ├── <instance_hash>.json       #   实例活跃时间及各监听者心跳与门铃声明
│   └── <instance_hash>.lock       #   Presence FileLock
├── cursors/                       # 每个消费者的游标与租约
│   ├── <consumer_hash>.json       #   Inbox 与线程高水位游标
│   ├── consumer-<hash>.lease.json #   Wait 独占租约与 epoch
│   └── <consumer_hash>.lock       #   游标与租约共用锁
└── .sock/                         # 本地总线可选的瞬态数据报 socket 目录

/tmp/cpr-b<hash>/                  # 兼容旧版本的本地门铃 socket 目录
└── ibx-<ch8>-<pid>-<rand>.sock    # 数据报 socket 或别名

/tmp/cpr-<hash>/                   # 按 CODEX_HOME 与 stateDir 隔离的托管服务目录
└── <key(provider)[:12]>.sock / <key(provider)>.json  # 托管 App Server socket 与元数据
```

## 安全边界

1. **外部 Agent 零侵入消息**：实时唤醒完全基于接收端主动挂载的 `wait --inbox`，离线邮件纯拉取，绝不向 Claude、Gemini/AGY、Pi 或 DSH 内部运行时注入消息。
2. **默认 Codex App 保护**：无论默认模式（`managed`）还是严格模式（`app-only`），只要外部 Codex App 控制 socket 可达均优先复用且绝不停止、重启或替换它；即使托管实例与外部 App 并存，已有线程也会按实际加载归属精准选路。
3. **禁止静默切换 provider**：已有 Codex 线程始终按元数据记录的 provider 路由，传入冲突的 `--provider` 会在投递前直接失败。
4. **未知反向请求不自动批准**：未识别的 Codex 服务端反向请求保持未响应，并如实上报为 `waitingForInput`。
5. **外部写入显式归属**：`--external` 变更必须附带 `--as` 或 `--sender`，并在发往 Codex 的消息前加上来源标注。
6. **先刷盘再推进游标**：多目标 `wait` 先将 JSON 事件刷新至 stdout 再推进消费者游标，避免输出管道中断导致丢事件。
7. **零守护进程多节点边界**：可选跨机传输完全复用既有 OpenSSH 配置，经由 UTF-8 `stdin`/`stdout` JSON-RPC 封包（`hmux rpc`）完成，配合两阶段 `peek` + `commit`、epoch 租约、`delivery_unknown`（退出码 `7`）与每主机独立的 `$CODEX_HOME` 隔离。详见 [多节点协作指南](multi-node.md)。
