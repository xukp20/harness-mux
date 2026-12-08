<div align="center">

# `harness-mux` (`hmux`)

**A symmetric local & multi-node agent collaboration bus (`mail` + `inbox` doorbells) and provider-isolated native Codex task runtime.**

<p>
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p>
  <img src="https://img.shields.io/badge/version-0.8.0-blue?style=flat-square" alt="Version 0.8.0" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/harnesses-Codex%20%7C%20Claude%20%7C%20Gemini%20%7C%20DSH%20%7C%20Pi-0f766e?style=flat-square" alt="Codex, Claude, Gemini, DSH, Pi" />
  <img src="https://img.shields.io/badge/transport-AF__UNIX%20%2B%20JSON--RPC-1f2937?style=flat-square" alt="AF_UNIX + JSON-RPC" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <em>Formerly <strong><code>codex-provider-runtime</code></strong> — the <code>cpr</code> CLI, legacy env vars, and existing <code>~/.codex/provider-runtime</code> data remain compatible throughout <code>v0.x</code>.</em>
</p>

<p>
  <a href="#supported-harnesses">Harnesses</a> ·
  <a href="#why-this-exists">Why This Exists</a> ·
  <a href="#the-3-skills--how-they-fit-together">3 Skills</a> ·
  <a href="#under-the-hood">Under the Hood</a> ·
  <a href="#multi-node--cross-os-extension-optional">Multi-Node</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#install--upgrade">Install &amp; Upgrade</a> ·
  <a href="#docs--validation">Docs &amp; Validation</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/en/overview-architecture.png" alt="Harness Mux architecture overview" width="100%" />
</p>

---

## Supported Harnesses

`harness-mux` connects heterogeneous AI coding agents over one symmetric bus — without patching host code or injecting into external agent servers.

<p align="center">
  <img src="assets/diagrams/en/supported-harnesses.png" alt="Supported Agent Harnesses: Codex, Claude Code, Gemini/AGY, DSH, Pi, and Shell/CI" width="100%" />
</p>

| Harness | Layer 2 Bus (`mail` / `inbox`) | Live Wakeup & Integration | Verified CLI Versions (Ref) | Setup Guide |
| --- | --- | --- | --- | --- |
| **Codex** | Full (`agent-mailbox`) | Native background shell + Layer 1 multi-provider RPC | `0.162.0` – `0.174.0` (Win/Linux/macOS) | [docs/harnesses/codex.md](docs/harnesses/codex.md) |
| **Claude Code** | Full (`agent-mailbox`) | Built-in background Bash tool + Layer 1 detached driver | `2.1.337` – `2.1.339` (Win/Linux/macOS) | [docs/harnesses/claude.md](docs/harnesses/claude.md) |
| **Gemini / AGY** | Full (`agent-mailbox`) | Built-in async command + Layer 1 detached `agy` driver | `agy 1.5.26` (Win/Linux/macOS) | [docs/harnesses/gemini.md](docs/harnesses/gemini.md) |
| **DSH** | Full (`agent-mailbox`) | Built-in background bash + `--add-dir` sandbox + Layer 1 driver | `0.2.2-rc.5` (Win/Linux/macOS) | [docs/harnesses/dsh.md](docs/harnesses/dsh.md) |
| **Pi** | Full (`agent-mailbox`) | Optional `npm:pi-async@0.5.4` + Layer 1 multi-provider driver | `0.73.0`, `1.8.0` (Win/Linux/macOS) | [docs/harnesses/pi.md](docs/harnesses/pi.md) |
| **Shell / CI / Custom** | Full (`hmux` CLI) | Blocking `hmux wait --inbox` + pluggable harness adapters | Any POSIX / PowerShell | [docs/harnesses/README.md](docs/harnesses/README.md) |

> *Verified CLI Versions record manual pre-release smoke-test baselines across Windows, Linux, and macOS (not hard version locks; automated CI suites run against deterministic mock harnesses). Layer 2 (`mail` / `inbox` / `wait --inbox`) has zero harness-protocol coupling, and Layer 1 detached drivers include shallow generic JSON + raw stdout fallback (`schemaFallback`) to remain resilient across upstream CLI updates.*

