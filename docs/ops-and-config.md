# Operations, Configuration, GC & Upgrading

**English** | [简体中文](zh-CN/ops-and-config.md)

> Operator / setup guide — agents read only when setup, `doctor`, configuration, cleanup, or upgrade troubleshooting requires it.

## Persistent Configuration & Directory Resolution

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

- **Config file**: `~/.config/hmux/config.json` (`$XDG_CONFIG_HOME/hmux/config.json` on POSIX, `%APPDATA%\hmux\config.json` on Windows). Override with `--config-file <FILE>` or `HMUX_CONFIG_FILE`.
- **Legacy `cpr` fallback**: when the primary config is absent and no explicit config override is passed, `hmux` reads legacy `cpr/config.json` (`config show` reports `configFile`, `configSource`, and `legacyFallback`). The first edit migrates effective settings to the primary path; deleting the last key leaves `{}` so removed legacy settings stay deleted.
- **Env precedence**: every `HMUX_*` variable takes precedence over its `CPR_*` alias (`v0.x` compatible).
- **State directory**: `--state-dir` -> `HMUX_STATE_DIR` -> explicit `--home` (`<home>/provider-runtime`) -> configured `stateDir` -> default (`$XDG_STATE_HOME/harness-mux` or `~/.local/share/harness-mux` on POSIX; `%LOCALAPPDATA%\harness-mux` on Windows). An existing populated `$CODEX_HOME/provider-runtime` is reused automatically when it is the only populated default.
- **Bus directory**: `--bus-dir` -> `HMUX_BUS_DIR` -> configured `busDir` (when neither `--home` nor `--state-dir` was passed) -> effective state directory. Setting a separate `busDir` allows sandboxed agents to write only to that directory for Layer 2 messaging.

## Installed Skill Invocation (Tool-Sources vs. Wheel)

- **Tool-sources install** (`scripts/install.py`): each host links `<home>/skills/<name>` -> `<home>/tool-sources/harness-mux/skills/<name>`. Resolving the skill directory itself (following symlinks or Windows junctions) and ascending two levels reaches `RUNTIME_ROOT/scripts/run.py` and `docs/`.
- **Wheel install** (`pip install harness-mux`): places docs and skill manifests under `<prefix>/share/harness-mux/` (which has no `src/` or `runtime-deps/`). Always invoke the owning environment's `hmux` entry point on `PATH`.

## State Hygiene (`hmux gc`)

```bash
# Preview reclaimable files and bytes (zero writes)
hmux gc --dry-run --format text

# Prune expired bus records only (safe inside messaging-only sandboxes)
hmux gc --bus-only

# Remove completed receipts, finished watches, and rotated driver logs older than 14 days
hmux gc --max-age-days 14 --format text

# Also trim old inbox events older than 7 days (high-watermark lastSeq is preserved)
hmux gc --max-age-days 14 --trim-inbox-days 7 --format text
```

- Inbox push receipts and inbox-only `wait --peek` tokens live under `<busDir>/receipts/` and `<busDir>/commits/`. Task/driver receipts, task wait tokens, and watcher logs live in node-local `stateDir`. Full `gc` preserves mail, cursors, pending/active/`delivery_unknown` receipts, active locks, sessions with deferred receipts, and live watches.
- **Release rollback hygiene**: when `stateDir` and `busDir` are identical, old and new releases share the same POSIX receipt lock protocol; keep receipts through any rollback window. With a separate `busDir`, pause inbox writers and let in-flight pushes settle before switching between pre-`0.6` and `0.6+` releases.

## Explicit Upgrading (`hmux upgrade`)

`hmux` never runs silent background auto-updates. Trigger upgrades explicitly:

```bash
# Check latest GitHub Release vs local version (read-only)
hmux upgrade --check --format text

# Preview planned changes without writing
hmux upgrade --dry-run --format text

# Download, verify SHA256SUMS.txt, and upgrade auto-detected tool-sources and/or wheel
hmux upgrade --format text
hmux upgrade --version v0.10.0 --format text

# Offline / air-gapped upgrade from a locally transferred bundle or wheel
hmux upgrade --from-file ./harness-mux-v0.10.0-bundle.tar.gz --format text

# Check or push-upgrade a registered remote SSH node from this machine
hmux --node mac-local upgrade --check --format text
hmux --node win-y9000p upgrade --version v0.10.0 --format text
```

- Upgrades preserve `.before-*` rollback copies created by `scripts/install.py` and never restart running `app-server` or reverse tunnel processes.
- **Custom `--external-home` installs**: `hmux upgrade --target auto` scans the 5 standard adapter homes (`codex`, `claude`, `gemini`, `pi`, `dsh`). If you originally installed into a custom directory via `--external-home <dir>`, re-run the incoming bundle's `python scripts/install.py --target external --external-home <dir>` so new skills (such as `hmux-sessions` in `v0.9.0`) are linked there as well.
- **Wheel-only upgrades**: upgrading only the Python wheel updates `share/harness-mux/skills/` without creating new host symlinks. On external hosts (`claude`, `gemini`, `pi`, `dsh`), run `hmux harness setup <host> --apply` (or upgrade the host's tool-sources tree) to link new skills. **Codex** strictly requires a self-contained `tool-sources/harness-mux` tree (`hmux harness setup codex` preview exits `0` reporting the missing tree as a conflict, and `--apply` exits `2` on a wheel-only install), so install or upgrade Codex via `scripts/install.py --target codex` or `hmux upgrade --mode tool-sources --target codex`.

## Native Codex Subagent Delegation

For native Codex subagent assignment prompts (`$CODEX_HOME/codex-delegation/division.md`), use the standalone companion repository: [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation).
