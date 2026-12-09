# Pi (`pi-coding-agent`) Setup Guide

**English** | [简体中文](../zh-CN/harnesses/pi.md)

> Operator / setup guide — agents read only when Pi setup, `pi-async`, or `doctor` troubleshooting requires it.

Pi (`@earendil-works/pi-coding-agent`, verified on `1.8.0`) works out of the box with `harness-mux` for offline `mail`, outbound `inbox push`, and driving Codex threads. Adding the optional **`pi-async@0.5.4`** extension enables full idle background doorbell wakeups.

## 1. Capabilities

- **Installed skills**: `agent-mailbox`, `hmux-sessions`, and `codex-provider-external`.
- **Default home**: `~/.pi/agent` (override with `PI_CODING_AGENT_DIR`).
- **Out-of-the-box**: offline `hmux mail`, outbound `hmux inbox push`, and `hmux --external` Codex control work with Pi's built-in synchronous `bash` tool.
- **Live idle wakeup (optional extension)**: Pi's built-in `bash` is synchronous-only. Installing the pinned community extension **`npm:pi-async@0.5.4`** lets Pi arm a background `hmux wait --inbox` listener and wake up automatically when an event arrives (verified in both interactive sessions and headless `pi -p`).

## 2. Install & Verify

```bash
# 1) Install harness-mux into Pi
python scripts/install.py --target pi --python /path/to/python3

# 2) Diagnose Pi executable, skill links, async extensions, and bus writability
hmux harness doctor pi --format text

# 3) Preview setup (add --with-async-ext to also install npm:pi-async@0.5.4)
hmux harness setup pi --with-async-ext --format text

# 4) Apply (runs `pi install npm:pi-async@0.5.4` with npm lifecycle scripts disabled
#    and snapshots settings.json + npm/ under ~/.pi/agent/.hmux-backups/)
hmux harness setup pi --with-async-ext --apply
```

To roll back the extension or skill links later:

```bash
hmux harness setup pi --revert --apply
```

## 3. Pi-Specific Notes

- **Why `pi-async@0.5.4` (and not `pi-background-bash`)**: during real-machine testing on Pi `1.8.0`, `pi-async@0.5.4` installed with zero `postinstall` scripts and cleanly woke idle sessions in both interactive and headless `pi -p` modes; `pi-background-bash@1.1.0` exited prematurely in headless mode and included a `postinstall` script. `hmux harness doctor pi` checks for both and recommends `pi-async@0.5.4`.
- **Environment variables in background tasks**: foreground Pi `bash` exports `AI_AGENT=pi`, `PI_CODING_AGENT=true`, and `PI_SESSION_ID`; background tasks spawned by `pi-async` inherit `AI_AGENT=pi`, `PI_CODING_AGENT=true`, and `PI_CODING_AGENT_DIR` (without `PI_SESSION_ID`). `hmux` detects both cleanly as `harness: "pi"` and never misattributes them to a parent `CODEX_THREAD_ID`.
- **Custom config directory**: if you set `PI_CODING_AGENT_DIR`, pass `--pi-home "$PI_CODING_AGENT_DIR"` to `scripts/install.py` (or `--home` to `hmux harness setup pi`).

## 4. 30-Second Smoke Test

```bash
# 1) Verify offline mailbox from Pi
hmux mail check --as pi-smoke --scope smoke --format text

# 2) With pi-async installed, ask Pi to arm a background listener:
#    hmux wait --inbox coord --consumer pi-smoke --timeout 120

# 3) From another terminal, ring the doorbell:
hmux inbox push --as tester --channel coord \
  --kind milestone --summary "hello pi" --request-id smoke-pi-1
```

Pi should automatically wake up on the `hello pi` event and process the JSON payload.
