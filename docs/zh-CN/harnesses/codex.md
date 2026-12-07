# Codex 配置指南

[English](../../harnesses/codex.md) | **简体中文**

Codex 是唯一同时使用 **第 2 层**（`agent-mailbox` 对等消息总线）与 **第 1 层**（`codex-provider-tasks` 多 provider 隔离 App Server 控制）的 harness。

## 1. 能力说明

- **安装的技能**：`agent-mailbox` 与 `codex-provider-tasks`（刻意不为 Codex 安装 `codex-provider-external`；从旧版本升级时会自动清理遗留的 `codex-provider-external` 软链）。
- **默认目录**：`~/.codex`（可通过 `CODEX_HOME` 覆盖）。
- **多 provider 隔离**：保持官方 Codex CLI / Desktop App 原样运行（默认只连接、绝不重启），同时为 `config.toml` 中配置的第三方 provider 托管隔离的后台 App Server。
- **默认 provider 路由模式（`v0.7.0`）**：支持通过 `defaultProviderMode`（`app-only` / `auto` / `managed`）控制默认 provider 在 App 控制 socket 不可达时的行为。
- **独立 `codex-delegation`**：原生子代理分工模板已独立至 [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)，可按需单独安装或定制。

## 2. 安装与验证

```bash
# 安装 harness-mux 到 Codex（绝不修改 ~/.codex/config.toml）
python scripts/install.py --target codex --python /path/to/python3

# 验证第 1 层 + 第 2 层健康状态及 Codex 技能软链
hmux doctor
hmux harness doctor codex --format text

# 可选：通过 setup 助手预览/修复 Codex 技能软链
hmux harness setup codex --format text
hmux harness setup codex --apply
```

## 3. 默认 Provider 路由模式（无头服务器与 Windows 桌面 App）

默认情况下（`app-only`），`hmux` 要求默认 `model_provider` 只能连接 Codex App 的本地控制 socket（`~/.codex/app-server-control/app-server-control.sock`），避免与正在运行的桌面 App 冲突。

如果你在**无头 Linux 服务器**上仅安装了 Codex CLI，或者在 **Windows 上打开了 Codex Desktop App 但该版本未暴露 `app-server-control.sock`**，可以按需切换 `defaultProviderMode`：

```bash
# 无头服务器 / 未运行桌面 App：检测确认本机无外部 Codex App 进程时自动拉起托管服务
hmux config set --default-provider-mode auto

# Windows 桌面 App 运行中但未暴露 .sock：显式允许为默认 provider 拉起独立托管服务
hmux config set --default-provider-mode managed

# 恢复默认严格模式（app-only）
hmux config unset --default-provider-mode
```

安全边界：
- **绝不停止外部 Codex App**：即使在 `auto` / `managed` 模式下，`hmux server stop` 也只会停止经 PID/创建时间/精确 `--listen` 参数双重验证的本工具托管进程。
- **已有线程归属保真**：若 App 中途恢复上线且同 provider 同时存在托管服务，`hmux` 会按各实例实际加载的线程精准选路，不会将正在托管服务上运行的任务误切给 App。

## 4. Codex 专项说明

- **严格 provider 路由**：已有线程始终按其元数据记录的 `modelProvider` 路由；传入冲突的 `--provider` 会在投递前快速失败。
- **独立安装 `codex-delegation`**：如需使用 `$CODEX_HOME/codex-delegation/division.md` 子代理分工模板，可单独安装：
  ```bash
  git clone https://github.com/xukp20/codex-delegation.git
  python codex-delegation/scripts/install.py --replace-legacy-link
  ```
- **老版本 `v0.4.x` 用户升级**：若 `~/.codex/provider-runtime` 已有历史数据，`hmux` 自动原位复用，零迁移成本。

## 5. 30 秒冒烟测试

```bash
# 检查总线可达性与离线邮箱
hmux mail check --as codex-smoke --scope smoke --format text

# 查看当前运行的 Codex provider（官方 App 与隔离托管服务）
hmux server status
```

更多用法请参见 [../usage.md](../usage.md)（`--provider`、`--reply-to`、`fork` 与多目标 `wait`）。
