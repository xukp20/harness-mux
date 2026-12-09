# 多 Harness 第 1 层驱动指南（`--harness`）

[English](../drivers.md) | **简体中文**

自 `v0.8.0` 起（并在 `v0.9.0` 扩展通用 ACP 协议驱动），`hmux` 将所有受支持的 CLI Agent 运行时（`codex`、`claude`、`pi`、`agy`、`dsh` 与通用 `acp`）抽象为平等的第 1 层 `SessionDriver`，统一纳入同一套命令与 RPC 接口（`create`、`send`、`list`、`read`、`status`、`watch`、`interrupt`、`fork`、`wait`），同时保持 Codex 多 provider `app-server` 运行时与其他非 Codex 独立 CLI/ACP 会话完全解耦。

## 架构与单一事实源（SSOT）

- **`codex`（省略 `--harness` 时的默认行为）**：直接实时读取 `codex app-server`（`sessionId == threadId`，不在 `<stateDir>/sessions/` 下写任何镜像副本）。所有旧版 `v0.7.x` Codex 命令、`--thread`、`--provider` 与 RPC 操作 100% 向后兼容。
- **非 Codex 驱动（`claude`、`pi`、`agy`、`dsh`）**：
  - **零 Codex 强依赖**：即使宿主机未安装 `codex`，本地与跨机 SSH `driver.*` RPC 均可独立运行 `claude` / `pi` / `agy` / `dsh`。
  - 每轮任务通过独立托管的 `_driver-run` 后台执行器运行（`0600` 临时 prompt 文件读取后立即删除、二进制 UTF-8 LF `stdin` 投递、`stderr` 严格隔离写入 `stderr.log`）。
  - 仅在节点本地 `<stateDir>/sessions/<harness>/<sessionId>/` 保存轻量运行态覆盖层（`session.json`、规范化 `events.jsonl`、`stderr.log`）；原生对话历史仍由各 CLI 自身管理，并通过 `nativeSessionId` 续接。
  - 双 PID 追踪（`runnerPid` + `childPid`）配合 Windows Job Object（`KILL_ON_JOB_CLOSE`）+ `taskkill /T /F` 兜底及 POSIX `setsid` + `killpg`，确保 `hmux interrupt` 连根清理整个进程树，不遗留散乱的 `-p` 孤儿进程。

## 驱动能力矩阵

| Harness | 传输方式 | `create` / `send` / `read` / `status` / `interrupt` | `fork` | `--provider` | `--effort` | `--permission-mode` | 已实测版本参考 | 二进制环境变量 / 配置覆盖 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| `codex` | `app-server`（SSOT） | 支持 | 支持 | 支持 | 支持 | 不支持 | `0.162.0` – `0.174.0` | `--binary` / `drivers.codex.binary` |
| `claude` | 独立 CLI（`-p --output-format stream-json`） | 支持 | 支持（`--fork-session`） | 不支持 | 不支持 | 支持 | `2.1.337` – `2.1.339` | `HMUX_CLAUDE_BINARY` / `drivers.claude.binary` |
| `pi` | 独立 CLI（`-p --mode json --session`） | 支持 | 支持（`--fork`） | 支持 | 支持（`--thinking`） | 不支持 | `0.73.0`、`1.8.0` | `HMUX_PI_BINARY` / `drivers.pi.binary` |
| `agy`（别名 `gemini`） | 独立 CLI（`--output-format stream-json -p`） | 支持 | 不支持 | 不支持 | 支持 | 支持（`--mode`） | `1.5.26` | `HMUX_AGY_BINARY` / `drivers.agy.binary` |
| `dsh` | 独立 CLI（`--profile headless --json -`） | 支持 | 不支持 | 不支持 | 不支持 | 支持 | `0.2.2-rc.5` | `HMUX_DSH_BINARY` / `drivers.dsh.binary` |
| `acp` | 纯标准库 ACP JSON-RPC 2.0 over stdio（`--agent <profile>`） | 支持 | 不支持 | 不支持 | 不支持 | 支持 | 内置：`cursor`、`opencode`、`copilot`、`gemini-cli`、`qwen`、`droid` | `drivers.acp.profiles.<name>` |

> **跨版本抗漂移机制**：独立 CLI 驱动只依赖 4 个最小稳定信号（进程退出码、会话 ID、回复文本、终态错误/权限状态），并内置浅层通用 JSON 提取与有界纯文本 stdout 兜底（`schemaFallback: true`），即使上游 CLI 升级改动事件结构也不会静默丢输出。

> 缺失隔离与快速失败：`hmux harness doctor`、`hmux node inventory` 与 `hmux list --harness all` 独立探测各 harness，某个 CLI 缺失绝不影响其余 harness。显式指定未安装的 `--harness <name>` 会以退出码 `2` 快速失败（`HarnessNotInstalledError`）；调用某驱动不支持的能力（如在 `claude` 传 `--provider` 或对 `agy`/`dsh` 执行 `fork`）会以退出码 `2` 快速失败（`UnsupportedCapabilityError`）。

## 日常用法

