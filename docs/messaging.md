# Local Multi-Agent Messaging (`mail`, `inbox`, `wait`, `gc`)

**English** | [简体中文](zh-CN/messaging.md)

Layer 2 of `harness-mux` is a symmetric, file-backed collaboration bus for Codex, Claude Code, Gemini/AGY, Pi, DSH, and shell scripts. It requires no Codex binary or App server. `cpr` remains a compatible command alias in v0.x.

It provides two orthogonal primitives:

| Primitive | Delivery Model | Interrupts Receiver? | Best For |
| --- | --- | --- | --- |
| **`hmux mail`** | Pull-only persistent scoped mailbox | Never (0 interruption) | Handoffs, requests, decisions, broadcast announcements, per-reader ack receipts |
| **`hmux inbox` + `wait --inbox`** | Receiver-armed wakeup from durable inbox files | Only when receiver arms `wait` | Real-time blockers, escalations, milestones, urgent pointers to mail |

> Online wakeups come from the receiver's own background `wait --inbox` process. Harness Mux does not inject messages into Claude, Gemini/AGY, Pi, or DSH servers.

<p align="center">
  <img src="../assets/diagrams/en/wakeup-and-messaging.png" alt="Messaging Flows: Live Doorbell Wakeups vs Pull-Only Offline Mail" width="100%" />
</p>

## The 3 Bundled Skills & Their Roles

| Skill | Installed On | Layer & Core Capabilities | Distinction & Handoff |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex, Claude, Gemini/AGY, DSH, Pi | **Layer 2 universal collaboration bus**: pull-only `mail`, live `inbox` + `wait --inbox`, `gc --bus-only` | **Zero Codex dependency**; strictly isolated to `busDir` (sandbox-safe) |
| **`codex-provider-external`** | Claude, Gemini/AGY, DSH, Pi | **Layer 1 external Codex control**: inspect, create, fork, send, interrupt, and multiplex-wait Codex threads with `--external --as <NAME>` | Built for **non-Codex harnesses driving Codex** with mandatory origin attribution |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex multi-provider orchestration**: isolated extra-provider servers, per-task model/effort/context-window overrides, `--reply-to` | Use when explicit provider routing or per-task overrides are needed; ordinary default tasks stay on built-in Codex tools |

## Symmetric Identity & Scope

