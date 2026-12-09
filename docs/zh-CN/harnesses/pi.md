# Pi (`pi-coding-agent`) 配置指南

[English](../../harnesses/pi.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在 Pi 安装、`pi-async` 扩展或 `doctor` 排障时按需阅读。

Pi（`@earendil-works/pi-coding-agent`，已在 `1.8.0` 实机验证）开箱即用支持 `harness-mux` 的离线 `mail`、主动 `inbox push` 以及驱动 Codex 线程；安装可选扩展 **`pi-async@0.5.4`** 后，即可启用完整的空闲后台门铃自动唤醒。

## 1. 能力说明

- **安装的技能**：`agent-mailbox`、`hmux-sessions` 与 `codex-provider-external`。
- **默认目录**：`~/.pi/agent`（可通过 `PI_CODING_AGENT_DIR` 覆盖）。
- **开箱能力**：通过 Pi 内置同步 `bash` 工具即可直接使用离线 `hmux mail`、发送 `hmux inbox push` 以及 `hmux --external` 控制 Codex。
- **实时空闲唤醒（可选扩展）**：Pi 内置 `bash` 仅支持同步执行。安装锁定版本的社区扩展 **`npm:pi-async@0.5.4`** 后，Pi 可在后台挂载 `hmux wait --inbox` 并在事件到达时自动唤醒（交互模式与无头 `pi -p` 均已实机验证）。

## 2. 安装与验证

```bash
# 1) 安装 harness-mux 到 Pi
python scripts/install.py --target pi --python /path/to/python3

# 2) 诊断 Pi 可执行文件、技能软链、异步扩展与总线可写性
hmux harness doctor pi --format text

# 3) 预览配置（加 --with-async-ext 一并安装 npm:pi-async@0.5.4）
hmux harness setup pi --with-async-ext --format text

# 4) 应用变更（以禁用 npm lifecycle scripts 的安全方式执行安装，
#    并自动备份 settings.json 与 npm/ 至 ~/.pi/agent/.hmux-backups/）
hmux harness setup pi --with-async-ext --apply
```

如需随时回滚扩展或技能软链：

```bash
hmux harness setup pi --revert --apply
```

## 3. Pi 专项说明

- **为何推荐 `pi-async@0.5.4`（而非 `pi-background-bash`）**：在 Pi `1.8.0` 实机验证中，`pi-async@0.5.4` 无 `postinstall` 脚本，且在交互模式与无头 `pi -p` 下均可稳定完成空闲唤醒；而 `pi-background-bash@1.1.0` 在无头模式下会提前退出且带有 `postinstall` 脚本。`hmux harness doctor pi` 会同时检测二者并推荐 `pi-async@0.5.4`。
- **后台任务中的环境变量识别**：前台 Pi `bash` 导出 `AI_AGENT=pi`、`PI_CODING_AGENT=true`、`PI_SESSION_ID`；`pi-async` 拉起的后台任务继承 `AI_AGENT=pi`、`PI_CODING_AGENT=true`、`PI_CODING_AGENT_DIR`（不含 `PI_SESSION_ID`）。`hmux` 均能准确识别为 `harness: "pi"`，绝不会误归属到外层 `CODEX_THREAD_ID`。
- **自定义配置目录**：若设置了 `PI_CODING_AGENT_DIR`，安装时可传 `--pi-home "$PI_CODING_AGENT_DIR"`（或向 `hmux harness setup pi` 传 `--home`）。

## 4. 30 秒冒烟测试

```bash
# 1) 在 Pi 中验证离线邮箱
hmux mail check --as pi-smoke --scope smoke --format text

# 2) 安装 pi-async 后，让 Pi 挂载后台监听：
#    hmux wait --inbox coord --consumer pi-smoke --timeout 120

# 3) 从另一终端按响门铃：
hmux inbox push --as tester --channel coord \
  --kind milestone --summary "hello pi" --request-id smoke-pi-1
```

Pi 将在收到 `hello pi` 事件后自动唤醒并处理 JSON 载荷。
