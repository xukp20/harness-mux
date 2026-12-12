# History search and exact Codex forks

**English** | [简体中文](zh-CN/history-search.md)

Use `search` for discovery. It leaves `find` and unique name resolution unchanged. Choose a specific node, harness and full ID before taking any action.

```bash
hmux --node all search "disconnect" --harness all --scope title --limit 20
hmux --node lab-a search "disconnect" --scope text --provider review
hmux --node lab-a search "disconnect" --occurrences T
```

## Read the coverage

The default scope is `title` and the default harness is Codex. Body searches require `--scope text`. Search ignores the mail scope. Use `--archived` for the Codex archive. Each hit carries a local routing alias (`routeNode`), the peer's identity (`reportedNode`), harness, session ID, provider, update time, match kind and coverage. For Codex, `sessionId` is the native thread ID.

| Coverage | What was searched |
|---|---|
| `indexedTitle` | Codex's title index on a connection known to support index-only reads. |
| `loadedTitle`, `initialTitle` | Metadata for loaded and newly created threads, including empty threads. Archive queries skip these supplements. |
| `nativeText` | Experimental Codex text search. Provider filtering happens after each page. A snippet alone gives no turn ID. |
| `occurrences` | Matches within one selected thread. Use `--occurrences T` (or `--scope text --thread T`) on a single node without provider or archive filters. |
| `retainedTitles`, `retainedEvents` | Local session titles or visible user and assistant events retained by hmux. A session contributes its first retained match. |

For occurrences, `turnCursor` anchors the matching turn. `snippetMatchRange` uses [Codex UTF-16 offsets](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/thread.rs) within the displayed snippet, with an inclusive start and exclusive end. For example, in `😀OK` the range for `OK` is 2–4. `textUnsupported` or `locationUnknown` indicates missing native methods. A failed endpoint has a separate warning.

For other harnesses, adjacent assistant chunks can match across event pages. Gaps break a match. `assistantOnly` indicates a scan without retained user input. Hidden reasoning, tool arguments, stderr, environment data and private host history stay outside the search. Purged ephemeral history cannot be recovered.

## Continue a bounded search

Inspect `partial`, `warnings`, `coverageByNode` and `nextCursorByNode`, even on empty results. Limits apply per node. Each source has a budget of 32 pages or requests and 4 MiB of serialized data per call. The default deadline is 10 seconds. `--limit` accepts 1–100, and `--timeout` accepts positive seconds through 120. Cross-node ordering by update time is approximate.

```bash
hmux --node lab-a search "disconnect" --harness all --scope title --limit 20 --cursor TOKEN
```

Use the token for one node with the same term, filters and limit. A changed session order can invalidate a retained-event position. Restart the search if coverage is incomplete and there is no usable continuation. A successful empty search exits zero. If every source fails, the command returns a nonzero status.

## Fork through a specific finished turn

```bash
hmux --node lab-a fork --thread T --last-turn U --request-id F --title "Continue from U"
```

Supply the **exact** native turn ID. The child includes U and omits later turns. Both threads must be on the same node. Optional `--provider` selects the destination provider. The source must be persistent and idle. The target must confirm both the boundary field and deferred goal continuation. Omitting `--last-turn` preserves the existing fork behavior.

The fork reply or child metadata must identify the source via `forkedFromId`, and the two must agree when both are present. If verification fails, inspect the parent and `childId`. After verification, a rejected rename gives `renameFailed` and a lost rename reply gives `renameUnknown`. Both retain `childId` and `boundaryVerified=true`. Incomplete verification or renaming sets `blocked=true` and prevents the first message even on replay.

A missing or mismatched remote receipt yields `delivery_unknown` (exit `7`, `retryable=false`). With `--message`, the reply must also confirm the corresponding `:send` request. Keep the original request ID and inspect the receipts before taking further action.

The parent stays usable. Files, settings and current goals do not rewind with history. A later explicit turn may resume an inherited goal. Other clients can still write during the checks, so coordinate writers when the boundary matters.