Run `hmux harness list --format text` or `hmux harness doctor --format text` for a read-only check across all five harnesses, and `hmux harness setup <name>` to preview guided setup with automatic backup and `--revert` rollback.

---

## Why This Exists

Running multiple AI coding agents locally (**Codex**, **Claude Code**, **Gemini / AGY**, **DSH**, **Pi**, and automation scripts) runs into three recurring gaps:

1. **Zero-intrusion peer communication (live wakeups + pull-only mail)**: External agents join on equal footing without changing a single line of host agent code. Use **live `inbox` doorbells** (the receiver simply arms a background shell `hmux wait` command — zero external server injection, sandbox-safe bus isolation) or **pull-only offline `mail`** (zero interruption, read and acknowledge on demand).
2. **Native cross-model orchestration**: Planner/reviewer harnesses (**Gemini / AGY**, **Claude Code**, **DSH**, **Pi**) can inspect, fork, send attributed briefs to, and multiplex-wait local or remote **Codex** threads directly over Codex App Server's native JSON-RPC protocol — bypassing CLI or Desktop UI wrappers.
3. **Breaking Codex's single-provider lock-in**: Modern Codex binds each thread to one fixed provider, and the App Server behind Codex CLI / Desktop App only interacts with threads matching the active provider in `config.toml`. With `hmux`, you keep your **official subscription logged into Codex CLI / Desktop App** untouched, while `hmux` hosts isolated background **third-party provider App Servers** that interoperate seamlessly with your official threads (`send`, `fork`, `--reply-to`, and multiplexed `wait`).

<p align="center">
  <img src="assets/diagrams/en/multi-provider-isolation.png" alt="Breaking Codex Single-Provider Lock-In: Official App + Isolated Third-Party" width="100%" />
</p>

---

## The 3 Skills & How They Fit Together

This repository ships **three core skills** sharing one venv-free CLI (`scripts/run.py` / `hmux`), one neutral shared bus directory, and one symmetric `--as` identity and cursor model:

| Skill | Installed On | Layer & Core Capabilities | Distinction & Handoff |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex, Claude, Gemini/AGY, DSH, Pi | **Layer 2 universal collaboration bus**: pull-only offline `mail` (direct, multi-recipient, broadcast, per-reader ack, threads), live `inbox` + `wait --inbox`, and `gc --bus-only` | **Zero Codex dependency**; strictly isolated to `busDir` (sandbox-safe) — does **not** control Codex threads |
| **`codex-provider-external`** | Claude, Gemini/AGY, DSH, Pi | **Layer 1 external Codex control**: inspect, create, fork, send, interrupt, and multiplex-wait local/remote Codex threads with `--external --as <NAME>` | Built for **non-Codex harnesses driving Codex**; enforces explicit origin attribution on every write |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex multi-provider orchestration**: isolated extra-provider servers, per-task model/effort/context-window overrides, `--reply-to` delivery | Use when **explicit provider routing, per-task overrides, or missing built-in ops** are needed; ordinary default tasks stay on built-in Codex tools |

> **Looking for `codex-delegation`?** Codex's native subagent division reference was split into its own lightweight repository at **[xukp20/codex-delegation](https://github.com/xukp20/codex-delegation)** so communication primitives and Codex-internal delegation prompts evolve independently.

### Choosing a Delivery Mode

| Primitive | Mechanism | Interrupts Receiver? | Best For |
| --- | --- | --- | --- |
| **`hmux mail`** | Scoped append-only JSONL (4 fixed files) | **Never** (100% pull-only) | Async handoffs, architectural rulings, broadcast announcements |
| **`hmux inbox` + `wait --inbox`** | Append-only JSONL + declared doorbell | **Only when receiver arms `wait`** | Real-time blockers, milestones, urgent mail pointers (`--notify-inbox`) |
| **`hmux send` / `wait --thread`** | Native Codex App Server JSON-RPC | Directly drives Codex thread | Driving Codex from Claude/Gemini/DSH/Pi & cross-provider workflows |

