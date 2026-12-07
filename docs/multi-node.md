# Multi-Node & Heterogeneous Collaboration Guide

`harness-mux` (`hmux`) preserves its **zero-daemon single-machine architecture** by default. Multi-machine support is strictly opt-in and built around three principles:

1. **Zero persistent broker daemons**: cross-machine traffic runs over your existing secure OpenSSH configuration (`~/.ssh/config`, keys, `ProxyJump`, or Tailscale SSH), with no open listening ports and no custom authentication layer.
2. **Object ownership + automatic routing**: you never have to guess whether to route via SSH or a shared filesystem.
3. **Heterogeneous Windows / macOS / Linux support**: wire traffic uses a fixed bootstrap command plus a UTF-8 JSON-RPC envelope on `stdin`/`stdout`, avoiding shell quoting divergence and legacy console encoding issues across platforms.

---

## 1. Four-Layer Entity Model

To keep multi-machine setups unambiguous, `hmux` distinguishes four orthogonal layers:

| Layer | Identifier | Scope & Ownership |
| :--- | :--- | :--- |
| **1. Machine (Node)** | `node` (e.g. `local`, `cpu05`, `win-pc`) | Physical or virtual host owning compute, local filesystem, and SSH endpoint |
| **2. Codex Provider Server** | `provider` (e.g. `openai`, `my-provider`) | Host-local `codex app-server` bound to a specific `node` (Layer 1) |
| **3. Agent Harness** | `harness` (`codex`, `claude`, `gemini`, `script`) | Host agent runtime; only `codex` supports native thread control, all others use symmetric `mail`/`inbox` |
| **4. Session vs Logical Address** | `threadId` / `instanceId` vs `agent@node` / `channel` / `scope` | Ephemeral session instances vs stable Layer 2 messaging addresses owned by a `bus` |

---

## 2. Unified Routing Model: Node vs Bus

- **Layer 1 objects** (Codex providers, threads, native `app-server` sockets) always belong to a **`node`**. Even when a cluster shares CephFS or NFSv4, Unix sockets and Codex processes are host-local.
- **Layer 2 objects** (`mail`, `inbox`, Layer 2 consumer `cursors`, `presence`) belong to a **`bus`** (a storage domain):
  - Without a shared filesystem, every node is its own implicit bus (`bus == node`).
  - With a reliable shared POSIX filesystem (CephFS or locked NFSv4), multiple nodes may declare the same logical `bus` name and shared `busDir`.
- **Single routing rule**:
  - Target belongs to the **same `bus`** as the local node -> operate directly on `busDir` (with hybrid local `AF_UNIX` + lightweight `stat()` wake).
  - Target belongs to a **different `bus`**, or target is a **Layer 1 remote Codex object** -> forward a JSON-RPC envelope over the node's transport (`ssh`).

> **Rule of thumb**: Have reliable CephFS/NFSv4 across Linux nodes? Share `busDir` for Layer 2 and use SSH for Layer 1. No shared filesystem (or mixing Windows/macOS/Linux)? Use SSH for both layers.

---

## 3. Quick Setup

### Registering a Remote Node (SSH)

Prerequisites:
- Passwordless SSH already works (`ssh <target> ...`) using your normal `~/.ssh/config` and `known_hosts`.
- Install `hmux` on the remote node. With the default bootstrap, a shell command lookup failure falls back to `cpr` for nodes still running the previous release. Use `--remote-command` for a custom launcher. Existing `--remote-cpr` flags and `remoteCpr` config keys are still accepted, with `remoteCommand` taking precedence when both keys are present.

```bash
# Register a Linux/macOS node with a custom launcher
python scripts/run.py node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py"

# Optional: bind a specific isolated CODEX_HOME on the remote node
python scripts/run.py node add cpu05 --ssh cpu05.internal \
  --remote-command "python3 /abs/path/to/harness-mux/scripts/run.py" \
  --codex-home /home/user/.codex-node5

# Register a Windows node (via OpenSSH Server or SSH ReverseForward alias)
python scripts/run.py node add win-pc --ssh my-win \
  --remote-os windows \
  --remote-command "python C:/Users/alice/.codex/tool-sources/harness-mux/scripts/run.py"

# Verify connectivity, protocol handshake, clock skew, and Codex status
python scripts/run.py node doctor cpu05
python scripts/run.py node list --format text
```

