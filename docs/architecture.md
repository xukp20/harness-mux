# Architecture & Storage Design

`harness-mux` (`hmux`) is organized into two orthogonal layers sharing a single local state directory, symmetric identity model, and zero-polling doorbell primitive:

```text
+-----------------------------------------------------------------------+
|  Layer 2: Universal Local Agent Collaboration Bus (Zero Codex Dep)    |
|  Works symmetrically across Codex, Claude Code, Gemini/AGY, scripts   |
|  - Identity: --as / --sender / HMUX_AGENT                              |
|  - Offline Mail: hmux mail (scoped single-table JSONL + per-reader ack)|
|  - Online Wake:  hmux inbox + hmux wait --inbox (AF_UNIX DGRAM doorbell)|
|  - Maintenance:  hmux gc (prune stale receipts/watches, optional trim) |
+-----------------------------------+-----------------------------------+
                                    | shares doorbell, cursor, & identity
+-----------------------------------v-----------------------------------+
|  Layer 1: Provider-Isolated Codex Task Runtime                        |
|  - Connects to default Codex App Server (never restarts/replaces it)  |
|  - Manages at most one owned local App Server per extra provider ID   |
|  - Thread lifecycle: list/find/create/fork/resume/send/read/interrupt |
|  - Multiplexed wait: N threads across providers + markers + inbox     |
|  - External write guardrail: --external requires explicit attribution |
+-----------------------------------------------------------------------+
```

## Collaboration Matrix

| Direction | Online Wake (Receiver-Armed) | Offline Pull-Only | Native Thread Control |
| --- | --- | --- | --- |
| Codex <-> Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `--reply-to` |
| Claude / Gemini -> Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` (`--external --as`) |
| Codex -> Claude / Gemini | `inbox push` wakes `wait` | `mail send` / `check` | Never injects external server |
| Gemini <-> Gemini / Claude | `inbox push` wakes `wait` | `mail send` / `check` | Never injects external server |

## Storage & Backup Layout

A fresh installation uses a [neutral state directory](usage.md#persistent-configuration). Existing state stays in place when only the legacy directory contains data. Select a directory explicitly when both defaults contain data. `hmux config set --state-dir <DIR>` and `install.py --state-dir <DIR>` persist an explicit choice. `cpr` remains a compatible CLI alias.
```text
<state_dir>/                       # Node-local effective stateDir
├── contexts/                      # Saved custom context-window limits (Layer 1, node-local)
├── initial/                       # Unstarted thread settings before turn 1 (Layer 1, node-local)
├── receipts/                      # Idempotency receipts (prune with `hmux gc`)
├── commits/                       # Two-phase remote wait commit tokens (prune with `hmux gc`)
└── watches/                       # --reply-to watcher logs (prune with `hmux gc`)

<bus_dir>/                         # Equals <state_dir> on single-machine; optionally shared on CephFS/NFSv4
├── mail/<scope>/                  # Constant 4 files per project scope
│   ├── messages.jsonl             #   Append-only canonical mail (m-<seq>)
│   ├── acks.jsonl                 #   Append-only per-reader ack receipts
│   ├── readers.json               #   Known participant identities in scope
│   └── .lock                      #   Scope-wide FileLock (fcntl.lockf on shared bus)
├── inboxes/                       # Constant 3 files per channel
│   ├── <ch_hash>.jsonl            #   Append-only event log (<= 16 KiB/event)
│   ├── <ch_hash>.meta.json        #   Monotonic high-watermark lastSeq
│   └── <ch_hash>.lock             #   Channel FileLock
├── presence/                      # Daemon-free opportunistic instance presence (armed/recent/stale)
│   ├── <instance_hash>.json       #   Written on wait arm/disarm and commands (0 heartbeat thread)
│   └── <instance_hash>.lock       #   Presence FileLock
└── cursors/                       # Cursor and lease files per consumer
    ├── <consumer_hash>.json       #   Inbox & thread watermarks + sticky state
    ├── consumer-<hash>.lease.json #   Wait ownership and epoch
    └── <consumer_hash>.lock       #   Shared by cursor and lease updates

/tmp/cpr-b<hash>/                  # Transient local sockets keyed by busDir
└── ibx-<ch8>-<pid>-<rand>.sock    # Active AF_UNIX DGRAM inbox doorbells

/tmp/cpr-<hash>/                   # Managed local services keyed by CODEX_HOME and stateDir
└── <key(provider)[:12]>.sock / <key(provider)>.json  # Owned extra-provider App Server sockets & metadata
```

## Safety Boundaries

1. **No external server injection**: `hmux` never pushes or injects messages into AGY/Gemini or Claude internal servers. Online wakeups happen strictly via receiver-armed `wait --inbox` doorbells; offline `mail` is 100% pull-only.
2. **Default Codex App preservation**: `hmux` connects to the user's running default Codex App Server and never stops, restarts, or replaces it.
3. **No silent provider switching**: existing Codex threads always route to the provider recorded in their metadata; conflicting `--provider` flags fail before delivery.
4. **No auto-approval of unknown reverse requests**: unknown Codex server-to-client requests remain unanswered and surface as `waitingForInput`.
5. **Explicit external attribution**: `--external` mutations require explicit `--as` or `--sender` attribution and prefix outbound Codex messages with origin metadata.
6. **Flush-before-commit cursors**: multi-target `wait` flushes stdout before committing consumer cursor advancement, preventing event loss if stdout is broken.
7. **Zero-daemon multi-node boundaries**: optional multi-machine transport runs exclusively over existing OpenSSH configuration via UTF-8 `stdin`/`stdout` JSON-RPC envelopes (`hmux rpc`) with two-phase `peek` + `commit` remote waits, epoch-aware leases, `delivery_unknown` (exit `7`) on uncertain SSH transport loss, and strict isolation of `$CODEX_HOME` per host. See [docs/multi-node.md](multi-node.md).