### Symmetric Collaboration Matrix (Never Injects External Agent Servers)

| Direction | Online Wake (Receiver-Armed) | Offline Pull-Only | Native Thread Control |
| --- | --- | --- | --- |
| **Codex <-> Codex (incl. Cross-Provider)** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `fork` / `--reply-to` |
| **Claude / Gemini / DSH / Pi -> Codex** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` (`--external --as`) |
| **Codex -> Claude / Gemini / DSH / Pi** | `inbox push` wakes its `wait` | `mail send` / `check` | Never injects external server |
| **Claude / Gemini / DSH / Pi <-> Peers** | `inbox push` wakes its `wait` | `mail send` / `check` | Never injects external server |

---

## Under the Hood

<p align="center">
  <img src="assets/diagrams/en/wakeup-and-messaging.png" alt="Messaging Flows: Live Doorbell Wakeups vs Pull-Only Offline Mail" width="100%" />
</p>

`hmux` is engineered around **zero host intrusion, sandbox-safe bus isolation, zero polling waste, and O(1) file count**:

- **Receiver-declared doorbells with automatic sandbox fallback**: Harnesses arm a standard background shell (`hmux wait --inbox ...`). On Linux/macOS, listeners bind a POSIX `AF_UNIX SOCK_DGRAM` doorbell and declare its endpoint in `busDir/presence/` (zero CPU polling). Inside restricted sandboxes (`bwrap`/`Landlock`), network filesystems, long paths, or Windows, `--doorbell auto` falls back cleanly to stat polling without crashing.
- **True Layer 2 single-directory isolation**: Pure bus commands (`mail`, `inbox`, `wait --inbox`, `gc --bus-only`, `config`, `harness`) lazily skip Codex binary discovery, `config.toml`, and `stateDir` — storing receipts, peek commits, and presence strictly under `busDir`. Sandboxed harnesses such as DSH only need write access to a single directory (`--add-dir <busDir>`).
- **Flush-before-commit cursors & exclusive leases**: Each `--consumer` holds a non-blocking exclusive lease lock (duplicate waiters exit `2`). On wakeup, `hmux wait` **drains all ready events as JSON and flushes stdout to wake the host agent before atomically advancing `cursors/<consumer>.json`**, deduplicating sticky error states so restarts neither drop events nor spin in loops.
- **Constant O(1) storage & clean XDG default**: Each `mail/<scope>/` always contains exactly **4 files** (`messages.jsonl`, `acks.jsonl`, `readers.json`, `.lock`). New installs default to `$XDG_STATE_HOME/harness-mux` (`~/.local/share/harness-mux`) with zero pollution inside agent homes, while existing `~/.codex/provider-runtime` users continue in place automatically.

See [docs/architecture.md](docs/architecture.md) and [docs/messaging.md](docs/messaging.md) for the full design.

---

## Multi-Node & Cross-OS Extension (Optional)

<p align="center">
  <img src="assets/diagrams/en/multi-node-topology.png" alt="Multi-Node & Cross-OS Topology: 4-Layer Entity Model, Zero-Daemon SSH JSON-RPC, and Optional Shared Bus" width="100%" />
</p>

Single-machine usage stays **100% unchanged** (omit `--node` for local work). When collaborating across machines or heterogeneous **Linux / macOS / Windows** hosts, opt into multi-node mode with **zero persistent broker daemons and zero open listening ports**:

- **Four-layer orthogonal model**: cleanly separates **Machine (`node`)**, **Codex Provider Server (`provider`)**, **Agent Harness (`harness`: `codex` / `claude` / `gemini` / `dsh` / `pi` / `script`)**, and **Session vs Logical Address**. Run `hmux node inventory --node all --format text` to locate remote threads, providers, channels, and daemon-free `presence` (`armed` / `recent` / `stale`) across hosts.
- **Object ownership + automatic routing**: Layer 1 (Codex threads) always belongs to a `node` over SSH; Layer 2 (`mail` / `inbox` / `presence`) belongs to a `bus` — nodes sharing a declared CephFS/NFSv4 `busDir` read/write directly (POSIX `fcntl` locking + hybrid wake), while non-shared or cross-OS nodes route transparently over UTF-8 SSH JSON-RPC envelopes (zero remote shell interpolation; Windows automatically skips `ControlMaster`).
- **Two-phase cross-node multiplexed `wait`**: remote waits run in `peek` mode returning a `commitToken`; the local caller flushes `stdout` first, commits the winning cursor (`at-least-once` + event ID dedup), and cancels sibling waits immediately via cross-platform `stdin` EOF. Uncertain SSH disconnects (`exit 255`) on writes return `delivery_unknown` (exit `7`) for safe retry with the same `--request-id`.

See [docs/multi-node.md](docs/multi-node.md) for setup, asymmetric topologies (laptops need no local `sshd`), shared-FS guardrails, and security boundaries.

---

## Quick Start

Pure Layer 2 commands (`mail`, `inbox`, `gc --bus-only`, `harness`, and inbox-only `wait`) require **no `codex` binary**.

### 1. Offline Pull-Only Mail (Any Harness Combination)

```bash
# Low-noise unread check (echoes resolved scope & storePath; auto-registers identity)
hmux mail check --as perf-data --scope myproj --format text