### Shared-FS Bus Configuration (Optional, CephFS / NFSv4 Only)

Keep `stateDir` strictly **node-local** (for Layer 1 `contexts/`, `initial/`, `receipts/`, `watches/`), and point only `busDir` to the shared mount:

```bash
# On each Linux node sharing the mount (use distinct node IDs!)
python scripts/run.py config set --node-id cpu04 --bus cluster-a --bus-dir /cephfs/team/cpr-bus
# On node 2:
python scripts/run.py config set --node-id cpu05 --bus cluster-a --bus-dir /cephfs/team/cpr-bus

# Record the peer's matching bus name so Layer 2 commands automatically use local busDir
python scripts/run.py node add cpu05 --ssh cpu05.internal --bus cluster-a \
  --remote-command "python3 /abs/path/to/scripts/run.py"

# Verify cross-node POSIX locking and hybrid wake before relying on shared bus
python scripts/run.py node doctor cpu05 --bus
```

> **NEVER share `$CODEX_HOME` across active hosts.** Codex session rollouts, SQLite indices, and auth refreshes are not safe for concurrent multi-host writes. `hmux doctor` flags network-mounted `$CODEX_HOME` paths as an error.
> **Unsupported for shared `busDir`**: SMB/CIFS, generic FUSE mounts, or NFSv3 without cross-host POSIX record locking. Use SSH transport instead.

---

## 4. Everyday Usage

Single-machine commands remain **100% unchanged** — omit `--node` for local operations.

```bash
# Discover Codex threads, providers, active presence, and channels across all nodes
python scripts/run.py node inventory --node all --format text
python scripts/run.py list --node all

# Control a remote Codex thread (explicit --external + --as attribution still enforced)
python scripts/run.py --node cpu05 --external --as gemini list
python scripts/run.py --node cpu05 --external --as gemini send --thread THREAD_ID \
  --message "Run benchmark suite" --request-id req-cpu05-1

# Send offline mail or online inbox notification to a remote node
python scripts/run.py --node cpu05 mail send --as gemini --scope proj --to astra --new \
  --subject "Stage 1 ready" --body "Artifacts are on cpu04."
python scripts/run.py --node cpu05 inbox push --as gemini --channel coord \
  --kind milestone --summary "Build green"

# Multiplexed cross-node wait (one local background bash process!)
python scripts/run.py wait --inbox lead --thread cpu05:THREAD_ID --inbox cpu05:coord \
  --consumer lead --timeout 3600
```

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
  - Repeated epochs are also rejected after release. Updated wait clients generate epochs at microsecond resolution. Upgrade wait initiators together when they use the same remote consumer identity, since older millisecond epochs fall below a newer consumer watermark.
- **Uncertain transport (`delivery_unknown`)**:
  - Mutating commands always generate `requestId` locally before transport.
  - If SSH fails with exit `255` (connection lost mid-flight), `hmux` returns exit code `7` and `{"status": "delivery_unknown", "requestId": "...", "retryable": true}` so the caller can inspect or safely retry with the **same** `requestId`.
- **Asymmetric networks (e.g., Windows/Mac laptop -> Linux server)**:
  - Remote nodes never SSH back to the caller. Replies are written to a bus reachable by the responder, and the initiating laptop pulls or runs cross-node `wait` over its outbound SSH connection.

---

## 6. Daemon-Free Presence (`presence/`)

Because `hmux wait` exits immediately on delivery, checking local `ibx-*.sock` alone misclassifies busy agents as offline. Each `hmux` command and `wait` arm/disarm opportunistically updates `<busDir>/presence/<instance_hash>.json` (zero heartbeat daemon):

- Fields: `agent` (logical address), `instanceId`, `node`, `harness`, `pid`, `bootTime` (cross-platform via `psutil.boot_time()`), `channels`, `armed`, `lastSeen`, `ttl`.
- Derived states:
  - `armed`: actively listening (`armed=true`, process/boot verified locally or within TTL remotely);
  - `recent`: active within `ttl` (default 300s);
  - `stale`: older than `ttl` (pruned by `hmux gc`).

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
