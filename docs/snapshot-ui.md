# Read-only snapshots and terminal UI

These examples describe the v0.10 commands after CLI and RPC registration. The
observation modules also work directly with a local fixture.

```sh
hmux snapshot --state active --format text
hmux --node all snapshot --harness all --limit 30 --format jsonl
hmux ui
hmux ui --state all
hmux --node lab-a ui --session codex:t-123
hmux --node all snapshot --events --format jsonl
```

## Choosing a view

`snapshot` defaults to local JSON. `ui` defaults to local plus configured nodes.
An explicit global `--node` overrides `HMUX_NODE`. Use `--node local` to force
the local view. Both accept `--harness`, `--provider`, a per-node `--limit`
of 1–200 (default 50) and a positive finite `--timeout` in seconds (default 4).
Non-interactive terminals print one table. JSON waits for all results. JSONL
first prints pending frames, then one result per route in completion order.
A successful empty source clears its rows. A failed source retains prior rows
and reports their age. Check `partial`, `warnings` and `failedSources` before
interpreting missing rows. An entirely unavailable query exits nonzero.

Both commands accept `--state all|loaded|active`. Interactive `ui` defaults to
`loaded`, which hides sessions whose native or turn status is `notLoaded`.
`active` shows running sessions and those waiting for approval or input.
`snapshot` and non-interactive `ui` default to `all`. Filtering applies after
each node's limit. The event stream accepts only `--state all` or no state option.

The UI keeps selection by full `routeNode:harness:sessionId`. Use
`--session last`, a unique ID prefix, a qualified address or `--name` with
an exact title to select within the first visible page. Ties fail. Cross-node
ordering by update time is approximate. Snapshots include full identifiers and
a deterministic title digest for matching. Treat them as private metadata.
Short or predictable titles can be guessed from the digest.

If `--session` or `--name` selects a `notLoaded` session, interactive `ui` opens
in `all` unless you supplied `--state`. The filter bar counts hidden sessions.
Changing filters uses only the cached page and makes no extra RPCs.

| Key | Action |
| --- | --- |
| ↑ / ↓ or k / j | Move and close the old observation |
| PgUp / PgDn or Ctrl+u / Ctrl+d | Move by a page |
| Home / End or g / G | Jump to the first or last session |
| f | Cycle through `loaded`, `active` and `all` |
| h / n | Cycle through cached harnesses / configured routes and back to all |
| / | Filter as you type by address (including node and harness), provider or displayed status, ignoring case |
| Backspace / Enter / Esc while typing | Delete a character / keep the filter / clear the keyword |
| x | Restore the startup state option or default and clear the other filters |
| Enter / Esc | Expand the selection / collapse it |
| c | Copy the full address through a local clipboard utility or display it |
| o | Show the native ID and an ordinary read command for manual use |
| q / Ctrl+C | Close the observer / exit with status 130 |

Only the expanded row polls for visible assistant text. The UI removes control
sequences, limits text and shows gaps. A terminal turn status confirms completion.
A live PID, idle thread or disconnected observer does not establish completion.
Handle approval and user input in the original client. Closing the panel leaves
the underlying turn running.

## Data and trust boundaries

* Observation never starts or repairs a service, updates ACLs or session records,
  probes business locks, registers a mail reader, refreshes presence, acknowledges
  messages or moves a wait cursor. Mail and inbox show names only. No unread
  counts are inferred. The combined view deduplicates explicitly shared buses.
  JSONL keeps self-contained node frames.
* Only existing private Unix sockets are considered. Managed records must match
  their path, process and provider. Windows and forced proxy mode show local
  metadata with Codex unavailable. The indexed list requires a recognized
  server handshake at version 0.177.0 or later and `useStateDbOnly`. Conflicting
  Codex version tokens disable index reads. Unknown builds can still expose loaded
  metadata. Ownership is checked across providers before filtering or paging.
  A thread loaded on multiple endpoints is excluded with `doubleLoaded`.
  Connections can affect server telemetry, operating-system access times and
  logs. SSH uses strict host keys without updates, forwarding or control sockets.
  Observation checks the effective route with `ssh -G`. If it requires
  `ProxyJump` or `ProxyCommand`, the observer reports `proxyUnsupported` because
  it cannot enforce these settings on a child connection. Ordinary RPC is unchanged.
  Only configure peers with a known safe ping. Missing capabilities stop at ping.
* Up to six nodes refresh concurrently, normally every five seconds. Failed
  probes back off with jitter up to a minute. Age uses local monotonic time.
  Clock offset compares the sample with the local wall-clock midpoint, with at
  least half the round-trip time as uncertainty. A local clock jump invalidates it.
* `snapshot.get` reads one node. Its optional cursor continues the native
  index. `snapshot.tail` needs a full ID and one harness. It returns events,
  gaps, mode, observation time and a disposable `nextPosition`. Use that only
  as the next tail position for the same target. A native page cursor and a
  consumer cursor have separate meanings. Initial overlay reads use at most
  256 KiB across four recent segments. Codex starts with one recent page and
  bounds catch-up to three. Missing history cannot be reconstructed by the UI.

## Changes only

`--events --format jsonl` runs in the foreground. Each source starts silently.
Each refresh checks the latest turn of at most 16 loaded or newly idle Codex
threads per node, prioritizing those active on the preceding refresh. Each
check reads one turn and retains only its ID and status. `incompleteCoverage`
signals that some checks could not be completed. Idle alone never implies success.
A change emits only `v`, `eventId`, `node`, `harness`, `shortId`, `kind`,
`observedAt` and `locatorHint`. Kinds are `needs_input`, `approval`, `failed`,
`completed` and `gap`. The short ID is a digest. Recovery rebuilds the baseline.
A bounded queue coalesces changes for slow readers and signals loss with a gap.
Deduplication lasts for this process only. There is no network notification
service, remote control channel or automatic forwarding.
