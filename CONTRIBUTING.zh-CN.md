# 参与贡献（Harness Mux）

请在 [Harness Mux 仓库](https://github.com/xukp20/harness-mux) 提交 Issue 或 Pull Request。贡献代码或文档时请遵守以下原则。

1. **零常驻转发守护进程**：保持单机零守护进程，外部智能体的唤醒由接收方启动的等待进程负责。
2. 保持单机默认流程可用。保留既有业务目录和跨版本安装锁路径，以隔离安装验证升级护栏。
3. **三端跨平台兼容**：保持 Linux / macOS / Windows（Python 3.11+）一致可用，避免写死 POSIX 专属路径或依赖本地代码页。
4. **安全优先**：不绕过 SSH 主机密钥校验，不向远端 shell 拼接用户正文，不在代码或文档中暴露私有凭据。

## 经 dev 合入主分支

贡献者的 PR 以 `dev` 为目标。只有本仓库的 `dev` 可以向 `main` 发起合入。开发前获取两个远端分支，将最新 main 合入 dev。上次合并后若可以快进，优先快进。存在分叉时在 dev 上处理并保留并行改动。

1. 本地测试后将目标提交推到 dev。使用 Python 3.11+ 和已登录的 GitHub CLI，在干净的 dev 工作树运行 `python3 scripts/promote.py` 可只读验证。
2. 获得合入授权后执行 `python3 scripts/promote.py --apply`。新 PR 可以指定 `--title` 和 `--body`。脚本等待该提交的 dev 推送测试成功，创建或复用 PR，等待必需检查，按指定提交合并，再核对 main 推送测试。分支变化时停下来核对。
3. main 要求通过 PR 合入，分支须跟上最新 main，三平台测试和 `Verify dev push CI` 都要通过。检查会核对来源仓库、分支、该提交最近的 ci.yml 推送记录，以及 Linux、macOS、Windows 各项结果。禁止直推、管理员绕过和跳过检查。无需人工审批。
4. 失败时在 dev 修复。合并后中断可用 `python3 scripts/promote.py --verify-main MERGE_SHA` 和完整合并提交号复核。该流程不安装软件或发布发行包。

调整 CI 时同步核对工作流名称、平台矩阵、合入脚本与 GitHub 规则。另见[仓库指令](https://github.com/xukp20/harness-mux/blob/main/AGENTS.md)。

## 本地开发与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
hmux --help
python -m pytest -q tests/
```

运行 `HMUX_TEST_BINARY=/path/to/codex python -m pytest -q tests/` 可一并验证隔离的原生 Codex 和字节代理。

- 示例使用 `hmux`。从仓库外验证干净 wheel 安装只提供该入口。
- 修改安装器或文档时，确认 `tests/test_install.py` 通过，并避免将私有路径和凭据写入受版本控制的文件。
- 保持 `skills/*/SKILL.md` 简明。详细配置、排障和协议说明放在 `docs/`，供智能体按需查阅。
