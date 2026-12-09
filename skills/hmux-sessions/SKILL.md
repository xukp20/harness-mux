---
name: hmux-sessions
description: Launch, follow up, wait on, or read-only `watch` non-Codex CLI and ACP coding-agent sessions (Claude Code, Pi, Gemini/AGY, DeepSeek/DSH, Cursor, OpenCode, Copilot, Qwen, Droid) locally or on remote SSH nodes, or list across all harnesses. Do NOT use for Codex App Server threads (use the installed `codex-provider-*` skill) or peer mail/inbox messaging (use `agent-mailbox`).
---

Invoke `hmux` from the owning wheel environment or `PATH`; for tool-sources installs, resolve this skill dir (following symlinks/junctions) and run `python <skill_dir>/../../scripts/run.py`.

> **Tie-break**: If the target turns out to be an existing Codex App Server thread, switch to the installed `codex-provider-*` skill.

## Guardrails

- Pass `--harness <claude|pi|agy|dsh|acp>` on `create`; for `--harness acp`, also pass `--agent <profile>` unless `drivers.acp.defaultAgent` is configured.
- Plain `hmux create --harness ...` works without attribution; if global `--external` is passed, writes require explicit `--as <NAME>` or `--sender` (reads require neither).
- Non-Codex drivers do **not** support Codex `--reply-to`; pass `--request-id` for idempotent retries and inspect `status`/`read` before re-sending.
- `hmux watch` is strictly read-only (zero wait lease, never advances cursors, `Ctrl+C` never interrupts the turn); use `hmux wait` when waiting for completion.

## Fast-Path Commands

```bash
hmux create --harness claude --ephemeral --wait --format quiet --message "Summarize risks"  # one-shot text output
hmux create --harness acp --agent cursor --cwd /abs/repo --message "Audit diff" --wait  # universal ACP agent
git diff | hmux send --session last --message-file - --message "Check edge cases" --wait  # stdin + follow-up
hmux list --harness all --limit 10 --format text  # list across all harnesses
hmux wait --session <ID> --timeout 1800  # wait for events (exit 0 -> check worst/events; 5=timeout, 130=interrupted)
hmux watch --session last --format text  # live read-only stream (human/UI view)
hmux --node mac-local create --harness pi --message "Run macOS tests" --wait  # remote SSH node
```

## Read ONLY When Needed

| Condition | Reference |
| --- | --- |
| Driver capability matrix, `--permission-mode`, `fork`, ACP profiles & 5 invariants, or `watch` cursors | [drivers.md](../../docs/drivers.md) |
| Multi-target `wait` across sessions/inboxes, `--consumer` leases, `--wake-on-marker`, or full exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| Registering remote SSH nodes, `HMUX_NODE`, or 3-segment `<node>:<harness>:<id>` targets | [multi-node.md](../../docs/multi-node.md) |
| Setting up on-demand reverse SSH tunnels for NAT/firewalled hosts | [tunnel.md](../../docs/tunnel.md) |
| Driver config overrides (`config set --driver-*`), `gc`, or `hmux upgrade` | [ops-and-config.md](../../docs/ops-and-config.md) |
