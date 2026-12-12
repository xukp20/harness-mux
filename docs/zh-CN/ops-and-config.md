# 运维、配置、状态清理与升级指南

[English](../ops-and-config.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在配置、诊断（`doctor`）、清理或升级排障时按需阅读。

## 持久化配置与目录解析

```bash
hmux config show --format text
hmux config set --state-dir /path/to/state
hmux config set --bus-dir ~/.local/share/agent-bus
hmux config set --socket-dir /tmp/hmux-sock
hmux config set --doorbell-mode poll
hmux config set --default-provider-mode app-only
hmux config set --driver-binary claude=/abs/path/to/claude
hmux config set --driver-permission-mode claude=accept-edits
hmux config set --driver-log-retention-days claude=14
hmux config unset --bus-dir
hmux config unset --driver claude
```

- **配置文件**：`~/.config/hmux/config.json`（POSIX 遵循 `XDG_CONFIG_HOME`，Windows 为 `%APPDATA%\hmux\config.json`），可用 `--config-file` 或 `HMUX_CONFIG_FILE` 覆盖。
- **旧版 `cpr` 兼容回退**：主配置不存在且未显式覆盖时自动读取旧版 `cpr/config.json`（`config show` 会标出 `configSource` 与 `legacyFallback`）；首次修改会自动迁移至主路径，清空最后一个字段会保留 `{}` 防止旧配置复活。
- **环境变量优先级**：所有 `HMUX_*` 优先于对应 `CPR_*` 别名（`v0.x` 全程兼容）。
- **状态目录（`stateDir`）**：`--state-dir` -> `HMUX_STATE_DIR` -> 显式 `--home`（`<home>/provider-runtime`）-> 配置 `stateDir` -> 默认目录（POSIX `~/.local/share/harness-mux`，Windows `%LOCALAPPDATA%\harness-mux`）；若仅 `$CODEX_HOME/provider-runtime` 已有数据则自动原地沿用。
- **总线目录（`busDir`）**：`--bus-dir` -> `HMUX_BUS_DIR` -> 配置 `busDir`（未传 `--home`/`--state-dir` 时）-> 生效的 `stateDir`。单独配置 `busDir` 可让沙盒 Agent 只放行单个目录即可完成第 2 层通信。

## Skill 调用路径说明（tool-sources 与 wheel）

- **tool-sources 安装**（`scripts/install.py`）：每个宿主将 `<home>/skills/<name>` 链接到 `<home>/tool-sources/harness-mux/skills/<name>`；解析 Skill 真实目录（跟随符号链接/Windows Junction）后向上两级即为 `RUNTIME_ROOT/scripts/run.py` 与 `docs/`。
- **wheel 安装**（`pip install harness-mux`）：文档与 Skill 清单位于 `<prefix>/share/harness-mux/`（不含 `src/` 与 `runtime-deps/`），请直接调用该环境 `PATH` 上的 `hmux`。

## 状态清理（`hmux gc`）

```bash
# 预览可清理文件与空间（只读不落盘）
hmux gc --dry-run --format text

# 仅清理总线目录过期回执与提交令牌（适合仅放行 busDir 的沙盒）
hmux gc --bus-only

# 清理超过 14 天的已完成回执、已结束监听日志与轮转驱动日志
hmux gc --max-age-days 14 --format text

# 顺带裁剪超过 7 天的旧 inbox 事件（严格保留高水位 lastSeq）
hmux gc --max-age-days 14 --trim-inbox-days 7 --format text
```

- 完整 `gc` 始终保留邮件、游标、未终态/`delivery_unknown` 回执、活跃锁、含延迟回执的会话及活跃监听。
- 若单独分离了 `busDir` 且需在 `0.6` 前后版本间回滚，请先暂停 inbox 写入待在途推送落盘后再切换版本。

## 显式升级（`hmux upgrade`）

`hmux` 绝不静默后台自更新，全部由人工或脚本显式触发：

```bash
# 只读对比最新 GitHub Release 与本地版本
hmux upgrade --check --format text

# 预览升级计划（不修改任何文件）
hmux upgrade --dry-run --format text

# 下载、强制校验 SHA256SUMS.txt 后原子升级 tool-sources 与 wheel
hmux upgrade --format text
hmux upgrade --version v0.10.0 --format text

# 内网 / 离线主机从本地包升级
hmux upgrade --from-file ./harness-mux-v0.10.0-bundle.tar.gz --format text

# 从本机校验后经 SSH 推送升级远端已登记节点
hmux --node mac-local upgrade --check --format text
hmux --node win-y9000p upgrade --version v0.10.0 --format text
```

- 升级保留 `scripts/install.py` 生成的 `.before-*` 回滚副本，且绝不重启正在运行的 `app-server` 或反向隧道。
- **自定义 `--external-home` 目录**：`hmux upgrade --target auto` 自动扫描 5 个标准宿主目录（`codex`/`claude`/`gemini`/`pi`/`dsh`）；若此前通过 `--external-home <dir>` 安装到了自定义目录，请使用新包重新运行一次 `python scripts/install.py --target external --external-home <dir>` 以补齐新增的 `hmux-sessions` 软链。
- **仅升级 wheel**：只更新 `share/harness-mux/skills/` 清单而不自动新建宿主软链。外部宿主（`claude`、`gemini`、`pi`、`dsh`）可运行 `hmux harness setup <host> --apply`（或升级该宿主的 tool-sources 副本）补齐新软链；**Codex** 强制要求独立的 `tool-sources/harness-mux` 源码树（纯 wheel 环境下 `hmux harness setup codex` 预览退出 `0` 并将缺失源码树标为冲突，执行 `--apply` 会退出 `2`），请通过 `scripts/install.py --target codex` 或 `hmux upgrade --mode tool-sources --target codex` 安装或升级。

## 原生 Codex 子代理分工

Codex 原生子代理分工提示词（`$CODEX_HOME/codex-delegation/division.md`）位于独立配套仓：[xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)。
