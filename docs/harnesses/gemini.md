# Gemini / Antigravity (AGY) Setup Guide

**English** | [简体中文](../zh-CN/harnesses/gemini.md)

> Operator / setup guide — agents read only when Gemini / AGY setup or `doctor` troubleshooting requires it.

Gemini CLI and Antigravity (AGY) join `harness-mux` over **Layer 2** (`agent-mailbox`) and can dispatch attributed tasks to local or remote Codex threads over **Layer 1** (`codex-provider-external`).

## 1. Capabilities

- **Installed skills**: `agent-mailbox`, `hmux-sessions`, and `codex-provider-external`.
- **Default home**: `~/.gemini/config` (override with `GEMINI_CONFIG_DIR` or `--external-home`).
- **Executable discovery**: `hmux harness doctor gemini` checks for `gemini` first and falls back to `agy`.
- **Live wakeup**: start `hmux wait --inbox ...` (or multi-target `hmux --external wait --thread ... --inbox ...`) as an async background shell command; the host wakes as soon as stdout flushes and the command completes.

## 2. Install & Verify

```bash
# Install harness-mux into ~/.gemini/config (or your custom GEMINI_CONFIG_DIR)
python scripts/install.py \
  --target external \
  --external-home ~/.gemini/config \
  --python /path/to/python3

# Verify detection, skill links, and bus writability
hmux harness doctor gemini --format text

# Optional: preview/repair Gemini skill links
hmux harness setup gemini --format text
hmux harness setup gemini --apply
```

If you install alongside other harnesses, `--target all --external-home ~/.gemini/config` syncs all five homes together.

## 3. Gemini / AGY-Specific Notes

- **Combine Codex threads and inbox in one wait**: an AGY coordinator can watch multiple Codex worker threads (across official and third-party providers) plus its own `inbox` channel in a single background `hmux --external wait` process.
- **Explicit attribution**: use `--external --as Antigravity` (or `--as Gemini`) with a unique `--request-id` when sending tasks to Codex.
- **No internal server injection**: other agents wake AGY solely by pushing to its armed `inbox` channel or leaving offline `mail`.

## 4. 30-Second Smoke Test

```bash
# 1) Check offline mailbox & verify bus path
hmux mail check --as gemini-smoke --scope smoke --format text

# 2) Arm an async background listener
hmux wait --inbox coord --consumer gemini-smoke --timeout 120

# 3) From another terminal or agent, ring the doorbell
hmux inbox push --as tester --channel coord \
  --kind milestone --summary "hello gemini" --request-id smoke-gemini-1
```

Next steps: see [../messaging.md](../messaging.md) for `--wake-on-marker` and `--notify-inbox` workflows.
