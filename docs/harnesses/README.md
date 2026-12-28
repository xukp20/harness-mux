# Harness Setup Guides

**English** | [简体中文](../zh-CN/harnesses/README.md)

> Operator / setup guide — agents read only when host setup, `doctor`, or sandbox troubleshooting requires it.

`harness-mux` (`hmux`) connects heterogeneous coding agents over a single, zero-intrusion collaboration bus (**Layer 2**) while keeping native Codex multi-provider control (**Layer 1**) strictly opt-in.

All supported harnesses share the same CLI, the same neutral bus directory, and the same non-destructive `hmux harness` helper.

<p align="center">
  <img src="../../assets/diagrams/en/supported-harnesses.png" alt="Supported Agent Harnesses: Codex, Claude Code, Gemini/AGY, DSH, Pi, and Shell/CI" width="100%" />
</p>

## Supported Harnesses at a Glance

| Harness | Default Home / Override | Offline Mail & Live Doorbell | Async Wakeup Mechanism | Guide |
| --- | --- | --- | --- | --- |
| **Codex** | `~/.codex` (`CODEX_HOME`) | Yes (`agent-mailbox`) | Native background shell + Layer 1 RPC | [codex.md](codex.md) |
| **Claude Code** | `~/.claude` (`CLAUDE_CONFIG_DIR`) | Yes (`agent-mailbox`) | Built-in background Bash tool | [claude.md](claude.md) |
| **Gemini / AGY** | `~/.gemini/config` (`GEMINI_CONFIG_DIR`) | Yes (`agent-mailbox`) | Built-in async background command | [gemini.md](gemini.md) |
| **DSH** | `~/.dsh` (`DSH_HOME`) | Yes (`agent-mailbox`) | Built-in `bash(run_in_background=true)` + `--add-dir` | [dsh.md](dsh.md) |
| **Pi** | `~/.pi/agent` (`PI_CODING_AGENT_DIR`) | Yes (`agent-mailbox`) | Optional `npm:pi-async@0.5.4` extension | [pi.md](pi.md) |
| **OpenCode** | `$XDG_DATA_HOME/opencode` (default `~/.local/share/opencode`) | Yes (`hmux` CLI) | Run `hmux wait --inbox` in an external script | [Native driver](../drivers.md#opencode) |
| **Shell / CI Scripts** | Any directory | Yes (`hmux mail` / `inbox`) | Blocking `hmux wait --inbox` | [../messaging.md](../messaging.md) |

## Universal Install & Diagnostics

### 1. Install the runtime and skills

From a release bundle or cloned repository:

```bash
# Install to all 5 supported harnesses in one pass
python scripts/install.py \
  --target all \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# Or install to a single harness (codex | claude | pi | dsh | external)
python scripts/install.py --target dsh --python /path/to/python3
```

You can optionally append `--state-dir /path/to/shared-bus` to persist a neutral bus directory outside every agent home.

### 2. Inspect installed harnesses (strictly read-only)

```bash
# List all built-in harness adapters and detection status
hmux harness list --format text

# Diagnose all harnesses (or pass one: codex | claude | gemini | dsh | pi | opencode)
hmux harness doctor --format text
hmux harness doctor dsh --format text
```

`hmux harness list` and `hmux harness doctor` are **100% read-only**: they inspect executable paths, skill links, static config files, and bus directory writability without spawning harness subprocesses or modifying any host configuration.

### 3. Safe guided setup with backup & rollback

```bash
# 1) Preview planned changes (dry-run by default — writes nothing)
hmux harness setup <name> --format text

# 2) Apply interactively (or add --yes in scripts)
hmux harness setup <name> --apply

# 3) Preview and restore the latest backup at any time
hmux harness setup <name> --revert --format text
hmux harness setup <name> --revert --apply
```

Safety guarantees of `hmux harness setup`:
- **Preview-first**: never writes unless `--apply` is passed and confirmed (or `--yes` is supplied).
- **Backup & rollback**: every applied change snapshots affected paths under `<home>/.hmux-backups/<name>-<UTC-timestamp>-<id>/manifest.json` (serialized by `<home>/.hmux-backups/setup.lock`).
- **No silent host mutation**: if a harness home does not have a local `tool-sources/harness-mux` install yet, `setup` reports a clear installer hint instead of linking across unrelated directories.

## Adding a New Harness Adapter

Harnesses are registered as lightweight, self-contained adapters under `src/harness_mux/harnesses/`:

1. Subclass `HarnessAdapter` in `src/harness_mux/harnesses/<name>.py` (implementing `detect`, `doctor`, and `plan_setup`).
2. Register the adapter in `src/harness_mux/harnesses/registry.py`.
3. Add environment-based session detection in `src/harness_mux/presence.py` (never inherit another harness's session ID).
4. Add unit tests under `tests/test_harnesses.py` covering static `doctor`, preview/apply/revert, and sandbox isolation.

See [../architecture.md](../architecture.md) for the Layer 1 / Layer 2 boundary and [../messaging.md](../messaging.md) for full `mail` and `inbox` command references.
