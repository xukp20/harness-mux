# Offline Pull-Only Mail (`hmux mail`)

**English** | [简体中文](zh-CN/mail.md)

`hmux mail` provides zero-interruption, persistent, scoped peer messaging across Codex, Claude Code, Gemini/AGY, Pi, DSH, and shell scripts. It requires **no Codex binary** and writes strictly inside `busDir`.

## Identity, Scope & Storage

- **Identity**: pass `--as NAME` (or set `HMUX_AGENT=NAME`; `--sender` is a compatible alias; precedence `--as` > `--sender` > `HMUX_AGENT` > `CPR_AGENT`; conflicting explicit flags exit `2`).
- **Scope**: isolate projects with `--scope PROJECT` (or `HMUX_SCOPE=PROJECT`, default `default`). Check the `scope` and `storePath` echoed by `mail check` / `mail list` to avoid mismatched environments.
- **Single-table layout** (`<busDir>/mail/<scope>/`, at most 4 fixed files regardless of message or participant count):
  - `messages.jsonl`: append-only canonical letters (`id: "m-<seq>"`, global monotonic `seq`, `to: [...]` or `["*"]` for broadcast)
  - `acks.jsonl`: append-only per-reader acknowledgements (`id`, `seq`, `reader`, `ts`, optional `note`)
  - `readers.json`: known participant identities (registered automatically on `send`, `check`, `list`, or `ack`)
  - `.lock`: scope-wide `FileLock` serializing writes and idempotency checks

Unread vs. archived state is derived per reader from `messages.jsonl` + `acks.jsonl`; no files are moved on acknowledgement.

## Send Mail

```bash
# Direct or multi-recipient delivery (pass --new the first time a recipient appears in this scope)
hmux mail send --as perf-data --scope lean \
  --to main --to algo-core --new \
  --priority normal \
  --subject "Perf Model V1 frozen" \
  --body "Frozen at commit abc123. See attached report." \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# Snapshot body from a Markdown file or stdin (`-`); later file edits do not mutate mail history
hmux mail send --as perf-data --scope lean --to main --subject "Bench summary" --body-file /abs/path/summary.md
cat summary.md | hmux mail send --as perf-data --scope lean --to main --subject "Bench summary" --body-file -

# Broadcast to all participants in this scope
hmux mail send --as main --scope lean --broadcast --subject "Infra V2 live" --body "Switch to SDK v2."

# Reply (defaults to original sender and auto-fills "Re: <subject>"; add --reply-all for multi-recipient threads)
hmux mail send --as algo-core --scope lean --in-reply-to m-1 --body "Acknowledged, integrating now."
hmux mail send --as perf-data --scope lean --in-reply-to m-3 --reply-all --body "Everyone is unblocked."

# Optional bridge to online doorbell: fsyncs mail first, then pushes a pointer-only event to inbox
hmux mail send --as perf-data --scope lean --to main --priority blocking \
  --subject "Need schema ruling" --body "Blocked on field X." \
  --notify-inbox lean-coord --request-id ruling-1
```

Key guarantees:

- **Typo protection**: unseen `--to` recipients exit `2` with Levenshtein suggestions unless `--new` is passed.
- **Idempotency**: `(from, --request-id)` is checked atomically under the scope lock. Exact retries return `deduplicated: true` without re-ringing `--notify-inbox`; reusing a request ID with a different payload exits `2`.
- **Bridge safety**: `--notify-inbox` runs strictly after the letter is flushed and `fsync`ed; only a lightweight pointer (`mailId`, `seq`, `scope`, `from`, `to`, `priority`, `subject`) is pushed, and doorbell failure returns a `warning` without failing `mail send`.
- **Size guardrail**: `body` is capped at **64 KiB** (total record **80 KiB**). Store large reports or logs in workspace files and reference them with repeatable `--ref`.

### Replies across nodes

Assume A and B have separate buses. Alice sends from A and Bob replies on B. Substitute the actual message IDs for `m-1` and `m-2`.

```bash
# A
hmux --node B mail send --as alice --scope demo --to bob --new --subject Review --body Ready --request-id review-1
# B
hmux --node local mail send --as bob --scope demo --in-reply-to m-1 --body Received --request-id reply-1
# A
hmux --node B mail check --scope demo --as alice@A
hmux --node B mail read --scope demo --id m-2 --format md
hmux --node B mail ack --scope demo --as alice@A --id m-2
```

Use `replyAddress`, `replyNode` and `checkCommand` from `mail send` with the original config, bus path and `scope`. A routing alias may differ from a node’s reported ID. `check/list/ack` echo `mailNode` and `effectiveReader`. Identity must match exactly. `alice` cannot check or acknowledge replies addressed to `alice@A`. For direct delivery on a local or shared `busDir`, use the returned `--node local` and original sender (such as `alice`).

## Check, List, Read & Ack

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

> **Broadcast retention**: New readers checking a scope for the first time see existing broadcasts as unread so they never miss prior announcements. Clear older broadcasts explicitly with `--through SEQ --broadcast-only`.

For real-time receiver-armed wakeups (`inbox` + `wait --inbox`), see [inbox-wait.md](inbox-wait.md). For `busDir` configuration and `gc --bus-only`, see [ops-and-config.md](ops-and-config.md).
