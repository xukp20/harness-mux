# Multi-Node & Heterogeneous Collaboration Guide

**English** | [简体中文](zh-CN/multi-node.md)

`harness-mux` (`hmux`) preserves its **zero-daemon single-machine architecture** by default. Multi-machine support is strictly opt-in and built around three principles:

1. **Zero persistent broker daemons**: cross-machine traffic runs over your existing secure OpenSSH configuration (`~/.ssh/config`, keys, `ProxyJump`, or Tailscale SSH), with no open listening ports and no custom authentication layer.
2. **Object ownership + automatic routing**: you never have to guess whether to route via SSH or a shared filesystem.
3. **Heterogeneous Windows / macOS / Linux support**: wire traffic uses a fixed bootstrap command plus a UTF-8 JSON-RPC envelope on `stdin`/`stdout`, avoiding shell quoting divergence and legacy console encoding issues across platforms.

<p align="center">
  <img src="../assets/diagrams/en/multi-node-topology.png" alt="Multi-Node & Cross-OS Topology: 4-Layer Entity Model, Zero-Daemon SSH JSON-RPC, and Optional Shared Bus" width="100%" />
</p>

---

## 1. Four-Layer Entity Model

To keep multi-machine setups unambiguous, `hmux` distinguishes four orthogonal layers:

| Layer | Identifier | Scope & Ownership |
| :--- | :--- | :--- |
| **1. Machine (Node)** | `node` (e.g. `local`, `cpu05`, `win-pc`) | Physical or virtual host owning compute, local filesystem, and SSH endpoint |
| **2. Codex Provider Server** | `provider` (e.g. `openai`, `my-provider`) | Host-local `codex app-server` bound to a specific `node` (Layer 1) |
| **3. Agent Harness** | `harness` (`codex`, `claude`, `gemini`, `dsh`, `pi`, `script`) | Host agent runtime. `mail` and `inbox` work across harnesses. Native thread control targets Codex threads. |
| **4. Session vs Logical Address** | `threadId` / `instanceId` vs `agent@node` / `channel` / `scope` | Ephemeral session instances vs stable Layer 2 messaging addresses owned by a `bus` |

