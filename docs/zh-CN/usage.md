# CLI 使用索引

[English](../usage.md) | **简体中文**

使用已安装的 `hmux` 命令（`cpr` 在 `v0.x` 中继续兼容）。全局选项放在子命令之前：

```text
hmux [-V|--version] [--config-file PATH] [--home PATH] [--state-dir PATH] [--bus-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND
```

可设置 `HMUX_NODE=<节点名>` 作为默认远端节点（`--node local` 强制回到本机；`config` / `tunnel` / `node` / `harness` / `gc` 等本机命令忽略 `HMUX_NODE`）。默认输出 JSON（常用命令支持 `--format text|quiet`）；写入请带 `--request-id` 并先读后试。

## v0.10.0 命令速查

| `hmux` 子命令 | 专题 |
| --- | --- |
| `snapshot`、`ui`、`snapshot --events --format jsonl` | [只读观察](snapshot-ui.md) |
| `search TERM`、`search TERM --occurrences T`、`fork --thread T --last-turn U` | [搜索与保留指定回合的分叉](history-search.md) |
| `send --mode queue`、`queue list/check/update/delete/reorder`、`send --mode start --service-tier-for-turn fast` | [Codex 队列与投递核验](codex-queue.md) |
| `create --harness acp --agent PROFILE`、`send --session acp:ID` | [ACP v1 会话恢复、选项与 MCP](acp-v1.md) |
| `handoff prepare`、`handoff verify`（仅本机） | [通过 mail 或 inbox 交接文件引用](handoff.md) |

退出码 `7` 表示 `delivery_unknown`。保留请求 ID，先核对回执。Codex 发送可用 `hmux queue check --thread T --request-id R` 核验。另见[远端能力表](multi-node.md#v0100)。

## 按场景直达参考卡片

| 需要做什么 | 阅读文档 |
| --- | --- |
| Codex 线程（`doctor`、`server`、`models`、`read --last`、`archive/unarchive/compact`、`create/fork/resume`、`send --mode`、`--service-tier fast`、`--effort persistent`、`--reply-to`、`--external`） | [codex-threads.md](codex-threads.md) |
| 非 Codex 与 ACP 驱动（`--harness claude\|pi\|agy\|dsh\|acp`、`--ephemeral`、只读 `watch`） | [drivers.md](drivers.md) |
| 离线拉取式邮箱（`mail send/check/list/read/ack`） | [mail.md](mail.md) |
| 在线门铃（`inbox`）与单/多目标 `wait`（游标租约、标记、退出码 `0`–`130`） | [inbox-wait.md](inbox-wait.md) |
| 多节点 SSH 路由（`node add/inventory`、共享文件系统 `busDir`） | [multi-node.md](multi-node.md) |
| 反向 SSH 隧道（`tunnel setup/up/down/autostart`） | [tunnel.md](tunnel.md) |
| 持久化配置、`cpr` 迁移、`gc`、`hmux upgrade`、`codex-delegation` | [ops-and-config.md](ops-and-config.md) |
| Windows Codex Desktop 共存与 Win32 ACL | [windows.md](windows.md) |
| 各 Harness 单独配置（`codex`、`claude`、`gemini`、`dsh`、`pi`） | [harnesses/README.md](harnesses/README.md) |

## 旧版章节锚点跳转

### 检查与连接
详见 [codex-threads.md](codex-threads.md#检查与连接)。

### 默认 Provider 路由模式（`defaultProviderMode`）
详见 [codex-threads.md](codex-threads.md#默认-provider-路由模式defaultprovidermode)。

### 创建、分叉与恢复
详见 [codex-threads.md](codex-threads.md#创建分叉与恢复)。

### 发送、等待与中断
详见 [codex-threads.md](codex-threads.md#发送中断与单线程-wait) 与 [inbox-wait.md](inbox-wait.md#标准-wait-退出码表)。

### 顺手 CLI 优化与只读 `watch`（`v0.9.0+`）
详见 [drivers.md](drivers.md#日常用法与顺手快捷键) 与 [drivers.md](drivers.md#只读实时流hmux-watch-vs-hmux-wait)。

### 多目标等待与结构化收件箱
详见 [inbox-wait.md](inbox-wait.md)。

### 持久化配置
详见 [ops-and-config.md](ops-and-config.md#持久化配置与目录解析)。

### 回复投递与外部 Agent
详见 [codex-threads.md](codex-threads.md#回传投递--reply-to-与-reply) 与 [codex-threads.md](codex-threads.md#外部-agent-调用--external)。

### 显式升级（`hmux upgrade`）
详见 [ops-and-config.md](ops-and-config.md#显式升级hmux-upgrade)。

### 原生子代理分工
详见 [ops-and-config.md](ops-and-config.md#原生-codex-子代理分工)。
