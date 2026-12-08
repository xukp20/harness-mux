# Architecture & Storage Design

**English** | [简体中文](zh-CN/architecture.md)

`harness-mux` (`hmux`) has a provider-isolated Codex task runtime and a file-backed collaboration bus. The bus defaults to `stateDir`. A separate `busDir` lets messaging run in a sandbox that can write only to that directory.

<p align="center">
  <img src="../assets/diagrams/en/multi-provider-isolation.png" alt="Breaking Codex Single-Provider Lock-In: Official App + Isolated Third-Party" width="100%" />
</p>

```text
+-----------------------------------------------------------------------+
|  Layer 2: Universal Local Agent Collaboration Bus (Zero Codex Dep)    |
|  Codex, Claude Code, Gemini/AGY, DSH, Pi, and shell scripts             |
|  - Identity: --as / --sender / HMUX_AGENT                              |
|  - Offline Mail: hmux mail (scoped single-table JSONL + per-reader ack)|
|  - Online wake: hmux inbox + hmux wait --inbox (doorbell and polling)  |
|  - Bus maintenance: hmux gc --bus-only                                |
+-----------------------------------+-----------------------------------+
                                    | shares doorbell, cursor, & identity
+-----------------------------------v-----------------------------------+
|  Layer 1: Provider-Isolated Codex Task Runtime                        |
|  - Default Codex App routing: managed fallback (default) or app-only  |
|  - Manages at most one owned local App Server per extra provider ID   |
|  - Thread lifecycle: list/find/create/fork/resume/send/read/interrupt |
|  - Multiplexed wait: N threads across providers + markers + inbox     |
|  - External write guardrail: --external requires explicit attribution |
+-----------------------------------------------------------------------+
```

## Collaboration Matrix

Supported external harnesses are Claude Code, Gemini/AGY, DSH, and Pi. See the [harness guides](https://github.com/xukp20/harness-mux/blob/main/docs/harnesses/README.md) for setup and diagnostics.

| Direction | Online Wake (Receiver-Armed) | Offline Pull-Only | Native Thread Control |
| --- | --- | --- | --- |
| Codex <-> Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `--reply-to` |
| External harness → Codex | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` (`--external --as`) |
| Codex → external harness | `inbox push` + `wait --inbox` | `mail send` / `check` | — |
| External harness ↔ external harness | `inbox push` + `wait --inbox` | `mail send` / `check` | — |

## Storage & Backup Layout

A fresh installation uses a [neutral state directory](usage.md#persistent-configuration). Existing state stays in place when only the legacy directory contains data. Select a directory explicitly when both defaults contain data. `hmux config set --state-dir <DIR>` and `install.py --state-dir <DIR>` persist an explicit choice. `cpr` remains a compatible CLI alias in v0.x.

```text
<state_dir>/                       # Node-local effective stateDir
├── contexts/                      # Saved custom context-window limits (Layer 1, node-local)
├── initial/                       # Unstarted thread settings before turn 1 (Layer 1, node-local)
├── receipts/                      # Task mutation receipts
├── commits/                       # Peek tokens for waits that include Codex threads
└── watches/                       # --reply-to watcher logs (prune with `hmux gc`)

<bus_dir>/                         # Defaults to stateDir; can be shared on CephFS/NFSv4
├── receipts/                      # Inbox push receipts
├── commits/                       # Inbox-only peek tokens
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
│   ├── <instance_hash>.json       #   Instance activity and per-listener heartbeat and doorbell
│   └── <instance_hash>.lock       #   Presence FileLock
├── cursors/                       # Cursor and lease files per consumer
│   ├── <consumer_hash>.json       #   Inbox and thread watermarks
│   ├── consumer-<hash>.lease.json #   Wait ownership and epoch
│   └── <consumer_hash>.lock       #   Shared by cursor and lease updates
└── .sock/                         # Optional transient datagram sockets on a local bus

/tmp/cpr-b<hash>/                  # Legacy-compatible local doorbell socket directory
└── ibx-<ch8>-<pid>-<rand>.sock    # Datagram sockets or aliases

/tmp/cpr-<hash>/                   # Managed local services keyed by CODEX_HOME and stateDir
└── <key(provider)[:12]>.sock / <key(provider)>.json  # Owned extra-provider App Server sockets & metadata
```

## Safety Boundaries

1. **External agent messaging**. Online wakeups use receiver-armed `wait --inbox`. Offline mail is pull-only. Harness Mux never injects messages into external harness servers.
2. **Default Codex App preservation**: in both `managed` (default) and `app-only` modes, `hmux` always reuses a reachable external Codex App control socket and never stops, restarts, or replaces it; when a managed server and external App coexist, existing threads route by actual loaded ownership. See [Windows Platform Guide](windows.md) for Windows Desktop coexistence.
3. **No silent provider switching**: existing Codex threads always route to the provider recorded in their metadata; conflicting `--provider` flags fail before delivery.
4. **No auto-approval of unknown reverse requests**: unknown Codex server-to-client requests remain unanswered and surface as `waitingForInput`.
5. **Explicit external attribution**: `--external` mutations require explicit `--as` or `--sender` attribution and prefix outbound Codex messages with origin metadata.
6. **Flush-before-commit cursors**: multi-target `wait` flushes stdout before committing consumer cursor advancement, preventing event loss if stdout is broken.
7. **Zero-daemon multi-node boundaries**: optional multi-machine transport runs exclusively over existing OpenSSH configuration via UTF-8 `stdin`/`stdout` JSON-RPC envelopes (`hmux rpc`) with two-phase `peek` + `commit` remote waits, epoch-aware leases, `delivery_unknown` (exit `7`) on uncertain SSH transport loss, and strict isolation of `$CODEX_HOME` per host. See [docs/multi-node.md](multi-node.md).
