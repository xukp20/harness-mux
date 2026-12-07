<div align="center">

# `harness-mux` (`hmux`)

**A symmetric local & multi-node agent collaboration bus (`mail` + `inbox` doorbells) and provider-isolated native Codex task runtime.**

<p>
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p>
  <img src="https://img.shields.io/badge/version-0.4.1-blue?style=flat-square" alt="Version 0.4.1" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/agents-Codex%20%7C%20Claude%20%7C%20Gemini-0f766e?style=flat-square" alt="Codex, Claude, Gemini" />
  <img src="https://img.shields.io/badge/transport-AF__UNIX%20%2B%20JSON--RPC-1f2937?style=flat-square" alt="AF_UNIX + JSON-RPC" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#why-this-exists">Why This Exists</a> ·
  <a href="#the-4-skills--how-they-fit-together">4 Skills</a> ·
  <a href="#under-the-hood">Under the Hood</a> ·
  <a href="#multi-node--cross-os-extension-optional">Multi-Node</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#install">Install</a> ·
  <a href="#safety-boundaries">Safety</a> ·
  <a href="#docs--validation">Docs &amp; Validation</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/en/overview-architecture.png" alt="Harness Mux architecture overview" width="100%" />
</p>

---

## Why This Exists

Running multiple AI coding agents locally (**Gemini 4 Neon / AGY**, **Claude Code / Opus**, **Codex Sol / Astra**, and automation scripts) runs into three recurring gaps:

1. **Native cross-model orchestration**: Gemini 4 Neon and Claude Opus shine at architectural planning, creative ideation, and big-picture design, yet high freedom can lead to overconfident drift during implementation. Meanwhile, Codex (**Sol** / **Astra**) remains unmatched for precise execution, deep code review, and scientific/mathematical rigor when given clear instructions. `hmux` wraps Codex App Server's native JSON-RPC protocol into clean skill scripts so external agents or peer Codex sessions communicate directly and natively — bypassing Codex CLI or Desktop UI wrappers.
2. **Breaking Codex's single-provider lock-in**: Modern Codex binds each thread to one fixed provider, and the App Server behind Codex CLI / Desktop App only interacts with threads matching the active provider in `config.toml` — preventing users from combining an official subscription with third-party providers in one workflow. With `hmux`, you keep your **official subscription logged into Codex CLI / Desktop App** for the full native experience, while `hmux` manages isolated background **third-party provider App Servers** that interoperate seamlessly with your official threads (`send`, `fork`, `--reply-to`, and multiplexed `wait`).
3. **Zero-intrusion peer communication (live wakeups + pull-only mail)**: External agents join on equal footing without changing a single line of host agent code. Use **live `inbox` doorbells** (the receiver simply arms a built-in background bash `hmux wait` command — zero external server injection, zero safety risk) or **pull-only offline `mail`** (zero interruption, read and acknowledge on demand).

<p align="center">
  <img src="assets/diagrams/en/multi-provider-isolation.png" alt="Breaking Codex Single-Provider Lock-In: Official App + Isolated Third-Party" width="100%" />
</p>

---

## The 4 Skills & How They Fit Together

This repository ships **three skills**. They share one venv-free CLI (`scripts/run.py` / `hmux`), one neutral shared state directory, and one symmetric `--as` identity and cursor model:

| Skill | Installed On | Layer & Core Capabilities | Distinction & Handoff |
| --- | --- | --- | --- |
| **`agent-mailbox`** | Codex, Claude, Gemini/AGY | **Layer 2 universal collaboration bus**: pull-only offline `mail` (direct, multi-recipient, broadcast, per-reader ack, threads), live `inbox` + `wait --inbox`, and `gc` | **Zero Codex dependency**; symmetric agent-to-agent messaging only — does **not** control Codex threads |
| **`codex-provider-external`** | Claude, Gemini/AGY, Codex | **Layer 1 external Codex control**: inspect, create, fork, send, interrupt, and multiplex-wait local Codex threads with `--external --as <NAME>` | Built specifically for **non-Codex agents driving local Codex**; enforces explicit origin attribution on all mutations |
| **`codex-provider-tasks`** | Codex | **Layer 1 Codex multi-provider orchestration**: isolated extra-provider servers, per-task model/effort/context-window overrides, `--reply-to` delivery | Use when **explicit provider routing, per-task overrides, or missing built-in ops** are needed; ordinary default tasks stay on built-in App tools |

### Choosing a Delivery Mode

| Primitive | Mechanism | Interrupts Receiver? | Best For |
| --- | --- | --- | --- |
| **`hmux mail`** | Scoped append-only JSONL (4 fixed files) | **Never** (100% pull-only) | Async handoffs, architectural rulings, broadcast announcements |
| **`hmux inbox` + `wait --inbox`** | Append-only JSONL + `AF_UNIX` doorbell | **Only when receiver arms `wait`** | Real-time blockers, milestones, urgent mail pointers (`--notify-inbox`) |
| **`hmux send` / `wait --thread`** | Native Codex App Server JSON-RPC | Directly drives Codex thread | Orchestrating Codex from Gemini/Claude & cross-provider workflows |

