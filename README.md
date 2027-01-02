<div align="center">

# `harness-mux` (`hmux`)

**Unified multi-harness agent runtime (`codex`, `claude`, `pi`, `agy`, `dsh`, `opencode` + universal `acp`), zero-intrusion collaboration bus (`mail` + `inbox`), and on-demand SSH reverse tunnels across Linux, macOS, and Windows.**

<p>
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p>
  <img src="https://img.shields.io/badge/version-1.3.1-blue?style=flat-square" alt="Version 1.3.1" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/harnesses-Codex%20%7C%20Claude%20%7C%20Gemini%20%7C%20DSH%20%7C%20Pi%20%7C%20OpenCode%20%7C%20ACP-0f766e?style=flat-square" alt="Codex, Claude, Gemini, DSH, Pi, OpenCode, ACP" />
  <img src="https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-1f2937?style=flat-square" alt="Linux, macOS, Windows" />
  <img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#what-it-does">What It Does</a> ·
  <a href="#supported-harnesses">Harnesses</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#install">Install</a> ·
  <a href="#documentation">Docs</a>
</p>

</div>

<p align="center">
  <img src="assets/diagrams/en/overview-architecture.png" alt="Harness Mux architecture overview" width="100%" />
</p>

---

## New in v1.3.1

AGY App now checks long inputs against the matching full transcript entry, avoiding false history divergence when the compact log clips a message. Missing or inconsistent entries still prevent confirmation.

## New in v1.3.0

