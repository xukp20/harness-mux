# DSH (DeepSeek Harness) 配置指南

[English](../../harnesses/dsh.md) | **简体中文**

> 运维与安装指南 —— Agent 仅在 DSH 安装、沙盒 `--add-dir` 或 `doctor` 排障时按需阅读。

DSH（`@deepseek-ai/dsh`，已在 `0.2.2-rc.5` 实机验证）原生兼容 `harness-mux`——包括在 `workspace-write` 沙盒（Linux `Landlock` / `bwrap` / macOS `Seatbelt`）下正常运行，并通过内置后台 bash 工具实现空闲自动唤醒。

## 1. 能力说明

- **安装的技能**：`agent-mailbox`、`hmux-sessions` 与 `codex-provider-external`。
- **默认目录**：`~/.dsh`（可通过 `DSH_HOME` 覆盖）。
- **单目录沙盒安全的第 2 层**：`hmux` 将全部第 2 层状态（邮件、收件箱、回执、提交记录、在线状态与自声明 doorbell）严格收敛在 `busDir` 内。通过 `--add-dir` 仅向 DSH 放行**这一个 `busDir`** 即可工作——总线命令绝不触碰 `~/.codex` 或其他目录。
- **实时空闲唤醒**：使用 DSH 内置的 `bash(run_in_background=true)` 运行 `hmux wait --inbox ...`，DSH 空闲期间收到门铃后自动触发下一回合。

## 2. 安装与验证

```bash
# 安装 harness-mux 到 DSH
python scripts/install.py --target dsh --python /path/to/python3

# 只读诊断（检查可执行文件、技能、静态 profile YAML 与总线可写性）
hmux harness doctor dsh --format text

# 预览推荐配置（技能软链 + 可选为标准 headless profile 生成 hmux-bus.patch.yml）
hmux harness setup dsh --format text

# 应用并自动备份至 ~/.dsh/.hmux-backups/
hmux harness setup dsh --apply
```

## 3. DSH 专项说明与避坑提示

- **向沙盒授予总线目录写权限（推荐做法）**：
  在 `workspace-write` 模式下通过 `--add-dir <busDir>` 放行总线目录即可（无需降级到 `danger-full-access`）：
  ```bash
  # 先查看当前生效的总线目录
  hmux config show --format text

  # 仅授权工作区 + busDir 读写
  dsh --profile headless --permission-mode workspace-write \
    --add-dir /path/to/your/bus-dir
  ```
- **保护自定义 `cordis.patch.yml` 配置**：DSH 补丁叠加会按插件 ID 整块替换 `config`，且官方配置可能包含动态 `!!js` 表达式。因此：
  - `hmux harness doctor dsh` **静态解析** profile YAML（绝不执行会落盘写文件的 `dsh --dump-config`）。
  - `hmux harness setup dsh` 仅在符合条件的标准 headless profile 下生成独立的 `hmux-bus.patch.yml`；若你已有自定义 bundle 或 sandbox patch，会跳过生成并直接打印 `--add-dir` 命令。
- **隔离沙盒中的 doorbell 兜底**：若在容器/bwrap 沙盒中无法绑定 `AF_UNIX` 或跨命名空间投递，`hmux wait --inbox`（默认 `--doorbell auto`）会自动无痛回退到文件轮询。
- **DeepSeek API 环境变量注意**：使用 DeepSeek API Key 运行 DSH 时，**仅导出 `DEEPSEEK_API_KEY`**，**不要**额外导出 `DEEPSEEK_BASE_URL=https://api.deepseek.com`（否则可能导致 DSH 内部 Anthropic 路由报 `HTTP 404`）。
- **连续唤醒上限**：DSH `0.2.2-rc.5` 默认不限制 `maxConsecutiveWakes`；若使用较早版本且被 `dsh-tool-jobs` 限制（例如 `3` 次），可在自定义 profile 补丁中调高上限。

## 4. 30 秒冒烟测试

```bash
# 以白名单方式放行 busDir 启动 DSH
BUS_DIR="$(hmux config show | python3 -c 'import json,sys; print(json.load(sys.stdin)["busDirectory"])')"
dsh --profile headless --permission-mode workspace-write --add-dir "$BUS_DIR" --approval-policy never
```

在 DSH 会话内：
1. 执行 `hmux mail check --as dsh-smoke --scope smoke --format text`。
2. 用后台 Shell（`run_in_background=true`）启动：
   `hmux wait --inbox coord --consumer dsh-smoke --timeout 120`
3. 从另一终端推送事件：
   `hmux inbox push --as tester --channel coord --kind milestone --summary "hello dsh" --request-id smoke-dsh-1`
4. 确认 DSH 自动唤醒并收到 JSON 事件。