### Symmetric Collaboration Matrix (Never Injects External Agent Servers)

| Direction | Online Wake (Receiver-Armed) | Offline Pull-Only | Native Thread Control |
| --- | --- | --- | --- |
| **Codex <-> Codex (incl. Cross-Provider)** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` / `fork` / `--reply-to` |
| **Gemini (AGY) / Claude -> Codex** | `inbox push` + `wait --inbox` | `mail send` / `check` | `send` (`--external --as`) |
| **Codex -> Gemini (AGY) / Claude** | `inbox push` wakes its `wait` | `mail send` / `check` | Never injects external server |
| **Gemini <-> Gemini / Claude** | `inbox push` wakes its `wait` | `mail send` / `check` | Never injects external server |

---

## Under the Hood

<p align="center">
  <img src="assets/diagrams/en/wakeup-and-messaging.png" alt="Messaging Flows: Live Doorbell Wakeups vs Pull-Only Offline Mail" width="100%" />
</p>

`hmux` is engineered around **zero host intrusion, zero polling waste, and O(1) file count**:

- **Zero-intrusion background wakeup loop**: AGY, Claude Code, and Codex keep their native workflows completely untouched — an agent simply runs a standard background bash command (`hmux wait ...`). On Linux/macOS, inbox listeners block on POSIX `AF_UNIX SOCK_DGRAM` doorbells (zero CPU polling; automatic stat-poll fallback on Windows). One process can multiplex **N cross-provider Codex threads + semantic markers (scanning only `agentMessage` outside Markdown code fences) + multiple inbox channels**.
- **Flush-before-commit cursors & exclusive leases**: Each `--consumer` holds a non-blocking exclusive lease lock (duplicate waiters exit `2`). On wakeup, `hmux wait` **drains all ready events as JSON and flushes stdout to wake the host agent before atomically advancing `cursors/<consumer>.json`**, deduplicating sticky error states so restarts neither drop events nor spin in loops.
- **Constant O(1) storage & neutral state directory**: Each `mail/<scope>/` always contains exactly **4 files** (`messages.jsonl`, `acks.jsonl`, `readers.json`, `.lock`). Payloads are capped (`64 KiB` mail body, `16 KiB` inbox event; large artifacts pass via `--ref` / `--details-path`). Persist a clean neutral shared directory via `hmux config set --state-dir` so pure Layer 2 usage never creates or touches `~/.codex`.

See [docs/architecture.md](docs/architecture.md) and [docs/messaging.md](docs/messaging.md) for the full design.

---

## Multi-Node & Cross-OS Extension (Optional)

<p align="center">
  <img src="assets/diagrams/en/multi-node-topology.png" alt="Multi-Node & Cross-OS Topology: 4-Layer Entity Model, Zero-Daemon SSH JSON-RPC, and Optional Shared Bus" width="100%" />
</p>

Single-machine usage stays **100% unchanged** (omit `--node` for local work). When collaborating across machines or heterogeneous **Linux / macOS / Windows** hosts, opt into multi-node mode with **zero persistent broker daemons and zero open listening ports**:

- **Four-layer orthogonal model**: cleanly separates **Machine (`node`)**, **Codex Provider Server (`provider`)**, **Agent Harness (`harness`)**, and **Session vs Logical Address**. Run `hmux node inventory --node all --format text` to locate remote Codex threads, providers, channels, and daemon-free `presence` (`armed` / `recent` / `stale`) across hosts.
- **Object ownership + automatic routing**: Layer 1 (Codex threads) always belongs to a `node` over SSH; Layer 2 (`mail` / `inbox` / `presence`) belongs to a `bus` — nodes sharing a declared CephFS/NFSv4 `busDir` read/write directly (POSIX `fcntl` locking + hybrid wake), while non-shared or cross-OS nodes route transparently over UTF-8 SSH JSON-RPC envelopes (zero remote shell interpolation; Windows automatically skips `ControlMaster`).
- **Two-phase cross-node multiplexed `wait`**: remote waits run in `peek` mode returning a `commitToken`; the local caller flushes `stdout` first, commits the winning cursor (`at-least-once` + event ID dedup), and cancels sibling waits immediately via cross-platform `stdin` EOF. Uncertain SSH disconnects (`exit 255`) on writes return `delivery_unknown` (exit `7`) for safe retry with the same `--request-id`.

See [docs/multi-node.md](docs/multi-node.md) for setup, asymmetric topologies (laptops need no local `sshd`), shared-FS guardrails, and security boundaries.

---

## Quick Start

Pure Layer 2 commands (`mail`, `inbox`, `gc`, and inbox-only `wait`) require **no `codex` binary**.

### 1. Offline Pull-Only Mail (Any Agent Combination)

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
  --wake-on-marker "::cpr:escalate" --wake-on-marker "::cpr:done" \
  --consumer agy-main --timeout 0
```

