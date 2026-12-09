# DSH (DeepSeek Harness) Setup Guide

**English** | [简体中文](../zh-CN/harnesses/dsh.md)

> Operator / setup guide — agents read only when DSH setup, sandbox `--add-dir`, or `doctor` troubleshooting requires it.

DSH (`@deepseek-ai/dsh`, verified on `0.2.2-rc.5`) integrates natively with `harness-mux` — including inside DSH's active `workspace-write` sandbox (`Landlock` / `bwrap` / macOS `Seatbelt`) and with automatic idle wakeups via DSH's built-in background bash tool.

## 1. Capabilities

- **Installed skills**: `agent-mailbox`, `hmux-sessions`, and `codex-provider-external`.
- **Default home**: `~/.dsh` (override with `DSH_HOME`).
- **Sandbox-safe Layer 2**: `hmux` keeps all Layer 2 files (mail, inbox, receipts, commits, presence, and self-declared doorbells) strictly inside `busDir`. Granting DSH write access to **that single `busDir`** via `--add-dir` is all you need — `hmux` will never touch `~/.codex` or external state directories during bus commands.
- **Live wakeup**: DSH's built-in `bash(run_in_background=true)` runs `hmux wait --inbox ...` and automatically triggers a follow-up turn when a doorbell arrives while DSH is idle.

## 2. Install & Verify

```bash
# Install harness-mux into DSH
python scripts/install.py --target dsh --python /path/to/python3

# Read-only diagnosis (checks executable, skills, static profile YAML, and bus writability)
hmux harness doctor dsh --format text

# Preview recommended DSH setup (skill links + optional hmux-bus.patch.yml for stock headless profiles)
hmux harness setup dsh --format text

# Apply with automatic backup under ~/.dsh/.hmux-backups/
hmux harness setup dsh --apply
```

## 3. DSH-Specific Notes & Caveats

- **Granting sandbox write access to the bus (recommended)**:
  Pass `--add-dir <busDir>` when starting DSH in `workspace-write` mode (no need for `danger-full-access`):
  ```bash
  # Find your active bus directory first
  hmux config show --format text

  # Launch DSH with read/write access to just the workspace + busDir
  dsh --profile headless --permission-mode workspace-write \
    --add-dir /path/to/your/bus-dir
  ```
- **Preserving custom `cordis.patch.yml` configs**: DSH patch overlays replace a plugin's entire `config` block by ID, and stock configs may contain dynamic `!!js` expressions. Because of this:
  - `hmux harness doctor dsh` reads profile YAML **statically** (never runs `dsh --dump-config`, which writes files to disk).
  - `hmux harness setup dsh` only generates a separate `hmux-bus.patch.yml` overlay for eligible stock headless profiles, and skips overlay generation with a printed `--add-dir` command if you already have a custom bundle or sandbox patch.
- **Doorbell fallback in isolated sandboxes**: if DSH runs under a container/bwrap sandbox where `AF_UNIX` bind or cross-namespace delivery is restricted, `hmux wait --inbox` automatically falls back to stat polling (`--doorbell auto`) without failing.
- **DeepSeek API env caveat**: when running DSH with a DeepSeek API key, export `DEEPSEEK_API_KEY` only — **do not** export `DEEPSEEK_BASE_URL=https://api.deepseek.com`, which can cause `HTTP 404` on DSH's internal Anthropic-messages route.
- **Consecutive wakeups**: DSH `0.2.2-rc.5` leaves `maxConsecutiveWakes` unlimited by default; on older DSH versions where `dsh-tool-jobs` caps consecutive wakes (e.g., `3`), you can raise it in your own DSH profile patch if running long watch loops.

## 4. 30-Second Smoke Test

```bash
# Launch DSH with your bus directory whitelisted
BUS_DIR="$(hmux config show | python3 -c 'import json,sys; print(json.load(sys.stdin)["busDirectory"])')"
dsh --profile headless --permission-mode workspace-write --add-dir "$BUS_DIR" --approval-policy never
```

Inside DSH:
1. Run `hmux mail check --as dsh-smoke --scope smoke --format text`.
2. Start a background shell (`run_in_background=true`):
   `hmux wait --inbox coord --consumer dsh-smoke --timeout 120`
3. From another terminal, push an event:
   `hmux inbox push --as tester --channel coord --kind milestone --summary "hello dsh" --request-id smoke-dsh-1`
4. Confirm DSH wakes up automatically and receives the JSON payload.
