# Codex queue and delivery checks

[简体中文](zh-CN/codex-queue.md)

These examples describe the v0.10 command contract. The standalone modules need the shared CLI, RPC, transport and receipt wiring before use.

## Send and check

```sh
hmux --node lab-a send --thread T --mode queue --request-id R --message-file -
hmux --node lab-a queue list --thread T --limit 20
hmux --node lab-a queue check --thread T --request-id R
```

Use the full thread ID on one node. Add `--provider` to assert ownership. For external writes provide `--external --as NAME` or an explicit `--sender`. The receiving node adds attribution once. The global node flag goes before the command.

Only `send --mode queue` enqueues. It can resume a cold thread and an idle thread can consume the message immediately. Followup still starts or steers. Queue mode excludes wait, reply-to, model, effort and both service tier options. An explicit consumer can anchor a send. Listing and checking never anchor, resume or start a turn.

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

The revision hashes ordered submission IDs, client IDs and input digests. A write rereads all pages, checks the revision and verifies the result afterwards. A scan is bounded to 50 pages of up to 100 entries. A native client can still change the queue between the check and the write. If `verified` is false, inspect the reported order and list again. A false `deleted` indicates the item was absent or changed. After a lost write response, inspect the queue and the edit receipt before deciding what to do.

Each remote operation needs its own advertised capability. An old hmux node is rejected. Only an older trusted native build with an explicit undispatched `thread/queue/add` method-not-found response can use the existing CLI fallback. Disabled queues, permission errors, malformed replies and timeouts never qualify. Legacy delivery exposes text in argv, has command-line length limits and lacks native correlation.

## Override one turn

```sh
hmux send --thread T --mode start --service-tier-for-turn fast --message "Review the diff"
hmux send --thread T --mode start --service-tier-for-turn default --message "Use standard speed"
```

Use explicit Codex start on an idle thread. Omit the option to inherit the persistent tier. A custom nonblank tier is passed through. Do not combine it with `--service-tier`, followup, steer or queue. The trusted connection must identify the verified 0.177.3 build. A request records `requestedServiceTierForTurn` without claiming an effective speed. A concurrent start can merge into an existing turn. Check delivery if the result is unconfirmed.

## Integration points

- Register `queue_cli.add_parser`, dispatch `queue_cli.run` and route only `queue_cli.OPS` to `handle_rpc`. Pass the envelope request ID, sender and external flag separately. Inject existing-endpoint Tasks for reads.
- Generate the send ID once before `Tasks.mutate`. Store `delivery.receipt_meta` as `deliveryMeta` with the first pending write. Preserve existing fingerprint bytes and protect uncertain receipts from collection. Invoke `codex_queue.add` inside the locked operation with the same ID, selected connection and optional legacy callback.
- Register `add_turn_tier_argument` only on send. Run `validate_send_options` on both sides and use `protected_send_op` after ping. Include explicit tier values in fingerprints. Store only `server_build(initialize, trusted=...)` on the actual RPC connection as `server_build`. Inside the operation check `require_turn_support` before resume, merge `turn_start_fields` only into turn/start and `turn_result_fields` into its receipt. Leave persistent settings and initial records untouched.

Protocol references for Codex 0.177.3 include the [native queue types](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/thread.rs) and [turn/start parameters](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/turn.rs).
