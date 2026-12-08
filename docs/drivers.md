# Multi-Harness Layer 1 Drivers Guide (`--harness`)

**English** | [简体中文](zh-CN/drivers.md)

Starting in `v0.8.0`, `hmux` treats every supported CLI agent runtime (`codex`, `claude`, `pi`, `agy`, `dsh`) as an equal Layer 1 `SessionDriver` behind one unified CLI & RPC surface (`create`, `send`, `list`, `read`, `status`, `interrupt`, `fork`, `wait`), while keeping Codex's multi-provider `app-server` runtime and non-Codex detached CLI sessions cleanly decoupled.

## Architecture & Single Source of Truth (SSOT)

- **`codex` (default when `--harness` is omitted)**: reads live directly from `codex app-server` (`sessionId == threadId`, zero mirrored files in `<stateDir>/sessions/`). All legacy `v0.7.x` Codex commands, `--thread`, `--provider`, and RPC ops remain 100% compatible.
- **Non-Codex drivers (`claude`, `pi`, `agy`, `dsh`)**:
  - Do **not** require `codex` to be installed — a host with only `claude` or `pi` works seamlessly both locally and over remote SSH `driver.*` RPCs.
  - Each turn runs via a detached `_driver-run` worker (`0600` temp prompt file read and immediately unlinked, binary UTF-8 LF `stdin`, strict `stderr` isolation into `stderr.log`).
  - Only a lightweight runtime overlay is stored per node under `<stateDir>/sessions/<harness>/<sessionId>/` (`session.json`, normalized `events.jsonl`, `stderr.log`). Native conversation history stays in each harness's native storage and is resumed via `nativeSessionId`.
  - Dual-PID tracking (`runnerPid` + `childPid`) with Windows Job Object (`KILL_ON_JOB_CLOSE`) + `taskkill /T /F` fallback and POSIX `setsid` + `killpg` ensures `hmux interrupt` cleanly stops the full process tree without leaving orphan CLI processes.

## Driver Capability Matrix

| Harness | Transport | `create` / `send` / `read` / `status` / `interrupt` | `fork` | `--provider` | `--effort` | `--permission-mode` | Verified Versions (Ref) | Binary Env / Config Override |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| `codex` | `app-server` (SSOT) | Yes | Yes | Yes | Yes | No | `0.162.0` – `0.174.0` | `--binary` / `drivers.codex.binary` |
| `claude` | detached CLI (`-p --output-format stream-json`) | Yes | Yes (`--fork-session`) | No | No | Yes | `2.1.337` – `2.1.339` | `HMUX_CLAUDE_BINARY` / `drivers.claude.binary` |
| `pi` | detached CLI (`-p --mode json --session`) | Yes | Yes (`--fork`) | Yes | Yes (`--thinking`) | No | `0.73.0`, `1.8.0` | `HMUX_PI_BINARY` / `drivers.pi.binary` |
| `agy` (`gemini` alias) | detached CLI (`--output-format stream-json -p`) | Yes | No | No | Yes | Yes (`--mode`) | `1.5.26` | `HMUX_AGY_BINARY` / `drivers.agy.binary` |
| `dsh` | detached CLI (`--profile headless --json -`) | Yes | No | No | No | Yes | `0.2.2-rc.5` | `HMUX_DSH_BINARY` / `drivers.dsh.binary` |

> **Resilience across upstream CLI versions**: Detached drivers only rely on 4 minimal signals (OS exit code, session/conversation ID, assistant text, and terminal error/permission state) and include a shallow generic JSON + bounded plain-text stdout fallback (`schemaFallback: true`) so future CLI format updates never silently drop output.

> Missing-harness isolation: `hmux harness doctor`, `hmux node inventory`, and `hmux list --harness all` probe each harness independently without failing if another binary is missing. Explicitly targeting an uninstalled harness (`--harness <name>`) fails fast with exit code `2` (`HarnessNotInstalledError`); requesting an unsupported capability (such as `--provider` on `claude` or `fork` on `agy`/`dsh`) fails fast with exit code `2` (`UnsupportedCapabilityError`).

## Everyday Usage

```bash
# Inspect all harnesses and Layer 1 driver readiness
hmux harness doctor --format text

# Create and run a detached Claude session (no codex binary required!)
hmux create --harness claude --title "audit-pr" --cwd /path/to/repo \
  --permission-mode accept-edits \
  --message "Review the authentication changes and summarize risks." --wait

# Follow up on an existing session idempotently (--harness is auto-detected from --session;
# passing --request-id + --consumer anchors pre-send state so replays never skip unconsumed turns)
hmux send --session <SESSION_ID> --message "Add unit tests for the edge case." \
  --request-id req-followup-1 --consumer lead

# Multi-provider Pi session with --provider, --model, and --effort (--thinking)
hmux create --harness pi --provider openai --model gpt-5 --effort high \
  --message "Refactor the parser"

# Unified listing across ALL harnesses (Codex + Claude + Pi + Agy + Dsh)
hmux list --harness all

# Inspect status, normalized events, or uproot a running turn cleanly
hmux status --session <SESSION_ID>
hmux read --session <SESSION_ID> --limit 50
hmux interrupt --session <SESSION_ID>

# Lease-safe multiplexed wait across sessions, Codex threads, and inboxes
# (--marker-match supports `line` and `substring`, deduplicating streaming deltas vs completed messages)
hmux wait --session <SESSION_ID> --inbox coord --wake-on-marker READY_FOR_REVIEW \
  --marker-match substring --consumer lead --timeout 1800

# Cross-node execution over SSH (uses `driver.*` RPCs)
hmux --node mac-mini create --harness agy --message "Run macOS build checks" --wait
hmux wait --session mac-mini:agy:<SESSION_ID> --inbox lead --consumer lead
```

## Driver Configuration & Maintenance

```bash
# Persist custom driver binary, default permission mode, or log retention
hmux config set --driver-binary claude=/abs/path/to/claude
hmux config set --driver-permission-mode claude=accept-edits
hmux config set --driver-log-retention-days claude=14

# Clear overrides for a driver
hmux config unset --driver claude

# Clean old rotated session logs and finished receipts (active & delivery_unknown receipts are preserved)
hmux gc --max-age-days 14
```
