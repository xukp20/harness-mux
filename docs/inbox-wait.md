# Online Wakeups & Unified `wait` (`hmux inbox` / `hmux wait`)

**English** | [简体中文](zh-CN/inbox-wait.md)

Single source of truth for receiver-armed `inbox` doorbells, single- and multi-target `wait` (Codex threads, non-Codex/ACP driver sessions, and inbox channels), consumer leases, semantic markers, and `wait` exit codes.

> Online wakeups come strictly from the receiver's own background `hmux wait` process. `hmux` never injects messages into Claude, Gemini/AGY, Pi, or DSH internal servers.

## Common Path: `inbox push` -> `wait --inbox` -> `ack`

```bash
# 1. Receiver arms a background listener (persists consumer cursor; single-owner lease)
hmux wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked --inbox-kind mail \
  --consumer agy-main --timeout 3600

# 2. Sender pushes a lightweight event (capped at 16 KiB; use --details-path for large reports)
hmux inbox push --as perf-data --channel lean-coord --kind milestone \
  --summary "Stage 2 complete" --details-path /abs/path/report.md --request-id ev-1

# 3. Audit channel history or advance consumer cursor manually (e.g. skip backlog)
hmux inbox list --channel lean-coord --consumer agy-main --unread-only --limit 20 --format text
hmux inbox ack --channel lean-coord --consumer agy-main --latest
```

- Pure inbox `wait` and `inbox push|list|ack` require **no Codex binary** and write strictly inside `busDir`.
- Ignored kinds (e.g. `progress` heartbeats when waiting with `--inbox-kind blocked`) are still persisted in `<busDir>/inboxes/<channel>.jsonl` for audit without waking the waiter.
- Creating a channel whose name closely resembles an existing channel emits a non-fatal `warning` without blocking cold start.
- Bridged blocking mail (`mail send --priority blocking --notify-inbox CHANNEL`) surfaces with `kind: "mail"` and `severity: "warning"` in `wait`.

## Advanced: Multi-Target Multiplexed `wait`

Combine multiple Codex threads, non-Codex/ACP driver sessions, and inbox channels in one background `wait` process:

```bash
# Anchor the consumer cursor BEFORE dispatching work to prevent send-to-wait races
hmux --external --as Antigravity send --thread THREAD_A --message "Start phase 1" \
  --consumer agy-main --request-id REQ_1

# Monitor Codex threads + driver sessions + inbox + semantic markers together
hmux --external wait \
  --thread THREAD_A --thread mac-local:THREAD_B \
  --session claude:SESS_1 --session mac-local:acp:SESS_2 \
  --inbox agy-coord --inbox-kind blocked --inbox-kind done --inbox-kind mail \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

Event-batch mode activates automatically whenever a non-Codex `--session`, more than one target, or any of `--inbox`, `--wake-on-marker`, `--consumer`, `--idle-timeout`, or `--no-advance` is used (only a single local Codex wait via `--thread`, `--name`, or `--session codex:<id>` without those flags uses single-thread exit codes `3`/`4`/`6`).

- **Unified event batch**: returns exit `0` with `status: "events"`, `worst` (`info` | `warning` | `error`), `events` (all ready events drained together), `threads` / `sessions` snapshots, and `cursor`. **Always inspect `worst` and each `event.kind`/`severity`** — unlike single-thread wait, an error/failed event in a multi-target batch still returns exit `0` so the coordinator processes the batch.
- **Semantic markers (`--wake-on-marker`)**: default `--marker-match line` matches the marker at line start outside Markdown code fences (legacy `::cpr:escalate` still works when both sides agree); `--marker-match substring` matches anywhere while deduplicating streaming deltas vs. completed messages. With markers configured, ordinary completions stay quiet, while `failed`, `interrupted`, `waitingForInput`, and sustained disconnect anomalies always wake.
- An ACP `session_turn_completed` with a `completionWarning` wakes even without a `--wake-on-marker` match. The batch still exits `0`. Inspect `severity: "warning"`, `stopReason` and `truncated` before deciding whether to follow up. Standalone `wait` returns JSON. For live answers alone, use [`watch --format quiet`](drivers.md).
- **Consumer leases, `--no-advance` & `--peek` / `commit`**: cursors live in `<busDir>/cursors/`. A duplicate `--consumer` lease exits `2`. Output is flushed to stdout before advancing the cursor; use `--no-advance` for read-only inspection or `--peek` + `hmux commit --token TOKEN` for two-phase commit.
- **Idle watchdog (`--idle-timeout SECONDS`)**: emits `thread_idle_timeout` if a watched thread stays continuously idle without starting a turn.
- **Doorbell modes (`--doorbell`)**: each inbox channel uses 3 files (`.jsonl`, `.meta.json`, `.lock`) plus `<busDir>/presence/`. `--doorbell auto` (default) prefers local `AF_UNIX` datagrams in `<busDir>/.sock/` on POSIX and falls back to file stat polling on Windows, network filesystems, or restricted sandboxes. Override with `--doorbell poll|dgram`, `HMUX_SOCKET_DIR`, `hmux config set --socket-dir DIR`, or `hmux config set --doorbell-mode poll`.

## Canonical `wait` Exit Codes

| Exit | Single Local Codex Thread `wait` (`--thread`, `--name`, or `--session codex:<id>`, no multi-target flags) | Non-Codex Driver Session (`--session`), Multi-Target, `--inbox`, `--consumer`, or Marker Mode |
| --- | --- | --- |
| `0` | Completed or idle (also normal success for other commands) | Events delivered — **always check `worst` and `events[*].severity`** (a failed driver turn returns exit `0` with `worst: "error"` / `session_turn_failed`; an interrupted turn returns exit `0` with `worst: "warning"` / `session_turn_interrupted`) |
| `1` | Runtime, transport, or native RPC error | Runtime, transport, or native RPC error |
| `2` | Invalid CLI usage or bad arguments | Invalid CLI usage or duplicate `--consumer` lease conflict |
| `3` | Target Codex turn failed | *(surfaced inside `events` with exit `0`)* |
| `4` | Target Codex turn interrupted | *(surfaced inside `events` with exit `0`)* |
| `5` | Wait timed out (not proof that the remote turn stopped) | Wait timed out |
| `6` | Waiting for input / unanswered native request | *(surfaced inside `events` with exit `0`)* |
| `7` | Ambiguous receipt state (`delivery_unknown`) | Ambiguous receipt state (`delivery_unknown`) |
| `130` | Client interrupted (`Ctrl+C`; remote turn may still be running) | Client interrupted (`Ctrl+C`) |

> For human/UI live progress viewing without leases or cursor mutation, use read-only `hmux watch` (see [drivers.md](drivers.md)). For `gc` cleanup of expired receipts and peek tokens, see [ops-and-config.md](ops-and-config.md).
