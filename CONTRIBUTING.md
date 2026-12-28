# Contributing to Harness Mux

Report bugs and propose changes in the [Harness Mux repository](https://github.com/xukp20/harness-mux). Keep changes focused on these project invariants.

1. **Zero persistent broker daemons**: preserve the single-machine zero-daemon experience and zero host-server injection boundary.
2. Keep single-node defaults usable. Preserve state paths and the cross-version install lock. Exercise upgrade guards in isolated installs.
3. **Cross-platform hygiene**: keep code working across Linux, macOS, and Windows (Python 3.11+, UTF-8 JSON I/O, no POSIX-only assumptions on Windows paths).
4. **Security first**: never bypass SSH host key verification, never interpolate user payloads into shell strings, and never log or transmit API credentials.

## Promote through dev

Base contributions on `dev`. Only this repository's `dev` may open a promotion PR into `main`. Integrate the latest main into dev first. If dev is behind after a merge, use a fast-forward when possible. Preserve concurrent work and resolve divergence on dev.

1. Test locally, then push the intended commit to dev. From a clean dev checkout with Python 3.11+ and an authenticated GitHub CLI, run `python3 scripts/promote.py` for read-only verification.
2. For an authorized promotion, run `python3 scripts/promote.py --apply`. Optional `--title` and `--body` apply to new PRs. The script waits for push CI on that exact dev SHA, opens or reuses the PR, waits for required checks, merges the pinned head and checks the main push. Stop and inspect if a branch moved.
3. Main requires a PR, up-to-date code, the three platform checks and `Verify dev push CI`. The gate checks the source repository and branch, the latest matching push run of ci.yml and the individual Linux, macOS and Windows job conclusions. Do not use direct pushes, administrative bypasses or skipped checks. No human approval is required.
4. Fix failures on dev. If interrupted after merge, run `python3 scripts/promote.py --verify-main MERGE_SHA` with the full merge SHA. This workflow does not install or release a package.

Keep the workflow names, platform matrix, promotion script and GitHub ruleset aligned when changing CI. See [repository instructions](https://github.com/xukp20/harness-mux/blob/main/AGENTS.md).

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
hmux --help
python -m pytest -q tests/
```

Use `HMUX_TEST_BINARY=/path/to/codex python -m pytest -q tests/` to include isolated native Codex and byte-proxy coverage.

- Use `hmux` in examples. Verify that a clean wheel exposes only this entry point from outside the checkout.
- For installer or documentation changes, check `tests/test_install.py` and keep private paths and credentials out of tracked files.
- Keep `skills/*/SKILL.md` concise. Put detailed setup and reference material in `docs/`.
