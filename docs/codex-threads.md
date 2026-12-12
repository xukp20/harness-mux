# Codex Layer 1 Threads Reference

**English** | [简体中文](zh-CN/codex-threads.md)

Layer 1 operations for inspecting, creating, forking, sending to, replying between, and interrupting local or remote Codex App Server threads across official and third-party providers.

Global options precede the command (`hmux [--home PATH] [--state-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND`). Provider IDs and credentials come strictly from native Codex configuration/environment — never place secrets in arguments or messages.

## Inspect & Connect

```bash
hmux doctor --format text
hmux server status --provider PROVIDER_ID
hmux list --name "part of a title" --limit 10 --format text
hmux find --name "Exact or unique title" --provider PROVIDER_ID
hmux list --archived
hmux models --format text
hmux --node B models --provider PROVIDER_ID --format text
hmux status --thread THREAD_ID --format text
hmux read --thread THREAD_ID --limit 3 --format text
hmux read --thread THREAD_ID --last --format quiet
```

- `list`, `find`, `read`, and `wait` never start inference. Titles resolve by exact match first, then unique case-insensitive substring; ambiguity returns candidates without delivery. Prefer resolved thread IDs for writes (or `--thread last` / unique short prefix).
- Existing threads route through their recorded `modelProvider` (and to the specific App vs. managed instance that currently loads the thread). An explicit conflicting `--provider` fails fast before delivery.
- Non-default providers have at most one tool-managed service per local provider ID:
  ```bash
  hmux server ensure --provider PROVIDER_ID --request-id ENSURE_REQ
  hmux server stop --provider PROVIDER_ID --request-id STOP_REQ
  ```
- `server stop` checks recorded PID, start time, exact `--listen` args, and active `inProgress` turns; it **never** stops an external Codex App.

### Model catalog and recent turns

`models` uses `model/list` to read visible models from one reachable App Server without starting a server or inference. Omit `--provider` for the endpoint’s default catalog. An explicit provider describes the request. Older servers may return no evidence that they applied the filter. An empty catalog still permits custom models. Text shows the default model, service tiers and reasoning efforts. `[]` means an empty array, `-` means null and `?` means missing.

`list --limit N` selects the N most recently updated matching threads. It can stop paging early, though ties, sparse matches or changes to loaded threads may require more pages. `read --limit N` returns the latest N turns in chronological order, including work in progress. Use `0` for metadata alone or omit the limit for full history. `--last` means `--limit 1` and excludes `--limit` and `--cursor`. `--last --format quiet` prints a final answer only when the thread is inactive and the latest turn is `completed`. It stays silent while a new turn is starting, even if only the previous turn is visible. Limited reads exit `2` if the server lacks turn pagination. Choose explicitly whether to read the full history.

| `status` field | Meaning |
| --- | --- |
| `threadStatus` | Native thread state. Text shows `idle`, `notLoaded`, `systemError` or `active`. `active[approval,input]` means both approval and user input are pending. |
| `turnStatus` / `status` | Latest turn state. With no turns, `turnStatus` is null and the legacy `status` field is `idle`. A completed turn can coexist with an active or errored thread. |
| `latestTurnId` / `lastTurnId` | Both refer to the latest turn. `turnCount` counts all turns. |
| `activeTurnId` | Set only for an identified `inProgress` turn. |

List JSON preserves raw `status`. Target `thread.id` because related threads may share a native `sessionId`.

### Default Provider Mode (`defaultProviderMode`)

- **`managed` (default)**: connects to `app-server-control.sock` whenever reachable; otherwise automatically hosts an isolated managed default server (enabling Windows Codex Desktop `stdio://` and headless servers). Legacy value `auto` normalizes to `managed` in `v0.x`.
- **`app-only`**: strictly requires an external App control socket and fails if unreachable.

```bash
hmux config set --default-provider-mode app-only
hmux config unset --default-provider-mode
```

For Windows byte-proxy transport, Win32 ACLs, and Codex Desktop coexistence, see [windows.md](windows.md).

## Create, Fork & Resume

```bash
hmux create --provider PROVIDER_ID --title "Review" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --auto-compact-token-limit 80000 \
  --request-id CREATE_REQ
hmux fork --thread SOURCE_THREAD --provider TARGET_PROVIDER_ID --title "Experiment" --request-id FORK_REQ
hmux resume --session codex:THREAD_ID --service-tier fast --effort persistent --request-id RESUME_REQ
```

- `create` and `fork` without `--message` create a thread without starting a turn; add `--message "..." --wait` to execute immediately.
- Full access and no approvals are fixed task settings. Unknown native server-to-client requests are never auto-approved and must be reported as waiting.
- Codex `create`, `fork` and `send` reject `--permission-mode` with exit `2` before connecting or writing receipts. If you need a restriction, do not drop the flag and retry.
- Custom context limits (and pre-first-turn model/effort) are persisted separately so cold resumes preserve them; changing a loaded thread's context window or provider requires `fork`. Native subagents inherit their parent's provider.
- Codex `create`, `fork`, `resume` and idle `send` accept `--service-tier` without editing `config.toml`. Use `fast` (reported as `priority`) for priority service or `default` for standard speed even when configured for fast service. Other values include `priority`, `ultrafast` and `flex`, subject to model support. Remote overrides require harness-mux v0.9.1+.
- Omit the tier to leave it unchanged on resume or send. A plain fork uses the target's new-thread default, independent of the parent's tier.
- `resume` updates model, effort and tier on loaded threads, including those open in Desktop. Codex 0.177.3+ waits for changes to take effect, while earlier versions such as 0.167.x queue them asynchronously, so an immediate snapshot may lag. If an empty thread has no readable snapshot, `settingsUpdated: true` confirms acceptance and the tier is omitted. `--effort` accepts `persistent` and non-empty model-specific values.
- `resume --message` rejects model, effort or tier changes before applying them if a turn is active.

