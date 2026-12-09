# Multi-Harness Layer 1 Drivers Guide (`--harness`)

**English** | [简体中文](zh-CN/drivers.md)

`hmux` treats every supported CLI agent runtime (`codex`, `claude`, `pi`, `agy`, `dsh`, and universal `acp`) as an equal Layer 1 `SessionDriver` behind one unified CLI & RPC surface (`create`, `send`, `list`, `read`, `status`, `watch`, `interrupt`, `fork`, `wait`), while keeping Codex's `app-server` and non-Codex detached CLI/ACP sessions cleanly decoupled.

## Architecture & Single Source of Truth (SSOT)

- **`codex` (default when `--harness` is omitted)**: reads live directly from `codex app-server` (`sessionId == threadId`). For Codex-specific controls, see [codex-threads.md](codex-threads.md).
- **Non-Codex & ACP drivers (`claude`, `pi`, `agy`, `dsh`, `acp`)**:
  - Require **no `codex` binary** locally or over remote SSH `driver.*` RPCs.
  - Each turn runs via a detached `_driver-run` worker (`0600` temp prompt file read & immediately unlinked, binary UTF-8 LF `stdin`, isolated `stderr.log`).
  - Lightweight node-local overlay under `<stateDir>/sessions/<harness>/<sessionId>/` (`session.json`, normalized `events.jsonl`, `stderr.log`); native history stays in each harness's storage and resumes via `nativeSessionId`.
  - Dual-PID tracking (`runnerPid` + `childPid`) with Windows Job Object / `taskkill /T /F` and POSIX `setsid` + `killpg` stops the full process tree on `hmux interrupt`.

## Driver Capability Matrix

| Harness | Transport | `fork` | `--provider` | `--effort` | `--permission-mode` | Binary Env / Config Override |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `codex` | `app-server` (SSOT) | Yes | Yes | Yes | No | `--binary` / `drivers.codex.binary` |
| `claude` | detached CLI (`stream-json`) | Yes | No | No | Yes | `HMUX_CLAUDE_BINARY` / `drivers.claude.binary` |
| `pi` | detached CLI (`--mode json`) | Yes | Yes | Yes | No | `HMUX_PI_BINARY` / `drivers.pi.binary` |
| `agy` (`gemini`) | detached CLI (`stream-json`) | No | No | Yes | Yes | `HMUX_AGY_BINARY` / `drivers.agy.binary` |
| `dsh` | detached CLI (`--json -`) | No | No | No | Yes | `HMUX_DSH_BINARY` / `drivers.dsh.binary` |
| `acp` | pure-stdlib ACP stdio (`--agent <profile>`) | No | No | No | Yes | `drivers.acp.profiles.<name>` |

- **Resilience**: detached drivers rely on 4 minimal signals (exit code, session ID, assistant text, terminal error/permission state) with bounded stdout fallback (`schemaFallback: true`).
- **Fail-fast**: explicitly targeting a missing binary (`HarnessNotInstalledError`) or unsupported capability (`UnsupportedCapabilityError`, e.g. `--provider` on `claude` or `--reply-to` on non-Codex drivers) exits `2`.
- **Attribution**: plain `hmux create --harness ...` works directly; when global `--external` is passed, writes require explicit `--as <NAME>` or `--sender` (reads require neither).

## Everyday Usage & CLI Ergonomics