# Direct or multi-recipient mail (pass --new the first time a recipient appears)
hmux mail send --as perf-data --scope myproj \
  --to main --to algo-core --new \
  --subject "Stage 1 Spec Frozen" \
  --body "Frozen at commit abc123. See attached path." \
  --ref /abs/path/to/report.md \
  --request-id freeze-v1

# Broadcast to all participants (each reader tracks unread & ack independently)
hmux mail send --as main --scope myproj --broadcast \
  --subject "SDK v2 Live" --body "Please switch all sessions to SDK v2."

# Side-effect-free full read with all ack receipts and reply chain
hmux mail read --id m-1 --scope myproj --format md

# Reply (defaults to original sender + auto "Re: ..."; add --reply-all for group reply)
hmux mail send --as algo-core --scope myproj --in-reply-to m-1 --body "Confirmed, integrating now."

# Acknowledge one letter or catch up safely up to a reviewed sequence number
hmux mail ack --as algo-core --scope myproj --id m-1 --note "Integrated in stage 2"
hmux mail ack --as algo-core --scope myproj --through 2 --broadcast-only
```

Need a `blocking` letter to wake an online listener immediately? Append `--notify-inbox CHANNEL` to `mail send`: the letter is flushed and `fsync`ed first, then a pointer-only event (`mailId / scope / from / to / priority / subject`) rings the doorbell.

### 2. Online Receiver-Armed Doorbells & Multiplexed `wait`

```bash
# Receiver arms a zero-polling background doorbell (pure inbox, zero Codex dependency)
hmux wait --inbox coord --inbox-kind blocked --inbox-kind milestone --inbox-kind mail \
  --consumer agy-main --timeout 3600

# Any agent or script pushes a lightweight structured event (<= 16 KiB; use --details-path for large files)
hmux inbox push --as perf-data --channel coord \
  --kind milestone --summary "Stage 2 complete" --details-path /abs/path/report.md --request-id ev-1

# Or multiplex N cross-provider Codex threads + semantic markers + inbox in one background wait
hmux --external --as Antigravity send --thread THREAD_A --message "Start stage 1" --consumer agy-main --request-id req-1
hmux --external wait \
  --thread THREAD_A --thread THREAD_B \
  --inbox coord --inbox-kind blocked --inbox-kind mail \
  --wake-on-marker "::hmux:escalate" --wake-on-marker "::hmux:done" \
  --consumer agy-main --timeout 0
