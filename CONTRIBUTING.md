# Contributing to Harness Mux

Report bugs and propose changes in the [Harness Mux repository](https://github.com/xukp20/harness-mux). Keep changes focused on these project invariants.

1. **Zero persistent broker daemons**: preserve the single-machine zero-daemon experience and zero host-server injection boundary.
2. **Backward compatibility**: keep single-machine workflows usable without multi-node configuration and preserve the v0.x `cpr` compatibility entry point.
3. **Cross-platform hygiene**: keep code working across Linux, macOS, and Windows (Python 3.11+, UTF-8 JSON I/O, no POSIX-only assumptions on Windows paths).
4. **Security first**: never bypass SSH host key verification, never interpolate user payloads into shell strings, and never log or transmit API credentials.

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
hmux --help
python -m pytest -q tests/
```

Use `HMUX_TEST_BINARY=/path/to/codex python -m pytest -q tests/` to include isolated native Codex and byte-proxy coverage.

- Use `hmux` in current examples and keep `cpr` in compatibility examples.
- For installer or documentation changes, check `tests/test_install.py` and keep private paths and credentials out of tracked files.
- Keep `skills/*/SKILL.md` concise. Put detailed setup and reference material in `docs/`.