```bash
# 查看各 harness 及第 1 层驱动就绪状态
hmux harness doctor --format text

# 拉起后台 Claude 会话（无需安装 codex！）
hmux create --harness claude --title "audit-pr" --cwd /path/to/repo \
  --permission-mode accept-edits \
  --message "审查鉴权改动并列出风险点。" --wait

# 幂等追问已有会话（传 --session 时可自动反查所属 harness；
# 同时传 --request-id 与 --consumer 会锚定发送前水位，重放不漏消费）
hmux send --session <SESSION_ID> --message "为边界情况补充单元测试。" \
  --request-id req-followup-1 --consumer lead

# 多 provider Pi 会话（支持 --provider / --model / --effort）
hmux create --harness pi --provider openai --model gpt-5 --effort high \
  --message "重构解析器"

# 跨所有 harness 统一盘点活跃与历史会话
hmux list --harness all

# 查看状态、读取规范化事件或连根中断运行中任务
hmux status --session <SESSION_ID>
hmux read --session <SESSION_ID> --limit 50
hmux interrupt --session <SESSION_ID>

# 单租约混合等待（同时监听 driver 会话、Codex 线程、inbox 通道与文本标记唤醒；
# --marker-match 支持 line / substring，并对流式增量与终态消息自动去重）
hmux wait --session <SESSION_ID> --inbox coord --wake-on-marker READY_FOR_REVIEW \
  --marker-match substring --consumer lead --timeout 1800

# 跨节点远程驱动（自动走 `driver.*` RPC）
hmux --node mac-mini create --harness agy --message "运行 macOS 构建检查" --wait
hmux wait --session mac-mini:agy:<SESSION_ID> --inbox lead --consumer lead
```

## 驱动配置与清理维护

```bash
# 持久化配置驱动二进制路径、默认权限模式或日志保留天数
hmux config set --driver-binary claude=/abs/path/to/claude
hmux config set --driver-permission-mode claude=accept-edits
hmux config set --driver-log-retention-days claude=14

# 清除某个驱动的自定义配置
hmux config unset --driver claude

# 清理过期的轮转会话日志与已完成回执（自动保留运行中与 delivery_unknown 回执）
hmux gc --max-age-days 14
```

## 通用 ACP 协议驱动（`--harness acp --agent <profile>`）

`v0.9.0` 新增纯 Python 标准库实现的 [Agent Client Protocol (ACP)](https://agentclientprotocol.com) stdio JSON-RPC 2.0 驱动，通过 `--harness acp --agent <profile>` 调用，既保持 `<node>:acp:<sessionId>` 三段寻址零冲突，也能零成本扩展生态工具。

### 内置与自定义 ACP Profile

所有内置 Profile 均严格只解析本机可执行文件（绝不触发运行时 `npx` 联网下载）：

| Profile（`--agent`） | 默认本地命令 |
| :--- | :--- |
| `cursor` | `cursor-agent acp` |
| `opencode` | `opencode acp` |
| `copilot` | `copilot --acp --stdio` |
| `gemini-cli` | `gemini --acp` |
| `qwen` | `qwen --acp` |
| `droid` | `droid exec --output-format acp` |

可在 `~/.config/hmux/config.json` 中新增或覆盖自定义 Profile：

```json
{
  "drivers": {
    "acp": {
      "defaultAgent": "cursor",
      "initTimeout": 15,
      "profiles": {
        "my-agent": {
          "command": ["/abs/path/to/my-agent", "--acp"],
          "permissionPolicy": "deny",
          "initTimeout": 20
        }
      }
    }
  }
}
```

### ACP 驱动强制落地的 5 条生命周期护栏

1. **纯本地二进制 + 独立握手超时（`initTimeout`）**：默认绝不运行时 `npx` 下载，照顾离线 GPU 节点；握手（`initialize` / `session/new` / `session/load`）与任务执行超时独立控制（默认 `15s`）。
2. **`session/load` 历史回放严格抑制**：多轮续接期间，适配器在返回 `session/load` 响应前重放的所有历史 `session/update` 推送会被彻底丢弃，绝不污染 `events.jsonl` 或触发 `wait --wake-on-marker` / `watch` 误唤醒。
3. **非阻塞权限应答（`session/request_permission`）**：后台无交互终端下按 `--permission-mode` 或 Profile 默认 `permissionPolicy`（默认保守拒绝 `deny`）立即应答并将决策完整写入 `events.jsonl`，绝不卡死。
4. **首次创建即缓存 `singleTurnOnly`**：在 `create` 握手阶段即记录 `agentCapabilities.loadSession`；不支持多轮的适配器当场标明 `singleTurnOnly: true` 并附带告警，后续 `send` 直接返回退出码 `2`（`UnsupportedCapabilityError`）。
5. **最小客户端面与优雅中断**：不向适配器暴露客户端 `fs`/`terminal` 能力（意外回调直接回 `-32601`）；执行 `hmux interrupt` 时先发标准 `session/cancel` 给短暂宽限期，再按需连根清理整个进程树（POSIX `killpg` / Windows Job Object）。

## 只读实时流：`hmux watch` vs `hmux wait`

- **`hmux wait` 等结果（面向 Agent）**：获取独占 `CursorStore.lease`，推进消费游标，支持混合监听 Codex 线程、驱动会话与 `inbox` 通道。
- **`hmux watch` 看进度（面向人类 / UI）**：严格**只读**——零租约、绝不修改任何游标或签收状态、绝不触碰 `mail`/`inbox`，`Ctrl+C` 随时安全退出且绝不中断后台正在运行的任务。

```bash
# 实时查看最近一条会话的输出流（或复用 `hmux read` 返回的 --cursor 断点续看）
hmux watch --session last --format text
hmux --node mac-local watch --session acp:<SESSION_ID> --format json
```
