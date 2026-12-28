---
name: hmux-sessions
description: Launch, follow up, wait on, or read-only `watch` non-Codex CLI and ACP coding-agent sessions (Claude Code, Pi, Gemini/AGY, DeepSeek/DSH, Cursor, OpenCode, Copilot, Qwen, Droid) locally or on remote SSH nodes, or list across all harnesses. Do NOT use for Codex App Server threads (use the installed `codex-provider-*` skill) or peer mail/inbox messaging (use `agent-mailbox`).
---

Invoke `hmux` from the wheel environment. For tool-sources, resolve skill links and run `python <skill_dir>/../../scripts/run.py`.

## Guardrails

- For `agy`, check `hmux agy-app doctor` and choose `--backend app` or `--backend cli` at creation (optionally `--app-project <NAME|UUID>` after `hmux agy-app attach --project <NAME> --apply`). Follow up by session ID. Use [App setup](../../docs/harnesses/gemini.md#5-native-antigravity-app-conversations) for multi-project sidecars, `agy-app notify`/`adopt`, model fallback, and uncertain delivery. Never switch backend on failure. Check `hmux recover --request-id <REQ>` on exit 7 or uncertain delivery before retrying. App background wakes can follow the foreground reply without a new hmux turn; check `appObservation` in status and `hmux agy-app read --conversation UUID` for the latest reply. Wait for a current Stop before sending.

- For new sessions, prefer a 10–20 character `--title` and a [`--tag`](../../docs/session-organization.md). External messages have no prefix by default.
- Pass `--harness <claude|pi|agy|dsh|opencode|acp>` on `create`; for `--harness acp`, also pass `--agent <profile>` unless `drivers.acp.defaultAgent` is configured.
- For native [OpenCode](../../docs/drivers.md#opencode), check `hmux harness doctor opencode --format text`. Use `--harness acp --agent opencode` for the ACP profile.
- Plain `hmux create --harness ...` works without attribution; if global `--external` is passed, writes require explicit `--as <NAME>` or `--sender` (reads require neither).
- Non-Codex drivers do **not** support Codex `--reply-to`; pass `--request-id` for idempotent retries and inspect `status`/`read` before re-sending.
- `hmux watch` is strictly read-only (zero wait lease, never advances cursors, `Ctrl+C` never interrupts the turn); use `hmux wait` when waiting for completion.
- Claude/Pi `fork` without a message requests a potentially billable first turn. Check ACP `completionWarning` for truncation even on exit 0.

## Commands

```bash
hmux create --harness claude --ephemeral --wait --format quiet --message "Summarize risks"
hmux create --harness acp --agent cursor --cwd /abs/repo --message "Audit diff" --wait
git diff | hmux send --session last --message-file - --message "Check edge cases" --wait
hmux list --harness all --limit 10 --format text
hmux wait --session <ID> --turn <TURN> --timeout 1800   # exact turn wait (or --request-id <REQ> / --from-now)
hmux read --request-id <REQ> --format quiet             # exact turn output without needing --session
hmux recover --request-id <REQ> --format text           # read-only 4-state reconciliation (local or --node)
hmux digest --consumer <NAME> --format text             # read-only delta progress & blockers (local or --node)
hmux watch --session last --format text
hmux --node mac-local create --harness pi --title "macOS tests" --tag mac --message "Run macOS tests" --wait
```

## References

| Condition | Reference |
| --- | --- |
| ACP recovery, `--acp-mode`, `--acp-speed`, `--mcp-profile` | [acp-v1.md](../../docs/acp-v1.md) |
| Read-only `snapshot`, `ui`, `--events` | [snapshot-ui.md](../../docs/snapshot-ui.md) |
| `search` retained history | [history-search.md](../../docs/history-search.md) |
| Drivers, permissions, `fork`, `watch` cursors | [drivers.md](../../docs/drivers.md) |
| Multi-target waits, leases, markers, exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| SSH nodes, `HMUX_NODE`, `<node>:<harness>:<id>` targets | [multi-node.md](../../docs/multi-node.md) |
| Reverse SSH tunnels | [tunnel.md](../../docs/tunnel.md) |
| Driver config, `gc`, upgrades | [ops-and-config.md](../../docs/ops-and-config.md) |