```bash
# Inspect installed drivers (zero spawns, 100% read-only)
hmux harness doctor --format text

# One-shot ephemeral run printing only the final assistant text
hmux create --harness claude --ephemeral --wait --format quiet --message "Summarize this repo"

# Pipe diff/logs on stdin + inline instruction; target `last` or a unique ID prefix
git diff | hmux send --session last --message-file - --message "Check edge cases" --request-id req-1 --wait --format quiet

# Multi-provider Pi session; unified cross-harness list
hmux create --harness pi --provider openai --model gpt-5 --effort high --message "Refactor parser"
hmux list --harness all --limit 10 --format text

# Inspect status/events, wait for completion, or interrupt cleanly
hmux status --session <ID> --format text
hmux read --session <ID> --limit 50 --format text     # returns opaque `nextCursor` for `read --cursor` / `watch --cursor`
hmux wait --session <ID> --timeout 1800               # for multi-target wait, leases & exit codes see inbox-wait.md
hmux interrupt --session <ID>

# Cross-node execution over SSH (uses `driver.*` RPCs)
hmux --node mac-local create --harness agy --message "Run macOS build checks" --wait
```

For multi-target `wait` (combining sessions, Codex threads, and inboxes) and canonical exit codes, see [inbox-wait.md](inbox-wait.md). For `config set --driver-*` and `gc`, see [ops-and-config.md](ops-and-config.md).

## Universal ACP Driver (`--harness acp --agent <profile>`)

Pure-Python-stdlib [Agent Client Protocol (ACP)](https://agentclientprotocol.com) JSON-RPC 2.0 stdio driver preserving 3-segment `<node>:acp:<sessionId>` routing. Pass `--agent <profile>` unless `drivers.acp.defaultAgent` is configured.

### Built-in & Custom ACP Profiles

All built-in profiles resolve strictly to local binaries (zero runtime `npx` downloads):

| Profile (`--agent`) | Default Local Command |
| :--- | :--- |
| `cursor` | `cursor-agent acp` |
| `opencode` | `opencode acp` |
| `copilot` | `copilot --acp --stdio` |
| `gemini-cli` | `gemini --acp` |
| `qwen` | `qwen --acp` |
| `droid` | `droid exec --output-format acp` |

Add or override profiles in `~/.config/hmux/config.json`:

```json
{
  "drivers": {
    "acp": {
      "defaultAgent": "cursor",
      "initTimeout": 15,
      "profiles": {
        "my-agent": {
          "command": ["/abs/path/to/my-agent", "--acp"],
          "permissionPolicy": "deny",
          "initTimeout": 20
        }
      }
    }
  }
}
```

### 5 Enforced ACP Lifecycle Invariants

1. **Local binaries only + separate `initTimeout`**: No runtime `npx` downloads; handshake (`initialize`, `session/new`, `session/load`) uses `initTimeout` (default `15s`) independently of turn duration.
2. **Strict `session/load` history replay suppression**: Replayed `session/update` notifications received while `session/load` is in flight are discarded so they never duplicate `events.jsonl` or false-wake `wait`/`watch`.
3. **Non-blocking `session/request_permission` handling**: Evaluated immediately against `--permission-mode` or profile `permissionPolicy` (default conservative `deny`) and logged into `events.jsonl`; never blocks on stdin.
4. **Upfront `singleTurnOnly` detection**: Caches `agentCapabilities.loadSession` on `create`. Adapters without `loadSession` are marked `singleTurnOnly: true` with a warning, and follow-up `send` exits `2` (`UnsupportedCapabilityError`).
5. **Minimal client surface & graceful interrupt**: Advertises zero client `fs`/`terminal` capabilities (unexpected callbacks get JSON-RPC `-32601`). `hmux interrupt` sends `session/cancel` first with a short grace window before tearing down the process tree.

## Read-Only Live Stream: `hmux watch` vs `hmux wait`

- **`hmux wait` waits for results (agent-facing)**: acquires an exclusive `CursorStore.lease`, advances consumer cursors, and multiplexes Codex threads, driver sessions, and `inbox` channels.
- **`hmux watch` watches progress (human/UI-facing)**: strictly **read-only** — zero lease, never mutates cursors or acks, never touches `mail`/`inbox`, and detaches cleanly on `Ctrl+C` without interrupting the running turn.

```bash
hmux watch --session last --format text
hmux --node mac-local watch --session acp:<SESSION_ID> --format json
```