```

### 3. Harness Diagnostics & Guided Setup

```bash
# Inspect all 5 built-in harnesses (100% read-only)
hmux harness list --format text
hmux harness doctor --format text

# Preview harness-specific setup (dry-run by default; --apply writes with backup & --revert)
hmux harness setup dsh --format text
hmux harness setup pi --with-async-ext --format text
```

### 4. Provider-Isolated Codex Orchestration (Official App + Third-Party Background Server)

```bash
# Check version, state directory, scopes, and App Server health
hmux doctor

# Keep your official Codex App untouched while spinning up an isolated third-party provider thread
hmux create --provider my-provider --title "Stage 2 Audit" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --request-id create-1

# External harness (Gemini / Claude / DSH / Pi) sends an attributed brief and waits for completion
hmux --external --as Antigravity send --thread THREAD_ID \
  --message-file /abs/path/brief.txt --mode followup --wait --request-id send-1

# Dispatch across providers and auto-deliver the result back to your official App lead thread
hmux send --thread WORK_THREAD --message "Run stage 2 verification" \
  --reply-to OFFICIAL_LEAD_THREAD --request-id dispatch-1
```

### 5. Neutral Shared Bus Directory & Hygiene

```bash
# Persist a custom shared state/bus directory once (~/.config/hmux/config.json)
hmux config set --state-dir ~/.local/share/agent-bus
hmux config show --format text

# Preview and prune expired receipts/watches (use --bus-only inside sandboxes)
hmux gc --dry-run --format text
hmux gc --bus-only --max-age-days 14 --format text
```

---

## Install & Upgrade

### Option 1: Install from GitHub Release Bundles (Recommended, No `git clone` Needed)

Download `harness-mux-v0.7.1-bundle.tar.gz` (or `.zip`) from [GitHub Releases](https://github.com/xukp20/harness-mux/releases), extract it, and run:

```bash
# Install across all 5 harnesses (Codex, Claude, Gemini/AGY, DSH, Pi)
python scripts/install.py --target all --external-home ~/.gemini/config
```

Need only the CLI package? Download the wheel from Releases and run `python -m pip install harness_mux-0.7.1-py3-none-any.whl`.

### Option 2: Install from Source Checkout

[scripts/install.py](scripts/install.py) installs self-contained code trees, vendored runtime dependencies, and relative skill symlinks across selected harnesses (`--target codex|claude|pi|dsh|both|external|all`) without ever touching Codex's `config.toml`:

```bash
python scripts/install.py \
  --target all \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# Verify installed runtime and harness readiness
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py doctor
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py harness doctor --format text
```

### Upgrading from `codex-provider-runtime` (`cpr`)

- **Your existing data stays in place**: if `~/.codex/provider-runtime` already contains data, `hmux` reuses it automatically (no manual copy needed; if both legacy and new XDG directories contain data, `hmux` fails loudly instead of split-braining).
- **Drop-in `cpr` compatibility through `v0.x`**: the `cpr` command, `CPR_*` environment variables, and Python import shim remain functional in `v0.x` and are scheduled for removal in `v1.0.0`.
- **Optional remote update for existing git clones**: GitHub automatically redirects the old repository URL, or you can update your local remote directly:
  ```bash
  git remote set-url origin https://github.com/xukp20/harness-mux.git
  ```
- **Need `codex-delegation`?** Install it independently from [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation) (`python scripts/install.py --replace-legacy-link`).

---

## Safety Boundaries

- **No external server injection**: Never pushes or injects messages into Claude, Gemini/AGY, DSH, or Pi internal servers; online wakeups happen strictly via receiver-armed `wait --inbox`, and offline `mail` is 100% pull-only.
- **No silent host config edits**: `hmux harness doctor` is strictly read-only, and `hmux harness setup` defaults to preview mode (`--apply` creates a timestamped backup with `--revert` rollback).
- **Default Codex App preservation**: Connects to your running default Codex App control socket whenever reachable and never stops, restarts, or replaces it; in the default `managed` mode, starts an isolated managed server only when no control socket is exposed (switch to `app-only` to require an external control socket).
- **No silent provider switching**: Existing threads always route via their recorded provider; conflicting `--provider` flags abort before delivery.
- **No auto-approval of unknown native requests**: Unknown server-to-client requests remain unanswered and surface accurately as `waitingForInput`.
- **Mandatory `--external` attribution**: External mutations require `--as` or `--sender` and prefix outbound Codex messages with origin metadata.
- **Exclusive consumer leases & flush-before-commit**: Duplicate `--consumer` waiters exit `2`; wakeup output flushes to stdout before advancing on-disk cursors.

---

## Docs & Validation

### Detailed Documentation

- [docs/harnesses/README.md](docs/harnesses/README.md): Per-harness setup guides ([Codex](docs/harnesses/codex.md), [Claude Code](docs/harnesses/claude.md), [Gemini/AGY](docs/harnesses/gemini.md), [DSH](docs/harnesses/dsh.md), [Pi](docs/harnesses/pi.md)) & adapter extension guide
- [docs/architecture.md](docs/architecture.md): Dual-layer architecture, storage layout, and safety boundaries
- [docs/messaging.md](docs/messaging.md): Layer 2 reference (`mail`, `inbox`, `wait --inbox`, `gc`, `config`)
- [docs/usage.md](docs/usage.md): Full Layer 1 + Layer 2 CLI reference (thread lifecycle, send modes, `--reply-to`, multiplexed `wait`)
- [docs/multi-node.md](docs/multi-node.md): Multi-node SSH, heterogeneous Linux/macOS/Windows interop, and optional shared `busDir` guide
- [docs/tunnel.md](docs/tunnel.md): On-demand loopback-only OpenSSH reverse tunnel manager (`hmux tunnel setup / up / down / status / list`)
- [docs/drivers.md](docs/drivers.md): Equal Layer 1 multi-harness `SessionDriver` guide (`--harness codex|claude|pi|agy|dsh`, detached runner, multiplexed `wait`)
- [docs/windows.md](docs/windows.md): Windows platform guide (standalone managed server, Desktop `stdio://` behavior, dual-instance coexistence & Layer 2 communication, troubleshooting)
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md)