### 3. Provider-Isolated Codex Orchestration (Official App + Third-Party Background Server)

```bash
# Check version, state directory, scopes, and App Server health
hmux doctor

# Keep your official Codex App untouched while spinning up an isolated third-party provider thread
hmux create --provider my-provider --title "Stage 2 Audit" --cwd /abs/project \
  --model gpt-6.2-sol --effort high --context-window 100000 --request-id create-1

# External agent (Gemini / Claude) sends an attributed brief and waits for terminal completion
hmux --external --as Antigravity send --thread THREAD_ID \
  --message-file /abs/path/brief.txt --mode followup --wait --request-id send-1

# Dispatch across providers and auto-deliver the result back to your official App lead thread
hmux send --thread WORK_THREAD --message "Run stage 2 verification" \
  --reply-to OFFICIAL_LEAD_THREAD --request-id dispatch-1
```

### 4. Neutral Shared State Directory & Hygiene

```bash
# Persist a clean custom state directory once (~/.config/hmux/config.json; zero pollution in agent homes)
hmux config set --state-dir ~/.local/share/agent-bus
hmux config show --format text

# Preview and prune expired receipts/watches (skips active locks & live PIDs; never touches mail/ or cursors/)
hmux gc --dry-run --format text
hmux gc --max-age-days 14 --format text
```

---

## Install

### Option 1: Install from GitHub Release Bundles (Recommended, No `git clone` Needed)

Download the matching tar.gz or zip bundle from [GitHub Releases](https://github.com/xukp20/codex-provider-runtime/releases), extract it, and run `python scripts/install.py --target both` from the extracted directory. Add `--external-home ~/.gemini/config` for Gemini/AGY. For just the CLI, install the release wheel with `python -m pip install <wheel-file>`.

### Option 2: Install from Source Checkout

Use [scripts/install.py](scripts/install.py) to install self-contained code trees, vendored runtime dependencies, and relative skill symlinks across Codex, Claude, and Gemini/AGY without touching your Codex configuration:

```bash
python scripts/install.py \
  --target both \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# Verify installed version and runtime health
python -I -B ~/.codex/tool-sources/harness-mux/scripts/run.py doctor
```

---

## Safety Boundaries

- **No external server injection**: Never pushes or injects messages into AGY/Gemini or Claude internal servers; online wakeups happen strictly via receiver-armed `wait --inbox`, and offline `mail` is 100% pull-only.
- **Default Codex App preservation**: Connects to your running default Codex App Server and never stops, restarts, or replaces it.
- **No silent provider switching**: Existing threads always route via their recorded provider; conflicting `--provider` flags abort before delivery.
- **No auto-approval of unknown native requests**: Unknown server-to-client requests remain unanswered and surface accurately as `waitingForInput`.
- **Mandatory `--external` attribution**: External mutations require `--as` or `--sender` and prefix outbound Codex messages with origin metadata.
- **Exclusive consumer leases & flush-before-commit**: Duplicate `--consumer` waiters exit `2`; wakeup output flushes to stdout before advancing on-disk cursors.

---

## Docs & Validation

### Detailed Documentation

- [docs/architecture.md](docs/architecture.md): Dual-layer architecture, storage layout, and safety boundaries
- [docs/messaging.md](docs/messaging.md): Layer 2 reference (`mail`, `inbox`, `wait --inbox`, `gc`, `config`)
- [docs/usage.md](docs/usage.md): Full Layer 1 + Layer 2 CLI reference (thread lifecycle, send modes, `--reply-to`, multiplexed `wait`)
- [docs/multi-node.md](docs/multi-node.md): Multi-node SSH, heterogeneous Linux/macOS/Windows interop, and optional shared `busDir` guide
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md)

### Test Suite & Exit Codes

```bash
# Run core unit, offline mail, live doorbell, multiplexed wait, installer, and multi-node tests
pytest -v tests/test_config.py tests/test_mail.py tests/test_inbox_and_multi_wait.py tests/test_tasks.py tests/test_transport.py tests/test_install.py tests/test_multi_node.py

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
- **Backward Compatibility**: Keeps the `cpr` alias, `--sender`, and single-thread `wait` JSON and exit codes. Install the separate `codex-delegation` skill for native subagent guidance.

---

## Community, Feedback & License

- **Issues & Feature Requests**: Open an issue on [GitHub Issues](https://github.com/xukp20/codex-provider-runtime/issues).
- **Community Recognition**: Thanks to the [LINUX DO](https://linux.do/) community for feedback and discussion; this project is shared in the community `#开源推广` section.

<p align="center">
  Released under the <a href="LICENSE">MIT License</a>.
</p>
