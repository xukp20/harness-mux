# Local Multi-Agent Messaging (`mail`, `inbox`, `wait`, `gc`)

Layer 2 of `codex-provider-runtime` is a symmetric, file-backed collaboration bus that requires **no Codex binary** and works identically for Codex, Claude Code, Gemini/AGY, or plain shell scripts.

It provides two orthogonal primitives:

| Primitive | Delivery Model | Interrupts Receiver? | Best For |
| --- | --- | --- | --- |
| **`cpr mail`** | Pull-only persistent scoped mailbox | Never (0 interruption) | Handoffs, requests, decisions, broadcast announcements, per-reader ack receipts |
| **`cpr inbox` + `wait --inbox`** | Receiver-armed `AF_UNIX` doorbell stream | Only when receiver arms `wait` | Real-time blockers, escalations, milestones, urgent pointers to mail |

> **Safety boundary**: Neither primitive ever pushes or injects messages into AGY/Gemini or Claude internal servers. Online wakeups occur solely when the receiver itself runs a background `wait --inbox` process.

## Symmetric Identity & Scope

- **Identity**: pass `--as NAME` (globally or after `mail`/`inbox push`), or set `CPR_AGENT=NAME`. `--sender NAME` remains a backward-compatible alias. Precedence is `--as` > `--sender` > `CPR_AGENT`; conflicting explicit flags exit `2`.
- **Scope**: isolate each project's mailbox with `--scope PROJECT` (or `CPR_SCOPE=PROJECT`, default `default`).
- **State directory**: defaults to `$CODEX_HOME/provider-runtime`, overridable per command (`--state-dir PATH`), per environment (`CPR_STATE_DIR`), or persistently across all local agents via neutral user config (`~/.config/cpr/config.json`, or `%APPDATA%\cpr\config.json` on Windows; override path with `CPR_CONFIG_FILE`):
  ```bash
  # Inspect active state directory and source (read-only)
  cpr config show --format text

  # Persist a clean custom state directory shared by Codex, Claude, and Gemini
  cpr config set --state-dir ~/.local/share/agent-bus

  # Revert to default ($CODEX_HOME/provider-runtime)
  cpr config unset --state-dir
  ```
  Precedence: `--state-dir` > `CPR_STATE_DIR` > explicit `--home` > user config `stateDir` > default `$CODEX_HOME/provider-runtime`.

## Offline Pull-Only Mail (`cpr mail`)

Every scope uses a **single-table** directory (`<state_dir>/mail/<scope>/`) containing at most **4 fixed files** regardless of message count or participant count:

- `messages.jsonl`: append-only canonical letters (`id: "m-<seq>"`, global monotonic `seq`, `to: [...]` or `["*"]` for broadcast)
- `acks.jsonl`: append-only per-reader acknowledgements (`id`, `seq`, `reader`, `ts`, optional `note`)
- `readers.json`: known participant identities in this scope (populated automatically on `send`, `check`, `list`, or `ack`)
- `.lock`: scope-wide `FileLock` serializing writes and idempotency checks

Unread vs. archived state is derived per reader from `messages.jsonl` + `acks.jsonl`; no files are moved on acknowledgement.

### Send Mail

```bash
# Direct or multi-recipient delivery (pass --new the first time a recipient appears in this scope)
cpr mail send --as perf-data --scope lean \
  --to main --to algo-core --new \
  --priority normal \
  --subject "Perf Model V1 frozen" \
  --body "Frozen at commit abc123. See attached report." \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# Snapshot body from a Markdown file (contents are copied into the record; later edits do not mutate history)
cpr mail send --as perf-data --scope lean --to main --subject "Bench summary" --body-file /abs/path/summary.md

# Broadcast to all participants in this scope
cpr mail send --as main --scope lean --broadcast --subject "Infra V2 cutover live" --body "Switch to SDK v2."

# Reply (defaults to replying only to the original sender and auto-fills "Re: <subject>")
cpr mail send --as algo-core --scope lean --in-reply-to m-1 --body "Acknowledged, integrating now."

# Reply-all on a multi-recipient thread
cpr mail send --as perf-data --scope lean --in-reply-to m-3 --reply-all --body "Everyone is unblocked."

# Optional bridge to online doorbell: fsyncs mail first, then pushes a pointer-only event to inbox
cpr mail send --as perf-data --scope lean --to main --priority blocking \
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
cpr mail check --as perf-data --scope lean --format text

# List unread, archived, or all mail addressed to you (ordered strictly by seq)
cpr mail list --as perf-data --scope lean --unread --format text
cpr mail list --as perf-data --scope lean --archived --limit 20
cpr mail list --as perf-data --scope lean --all --priority blocking

# Read full letter + all ack receipts + replies (100% read-only; never marks acked)
cpr mail read --id m-1 --scope lean --format md

# Acknowledge a single letter (must be a recipient or broadcast; others exit 2)
cpr mail ack --as perf-data --scope lean --id m-1 --note "Integrated in stage 2"

# Race-free bulk catch-up up to a reviewed sequence number (never swallows newer arrivals)
cpr mail ack --as perf-data --scope lean --through 14 --broadcast-only
```

> **Broadcast retention**: New readers checking a scope for the first time see existing broadcasts as unread so they never silently miss prior announcements. To clear older broadcasts explicitly, pass `--through SEQ --broadcast-only`.

## Online Wake Channels (`cpr inbox` + `wait --inbox`)

Each channel is stored under `<bus_dir>/inboxes/` as 3 fixed files (`.jsonl`, `.meta.json`, `.lock`), paired with transient `AF_UNIX` `SOCK_DGRAM` doorbells in `/tmp/cpr-b<hash>/` (with automatic stat-polling fallback on Windows).

```bash
# Arm a zero-polling background listener (single-owner consumer lease; duplicate waiter exits 2)
cpr wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked --inbox-kind mail \
  --consumer agy-main --timeout 3600

# Push a lightweight event (capped at 16 KiB; use --details-path for large reports)
cpr inbox push --as perf-data --channel lean-coord --kind milestone \
  --summary "Stage 2 complete" --details-path /abs/path/report.md --request-id ev-1

# Audit channel history or unread events
cpr inbox list --channel lean-coord --consumer agy-main --unread-only --format text

# Advance consumer cursor manually
cpr inbox ack --channel lean-coord --consumer agy-main --latest
```

- Creating a new channel whose name closely resembles an existing channel emits a non-fatal `warning` naming the similar channel(s) without blocking cold start.
- Bridged blocking mail (`kind="mail"`, `priority="blocking"`) surfaces with `severity: "warning"` in `wait`.

## State Hygiene (`cpr gc`)

Long-running usage accumulates completed Layer 1 mutation receipts (`receipts/`) and finished `--reply-to` watcher logs (`watches/`). `cpr gc` prunes expired files safely without touching `mail/`, `cursors/`, `initial/`, `contexts/`, pending receipts, held locks, or live watcher PIDs:

```bash
# Preview reclaimable files and bytes
cpr gc --dry-run --format text

# Remove completed receipts & finished watches older than 14 days
cpr gc --max-age-days 14 --format text

# Also trim old inbox events older than 7 days (high-watermark lastSeq is strictly preserved)
cpr gc --max-age-days 14 --trim-inbox-days 7 --format text
```
