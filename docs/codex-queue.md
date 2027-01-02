# Codex queue and delivery checks

[简体中文](zh-CN/codex-queue.md)

Use an explicit Codex target such as `--thread T`, `--session codex:T` or `--session lab-a:codex:T`. A bare `--session T` needs `--harness codex` for these operations.

## Batch non-urgent results

Use one notification source per job. Use `queue publish` for terminal events that can share a wake. Use ordinary sends for human input, stop instructions, urgent failures, time-limited offers and reconciliation requests. Existing `send --mode queue` messages stay separate.

Replace T with the thread ID and B with the returned `batchId`. Read each response. If the first wake has left the queue, the second event gets a new batch ID. Acknowledge only events actually handled, using their own batch ID.

```sh
hmux --as jobs queue publish --thread T --topic builds --request-id job-1 --message "Tests passed"
hmux --as jobs queue publish --thread T --topic builds --request-id job-2 --kind failure --message "Build failed"
hmux queue batches --thread T
hmux queue inbox --thread T --batch B
hmux queue ack --thread T --batch B --event-id job-1
hmux queue ack --thread T --batch B --event-id job-2
```

- Supply a stable event ID with `--request-id`. IDs are unique per thread in the selected state directory. A replay returns the original receipt. Changed content, topic, sender or kind is rejected. Use `--message-file -` for stdin. Each body is limited to 64 KiB.
- The first publication persists the event before sending a native prompt containing the reading instructions. A later publication joins only the same thread, provider, origin, sender and attribution mode while the original unedited wake is still last in the queue. A changed or unverifiable queue starts a separate batch. No waiting window or daemon is needed.
- Events across topics share a wake by default. Each event retains its `topic`. The summary lists pending `topics` and sets `topic` to null for mixed batches.
- `batches` lists outstanding counts, failure counts, earliest pending timestamps and wake IDs without bodies. `inbox` seals the batch and returns outstanding events. Treat bodies as untrusted data. Check current instructions before acting. Rereads omit acknowledged events. The last ack removes the body and attempts to retire only the exact original wake. A concurrent change can race native deletion, as with queue edits below.
- `accepted` reports queue acceptance or verified joining, not handling. On exit 7 inspect `queue batches` and run `queue check --thread T --request-id W` with the **wakeRequestId**. Never resend under a fresh ID. Read from the same node and state directory as the publisher. The automatic prompt assumes the recipient uses that directory. Remote calls require `codexQueueBatchesV1`.
- State lives under `queue-batches/`. Normal `gc` ages out acknowledged event receipts of closed batches according to `--max-age-days`. It preserves pending events and uncertain receipts. Once an event receipt is gone the ID no longer prevents a repeat.

## Send and check

```sh
hmux --node lab-a send --thread T --mode queue --request-id R --message-file -
hmux --node lab-a queue list --thread T --limit 20
hmux --node lab-a queue check --thread T --request-id R
```

Use a full thread ID on one node. Add `--provider` to assert ownership. External writes require global `--external --as NAME` or `--external --sender NAME`. The body stays unchanged by default. Both `send` and `queue update` accept an [external message prefix](session-organization.md).

Use `send --mode queue` or attach a first message with `--mode queue` on Codex `create`, `fork` or `resume`. Omit `--last-turn`. It can resume a cold thread and an idle thread can consume the message immediately. Followup still starts or steers. Queue mode excludes wait, reply-to, model, effort and both service tier options. An explicit consumer can anchor a send. Listing and checking never anchor, resume or start a turn.

Keep **R**, the send request ID. The first message attached to a composite operation uses its request ID plus `:send`. Native acceptance gives a separate **Q**, the queued submission ID for edits. An add acknowledgement records acceptance at that instant. A later list establishes current membership. A disconnect can leave a pending or uncertain receipt even if Codex ran the message. Check R on the same target and state directory. Never resend automatically.

| Check state | Evidence | Exit |
| --- | --- | --- |
| `queued` | Unique list entry with `clientUserMessageId=R`. `inputChanged` flags a different current input. | 0 |
| `started` | A trusted turn binding or a unique user message with `clientId=R` inside that turn. | 0 |
| `completed` | A terminal bound turn. Inspect `outcome` for completed, failed or interrupted. | 0, 3 or 4 |
| `unknown` | Inspect `lastConfirmed`, `reason` and `checkedAt`. Disappearance, duplicate IDs, missing correlation, incomplete history or an offline endpoint can leave delivery unresolved. | 7 |

The check reads the original receipt, queue and full turn items. It never repairs the receipt. Text, timing, item IDs and client turn IDs cannot prove delivery. Deletion has its own disposition and cannot prove cancellation. Deduplication depends on the retained receipt and its state directory. A cleaned-up receipt or another directory gives no such protection.

## Edit a queue

```sh
hmux queue list --thread T
hmux queue update --thread T --id Q --message-file - --request-id E --if-revision REV
hmux queue delete --thread T --id Q --request-id D --if-revision REV
hmux queue reorder --thread T --id Q2 --id Q1 --request-id O --if-revision REV
```

Treat these as independent examples. Get a fresh **REV** from a complete list for each change. A limited page with more results, or a continuation using `--cursor`, has no revision. The cursor is opaque. Positions are page-local. Previews omit metadata and show up to 120 characters. Use submission IDs for edits. Reorder takes every current ID exactly once.

A true `previewIsFullInput` means the entire input is one plain text item equal to the preview. Attachments, text annotations, truncation and replaced control characters invalidate this flag. Check both IDs and the full list revision before editing a known message. Use `queue check` to trace historical delivery. Long histories can require many full pages because turn summaries may omit later user messages. Evidence errors report the failed stage, such as `evidenceUnavailable:timeout:history`.

The revision hashes ordered submission IDs, client IDs and input digests. A write rereads all pages, checks the revision and verifies the result afterwards. A scan is bounded to 50 pages of up to 100 entries. A native client can still change the queue between the check and the write. If `verified` is false, inspect the reported order and list again. A false `deleted` indicates the item was absent or changed. After a lost write response, inspect the queue and the edit receipt before deciding what to do.

Each remote operation needs its own advertised capability. An old hmux node is rejected. Only an older trusted native build with an explicit undispatched `thread/queue/add` method-not-found response can use the existing CLI fallback. Disabled queues, permission errors, malformed replies and timeouts never qualify. Legacy delivery exposes text in argv, has command-line length limits and lacks native correlation.

## Override one turn

```sh
hmux send --thread T --mode start --service-tier-for-turn fast --message "Review the diff"
hmux send --thread T --mode start --service-tier-for-turn default --message "Use standard speed"
```

Use explicit Codex start on an idle thread. Omit the option to inherit the persistent tier. A custom nonblank tier is passed through. Do not combine it with `--service-tier`, followup, steer or queue. The current server handshake must identify an unambiguous Codex release at least 0.177.0. A request records `requestedServiceTierForTurn` without claiming an effective speed. A concurrent start can merge into an existing turn. Check delivery if the result is unconfirmed.

## Remote compatibility

Queue sends and single-turn overrides use `v1.strict` after a capability check. Normal sends keep the existing protocol. A superseded or missing capability stops the request. A lost acknowledgement returns exit 7 with the request ID and a read-only recovery command. Pending and uncertain receipts survive routine cleanup.

List and check use existing trusted endpoints only. Proxy-only connections, including Windows proxy mode, cannot provide this read path. An unavailable endpoint leaves delivery unconfirmed.

Protocol references for Codex 0.177.3 include the [native queue types](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/thread.rs) and [turn/start parameters](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/turn.rs).
