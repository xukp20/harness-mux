---
name: agent-mailbox
description: Symmetric peer messaging between Codex, Claude Code, Gemini/AGY, Pi, DeepSeek/DSH, and scripts via offline pull-only `mail` and receiver-armed `inbox` doorbells (`wait --inbox`). Do NOT use for Codex App Server threads (use the installed `codex-provider-*` skill) or launching non-Codex/ACP CLI sessions (use `hmux-sessions`).
---

Invoke `hmux` (alias `cpr`) from the owning wheel environment or `PATH`; for tool-sources installs, resolve this skill dir (following symlinks/junctions) and run `python <skill_dir>/../../scripts/run.py`.

## Choose the Right Primitive

| Need | Primitive | Interrupts Receiver? |
| --- | --- | --- |
| Handoffs, decisions, broadcasts, async requests | **`hmux mail`** | Never (pull-only, per-reader ack) |
| Real-time blockers, milestones, escalations | **`hmux inbox` + `wait --inbox`** | Only when receiver arms background `wait` |

## Guardrails

- Identify symmetrically with `--as NAME` (or `HMUX_AGENT`) and isolate projects with `--scope PROJECT` (or `HMUX_SCOPE`).
- Never inject messages into Claude, Gemini/AGY, Pi, or DSH internal servers; never poll in a shell loop (arm `wait --inbox` instead).
- Keep `mail` bodies ≤ 64 KiB (`--ref` for large workspace files); ack mail only after processing; pass `--request-id` for idempotent sends/pushes.

## Fast-Path Commands

```bash
hmux mail check --as ME --scope PROJ --format text  # check unread & register identity
hmux mail read --id m-1 --scope PROJ --format md && hmux mail ack --as ME --scope PROJ --id m-1  # read, then ack
hmux mail send --as ME --scope PROJ --to PEER --new --subject "Topic" --body-file - --request-id REQ1
hmux inbox push --as ME --channel CH --kind milestone --summary "Done" --request-id EV1  # doorbell (<=16 KiB)
hmux wait --inbox CH --consumer ME --timeout 3600  # arm background wakeup (0=events, 5=timeout, 130=interrupted)
```

## Read ONLY When Needed

| Condition | Reference |
| --- | --- |
| Multi-recipient, `--broadcast`, `--in-reply-to`, `--notify-inbox` bridge, or `--through` bulk ack | [mail.md](../../docs/mail.md) |
| Multi-target `wait`, `--consumer` leases, `--peek`/`commit`, `--wake-on-marker`, `--doorbell`, or full exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| Cross-machine `--node NAME` bus routing or `<node>:<channel>` waiting | [multi-node.md](../../docs/multi-node.md) |
| Pi (`pi-async`), DSH (`--add-dir` / sandbox), or host setup failures | [harnesses/README.md](../../docs/harnesses/README.md) |
| `busDir` / `config set` / `gc --bus-only` / upgrade maintenance | [ops-and-config.md](../../docs/ops-and-config.md) |
