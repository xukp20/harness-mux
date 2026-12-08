# 多 Harness 第 1 层驱动指南（`--harness`）

[English](../drivers.md) | **简体中文**

自 `v0.8.0` 起，`hmux` 将所有受支持的 CLI Agent 运行时（`codex`、`claude`、`pi`、`agy`、`dsh`）抽象为平等的第 1 层 `SessionDriver`，统一纳入同一套命令与 RPC 接口（`create`、`send`、`list`、`read`、`status`、`interrupt`、`fork`、`wait`），同时保持 Codex 多 provider `app-server` 运行时与其他非 Codex 独立 CLI 会话完全解耦。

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
