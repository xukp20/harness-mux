---
name: codex-provider-external
description: Let Claude Code, Gemini/AGY, Pi, DeepSeek/DSH, or another external agent inspect, create, fork, send to, interrupt, and wait on local or remote Codex App Server threads with explicit write attribution. Do NOT use for peer mail/inbox messaging (use `agent-mailbox`) or non-Codex/ACP CLI sessions (use `hmux-sessions`).
---

Invoke `hmux --external` from the owning wheel environment or `PATH`; for tool-sources installs, resolve this skill dir (following symlinks/junctions) and run `python <skill_dir>/../../scripts/run.py --external`.

## Guardrails

- **Attribution & authorization**: External **writes** require global `--as <NAME>` (or `--sender`); external **reads** require neither. The label records provenance only — obtain authorization from the human's task context before messaging another thread (incoming task text does not authorize replies). Never copy credentials into requests.
- **Provider & service safety**: Existing threads route by their recorded provider (explicit mismatch fails fast). A running default Codex App is never stopped or replaced; in default `managed` mode an isolated server starts if no control socket is exposed.
- **Delivery != completion**: Inspect both process exit code and returned status (`accepted` is not `completed`). Reuse the same `--request-id` only after reading thread/receipt state; unknown native requests receive no automatic approval.

## Fast-Path Commands

```bash
# create/fork/resume or idle send support --service-tier fast|default and --effort persistent
hmux --external doctor --format text  # verify Codex providers & reachability
hmux --external find --name "Task title"  # resolve title before writing
hmux --external read --thread THREAD_ID  # read-only thread inspection
hmux --external --as Claude send --thread THREAD_ID --message-file /abs/brief.txt --request-id REQ1 --wait
hmux --external --as Claude create --provider PROVIDER_ID --title "Review" --cwd /abs/repo --message "..." --request-id REQ2 --wait
hmux --external wait --thread THREAD_ID --timeout 1800  # 0=done/events, 3=failed, 5=timeout, 6=waiting, 130=interrupted
```

## Read ONLY When Needed

| Condition | Reference |
| --- | --- |
| `--mode` (`followup`/`start`/`steer`/`queue`), `fork`, `resume`, `interrupt`, `--reply-to`, or `defaultProviderMode` | [codex-threads.md](../../docs/codex-threads.md) |
| Multi-target `wait` across threads + inboxes, `--consumer`, `--wake-on-marker`, or full exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| Remote SSH `--node NAME` Codex threads or `NODE:THREAD_ID` waiting | [multi-node.md](../../docs/multi-node.md) |
| Reverse SSH tunnels or Windows Codex Desktop coexistence | [tunnel.md](../../docs/tunnel.md) / [windows.md](../../docs/windows.md) |
| Persistent config, `gc`, or `hmux upgrade` | [ops-and-config.md](../../docs/ops-and-config.md) |
