# Codex Setup Guide

Codex is the only harness that uses both **Layer 2** (`agent-mailbox` for peer messaging) and **Layer 1** (`codex-provider-tasks` for multi-provider isolated App Servers).

## 1. Capabilities

- **Installed skills**: `agent-mailbox` and `codex-provider-tasks` (the external skill `codex-provider-external` is intentionally omitted on Codex; upgrading from older versions automatically prunes any legacy `codex-provider-external` link).
- **Default home**: `~/.codex` (override with `CODEX_HOME`).
- **Multi-provider isolation**: keeps your official Codex CLI / Desktop App untouched (connect-only) while hosting isolated background App Servers for third-party providers configured in `config.toml`.
- **Native subagent delegation**: moved to a standalone repository ([xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)) so you can install or customize delegation templates independently.

## 2. Install & Verify

```bash
# Install harness-mux into Codex (never edits ~/.codex/config.toml)
python scripts/install.py --target codex --python /path/to/python3

# Verify Layer 1 + Layer 2 health and Codex skill links
hmux doctor
hmux harness doctor codex --format text

# Optional: preview/repair Codex skill symlinks via setup helper
hmux harness setup codex --format text
hmux harness setup codex --apply
```

## 3. Codex-Specific Notes

- **Official App is never restarted**: `hmux` only connects to the default App Server. If it is unreachable, `hmux` returns an explicit error instead of spawning a conflicting daemon.
- **Strict provider routing**: existing threads are always routed to the provider recorded in thread metadata; passing a conflicting `--provider` fails fast before delivery.
- **Standalone `codex-delegation`**: if you also use Codex's native subagent division templates (`$CODEX_HOME/codex-delegation/division.md`), install the standalone skill separately:
  ```bash
  git clone https://github.com/xukp20/codex-delegation.git
  python codex-delegation/scripts/install.py --replace-legacy-link
  ```
- **Existing `v0.4.x` users**: if `~/.codex/provider-runtime` already contains data, `hmux` automatically reuses it in place with zero migration needed.

## 4. 30-Second Smoke Test

```bash
# Check bus reachability & mail scope
hmux mail check --as codex-smoke --scope smoke --format text

# Inspect running Codex providers (official + any isolated third-party servers)
hmux server status
```

Next steps: see [../usage.md](../usage.md) for `--provider`, `--reply-to`, `fork`, and multi-target `wait`.
