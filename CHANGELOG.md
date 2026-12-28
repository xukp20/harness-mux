# Changelog

**English** | [简体中文](CHANGELOG.zh-CN.md)

Release history for [Harness Mux](https://github.com/xukp20/harness-mux), formerly `codex-provider-runtime`.

## [1.3.1] - 2026-12-28

- AGY App now checks long inputs against the matching full transcript entry, avoiding false history divergence when the compact log clips a message. Missing or inconsistent entries still prevent confirmation.

## [1.3.0] - 2026-12-28

- **[Native OpenCode driver](docs/drivers.md#opencode)** adds `--harness opencode`, validates session IDs and completion events, and keeps the existing ACP profile available.
- **[Batched Codex notifications](docs/codex-queue.md)** let routine results share a queued notification via `queue publish`. Inspect outstanding batches with `queue batches`, read with `queue inbox` and acknowledge each event with `queue ack`. Remote nodes need `codexQueueBatchesV1`. Existing `send --mode queue` behavior is unchanged.
- **Queue and wait reliability** fixes blocked receipt writes under contention, delivery checks timing out on long histories and premature wakeups from incomplete interruption snapshots.
- **Portability** improves executable and configuration discovery and preserves LF bytes on Windows.
- **Session adoption** serializes concurrent attempts to adopt the same Antigravity App conversation and checks for conflicts first.
- **Promotion** requires three-platform push CI for the exact `dev` commit and PR checks before merging into `main`. See [Contributing](CONTRIBUTING.md).

## [1.2.0] - 2026-12-19

- **Multi-project Antigravity App sidecars, lightweight notifications & session adoption**: keep the default `hmux` sidecar isolated while optionally attaching additional App projects via `hmux agy-app projects|attach|detach`, selecting target projects via `create --app-project` or `config set --agy-app-project`. Send lightweight same-project agent notifications (without `--as-user` or history/`Stop` checks) via `hmux agy-app notify`, or explicitly adopt an idle manual App conversation with history intact via `hmux agy-app adopt`.
- **Automatic full-text transcript recovery**: when Antigravity App truncates long replies (`truncated_fields`) in compact `transcript.jsonl`, `hmux` automatically reads the complete untruncated reply from the line-aligned `transcript_full.jsonl` (or surfaces explicit `truncated: true` and `completionWarning` if unavailable). Includes the foreground completion vs. native background task wakeup separation fix.
- **Exact turn wait/read, 4-state recovery & delta-only digest**: non-Codex drivers now support `wait --turn`, `wait --request-id`, `wait --from-now`, and `read --turn` / `read --request-id`. Added read-only `hmux recover --request-id` (`accepted` / `delivered` / `completed` / `failed` / `delivery_unknown`) with automatic dead-runner App reconciliation, and `hmux digest --consumer` to summarize only changed progress, blockers, and unread blocking mail.
- **Cross-node RPC support**: `create --app-project`, `read/wait --turn|--request-id|--from-now`, `recover`, `digest`, and `agy-app notify` work over `--node` with explicit capability negotiation (`agyAppProject`, `agyAppNotify`, `driverReadTurn`, `driverWaitTurn`, `requestRecover`, `sessionDigest`).

## [1.1.0] - 2026-12-16

- Antigravity App joins the `agy` harness through the official sidecar. Use create, send, list, status, read, wait and watch with either backend. Existing CLI sessions stay on CLI.
- Choose a backend at creation or configure the default for new sessions. Explicit remote selection requires a capable peer. App turns retain their project and check input history, completion signals and observed model.
- Added setup diagnostics, receipt recovery and concurrent send guards. Native App interrupt, fork and per-turn permission changes are unavailable. See [setup and limitations](docs/harnesses/gemini.md#agy-app).
- Updated inbox and mail guidance and included the post-1.0 Codex compatibility fixes.

## [1.0.0] - 2026-12-12

**Direct pip upgrades from 0.8–0.10.2 wheels bypass the installer guard. Upgrade to 0.10.3 first.**

### Breaking Changes

- Use `hmux` and the `harness_mux` Python package. Removed `cpr`, `codex_provider_runtime`, `CPR_*` fallback, implicit legacy config reads, `--remote-cpr` and SSH retries with the old command. Conflicting legacy source trees or skill links stop installation with migration guidance.
- `--external` still requires explicit identity but now preserves the message body by default. Opt into `--message-prefix minimal` or a template. New external receipts bind the raw request, identity, explicit prefix and reply destination. Retrying an unversioned external receipt exits `2`.

### Session organization and recovery

- Tag, track origin and rename by full ID across six harnesses. `list`, `snapshot`, `ui` and `search` filter before limiting results. The UI adds `r` and `t`. Claude, Pi and title-capable ACP adapters can receive native titles.
- Codex adds `section list/create/move` with automatic placement off by default. Creation records the thread ID before naming or moving it. `cleanup` previews by default and skips manual takeovers, Pinned threads and uncertain subtrees. Undo `--apply` archives with `unarchive --manifest`.
- Queue the first Codex message on `create`, `fork` or `resume`. Remote requests negotiate new capabilities and reject unsupported options on older peers. Uncertain deliveries retain available batch recovery details.

### 0.10.3 → 1.0.0

1. Run `hmux upgrade --version 1.0.0 --check` on each node. [Migrate launchers, environment and config](docs/session-organization.md#upgrade-and-rollback). A redundant equal `remoteCpr` warns on read and disappears on the next config write.
2. Drain writes, resolve pending receipts, then run `hmux upgrade --version 1.0.0 --accept-breaking`. Local and remote upgrades require confirmation even with `--force`. Mail, cursors, receipts, sessions and the install lock keep their paths.
3. Before downgrading, drain writes again and verify outcomes. 0.10.x ignores the separate Codex organization index. External receipts cannot reliably replay across major versions.

## [0.10.3] - 2026-12-12

- Local and remote major upgrades now require `--accept-breaking`, even with `--force`. Run `hmux upgrade --check` or `--dry-run` locally to review legacy configuration, `CPR_*` variable names, `cpr` launchers and pending external receipts before upgrading.

## [0.10.2] - 2026-12-12

- `hmux ui` batches repeated navigation keys and redraws lines without clearing the screen. Added page, first-row and last-row shortcuts.
- Interactive `ui` hides `notLoaded` sessions by default. Filter cached sessions by state, harness, node or keyword. Both `snapshot` and `ui` accept `--state all|loaded|active`. Snapshots and piped output still include all states by default.

## [0.10.1] - 2026-12-12

- Fixed read-only endpoint discovery (`snapshot`, `ui`, `search`, `queue`) rejecting official Codex `app-server-control.sock` symlinks on POSIX when both the control directory and resolved daemon directory are private to the current user (`0700`).
- Avoided emitting a spurious `unsafeEndpoint` warning when no managed provider runtime directory exists yet.

## [0.10.0] - 2026-12-12

- ACP v1 prefers `session/resume`, isolates replay during `session/load` and reports single-turn adapters. It validates model, mode, effort and speed before prompting, reports the effective permission policy and accepts target-defined stdio MCP profiles per turn.
- Added read-only `snapshot`, terminal `ui` and `snapshot --events --format jsonl` across nodes. They report gaps and partial coverage without starting services or advancing wait cursors. Index-only reads, per-turn tiers and exact forks check the connected Codex server's handshake.
- Codex `send --mode queue` uses the native queue when supported. Added `queue list/check/update/delete/reorder`, revision checks for edits and `--service-tier-for-turn` for idle `send --mode start`. Exit `7` means `delivery_unknown`. Check the original request ID before acting.
- Unified Codex write receipts in `Tasks.mutate` and preserved legacy request fingerprints. Remote writes that require new ACP options, queue submission, per-turn tiers or exact forks use capability checks and `v1.strict` without silently dropping fields.
- Added title and text `search`, single-thread `--occurrences` and per-node cursors. Title search can still include live threads after a 32-page continuation. Codex `fork --last-turn` includes the selected completed turn and verifies the child before sending. A lost rename reply preserves the child ID and blocks the first message on replay. Unconfirmed forks report `retryable=false`.
- Local `handoff prepare` and `handoff verify` share file references and SHA-256 digests via `mail` or `inbox`. Files travel separately. There is no `handoff fetch`. RPC keeps one JSON line in each direction.
- Packaged five bilingual guides and updated all four skills with links to the relevant commands.

## [0.9.2] - 2026-12-12

- Codex rejects `--permission-mode` with exit `2` before connecting or writing receipts. Existing permission defaults and request fingerprints stay unchanged.
- Added read-only `models` and single-thread `archive`, `unarchive` and `compact` with request ID receipts for writes. These writes require an exact, unique match for `--name`. Compaction may incur charges and confirms acceptance only. Upgrade both peers to v0.9.2+ for new remote commands and limited Codex reads or driver `read --last`.
- `read --last` selects the latest turn. Codex pages `--limit N` by turn. Codex `watch` distinguishes appends from replacements and prints the final answer once per turn in quiet mode. `status` separates thread and turn state.
- Codex `list --limit` stops paging when rankings are settled. Cross-node lists retain valid threads, warnings and offline errors.
- ACP preserves `stopReason` and warns about truncation. Permanent tunnel failures remain visible after exit. Mail reports the reply address and check command. Claude/Pi forks warn about implicit, potentially billable first turns.

## [0.9.1] - 2026-12-12

- Codex `create`, `fork`, `resume` and idle `send` accept `--service-tier`, `--effort persistent` and custom effort values. Remote tier overrides check support before delivery. Omitting the tier preserves v0.9.0 receipts.
- Aligned loaded thread updates with Codex 0.177.3 and fixed `resume --session codex:<id>`. Active `resume --message` now rejects overrides before changing settings. Codex driver sends honor `--mode`.

## [0.9.0] - 2026-12-09

### Added
- **Universal ACP Driver (`--harness acp --agent <profile>`)**: pure-Python-stdlib [Agent Client Protocol (ACP)](https://agentclientprotocol.com) JSON-RPC 2.0 over stdio running inside the detached `_driver-run` worker, preserving 3-segment `<node>:acp:<sessionId>` routing and full `SessionOverlayStore` / 3-state receipt / SSH `driver.*` RPC compatibility.
  - Ships built-in local-binary profiles (`cursor`, `opencode`, `copilot`, `gemini-cli`, `qwen`, `droid`) plus custom `drivers.acp.profiles` / `defaultAgent` / `initTimeout` overrides in `config.json`, with zero-spawn availability probing in `hmux harness doctor`, `ping`, and `node inventory`.
  - Enforces 5 lifecycle invariants: zero runtime `npx` downloads with independent handshake `initTimeout`, strict `session/load` history replay suppression (no duplicate events or false `wait`/`watch` wakes), non-blocking `session/request_permission` evaluation defaulting to conservative `deny` and logged to `events.jsonl`, upfront `initialize` capability caching (`singleTurnOnly` warning on `create` + exit `2` `UnsupportedCapabilityError` on follow-up `send`), and minimal client surface (zero `fs`/`terminal` callbacks + graceful `session/cancel` before POSIX `killpg` / Windows Job Object teardown).
- **Strictly read-only live stream (`hmux watch`)**: human/UI-facing live session/thread streaming (`--format text|json|quiet`, `--cursor`, `--timeout`, `--follow`, local and remote SSH long-poll via `driver.read`) cleanly separated from agent-facing `hmux wait` — zero `CursorStore.lease`, zero cursor/ack mutation, never touches `mail`/`inbox`, and detaches cleanly on `Ctrl+C` (exit `130`) without interrupting the running turn.
- **Practical CLI ergonomics (100% backward-compatible defaults)**:
  - Top-level `-V` / `--version`.
  - `list --limit N` locally, over SSH `list`/`driver.list`, and across `--node all` fan-out.
  - `HMUX_NODE` environment variable for default remote targeting (`--node` and `--node local` always take precedence; local-only commands ignore `HMUX_NODE`).
  - `--session last` / `--thread last` and unique short-prefix resolution across `read`, `status`, `send`, `fork`, `interrupt`, `wait`, and `watch` (ambiguous prefixes fail fast with exit `2` and candidate list).
  - `create --ephemeral` one-shot sessions that purge overlay state automatically after `--wait` reaches a terminal state (and during `hmux gc` for non-wait ephemeral sessions).
  - `--format {json,text,quiet}` across `list`, `read`, `status`, `doctor`, `create`, and `send` (default remains `json`; `--format quiet` prints only the final assistant text on stdout).
  - Stdin piping (`--message-file -` on `create`/`send`/`fork`/`resume` and `--body-file -` on `mail send`) with clean `\n\n` concatenation when combined with `--message` / `--body`, plus opaque `nextCursor` / `read --cursor` incremental reading.

- **4-Skill Orthogonal & 3-Layer Progressive-Disclosure Skill/Doc Architecture** (benchmarked with `tiktoken` 0.12.0 `o200k_base` / `cl100k_base`):
  - Added the 4th bundled skill **`hmux-sessions`** (installed across Codex, Claude, Gemini/AGY, Pi, DSH, and external homes) as the dedicated Layer 1 entry point for non-Codex CLI & ACP sessions (`--harness`), `--ephemeral`, read-only `watch`, and cross-node `--node` execution, with host-safe mutual-exclusion rules (`codex-provider-*`).
  - Slimmed all 4 `SKILL.md` routers (`~608–788` `o200k_base` tokens each) with inline high-frequency commands and explicit conditional read tables; split monolithic `docs/usage.md` (4,319 tok) and `docs/messaging.md` (3,078 tok) into focused EN/`zh-CN` cards (`docs/mail.md`, `docs/inbox-wait.md` as unified `inbox`+`wait` SSOT, `docs/codex-threads.md`, and operator-only `docs/ops-and-config.md`), while preserving `usage.md` / `messaging.md` as slim backward-compatible anchor hubs.
  - **Measured agent token reduction (`o200k_base` / `cl100k_base`)**:
    - Offline `mail` workflow: `4,595` -> `2,046` (**-55.5%** with `mail.md`), or `749` (**-83.7%** skill fast-path).
    - `inbox` doorbell + multi-target `wait`: `8,914` -> `2,403` (**-73.0%** with `inbox-wait.md`), or `749` (**-91.6%** skill fast-path).
    - External agent driving Codex threads: `5,207` -> `2,127` (**-59.2%** with `codex-threads.md`), or `701` (**-86.5%** skill fast-path).
    - Codex internal multi-provider tasks: `5,106` -> `2,034` (**-60.2%** with `codex-threads.md`), or `608` (**-88.1%** skill fast-path).
    - Non-Codex / ACP session dispatch: `3,366` -> `2,741` (**-18.6%** with `drivers.md`), or `788` (**-76.6%** skill fast-path), now first-class discoverable via `hmux-sessions`.

### Documentation
- Updated bilingual `README.md` / `README.zh-CN.md`, pure-vector `assets/diagrams/{en,zh-CN}/supported-harnesses.png` (showing the 5 zero-adapter native drivers alongside the 6th ACP pillar and ACP-bridged extended harnesses), all 5 EN/ZH host setup guides (`docs/harnesses/*`), operator banners on Layer-3 docs, and Related Projects links to [`openclaw/acpx`](https://github.com/openclaw/acpx) and [ACP](https://agentclientprotocol.com).

## [0.8.2] - 2026-12-09

### Fixed
- **Windows OpenSSH `sshd` `WinError 448` (`ERROR_UNTRUSTED_MOUNT_POINT`) on NTFS skill junctions**: adds a shared `resolve_link_target()` helper in `harness_mux.harnesses.base` that falls back to `os.readlink()` (stripping `\\?\` / `\??\` device prefixes while preserving UNC paths) when Windows 11 blocks elevated SSH sessions from traversing non-elevated user NTFS junctions via `Path.resolve()`. Fixes both remote push upgrades (`hmux --node <win> upgrade` -> `scripts/install.py`) and remote `hmux harness doctor` / `setup` skill status checks (which previously misreported valid junctions as `unrelated`).

## [0.8.1] - 2026-12-09

### Added
- **Explicit, SHA-256-verified upgrade command (`hmux upgrade` & standalone `scripts/upgrade.py`)**: strictly user-triggered (zero silent background auto-updates) so long-running sessions, daemons, and offline GPU nodes are never disrupted.
  - `hmux upgrade --check` compares local (or `--node <name>` remote) version against the latest GitHub Release with zero side effects.
  - `hmux upgrade [--version vX.Y.Z]` downloads `SHA256SUMS.txt` plus the matching release bundle and/or wheel, enforces mandatory SHA-256 verification and traversal/symlink-safe extraction, auto-detects installed `tool-sources` homes and venv/wheel `hmux` shims (`--mode auto|tool-sources|wheel|both`), reuses `scripts/install.py` `.before-*` backups for rollback, and verifies wheel dependency ranges (preventing conflicts such as `websockets >= 17`).
  - Supports offline/air-gapped upgrades via `--from-file <bundle.tar.gz|.zip|.whl|dir>` (with optional `--sha256` or automatic sibling `SHA256SUMS.txt` verification) and cross-node push upgrades via `hmux --node <name> upgrade` (downloads and verifies locally, streams verified artifacts over OpenSSH, and applies without requiring the remote node to reach GitHub).
  - Pure-stdlib fast-path in `scripts/run.py` skips importing C extensions (`psutil`) during local upgrades to avoid Windows `.pyd` directory-rename locks.

## [0.8.0] - 2026-12-09

### Added
- **On-demand loopback-only OpenSSH reverse tunnel manager (`hmux tunnel`)**: adds `tunnel setup / up / down / status / list` plus detached `_tunnel-watch` reconnect supervisor and narrow bridge `tunnel.register` / `tunnel.deregister` RPCs without deploying any persistent public relay daemon or OS auto-start service.
  - Safe-by-default with concrete fix guidance and explicit user override flags: respects `~/.ssh/config` by default (opt-in `--isolated-ssh-config` via minimal `-F` config without `ClearAllForwardings=yes`), pre-flight bridge `sshd -T` policy inspection (`GatewayPorts` / `AllowTcpForwarding`) + cross-OS post-bind IPv4/IPv6 loopback verification (Linux `ss → netstat → /proc/net/tcp + /proc/net/tcp6`, macOS `lsof → netstat`, Windows `Get-NetTCPConnection → netstat`), positive `--ssh-option` allowlist with `--unsafe-ssh-options`, and `--allow-non-loopback` / `--skip-bridge-checks` overrides.
  - Adaptive `tunnel setup` with read-only `--dry-run`, deterministic `planHash` consent gate (`--yes --accept-plan-hash <hash>` in non-TTY mode, separate `--allow-remote-mutations`), Direction 1 vs Direction 2 key separation, Windows `administrators_authorized_keys` detection with SID `icacls` (`*S-1-5-18`, `*S-1-5-32-544`) and exit code `4` (`incomplete`) when non-elevated.
  - Independent ephemeral bridge registry (`<stateDir>/tunnels/registered-nodes.json`, merged read-only into `NodeRegistry`, never mutating `config.json` or overwriting manual nodes), opt-in via `hmux config set --allow-tunnel-registration true`, SHA-256 token hashing, multi-entry pending-registration recovery bound to `(requestId, epoch, recoverySecret)`, and `deregister_pending` tombstone on unreachable bridge teardown.
  - Optional user-level OS autostart (`hmux tunnel autostart install / uninstall / status / list` + `_tunnel-service` foreground reconnect supervisor): preview-first (`--dry-run` + `planHash`), zero root/Admin required — macOS `launchd` LaunchAgent, Windows `HKCU\...\Run` (`pythonw.exe` zero-popup), and Linux `systemd --user`, with clean one-command uninstall leaving zero residue.
- **Equal Layer 1 multi-harness `SessionDriver` architecture (`codex`, `claude`, `pi`, `agy`, `dsh`)**:
  - Unified `(command, harness)` routing across `create`, `send`, `list` (including `list --harness all`), `read`, `status`, `interrupt`, `fork`, and `wait` while keeping legacy Codex `app-server` SSOT (`sessionId == threadId`, zero mirrored overlay) and v0.7.x RPC ops 100% compatible.
  - Zero Codex dependency for non-Codex harnesses locally and over remote SSH `driver.*` RPCs (`driver.create/send/list/read/status/interrupt/fork/wait_peek/wait_commit`); `ping` advertises `capabilities: {harnesses, driverOps, tunnelOps}`.
  - Detached `_driver-run` executor with `0600` temp prompt handoff (immediately unlinked), binary UTF-8 LF `stdin`, strict `stderr` isolation (`stderr.log`), exclusive `(harness, nativeStorageRoot, nativeSessionId)` locks, dual-PID lifecycle + Windows Job Object (`KILL_ON_JOB_CLOSE`) / POSIX `setsid` + `killpg` cleanup, `--permission-mode` (`permission_denied` vs `waitingForInput`), and crash-safe 3-state receipts preserved by `hmux gc`.
  - Lease-safe multiplexed `hmux wait` sharing ONE `CursorStore.lease` across Codex threads, driver sessions (`CursorStore.sessions`), and inboxes with `--wake-on-marker` (`line` / `substring`) support and parameterized remote `SshTransport.call_wait(op=...)`.
  - Schema-drift resilience across upstream CLI updates: detached drivers rely on 4 minimal signals with shallow generic JSON + bounded raw stdout fallback (`schemaFallback: true`, `nativeSessionIdSource: "native" | "fallback"`), alongside verified CLI baselines for Codex (`0.162.0`–`0.174.0`), Claude Code (`2.1.337`–`2.1.339`), Pi (`0.73.0`, `1.8.0`), Agy (`1.5.26`), and DSH (`0.2.2-rc.5`).
  - Missing-harness isolation across `harness doctor`, `node inventory`, `ping`, and `list --harness all`, with fail-fast `HarnessNotInstalledError` / `UnsupportedCapabilityError` (exit code `2`) and independent `agy` binary discovery separate from Google `gemini` CLI.

### Fixed
- **Tunnel readiness, recovery & SSH config hardening**: enforced OpenSSH `LogLevel=DEBUG1` exact `listen`-port forward confirmation and Windows PowerShell `-EncodedCommand` fallback; added multi-entry `pending-register` recovery and recovery-credential `tunnel.deregister` with per-entry dedicated isolated `-F` configs so lost registration replies survive bridge/port/isolation changes and policy toggles and clean up via `tunnel down` / `down --all`; preserved OpenSSH `Host=` / `Host =` / `Match=` / indented config blocks; added cross-`stateDir` OS autostart service conflict guards and atomic tunnel ownership checks.
- **Driver wait, log rotation & idempotent send hardening**: bound incremental event reads to `(readSegment, readOffset, readGeneration)` to avoid skipped events or false `session_cursor_gap` across rotation; anchored `create --wait --consumer` and persisted `preSeq` / `preLogGeneration` for `send --request-id --consumer` replay backfill; scoped `substring` marker deduplication per assistant message (`pendingMarkerMsgIndex`, O(1) in-place update on long streams, blank-line-safe indexing, and Pi `message_update` + `message_end` deduplication); supported shared-bus multi-node `CursorStore.lease` fan-out.
- **Packaging completeness**: added `MANIFEST.in` so `sdist` archives bundle `tests/`, `docs/`, `assets/`, `skills/`, and `scripts/` cleanly alongside wheels.

### Documentation
- Added standalone bilingual guides [docs/tunnel.md](docs/tunnel.md) / [docs/zh-CN/tunnel.md](docs/zh-CN/tunnel.md) and [docs/drivers.md](docs/drivers.md) / [docs/zh-CN/drivers.md](docs/zh-CN/drivers.md), streamlined `README.md` / `README.zh-CN.md` while relocating deep architecture, messaging, and topology diagrams into their dedicated `docs/` pages, kept daily `SKILL.md` files lean with 1-line conditional footer links, and registered all docs in both `pyproject.toml` and `scripts/install.py`.

## [0.7.1] - 2026-12-08

### Changed
- Simplify `defaultProviderMode` to two canonical modes — `managed` *(new default)* and `app-only` (strict external control socket only) — while keeping `auto` as a `v0.x` backward-compatible alias normalizing to `managed`. In `managed` mode, `hmux` still prefers a reachable `app-server-control.sock` first and automatically starts an isolated default server when no control socket is exposed (unblocking Windows Codex Desktop `stdio://` setups and headless hosts out of the box), blocking only when an unreachable external `unix://` daemon holds the exact same socket path.

### Fixed
- Close two `app-only` routing bypasses (App serving a different provider than the configured default, and existing threads falling back to a leftover managed default server) and probe App and managed endpoints independently in `endpoint_for_thread` so an unreachable managed process never blocks threads loaded on a healthy Codex App.
- Harden same-socket `unix-daemon` conflict detection using canonical `realpath` resolution and per-process home derivation (eliminating both isolated `--home` false positives and explicit cross-home `--listen unix://` false negatives), and guard managed startup/rollback against ever unlinking a path matching `app_socket`.
- Harden Windows runtime discovery and diagnostics: detect Microsoft Store MSIX `OpenAI.Codex_*` bundled `codex.exe` via `winreg` without listing restricted `WindowsApps`, skip `%LOCALAPPDATA%\OpenAI\Codex\Codex.exe` GUI binaries and empty `LOCALAPPDATA`, reject unresolvable explicit Windows script wrappers consistently, detect Windows Administrator token elevation (`GetTokenInformation(TokenElevation)`) across `doctor` / `app-only` / proxy / early-exit failures, parse `.cmd`/`.bat`/`.ps1` npm/pnpm shims in `package_version()`, suppress child console windows (`CREATE_NO_WINDOW`), and fix non-admin Windows `WinError 1314` test failures.

### Documentation
- Add bilingual [Windows Platform Guide](docs/windows.md) / [Windows 平台指南](docs/zh-CN/windows.md) covering Desktop `stdio://` behavior, standalone managed servers, safe dual-instance coexistence and Layer 2 communication, and troubleshooting.
- Align `README.md`, `README.zh-CN.md`, `docs/`, `docs/zh-CN/`, `skills/codex-provider-external/SKILL.md`, and bundle/wheel packaging manifests (now including `docs/zh-CN/` mirrors).

## [0.7.0] - 2026-12-07

### Added
- Add `defaultProviderMode` (`app-only`, `auto`, `managed`) via `hmux config set/unset --default-provider-mode` and `HMUX_DEFAULT_PROVIDER_MODE` (`CPR_DEFAULT_PROVIDER_MODE`), defaulting to `app-only` for zero breaking changes while unblocking headless servers (`auto`) and Windows desktop setups whose Codex App does not expose `app-server-control.sock` (`managed`).
- Route existing threads by actual loaded ownership (`Runtime.endpoint_for_thread`) and group `wait_multi` watchers by `(provider, socket)` so App recovery never misroutes active managed threads or splits `steer` followups.
- Allow `hmux server stop` to cleanly stop a verified owned managed server for the default provider (with full paginated `thread/loaded/list` active-turn checks) while strictly refusing to stop the external Codex App.
- Surface `defaultProvider`, `configuredDefaultProvider`, `defaultProviderMode`, and split-brain dual-endpoint warnings in `hmux doctor`.
- Add strict bilingual `.github/RELEASE_TEMPLATE.md`, `CHANGELOG.zh-CN.md`, and complete `docs/zh-CN/` Chinese documentation mirrors.

## [0.6.1] - 2026-12-07

### Fixed
- Replace Windows `icacls /inheritance:r /grant:r` socket-directory hardening with atomic Win32 protected-DACL (and owner) replacement (`SetNamedSecurityInfoW` with `D:P(A;OICI;FA;;;<sid>)`) and strict post-apply validation matching native Codex (exact single `ACCESS_ALLOWED_ACE`, `OI|CI`, `FILE_ALL_ACCESS`, no reparse point/junction), automatically repairing pre-existing `cpr-*` runtime directories without manual intervention.
- Automatically tighten pre-existing loose or non-writable POSIX runtime directories (`0700`), unify local and remote SSH `hmux doctor` diagnostics with `runtimeDirectorySecurity` (never crashing when the runtime directory or Codex binary is unavailable), and keep `node doctor` ping/bus probes independent of the managed socket directory.
- Resolve Windows npm `codex.cmd` wrappers to the bundled native `codex.exe`, pass `--home` to Windows binary discovery, preserve bounded stderr/exit codes from `app-server proxy`, and fix Windows cross-drive skill symlinks and PowerShell junction creation.
- Open readable state/inbox files with `FILE_SHARE_DELETE` on Windows and use Win32 `FileRenameInfoEx` POSIX rename semantics in `atomic_replace`, fix macOS/BSD shared-bus lock self-contention between `flock` and `fcntl(F_SETLK)`, drain `app-server proxy` stderr asynchronously without blocking, fix double-cancellation lock release in `state.locked()`, keep `trim_before(..., dry_run=True)` free of lock-file creation, and verify real cross-host lock exclusion in `node doctor --bus`.
- Add cross-platform GitHub Actions CI (`ubuntu-latest`, `macos-latest`, `windows-latest`, including live Windows ACL/junction/shared-read tests) and gate Release asset builds on the 3-OS verification matrix.

## [0.6.0] - 2026-12-07

- Release as `harness-mux` with `hmux` as the primary CLI, following the v0.5.0 rename. Keep the `cpr` entry point and legacy config and environment compatibility in v0.x. Native Codex delegation is maintained in [xukp20/codex-delegation](https://github.com/xukp20/codex-delegation).
- Run Layer 2 messaging in sandboxes with only `busDir` writable. Inbox mutation receipts and inbox-only peek tokens live on the bus, with `hmux gc --bus-only` for maintenance.
- Declare receiver doorbells in presence records. Local Unix datagrams support legacy senders, and file polling recovers missed notifications and sandbox bind failures.
- Add first-class DSH and Pi support with portable installer targets and session detection. Add read-only `hmux harness list` and `hmux harness doctor`, plus preview-first `hmux harness setup` with backups and revert for all five supported harnesses.
- Build on v0.4.2's managed-service isolation and flush-before-commit fixes. Preserve legacy listeners across PID namespaces, fence replayed wait leases across epoch units, and discover v0.4.1 managed services and doorbells.
- Preserve shared-directory retries across upgrades. Use one inbox writer release on split buses and reconcile outstanding request IDs before rolling back, because pre-0.6 and 0.6 check different receipt directories.

## [0.5.0] - 2026-12-07

- Renamed the package, install tree, and main CLI to `harness-mux`, `tool-sources/harness-mux`, and `hmux`.
- Kept the `cpr` entry point, legacy environment variables and config, and SSH fallback for older nodes.
- Added neutral default state for new users, in-place legacy state discovery, and an explicit error when both default directories contain data.
- Moved `codex-delegation` to an independent skill and limited the Codex install to `agent-mailbox` and `codex-provider-tasks`.

## [0.4.2] - 2026-12-07

### Fixed
- Isolated managed Codex services by home and state directory, while keeping inbox doorbells shared by bus.
- Preserved GC locks, rejected invalid retention limits, and recovered mail and inbox appends after a truncated log line.
- Fixed cross-node peek, provider selection, wait errors and timeouts, and same-bus target routing.
- Protected cursor progress after lease preemption and preserved listener presence during ordinary bus activity.
- Serialized configuration updates, restored explicit state-directory isolation, and cleaned up failed service and watcher launches.
- Isolated SSH connection reuse by connection options.

### Improved
- Reduced inbox log parsing and shared CLI routing and payload parsing code.
- Reported the package version during native RPC initialization.

## [0.4.1] - 2026-12-03

### Improved
- Accepted `--as` directly on the `wait` subcommand (matching `mail` and `inbox push` flag ergonomics) while keeping global `--as` fully supported.
- Updated `README.md` / `README.zh-CN.md` installation guides with direct GitHub Release bundle (`.tar.gz` / `.zip`) and Python wheel (`.whl`) one-line install commands.

## [0.4.0] - 2026-12-03

### Added
- **Multi-Node & Heterogeneous Collaboration (Linux / macOS / Windows)**:
  - Unified **4-Layer Entity Model** (`node` / `provider` / `harness` / `session vs logical address`) and **Object Ownership Router** (Layer 1 bound to `node`; Layer 2 bound to `bus` with automatic local-vs-SSH routing).
  - Zero-daemon **JSON-RPC over SSH (`cpr rpc`)**: fixed bootstrap command + UTF-8 JSON envelope on `stdin`/`stdout` (immune to Windows `cmd.exe` / PowerShell / POSIX shell quoting differences and legacy codepages), POSIX `ControlMaster` auto-multiplexing (cleanly skipped on Windows `ssh.exe`), and strict SSH option security allowlist.
  - **Two-phase cross-node multiplexed `wait`** (`peek` + `commit` token after stdout flush, explicit at-least-once semantics), cross-platform `stdin`-EOF disconnect cleanup, epoch-aware consumer lease preemption, and `delivery_unknown` (exit `7`) on uncertain SSH transport loss (`exit 255`).
  - **Shared-FS Bus Mode** (`config set --bus-dir --bus --node-id`): separates shareable Layer 2 `busDir` from strictly node-local Layer 1 `stateDir`, enables POSIX `fcntl.lockf` (`F_SETLK`) + hybrid `AF_UNIX`/`stat()` wakeup, forbids shared `$CODEX_HOME` in `doctor`, and adds `node doctor --bus` two-node lock/visibility probe.
  - **Daemon-free Presence & Discovery**: opportunistic `<busDir>/presence/<instance>.json` (`armed` / `recent` / `stale`) using cross-platform `psutil.boot_time()`, plus `cpr node add/list/remove/doctor/inventory` and read-only `--node all` fan-out.
- **Repository, Docs & Release Packaging**:
  - Added `docs/multi-node.md`, bilingual `multi-node-topology.png` architecture diagram, `CHANGELOG.md`, `CONTRIBUTING.md` / `CONTRIBUTING.zh-CN.md`, GitHub issue/release templates, and automated `.github/workflows/release-asset.yml` (publishes `.whl`, `.tar.gz` sdist, portable `.tar.gz`/`.zip` bundles, and `SHA256SUMS.txt`).

## [0.3.1] - 2026-12-02

### Added
- Added MIT `LICENSE`, bilingual minimalist architecture diagrams (`assets/diagrams/{zh-CN,en}/`), and refined `README.md` / `README.zh-CN.md` highlighting Codex multi-provider isolation.
- Anonymized example provider names in public documentation.

## [0.3.0] - 2026-11-30

### Added
- Added `agent-mailbox` skill and Layer 2 universal local collaboration bus (`mail` offline single-table JSONL + per-reader acks, `inbox` + zero-polling `AF_UNIX DGRAM` doorbell `wait --inbox`).
- Added neutral user-level `config set/show/unset --state-dir` (`~/.config/cpr/config.json`) and `cpr gc` maintenance.
- Added multiplexed `wait` supporting repeatable `--thread`/`--name`/`--inbox`, `--wake-on-marker`, flush-before-commit consumer cursors, and single-owner consumer leases.

## [0.2.0] - 2026-11-07

### Added
- Initial provider-isolated Codex task runtime (`codex-provider-tasks`, `codex-provider-external`, `codex-delegation`) over native WebSocket JSON-RPC Unix sockets with `--external` attribution guardrails and idempotent mutation receipts.
