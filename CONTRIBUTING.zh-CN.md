# 参与贡献（Harness Mux）

请在 [Harness Mux 仓库](https://github.com/xukp20/harness-mux) 提交 Issue 或 Pull Request。贡献代码或文档时请遵守以下原则。

1. **零常驻转发守护进程**：保持单机零守护进程，外部智能体的唤醒由接收方启动的等待进程负责。
2. **向后兼容**：多机与共享总线均为可选扩展。保持单机默认操作可用，并保留 v0.x 的 `cpr` 兼容入口。
3. **三端跨平台兼容**：保持 Linux / macOS / Windows（Python 3.11+）一致可用，避免写死 POSIX 专属路径或依赖本地代码页。
4. **安全优先**：不绕过 SSH 主机密钥校验，不向远端 shell 拼接用户正文，不在代码或文档中暴露私有凭据。

## 本地开发与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
hmux --help
python -m pytest -q tests/
```

运行 `HMUX_TEST_BINARY=/path/to/codex python -m pytest -q tests/` 可一并验证隔离的原生 Codex 和字节代理。

- 当前命令示例使用 `hmux`，兼容性示例保留 `cpr`。
- 修改安装器或文档时，确认 `tests/test_install.py` 通过，并避免将私有路径和凭据写入受版本控制的文件。
- 保持 `skills/*/SKILL.md` 简明。详细配置、排障和协议说明放在 `docs/`，供智能体按需查阅。
