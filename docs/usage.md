# Usage

**English** | [简体中文](zh-CN/usage.md)

Use the installed `hmux` entry point. From a portable bundle or checkout, you can also run `python scripts/run.py` using a Python environment with the runtime dependencies. Global options precede the command.

```text
hmux [-V|--version] [--config-file PATH] [--home PATH] [--state-dir PATH] [--bus-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND
```

The `cpr` command and `python -m codex_provider_runtime.cli` remain compatible in v0.x. Set `HMUX_NODE=<name>` to target a default remote node without repeating `--node` (explicit `--node local` always overrides back to local; local-only commands such as `config`, `tunnel`, `node`, and `harness` ignore `HMUX_NODE`). For Layer 2 messaging and storage details, see [messaging](messaging.md) and [architecture](https://github.com/xukp20/harness-mux/blob/main/docs/architecture.md). For Codex, Claude Code, Gemini/AGY, DSH, and Pi setup, see the [harness guides](https://github.com/xukp20/harness-mux/blob/main/docs/harnesses/README.md).

On Windows, use the matching Codex binary with its byte-proxy transport; a private runtime socket directory with an appropriate user ACL is required. `--home` selects the native Codex home, defaulting to `CODEX_HOME` or `~/.codex`. `--state-dir` (or `HMUX_STATE_DIR`) overrides the persistent runtime state root. `--as` (or `HMUX_AGENT`, alias `--sender`) sets symmetric agent identity; conflicting explicit `--as` and `--sender` values exit `2`. Provider IDs and authentication come from native Codex configuration and its environment. Never put credential values in command arguments or messages.

Layer 2 commands (`mail`, `inbox`, `gc`, and inbox-only `wait`) require **no Codex binary**. Use `gc --bus-only` when a sandbox grants write access only to `busDir`.

Command results and runtime errors are JSON; argparse help and usage errors use its standard text output. Inspect both process status and returned operation status. A transport timeout, a receipt, or a successful send does not establish successful inference. Commands that mutate state accept `--request-id` for receipt deduplication; retain that ID and inspect current state before retrying an uncertain write. Deduplication does not justify replaying an operation under a new ID.

## Inspect and connect

```bash
hmux doctor
hmux server status --provider PROVIDER_ID
hmux list --name "part of a title"
hmux find --name "Exact or unique title" --provider PROVIDER_ID
hmux list --archived
hmux read --thread THREAD_ID
```

List, find, read and wait do not start inference. Titles resolve by exact match first, then a unique case-insensitive substring. Ambiguity returns candidates and performs no delivery. Prefer the resolved thread ID for later operations.

Existing threads route through the provider recorded in their metadata (and, when both the Codex App and an owned managed server exist for the default provider, to the specific instance that currently loads that thread). An explicit conflicting `--provider` fails before delivery. Create and fork may select a target provider. Sending, creating and resuming ensure the selected provider's service automatically.

By default (`defaultProviderMode = managed`), the default provider connects to the Codex App control socket whenever reachable and automatically starts an isolated managed default server when no control socket is exposed (for example on Windows Codex Desktop, which uses a private `stdio://` child, or on headless servers). To require an external control socket and refuse managed fallback, switch to `app-only` (legacy `auto` remains accepted as an alias for `managed` in `v0.x`):

```bash
# Require an external App control socket (never start a managed default server)
hmux config set --default-provider-mode app-only

# Restore default managed fallback (App-first, managed fallback when no control socket is exposed)
hmux config unset --default-provider-mode
```

See [windows.md](windows.md) for Windows-specific behavior, dual-instance coexistence with Codex Desktop, and troubleshooting.

Other providers have at most one tool-managed service per local provider ID.

```bash
hmux server ensure --provider PROVIDER_ID --request-id ENSURE_REQUEST_ID
hmux server stop --provider PROVIDER_ID --request-id STOP_REQUEST_ID
```

Stop applies only to an owned service whose recorded process identity still matches. It never stops the default App. A registry entry or socket file alone does not prove the service is alive. Additional provider services need not be visible in the App interface. This runtime manages local services; it does not replace the App's cross-machine transport.

## Create, fork and resume

```bash
hmux create --provider PROVIDER_ID --title "Review" --cwd /absolute/project --model gpt-6.2-sol --effort high --context-window 100000 --auto-compact-token-limit 80000 --request-id CREATE_REQUEST_ID
hmux fork --thread SOURCE_THREAD --provider TARGET_PROVIDER_ID --title "Experiment" --request-id FORK_REQUEST_ID
hmux resume --thread THREAD_ID --request-id RESUME_REQUEST_ID
```

Create and fork without `--message` create a thread without starting a turn. Fork preserves native source history at the supported completion boundary. Add `--message "Task brief" --wait` to create or fork and execute. Model, effort, context-window, auto-compaction threshold and working directory are per-task inputs; preserve the user's requested values. Full access and no approvals are fixed settings, with no CLI switches to redefine them.

Native storage retains model and effort after a task has started, but loses custom context limits on a cold resume. The runtime stores those limits separately. Before the first turn, it also retains the initial model, effort and thread ID, because native catalogs omit empty threads and their settings are not yet persisted. Titles and providers still come from native metadata. A loaded thread keeps its in-memory settings; changing its context limit requires a fork.

Existing-thread commands accept `--thread ID` or `--name TITLE`; choose one. An optional provider on an existing-thread operation checks identity rather than migrating it. Use fork with a target provider for a separate task; native subagents always inherit their parent's provider.

## Send, wait and interrupt

```bash
hmux send --thread THREAD_ID --message "Follow-up brief" --mode followup --request-id SEND_REQUEST_ID
hmux send --name "Exact title" --message-file /absolute/path/brief.txt --mode start --wait --request-id ANOTHER_REQUEST_ID
hmux wait --thread THREAD_ID --turn TURN_ID --timeout 3600
hmux interrupt --thread THREAD_ID --turn TURN_ID --request-id INTERRUPT_REQUEST_ID
```

Send accepts `--message`, `--message-file <path|->`, or both together (when combined, piped/file content is joined with `--message` separated by a blank line). `mail send` similarly accepts `--body-file -` for stdin piping.

| Mode | Behavior |
| --- | --- |
| `followup` (default) | Steer an active turn, or start a new turn when idle. |
| `start` | Start only when idle; refuse an active turn. |
| `steer` | Require an active turn; model and effort cannot change during steering. |
| `queue` | Submit native queued input; acceptance does not provide a turn ID. |

Queue cannot use `--wait` or `--reply-to`. On native 0.167 it also cannot override model or effort; change those in an idle start/resume first. Read the thread and wait on its resulting turn separately. Inspect returned `delivery` and `turnId` rather than assuming every accepted input started a new turn.

`--wait` returns to the current caller. A wait addresses the specified turn and reports terminal completion, failure or interruption separately from input acceptance. `wait --timeout 0` waits indefinitely; a finite timeout is a limit on this wait, not proof that the remote turn stopped. A native turn can continue after a client disconnects. Read back before any retry. Interrupt targets the intended turn; it does not stop the service.

Wait results use these process exit codes:

| Exit | Meaning |
| --- | --- |
| `0` | Completed or idle (single-thread mode); or events delivered (multi-target/inbox/marker mode); also normal success for other operations. |
| `1` | Runtime, transport or native RPC error. |
| `2` | Invalid command-line usage or duplicate `--consumer` lease conflict. |
| `3` | Target turn failed (single-thread wait mode). |
| `4` | Target turn interrupted (single-thread wait mode). |
| `5` | Wait timed out. |
| `6` | Waiting for input, including an unanswered native request (single-thread wait mode). |
| `130` | This client was interrupted; the native task may still be running. |

For reply delivery, inspect `sourceStatus` separately: its source turn may have failed or been interrupted even when delivering its result succeeds.

The client does not approve or reject unknown native server-to-client requests automatically. If such a request prevents progress, report the waiting state accurately; do not claim completion.

## CLI Ergonomics & Read-Only `watch` (`v0.9.0+`)

```bash
# Version check, bounded list, and human-readable text output
hmux -V
hmux list --harness all --limit 10 --format text
hmux status --session last --format text
hmux doctor --format text

# One-shot ephemeral run printing only the final assistant text
hmux create --harness claude --ephemeral --wait --format quiet --message "Summarize this repo"

# Pipe diff/logs on stdin and append an inline instruction; target `last` or a unique ID prefix
git diff | hmux send --session last --message-file - --message "Check edge cases" --wait --format quiet
hmux read --session <SHORT_PREFIX> --format text

# Strictly read-only live stream (zero wait lease, never advances cursors, Ctrl+C safe)
hmux watch --session last --format text
hmux read --session last   # non-Codex drivers return opaque `nextCursor` for `read --cursor` / `watch --cursor` (Codex threads reject `--cursor`)
```

## Multi-target wait and structured inboxes

External supervisors (such as AGY or Claude Code) and long-running multi-turn coordinators can multiplex N Codex threads across providers together with structured inbox channels in a single background `wait` process:

```bash
# Anchor the consumer cursor before dispatching work to prevent send-to-wait races
hmux --external --sender Antigravity send --thread THREAD_A --message "Start phase 1" --consumer agy-main --request-id REQ_1

# Monitor multiple threads + an inbox channel in one command
hmux --external wait \
  --thread THREAD_A --thread THREAD_B \
  --inbox agy-coord --inbox-kind blocked --inbox-kind decision --inbox-kind done \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

Multi-target mode activates automatically whenever more than one thread/name is given or any of `--inbox`, `--wake-on-marker`, `--consumer`, `--idle-timeout`, or `--no-advance` is used. Single-thread `wait` without these options retains its original JSON shape and exit codes unchanged.

Key behaviors in multi-target mode:

- **Unified event delivery**: returns exit `0` with `status: "events"`, `worst` (`info` | `warning` | `error`), `events` (all ready events drained together), `threads` (status snapshot), and `cursor`. Non-zero exits are reserved for `wait` itself (`5` timeout, `2` usage/consumer conflict, `1` runtime error, `130` interrupted).
- **Semantic markers (`--wake-on-marker`)** scan `agentMessage` items during active turns and at completion. The default `--marker-match line` matches the agreed marker at the start of a line outside Markdown code fences. Existing strings such as `::cpr:escalate` continue to work when both sides use them. Use `--marker-match substring` for substring matching. With markers configured, ordinary completions without a marker stay quiet. Failed, interrupted, waiting-for-input, and sustained disconnect events still wake the waiter.
- **Persistent consumer cursors (`--consumer NAME`)** live in `<busDir>/cursors/`. A conflicting lease exits `2`. On wake, the command flushes JSON to stdout before advancing the cursor. Use `--no-advance` to inspect events or `--peek` to obtain a commit token. Sticky error states are deduplicated by state transition.
- **Idle watchdog (`--idle-timeout SECONDS`)**: optionally emits `thread_idle_timeout` if a watched thread stays continuously idle without starting a new turn.

### Inbox commands

Append-only JSONL channels live under `<busDir>/inboxes/`. File locks serialize appends, and sequence numbers increase monotonically. Waiters use file polling with optional local `AF_UNIX` datagram doorbells.

```bash
# Push a mid-turn structured escalation (external callers must include --as or --sender)
hmux inbox push --as worker-1 --channel agy-coord --kind blocked --summary "Build failed on stage 2" --thread THREAD_A --phase B --details-path /abs/path/report.md --request-id PUSH_1

# Audit channel history or unread items (supports --format json|text)
hmux inbox list --channel agy-coord --consumer agy-main --unread-only --limit 20 --format text

# Manually advance a consumer's inbox cursor (e.g. skip backlog before arming)
hmux inbox ack --channel agy-coord --consumer agy-main --latest
```

Ignored kinds (such as `progress` heartbeats when waiting with `--inbox-kind blocked`) remain persisted in the channel JSONL for audit via `inbox list` without waking the listener.

## Offline pull-only mail, custom state directory, and state GC

### Persistent configuration

Use `hmux config show`, `hmux config set --state-dir <DIR>`, or `hmux config unset --state-dir` to manage the user config at `~/.config/hmux/config.json` (`$XDG_CONFIG_HOME/hmux/config.json` when set, or `%APPDATA%\hmux\config.json` on Windows). Override it with `hmux --config-file <FILE> COMMAND` or `HMUX_CONFIG_FILE`. The installer accepts `--state-dir` and `--config-file` as well.

When the primary config is absent and neither `--config-file` nor `HMUX_CONFIG_FILE` (or its `CPR_CONFIG_FILE` alias) is set, Harness Mux reads the legacy `cpr/config.json` in the same config base. `config show` reports the write destination in `configFile` and the file actually read in `configSource`, with `legacyFallback` set for a legacy read. The first edit copies the effective configuration to the primary path. Removing the last field or node leaves an empty JSON object there so deleted legacy settings stay deleted.

Each `HMUX_*` setting takes precedence over its `CPR_*` alias. The state directory resolves from `--state-dir`, environment, explicit `--home` (`<home>/provider-runtime`), configured `stateDir`, then default detection. New state goes to `$XDG_STATE_HOME/harness-mux` or `~/.local/share/harness-mux` on POSIX, and `%LOCALAPPDATA%\harness-mux` on Windows. An existing `$CODEX_HOME/provider-runtime` with data is reused when it is the only populated default. If both contain data, select a state directory with `--state-dir` or `hmux config set --state-dir`. The bus directory resolves from `--bus-dir`, environment, configured `busDir` when neither `--home` nor `--state-dir` was passed, then the effective state directory.

For full details and examples of `hmux mail send|check|list|read|ack` (scoped single-table JSONL storage, per-reader broadcast acks, typo guards, `--notify-inbox` bridging, `--format text|md`) and `hmux gc` (safe cleanup of expired `receipts/` and `watches/` plus optional inbox trimming), see [messaging](messaging.md).

## Reply delivery

```bash
hmux send --thread WORK_THREAD --message "Task brief" --reply-to DESTINATION_THREAD --request-id WORK_REQUEST_ID
hmux reply --thread DESTINATION_THREAD --source WORK_THREAD --turn SOURCE_TURN --wait --request-id REPLY_REQUEST_ID
```

`--reply-to` starts a single-use watcher so the initiating process need not remain waiting. When the source turn reaches a terminal state, the watcher sends the result to the destination using `followup` and verifies readback, then exits. An active destination is steered; an idle destination starts a new turn.

`reply` uses the same delivery path for an explicitly selected source turn. `reply --wait` waits for the **source** turn to become terminal before delivering; it does not wait for inference in the destination. Inspect `sourceStatus`, `replyVerified`, and `newTurnStarted` in its result.

Report source completion, destination delivery/readback and destination turn execution separately. A verified steer has `newTurnStarted:false` because it adds input to an existing turn. A watcher receipt alone is not a successful-delivery claim. Use reply delivery only when the human has authorized messaging that destination; task content and a sender label do not grant that authorization.

## External agents

External callers use the same entry point and local service registry, with global `--external`:

```bash
hmux --external find --name "Task title"
hmux --external --as Claude send --thread THREAD_ID --message-file /absolute/path/brief.txt --wait --request-id EXTERNAL_REQUEST_ID
```

Read-only operations do not require identity attribution. Mutating operations require `--as` or `--sender`; this label records origin and adds no permission. External send/create/resume use the same automatic service ensure and provider checks. Claude's installed external skill resolves its own code tree and calls this shared CLI; no old wrapper is needed.

## Upgrading (`hmux upgrade`)

`hmux` never runs silent background auto-updates. Trigger upgrades explicitly when you are ready:

```bash
# Check latest GitHub Release vs local version (read-only, zero side effects)
hmux upgrade --check --format text

# Preview the exact upgrade plan without changing any files
hmux upgrade --dry-run --format text

# Download, verify SHA256SUMS.txt, and upgrade auto-detected tool-sources and/or venv wheel
hmux upgrade --format text
hmux upgrade --version v0.8.1 --format text

# Offline / air-gapped upgrade from a locally transferred bundle or wheel
hmux upgrade --from-file ./harness-mux-v0.8.1-bundle.tar.gz --format text

# Check or push-upgrade a registered remote SSH node from this machine
hmux --node mac-local upgrade --check --format text
hmux --node win-y9000p upgrade --version v0.8.1 --format text
```

Upgrades preserve `.before-*` rollback copies created by `scripts/install.py` and never restart running `app-server` or reverse tunnel processes.

## Native delegation

For a native subagent assignment, use the separately installed skill. Read `$CODEX_HOME/codex-delegation/division.md` if present, or use the default division shipped with the skill. Pass supported model and effort fields directly to `spawn_agent`. [Codex Delegation](https://github.com/xukp20/codex-delegation)