- **Identity**: pass `--as NAME` (globally or after `mail`/`inbox push`), or set `HMUX_AGENT=NAME`. `--sender NAME` remains a backward-compatible alias. Precedence is `--as` > `--sender` > `HMUX_AGENT` > `CPR_AGENT`; conflicting explicit flags exit `2`.
- **Scope**: isolate each project's mailbox with `--scope PROJECT` (or `HMUX_SCOPE=PROJECT`, default `default`).
- **Bus directory**: set `HMUX_BUS_DIR`, pass the global `--bus-dir` flag, or persist the path with `hmux config set --bus-dir DIR`. With a separate bus, sandboxed agents need write access only to that directory for messaging. The bus defaults to the effective state directory. See [config discovery and default paths](usage.md#persistent-configuration).

  ```bash
  hmux config show --format text
  hmux config set --bus-dir ~/.local/share/agent-bus
  hmux config unset --bus-dir
  ```

## Offline Pull-Only Mail (`hmux mail`)

Every scope uses a **single-table** directory (`<busDir>/mail/<scope>/`) containing at most **4 fixed files** regardless of message count or participant count:

- `messages.jsonl`: append-only canonical letters (`id: "m-<seq>"`, global monotonic `seq`, `to: [...]` or `["*"]` for broadcast)
- `acks.jsonl`: append-only per-reader acknowledgements (`id`, `seq`, `reader`, `ts`, optional `note`)
- `readers.json`: known participant identities in this scope (populated automatically on `send`, `check`, `list`, or `ack`)
- `.lock`: scope-wide `FileLock` serializing writes and idempotency checks

Unread vs. archived state is derived per reader from `messages.jsonl` + `acks.jsonl`; no files are moved on acknowledgement.

### Send Mail

```bash
# Direct or multi-recipient delivery (pass --new the first time a recipient appears in this scope)
hmux mail send --as perf-data --scope lean \
  --to main --to algo-core --new \
  --priority normal \
  --subject "Perf Model V1 frozen" \
  --body "Frozen at commit abc123. See attached report." \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# Snapshot body from a Markdown file (contents are copied into the record; later edits do not mutate history)
hmux mail send --as perf-data --scope lean --to main --subject "Bench summary" --body-file /abs/path/summary.md

# Broadcast to all participants in this scope
hmux mail send --as main --scope lean --broadcast --subject "Infra V2 cutover live" --body "Switch to SDK v2."

# Reply (defaults to replying only to the original sender and auto-fills "Re: <subject>")
hmux mail send --as algo-core --scope lean --in-reply-to m-1 --body "Acknowledged, integrating now."

# Reply-all on a multi-recipient thread
hmux mail send --as perf-data --scope lean --in-reply-to m-3 --reply-all --body "Everyone is unblocked."

# Optional bridge to online doorbell: fsyncs mail first, then pushes a pointer-only event to inbox
hmux mail send --as perf-data --scope lean --to main --priority blocking \
  --subject "Need schema ruling" --body "Blocked on field X." \
  --notify-inbox lean-coord --request-id ruling-1
```

Key guarantees:

- **Typo protection**: unseen `--to` recipients are rejected with exit `2` and Levenshtein suggestions unless `--new` is passed.
- **Idempotency**: `(from, --request-id)` is checked atomically under the scope lock. Exact retries return `deduplicated: true` without re-ringing `--notify-inbox`; reusing a request ID with a different payload exits `2`.
- **Bridge safety**: `--notify-inbox` runs strictly after the letter is flushed and `fsync`ed; only a pointer (`mailId`, `seq`, `scope`, `from`, `to`, `priority`, `subject`) is pushed, and doorbell failure returns a `warning` without failing `mail send`.
- **Size guardrail**: `body` is capped at **64 KiB** (total record **80 KiB**). Put large reports or logs in workspace files and reference them with repeatable `--ref`.

### Check, List, Read & Ack

```bash
# Low-noise unread check (echoes resolved scope & storePath; registers reader if new)
hmux mail check --as perf-data --scope lean --format text

# List unread, archived, or all mail addressed to you (ordered strictly by seq)
hmux mail list --as perf-data --scope lean --unread --format text
hmux mail list --as perf-data --scope lean --archived --limit 20
hmux mail list --as perf-data --scope lean --all --priority blocking

# Read full letter + all ack receipts + replies (100% read-only; never marks acked)
hmux mail read --id m-1 --scope lean --format md

# Acknowledge a single letter (must be a recipient or broadcast; others exit 2)
hmux mail ack --as perf-data --scope lean --id m-1 --note "Integrated in stage 2"

# Race-free bulk catch-up up to a reviewed sequence number (never swallows newer arrivals)
hmux mail ack --as perf-data --scope lean --through 14 --broadcast-only
```

> **Broadcast retention**: New readers checking a scope for the first time see existing broadcasts as unread so they never silently miss prior announcements. To clear older broadcasts explicitly, pass `--through SEQ --broadcast-only`.

## Online Wake Channels (`hmux inbox` + `wait --inbox`)

Each channel is stored under `<busDir>/inboxes/` as three files (`.jsonl`, `.meta.json`, `.lock`). The receiver declares its wakeup mode in `<busDir>/presence/`. Datagrams signal that the inbox may have changed. The waiter reads the on-disk event and polls the files to recover missed notifications.

- `--doorbell auto` prefers local Unix sockets in `<busDir>/.sock/` when the encoded path fits. It polls on Windows, on network buses, or when the sandbox denies a socket bind.
- Use `--doorbell poll` to run entirely on file updates. Use `--doorbell dgram` to require a working socket on POSIX and get a diagnostic on failure.
- Set `HMUX_SOCKET_DIR` or `hmux config set --socket-dir DIR` to choose a private physical socket directory. `hmux config set --doorbell-mode poll` sets the default for future waits. The CLI flag takes precedence over the configured mode.

```bash
# Arm a background listener with a single-owner consumer lease
hmux wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked --inbox-kind mail \
  --consumer agy-main --timeout 3600

# Push a lightweight event (capped at 16 KiB; use --details-path for large reports)
hmux inbox push --as perf-data --channel lean-coord --kind milestone \
  --summary "Stage 2 complete" --details-path /abs/path/report.md --request-id ev-1

# Audit channel history or unread events
hmux inbox list --channel lean-coord --consumer agy-main --unread-only --format text

# Advance consumer cursor manually
hmux inbox ack --channel lean-coord --consumer agy-main --latest
```

- Creating a new channel whose name closely resembles an existing channel emits a non-fatal `warning` naming the similar channel(s) without blocking cold start.
- Bridged blocking mail (`kind="mail"`, `priority="blocking"`) surfaces with `severity: "warning"` in `wait`.

## Pi and DSH

For help installing or checking any of the five integrations, see the [harness guides](https://github.com/xukp20/harness-mux/blob/main/docs/harnesses/README.md).

- **Pi 1.8.0** can use the pinned `pi-async@0.5.4` extension to run `hmux wait --inbox` in the background and wake an idle session. Preview the skill and extension changes with `hmux harness setup pi --with-async-ext --format text`. Add `--apply` to confirm interactively or `--apply --yes` in scripts. Setup honors `PI_CODING_AGENT_DIR` (default `~/.pi/agent`). Background Pi children without `PI_SESSION_ID` use a process-scoped presence ID.
- **DSH 0.2.2-rc.5** supports background `bash(run_in_background=true)`. Create the bus as a physical directory and launch headless DSH with `dsh --profile headless --permission-mode workspace-write --add-dir "$HMUX_BUS_DIR"`. DSH supplies its own endpoint for the DeepSeek provider. Set `DEEPSEEK_API_KEY` and leave `DEEPSEEK_BASE_URL` unset for that provider. A session with the default unlimited wake budget can continue waking while background completions arrive. Use `hmux harness doctor dsh` to inspect profile limits and any quiet delivery setting.
- `hmux harness list` reports the five integrations. `hmux harness doctor [NAME]` reads host metadata and reports bus access and skill link status. `hmux harness setup dsh` previews skill links and an optional standalone overlay for the stock headless profile. The overlay is skipped for a custom bundle configuration or an existing home or headless patch that defines a sandbox policy. After setup, preview a restore with `hmux harness setup NAME --revert` and confirm with `--apply`.

## State Hygiene (`hmux gc`)

Inbox push receipts and inbox-only `wait --peek` tokens live under `<busDir>/receipts/` and `<busDir>/commits/`. Commit a peeked cursor with `hmux commit --token TOKEN`. Task receipts, task wait tokens and watcher logs use the node-local state directory. Full GC prunes expired files across both directories and preserves mail, cursors, pending receipts, active locks, and live watches.

When `stateDir` and `busDir` are the same physical directory, old and new releases read the same inbox receipts. Shared receipt writers use the channel's POSIX lock protocol and honor the v0.4.2 receipt lock on that same file. Keep the receipts through the rollback window. The current release can also recover a matching retained event when an explicit request ID is retried on its original channel.

With a separate `busDir`, pre-0.6 writers consult node-local receipts and 0.6 writers consult bus receipts. Pause inbox writers and let in-flight pushes settle before changing releases. Reconcile outstanding request IDs against the retained events and receipts, including any pending or uncertain requests, before resuming with a single writer release. On rollback, an old writer can redeliver a 0.6 event if the old receipt directory lacks its successful receipt.

```bash
# Preview reclaimable files and bytes
hmux gc --dry-run --format text

# Prune expired bus records from a messaging sandbox
hmux gc --bus-only

# Remove completed receipts & finished watches older than 14 days
hmux gc --max-age-days 14 --format text

# Also trim old inbox events older than 7 days (high-watermark lastSeq is strictly preserved)
hmux gc --max-age-days 14 --trim-inbox-days 7 --format text
```