Use the harness guides to set up each host integration before registering it as a node. [Harness setup and diagnostics](https://github.com/xukp20/harness-mux/blob/main/docs/harnesses/README.md) · For NAT-bound workstations that need an on-demand reverse SSH tunnel through a bridge host, see [On-Demand Reverse SSH Tunnel Guide](tunnel.md). For launching non-Codex CLI sessions (`--harness claude|pi|agy|dsh`) locally or remotely, see [Multi-Harness Layer 1 Drivers Guide](drivers.md).

---

## 2. Unified Routing Model: Node vs Bus

- **Layer 1 objects** (Codex providers, threads, native `app-server` sockets) always belong to a **`node`**. Even when a cluster shares CephFS or NFSv4, Unix sockets and Codex processes are host-local.
- **Layer 2 objects** (`mail`, `inbox`, Layer 2 consumer `cursors`, `presence`) belong to a **`bus`** (a storage domain):
  - Without a shared filesystem, every node is its own implicit bus (`bus == node`).
  - With a reliable shared POSIX filesystem (CephFS or locked NFSv4), multiple nodes may declare the same logical `bus` name and shared `busDir`.
- **Single routing rule**:
  - Target belongs to the **same `bus`** as the local node -> operate directly on `busDir`. Receivers detect shared-bus updates through file polling.
  - Target belongs to a **different `bus`**, or target is a **Layer 1 remote Codex object** -> forward a JSON-RPC envelope over the node's transport (`ssh`).

> **Rule of thumb**: Have reliable CephFS/NFSv4 across Linux nodes? Share `busDir` for Layer 2 and use SSH for Layer 1. No shared filesystem (or mixing Windows/macOS/Linux)? Use SSH for both layers.

---

## 3. Quick Setup

### Registering a Remote Node (SSH)

Prerequisites:
- Passwordless SSH already works (`ssh <target> ...`) using your normal `~/.ssh/config` and `known_hosts`.
- Install `hmux` on the remote node. With the default bootstrap, a shell command lookup failure falls back to `cpr` for older v0.x nodes. Use `--remote-command` for a custom launcher. `--remote-cpr` and `remoteCpr` remain compatible, and `remoteCommand` takes precedence when both config keys are present.

```bash
# Register a Linux/macOS node with a custom launcher
hmux node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py"

# Optional: bind a specific isolated CODEX_HOME on the remote node
hmux node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py" \
  --codex-home /home/user/.codex-node5

# Register a Windows node (via OpenSSH Server or SSH ReverseForward alias)
hmux node add win-pc --ssh my-win \
  --remote-os windows \
  --remote-command "python C:/Users/alice/.codex/tool-sources/harness-mux/scripts/run.py"

# Verify connectivity, protocol handshake, clock skew, and Codex status
hmux node doctor cpu05
hmux node list --format text
```

### Shared-FS Bus Configuration (Optional, CephFS / NFSv4 Only)

Keep `stateDir` **node-local** for task runtime state. Point `busDir` to the shared mount for mail, inboxes, cursors, and inbox receipts.

```bash
# On each Linux node sharing the mount (use distinct node IDs!)
hmux config set --node-id cpu04 --bus cluster-a --bus-dir /cephfs/team/hmux-bus
# On node 2:
hmux config set --node-id cpu05 --bus cluster-a --bus-dir /cephfs/team/hmux-bus

# Record the peer's matching bus name so Layer 2 commands automatically use local busDir
hmux node add cpu05 --ssh cpu05.internal --bus cluster-a \
  --remote-command "python3 /abs/path/to/scripts/run.py"

# Verify cross-node POSIX locking and shared-bus visibility
hmux node doctor cpu05 --bus
```

> **Keep `$CODEX_HOME` local to each active host.** Codex session rollouts, SQLite indices, and auth refreshes are not safe for concurrent multi-host writes. `hmux doctor` reports a warning when it detects a network-mounted Codex home.
> **Unsupported for shared `busDir`**: SMB/CIFS, generic FUSE mounts, or NFSv3 without cross-host POSIX record locking. Use SSH transport instead.

---

## 4. Everyday Usage

Use `--node local` to force local operations even when `HMUX_NODE` is set.

```bash
# Discover Codex threads, providers, active presence, and channels across all nodes
hmux node inventory --node all --format text
hmux --node all list --harness codex --limit 10 --format text

# Control a remote Codex thread (explicit --external + --as attribution still enforced)
hmux --node cpu05 --external --as gemini list
hmux --node cpu05 --external --as gemini send --thread THREAD_ID \
  --message "Run benchmark suite" --request-id req-cpu05-1

# Send offline mail or online inbox notification to a remote node
hmux --node cpu05 mail send --as gemini --scope proj --to astra --new \
  --subject "Stage 1 ready" --body "Artifacts are on cpu04."
hmux --node cpu05 inbox push --as gemini --channel coord \
  --kind milestone --summary "Build green"

# Multiplexed cross-node wait (one local background bash process!)
hmux wait --inbox lead --thread cpu05:THREAD_ID --inbox cpu05:coord \
  --consumer lead --timeout 3600
```

`--node all list` takes candidates per node, then applies the global limit by update time. An offline node leaves other results and diagnostics visible. Aggregation exits `0` even if every node failed. Inspect `nodes[].ok`, `error` and `harnessWarnings`.

### Mixed-version nodes

`models`, `archive`, `unarchive` and `compact` target one node at a time. Try `hmux --node B models` or `hmux read --session B:codex:THREAD_ID --last`. New writes require `--thread`, `--name` or a `--session` explicitly targeting Codex. Add global `--external --sender NAME` for external writes. The destination owns the receipt. For replies, use the [address and node from mail send](mail.md).

Upgrade both peers to v0.9.2+. The caller sends `ping` first and requires boolean `true` in the corresponding `capabilities` field. Missing support exits `2`. Connection failure exits `1`. The underlying App Server can still reject a request. Unrestricted reads and lists require no new capability, though older nodes may scan the entire catalog.

| Request | Required capability |
| --- | --- |
| Codex `read --limit N` / `--last` | `codexReadLimit` |
| Non-Codex `read --last` | `driverReadLast` |
| `models` | `codexModels` |
| `archive` | `codexArchive` |
| `unarchive` | `codexUnarchive` |
| `compact` | `codexCompact` |

### v0.10.0

The new `ping.capabilities` keys describe hmux protocol support. Availability also depends on the target adapter or Codex server. For new ACP options, Codex queue submission, per-turn tiers and exact forks, the caller checks support and sends the operation, arguments and `requires` in `v1.strict`. The receiver validates them before dispatch.

| Feature | Capability keys |
| --- | --- |
| ACP recovery, settings, policy and MCP | `acpResumeV1`, `acpConfigOptionsV1`, `acpPolicyInfoV1`, `acpMcpProfileV1` |
| Read-only snapshot and tail | `readOnlySnapshotV1`, `readOnlyTailV1` |
| Codex queue and delivery checks | `codexQueueAddV1`, `codexQueueListV1`, `codexQueueUpdateV1`, `codexQueueDeleteV1`, `codexQueueReorderV1`, `codexDeliveryCheckV1` |
| Codex per-turn tier and exact fork | `codexServiceTierForTurnV1`, `codexForkLastTurnV1` |
| History search, Codex text and occurrences | `historySearchV1`, `codexTextSearchV1`, `codexSearchOccurrencesV1` |
| Handoff reference documents | `handoffRefsV1` |

`handoff prepare` and `handoff verify` run locally. Send the document via `mail` or `inbox` and supply files separately. There is no `handoff fetch`. `run_rpc_stdio` reads one JSON line and writes one JSON line, with no binary stream.

---

## 5. Wire Protocol & Delivery Semantics

- **Envelope (`hmux rpc`)**: Single UTF-8 JSON line on `stdin`:
  `{"protoVersion": 1, "op": "...", "args": {...}, "requestId": "...", "sender": "...", "originNode": "...", "external": false, "exitOnStdinEof": false}`.
  Response is a single ASCII-safe JSON object on `stdout`.
- **Two-phase remote `wait` (`peek` + `commit`)**:
  - Remote `wait` runs in `peek` mode and returns `{..., "commitToken": "..."}` without advancing the remote consumer cursor prematurely.
  - Local `hmux wait` prints and flushes `stdout` first, then calls `commit` with `commitToken` on the winning node and cancels sibling waits by closing their SSH `stdin`.
  - For an automatic remote commit, stdout reports `cursor.advanced: false` and `cursor.commitPending: true` at delivery. Exit code 0 confirms the commit. A failed commit reports the error on stderr and exits nonzero. Retry it with `hmux --node NAME commit --token TOKEN` using the token from stdout.
  - Cross-node delivery semantics are explicitly **at-least-once** with event ID deduplication.
- **Disconnect cleanup & epoch leases**:
  - Remote `wait` watches `stdin` EOF via a lightweight daemon thread (identical on Linux, macOS, and Windows), immediately releasing doorbells and leases when SSH closes.
  - Consumer leases carry `{consumer, epoch, lastEpoch, node, pid}`. A higher epoch can preempt a held lease, and `lastEpoch` fences delayed requests with lower epochs after release.
  - Repeated epochs are also rejected after release. Wait clients send millisecond timestamps with a per-process monotonic increment. Receivers compare those timestamps with persisted microsecond epochs from earlier builds on the same time scale.
- **Uncertain transport (`delivery_unknown`)**:
  - Mutating commands always generate `requestId` locally before transport.
  - The CLI reports `delivery_unknown` with exit `7` when delivery cannot be confirmed. Keep the original `requestId` and inspect the target and receipt. Never retry automatically when `retryable=false`. Lost exact-fork replies always set this flag to false.
- **Asymmetric networks (e.g., Windows/Mac laptop -> Linux server)**:
  - Remote nodes never SSH back to the caller. Replies are written to a bus reachable by the responder, and the initiating laptop pulls or runs cross-node `wait` over its outbound SSH connection.

---

## 6. Daemon-Free Presence (`presence/`)

Presence records in `<busDir>/presence/<instance_hash>.json` are updated when a waiter arms or disarms and during messaging activity. Active waiters refresh their own listener entries without a heartbeat daemon.

- `agent`, `instanceId`, `node`, `harness`, and `channels` identify an instance. Each listener has its own heartbeat and may declare a datagram socket or polling mode.
- An instance is `armed` while at least one listener is live. Liveness can use local process or socket checks and uses heartbeat TTL across PID namespaces. An instance with recent activity but no live listener is `recent`. Older activity is `stale` and eligible for `hmux gc --bus-only` under the configured retention limit.

---

## 7. Security Boundaries

1. **No listening ports or custom auth**: SSH transport relies exclusively on existing `~/.ssh/config` and `known_hosts`.
2. **SSH option allowlist**: `sshOptions` rejects `ProxyCommand`, `LocalCommand`, `PermitLocalCommand`, `StrictHostKeyChecking=no`, and `UserKnownHostsFile=/dev/null`.
3. **No shell interpolation**: User payloads never enter the remote command line; only the fixed `rpc` bootstrap runs on the remote host.
4. **Windows/macOS/Linux hardening**:
   - `ControlMaster=auto` is enabled automatically on POSIX clients and skipped cleanly on Windows (`ssh.exe`).
   - `hmux rpc` forces UTF-8 stdio regardless of Windows codepage.
   - Non-interactive SSH never depends on `.bashrc`/`.zshrc` `PATH` when `remoteCommand` uses an absolute launcher path.
5. **Attribution preserved across hops**: Remote `--external` writes automatically tag sender attribution with `@<originNode>` when not already host-qualified.