## Send, Interrupt & Single-Thread `wait`

```bash
hmux send --thread THREAD_ID --message "Follow-up brief" --mode followup --request-id SEND_REQ
git diff | hmux send --thread THREAD_ID --message-file - --message "Check edge cases" --mode start --wait --format quiet --request-id SEND_REQ_2
hmux wait --thread THREAD_ID --turn TURN_ID --timeout 3600
hmux interrupt --thread THREAD_ID --turn TURN_ID --request-id INT_REQ
```

`send` / `create` / `fork` / `resume` accept `--message`, `--message-file <path|->`, or both concatenated with a blank line. Codex threads explicitly reject `read --cursor` / `watch --cursor`.

| `--mode` | Behavior |
| --- | --- |
| `followup` (default) | Steer an active turn, or start a new turn when idle. |
| `start` | Start only when idle; refuse an active turn. |
| `steer` | Requires an active turn. Model, effort and tier overrides are rejected, including during active `followup`. |
| `queue` | Queues input without a `turnId`. Rejects `--wait`, `--reply-to` and model, effort or tier overrides. |

- Inspect both exit code and returned `delivery` / `turnId` / `status`: acceptance does not prove inference completed, and a finite `--timeout` does not stop a running turn. Retain `--request-id` and read thread/receipt state before retrying.
- For multi-target `wait` (combining threads, sessions, inboxes, `--consumer`, `--wake-on-marker`) and the canonical exit-code table (`0`–`7`, `130`), see [inbox-wait.md](inbox-wait.md).

## Archive, restore and compact a single thread

```bash
hmux --external --sender alice --node B archive --thread THREAD_ID --request-id arch-001
hmux --node B list --archived --provider P --format text
hmux --external --sender alice --node B unarchive --session codex:THREAD_ID --request-id restore-001
hmux --node B list --provider P --format text
```

- `archive` and `compact` search the regular catalog. `unarchive` searches only the archive. Prefer full thread IDs. `--name` requires one exact, case-sensitive match in the selected catalog. Duplicate names exit `2`. If metadata is missing, use a full `--thread` ID. Unique ID prefixes and `last` require a complete catalog. An explicit `--provider` must match. Archive and compaction reject active or errored threads. Neither starts a server or resumes a thread.
- Use a separate `--request-id` for each operation. Verify `actor`, `external` and `threadId` in the target node’s receipt. Replaying a successful request with the same ID, target, provider, operation and attribution returns `reusedReceipt: true` without repeating the action. If SSH delivery is unknown (exit `7`), check the thread and receipt first. Resolve conflicting, pending, failed or uncertain receipts before considering a new request.

**Compaction may call a model and incur charges.** The thread must be loaded and idle. Review settings and explicitly `resume` a cold thread first. Record existing turn and compaction item IDs before starting.

```bash
hmux --node B status --thread THREAD_ID --format text
hmux --node B read --thread THREAD_ID --last
hmux --external --sender alice --node B compact --thread THREAD_ID --request-id compact-001
hmux --node B read --thread THREAD_ID --limit 3
```

Exit `0` and `accepted: true, completion: "unknown"` confirm acceptance only. There is no `--wait` or returned turn ID to track. Look for a new `contextCompaction` item and check its turn’s terminal state. Widen the read window if needed. An old item, idle state or receipt replay cannot establish completion. If concurrent operations make attribution unclear, leave completion unverified.

## Reply Delivery (`--reply-to` & `reply`)

```bash
hmux send --thread WORK_THREAD --message "Task brief" --reply-to DEST_THREAD --request-id WORK_REQ
hmux reply --thread DEST_THREAD --source WORK_THREAD --turn SOURCE_TURN --wait --request-id REPLY_REQ
```

- `--reply-to` spawns a single-use watcher that delivers the terminal result to `DEST_THREAD` via `followup` (steering if active, starting if idle) and verifies readback.
- `reply --wait` waits for the **source** turn to reach a terminal state, not destination inference. Inspect `sourceStatus`, `replyVerified`, and `newTurnStarted` separately (`newTurnStarted: false` on a verified steer).
- Use only when the human authorized messaging `DEST_THREAD`.

## External Agents (`--external`)

```bash
hmux --external find --name "Task title"
hmux --external --as Claude send --thread THREAD_ID --message-file /abs/brief.txt --wait --request-id EXT_REQ
```

- External **reads** require no identity flag; external **writes** require explicit global `--as <NAME>` or `--sender <NAME>` (`HMUX_AGENT` alone does not satisfy `--external`).
- Identity labels record provenance only and grant no authorization.