- **Native OpenCode driver**. Start a session with `hmux create --harness opencode --message "Check test coverage" --wait`. The existing ACP profile remains available. [OpenCode guide](docs/drivers.md#opencode)
- **Batched Codex notifications**. Use `hmux queue publish` to let routine results from the same source across topics share one pending notification. Read a batch and acknowledge each event separately. Existing `send --mode queue` behavior is unchanged. [Queue guide](docs/codex-queue.md)
- **Failure alerts for local workers.** Add `--notify-failure "$CODEX_THREAD_ID"` to a local non-Codex `create`, `send` or `fork` with a message. After recording `failed`, `permission_denied` or `delivery_unknown`, the runner publishes one failure event keyed by turn to the local Codex queue. Only the harness, session, turn and status are sent. Success, interruption and input requests stay silent. The option applies to that turn only. Delivery is best effort. Check `hmux read` for unconfirmed delivery and use `hmux status` if the runner itself dies.

## What It Does

`harness-mux` connects multiple AI coding agents on one machine or across Linux / macOS / Windows hosts — **without patching host agents or running any public relay daemon**:

1. **Equal Layer 1 Multi-Harness Drivers + Universal ACP (`--harness`)**: Drive 6 zero-adapter native harnesses (`codex`, `claude`, `pi`, `agy`, `dsh`, `opencode`) plus any [Agent Client Protocol (ACP)](https://agentclientprotocol.com) CLI (`--harness acp --agent <profile>`) locally or over SSH through one CLI (`create`, `send`, `list --harness all`, `read`, `status`, `watch`, `interrupt`, `fork`, `wait`). Non-Codex harnesses require **zero `codex` binary**; Codex keeps its native `app-server` SSOT and lets your official subscription Codex App coexist with isolated third-party provider servers.
2. **Zero-Intrusion Layer 2 Collaboration Bus (`mail` + `inbox`)**: Connect any combination of agents via **pull-only offline `mail`** (never interrupts; constant 4 files per scope) or **receiver-armed live `inbox` doorbells** (POSIX `AF_UNIX` datagram with automatic polling fallback; single-directory `busDir` isolation for sandboxes; never injects into external agent servers).
3. **Zero-Daemon Cross-OS Multi-Node & Reverse Tunnels (`hmux node` / `hmux tunnel`)**: Route across Linux, macOS, and Windows over your existing OpenSSH config (`~/.ssh/config`, keys, `ProxyJump`). NAT-bound laptops and desktops can expose loopback-only reverse tunnels on demand via `hmux tunnel up` (with optional user-level login auto-start via `hmux tunnel autostart`).
4. **Safe by Default & Resilient Across CLI Updates**: Read-only diagnostics (`doctor`, `harness doctor`), preview-first mutations (`--dry-run` + deterministic `planHash`), exclusive consumer wait leases, and shallow generic JSON/text fallback (`schemaFallback`) so upstream CLI format changes never silently drop output.

---

## Supported Harnesses

<p align="center">
  <img src="assets/diagrams/en/supported-harnesses.png" alt="Supported Agent Harnesses" width="100%" />
</p>

| Harness | Layer 1 Driver (`--harness`) | Layer 2 Bus (`mail` / `inbox`) | Verified CLI / Profiles | Setup Guide |
| --- | --- | --- | --- | --- |
| **Codex** | Native `app-server` SSOT + multi-provider isolation | Full (`agent-mailbox`) | `0.162.0` – `0.174.0` (earlier Win/Linux/macOS checks)<br>`0.177.3` (local Linux schema checks and isolated tests) | [docs/harnesses/codex.md](docs/harnesses/codex.md) |
| **Claude Code** | Native detached CLI (`stream-json`, `fork`, `--permission-mode`) | Full (`agent-mailbox`) | `2.1.337` – `2.1.339` (Win/Linux/macOS) | [docs/harnesses/claude.md](docs/harnesses/claude.md) |
| **Gemini / AGY** | App sidecar or detached CLI (`agy` `stream-json`, `--effort`, `--permission-mode`) | Full (`agent-mailbox`) | `agy 1.5.26` (Win/Linux/macOS) | [docs/harnesses/gemini.md](docs/harnesses/gemini.md) |
| **DSH** | Native detached CLI (`--profile headless --json`, `--permission-mode`) | Full (`agent-mailbox`) | `0.2.2-rc.5` (Win/Linux/macOS) | [docs/harnesses/dsh.md](docs/harnesses/dsh.md) |
| **Pi** | Native detached CLI (`--mode json`, `--provider`, `--effort`, `fork`) | Full (`agent-mailbox`) | `0.73.0`, `1.8.0` (Win/Linux/macOS) | [docs/harnesses/pi.md](docs/harnesses/pi.md) |
| **OpenCode** | Native detached CLI (`run --format json`) | Full (`hmux` CLI) | Tested with CLI fixtures | [OpenCode guide](docs/drivers.md#opencode) |
| **ACP (Universal)** | Pure-stdlib ACP JSON-RPC 2.0 over stdio (`--harness acp --agent <profile>`) | Full (`hmux` CLI) | Built-in: `cursor`, `opencode`, `copilot`, `gemini-cli`, `qwen`, `droid` + custom `config.json` | [docs/drivers.md](docs/drivers.md) |
| **Shell / CI** | — | Full (`hmux` CLI) | Any POSIX / PowerShell | [docs/harnesses/README.md](docs/harnesses/README.md) |

> Run `hmux harness doctor --format text` for a read-only check of all six native drivers and local ACP profiles. OpenCode uses the CLI directly and needs no skill installation. For hosts with skill adapters, preview setup with `hmux harness setup <name>` and restore a backup with `--revert`. Version numbers above are tested examples.

---

## Quick Start

### 1. Drive Any Harness Locally or Remotely (Layer 1)

```bash
# Launch a detached Claude or Pi session (no codex binary needed)
hmux create --harness claude --cwd /abs/repo --permission-mode accept-edits \
  --message "Audit the auth changes and end with READY." --consumer lead --wait

# Follow up idempotently and wake on a marker (line or substring)
hmux send --session <SESSION_ID> --message "Add unit tests." --request-id req-2 --consumer lead
hmux wait --session claude:<SESSION_ID> --wake-on-marker READY --marker-match substring --consumer lead

# List sessions across all harnesses, watch live (read-only), or drive ACP agents
hmux list --harness all --limit 10 --format text
hmux watch --session last --format text
hmux create --harness acp --agent cursor --cwd /abs/repo --message "Review diff" --wait --format quiet
git diff | hmux send --session last --message-file - --message "Check edge cases" --wait --format quiet
hmux create --harness claude --ephemeral --wait --format quiet --message "Summarize README.md"
hmux --node mac-mini create --harness pi --provider openai --model gpt-5 --message "Run checks" --wait
```

### 2. Peer Messaging: Offline Mail & Live Doorbells (Layer 2)

```bash
# Offline pull-only mail (zero interruption; --new required for unseen recipients)
hmux mail send --as worker-a --scope myproj --to lead --new --subject "Stage 1 ready" --body "See report.md"
hmux mail check --as lead --scope myproj --format text
hmux mail read --id m-1 --scope myproj --format md
hmux mail ack --as lead --scope myproj --id m-1

# Online receiver-armed doorbell (zero CPU polling on POSIX, auto fallback on Windows/sandboxes)
hmux wait --inbox coord --inbox-kind blocked --inbox-kind milestone --consumer lead --timeout 3600
hmux inbox push --as worker-a --channel coord --kind milestone --summary "Tests green" --request-id ev-1
```

### 3. On-Demand Reverse SSH Tunnel (NAT Workstations)

```bash
# Preview adaptive setup, then start a loopback-only reverse tunnel to a bridge host
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --dry-run --format text
hmux tunnel up win-laptop --register-as win-laptop --remote-os windows --reconnect
hmux tunnel status win-laptop
hmux tunnel down win-laptop
```

### 4. Multi-Provider Codex Isolation

```bash
# Keep official Codex App untouched while running an isolated third-party provider thread
hmux create --provider my-provider --title "Deep Audit" --cwd /abs/repo --model gpt-6.2-sol --effort high
hmux send --thread <WORK_THREAD> --message "Verify edge cases" --reply-to <OFFICIAL_LEAD_THREAD>
hmux models --provider my-provider --format text
hmux read --thread <WORK_THREAD> --last --format quiet
```

Codex rejects `--permission-mode` with exit `2`. Tasks use full access with no approval prompts. See [Codex threads](docs/codex-threads.md) for archive, restore and potentially billable asynchronous compaction.

---

## Install

### Option 1: Portable Release Bundle (Recommended, Installs Skills and Dependencies)

Download `harness-mux-v1.3.1-bundle.tar.gz` (or `.zip`) from [GitHub Releases](https://github.com/xukp20/harness-mux/releases), extract it, and run:

```bash
python scripts/install.py --target all --external-home ~/.gemini/config
```

### Option 2: CLI Wheel Only

```bash
python -m pip install harness_mux-1.3.1-py3-none-any.whl
hmux doctor
```

### Explicit One-Line Upgrade (No Silent Auto-Updates)

```bash
hmux upgrade --check --format text          # Read-only check against latest GitHub Release
hmux upgrade --format text                  # Download, verify SHA256SUMS.txt, upgrade tool-sources & wheel
hmux upgrade --from-file ./bundle.tar.gz    # Offline upgrade for air-gapped hosts
hmux --node mac-local upgrade --format text # Push verified bundle over SSH to a registered node
```

> **Upgrading from 0.x? Install 0.10.3 first.** Drain pending writes and [migrate launchers and settings](docs/session-organization.md#upgrade-and-rollback) before running `hmux upgrade --version 1.0.0 --accept-breaking`. Direct pip wheel installs bypass the guard.

---

## Documentation

| Guide | What It Covers |
| --- | --- |
| [Session organization](docs/session-organization.md) | Tags, origins, titles, message prefixes, Codex sections and reversible archives |
| [Multi-Harness Drivers](docs/drivers.md) | Layer 1 `--harness codex\|claude\|pi\|agy\|dsh\|opencode\|acp`, ACP profiles & invariants, capability matrix, `watch` vs `wait`, `schemaFallback` |
| [Codex queue and event batches](docs/codex-queue.md) | Group routine job results, acknowledge each event and preserve user input order |
| [Codex Layer 1 Threads](docs/codex-threads.md) | Codex `doctor`, `server`, `create/fork/resume`, `send --mode`, `--reply-to`, `defaultProviderMode`, `--external` attribution |
| [Offline Mail](docs/mail.md) | Layer 2 pull-only `hmux mail` (`send/check/list/read/ack`), `--scope`, `--broadcast`, `--notify-inbox`, 64 KiB cap |
| [Online Wakeups & `wait`](docs/inbox-wait.md) | `hmux inbox`, single & multi-target `wait`, `--consumer` leases, `--wake-on-marker`, `--doorbell`, exit codes (`0`–`130`) |
| [Messaging & 4-Skill Overview](docs/messaging.md) | Layer 2 overview, Mail vs Inbox comparison, 4 orthogonal skills (`agent-mailbox`, `hmux-sessions`, `codex-provider-external`, `codex-provider-tasks`) |
| [Multi-Node & Cross-OS](docs/multi-node.md) | Zero-daemon SSH JSON-RPC, 4-layer model (`node` / `provider` / `harness` / `session`), optional shared `busDir` |
| [Reverse SSH Tunnels](docs/tunnel.md) | `hmux tunnel setup / up / down / status / list`, bridge loopback checks, ephemeral registration, user-level `tunnel autostart` |
| [Ops, Config, GC & Upgrade](docs/ops-and-config.md) | Persistent `config`, 1.0 migration, `hmux gc`, explicit `hmux upgrade`, standalone `codex-delegation` |
| [CLI Topic Index](docs/usage.md) | Global flags summary and quick links to all focused task references |
| [Architecture & Safety](docs/architecture.md) | Storage layout, multi-provider Codex isolation, doorbell internals, safety boundaries |
| [Windows Platform Guide](docs/windows.md) | Codex Desktop `stdio://` coexistence, Win32 ACL socket security, PowerShell / OpenSSH tips |
| [Per-Harness Setup](docs/harnesses/README.md) | Dedicated guides for [Codex](docs/harnesses/codex.md), [Claude Code](docs/harnesses/claude.md), [Gemini/AGY](docs/harnesses/gemini.md), [DSH](docs/harnesses/dsh.md), [Pi](docs/harnesses/pi.md) |

Additional references: [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md)

---

## Related Projects & Acknowledgments

- **[Agent Client Protocol (ACP)](https://agentclientprotocol.com)** — open JSON-RPC protocol for driving coding agents over stdio, supported directly by `hmux --harness acp --agent <profile>`.
- **[`openclaw/acpx`](https://github.com/openclaw/acpx)** — headless ACP CLI client whose ergonomics (`--format quiet`, stdin piping, read-only session streaming, ACP lifecycle edge cases) inspired several CLI improvements in `v0.9.0`.
- **[`xukp20/codex-delegation`](https://github.com/xukp20/codex-delegation)** — companion repository for native Codex subagent delegation prompts.

---

## Validation, Compatibility & License

- **Run tests**: `pytest -v` (or `HMUX_TEST_BINARY=/path/to/codex pytest -v` for live native Codex App Server tests).
- **Requirements**: Python `3.11+` on Linux, macOS, and Windows.
- **Feedback & Community**: Report issues on [GitHub Issues](https://github.com/xukp20/harness-mux/issues). Thanks to the [LINUX DO](https://linux.do/) community for feedback and discussion.

<p align="center">
  Released under the <a href="LICENSE">MIT License</a>.
</p>