### Test Suite & Exit Codes

```bash
# Run core unit, offline mail, live doorbell, sandbox bus, harness, installer, and multi-node tests
pytest -v

# Run full suite including native Codex binary mock App Server integration tests
HMUX_TEST_BINARY=/path/to/codex pytest -v
```

| Exit Code | Meaning |
| --- | --- |
| `0` | Success; single-thread `wait` completed/idle; multi-target `wait` delivered events (inspect `worst`: `info` \| `warning` \| `error`) |
| `1` | Runtime, transport, or native RPC error |
| `2` | Usage error, unseen recipient without `--new`, unauthorized ack, identity conflict, or duplicate `--consumer` lease |
| `3` / `4` / `6` | Single-thread `wait` target is `failed` / `interrupted` / `waitingForInput` |
| `5` | Wait timed out |
| `7` | Cross-node write lost SSH transport (`delivery_unknown`); inspect or safely retry with the same `--request-id` |
| `130` | Client interrupted (remote task may still be running) |

### Compatibility

- **Python**: `3.11+`
- **OS**: Linux / macOS (native `AF_UNIX SOCK_DGRAM` doorbells + direct WebSocket RPC), Windows (stat-polling fallback + native Codex byte-proxy transport + private ACL socket directory)
- **Backward Compatibility**: Keeps the `cpr` alias, `CPR_*` env vars, `--sender`, and single-thread `wait` JSON and exit codes throughout `v0.x`.

---

## Community, Feedback & License

- **Issues & Feature Requests**: Open an issue on [GitHub Issues](https://github.com/xukp20/harness-mux/issues).
- **Community Recognition**: Thanks to the [LINUX DO](https://linux.do/) community for feedback and discussion; this project is shared in the community `#开源推广` section.

<p align="center">
  Released under the <a href="LICENSE">MIT License</a>.
</p>
