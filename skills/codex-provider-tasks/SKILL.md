---
name: codex-provider-tasks
description: Let Codex manage local or remote Codex threads when explicit provider routing, per-task model/effort/context-window overrides, or operations missing from built-in App tools are required. Do NOT use for ordinary default-provider tasks, peer mail/inbox (use `agent-mailbox`), or non-Codex/ACP CLI sessions (use `hmux-sessions`).
---

Invoke `hmux` from the owning wheel environment or `PATH`; for tool-sources installs, resolve this skill dir (following symlinks/junctions) and run `python <skill_dir>/../../scripts/run.py`.

## Guardrails

- Keep ordinary default-provider tasks on built-in App tools; use the separately installed `codex-delegation` skill for native subagents.
- Existing threads route by recorded provider (conflicting `--provider` fails fast); connecting to the default App never stops or replaces it.
- Full access and no approvals are fixed settings; unknown native requests remain unanswered and must be reported as waiting.
- **Delivery != completion**: report terminal status separately from acceptance. Use `--reply-to` only when authorized by the human; inspect thread/receipt before retrying the same `--request-id`.

## Fast-Path Commands

```bash
# create/fork/resume or idle send support --service-tier fast|default and --effort persistent
hmux doctor --format text  # inspect Codex providers & servers
hmux find --name "Task title"  # resolve thread ID (never guess ambiguous titles)
hmux create --provider PROVIDER_ID --title "Review" --cwd /abs/repo --model MODEL --effort high --context-window 100000 --request-id REQ1
hmux send --thread THREAD_ID --message "Brief" --mode followup --request-id REQ2 --wait  # 0=done, 3=failed, 5=timeout, 6=waiting, 130=interrupted
hmux fork --thread SOURCE_ID --provider TARGET_PROVIDER --title "Branch" --request-id REQ3  # change provider or context limits via fork
```

## Read ONLY When Needed

| Condition | Reference |
| --- | --- |
| `--mode` (`followup`/`start`/`steer`/`queue`), `resume`, `interrupt`, `--reply-to`/`reply`, or `defaultProviderMode` | [codex-threads.md](../../docs/codex-threads.md) |
| Multi-target `wait`, `--consumer` cursors, `--wake-on-marker`, or full exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| Remote SSH `--node NAME` Codex routing or `NODE:THREAD_ID` waiting | [multi-node.md](../../docs/multi-node.md) |
| Persistent config, `gc`, `hmux upgrade`, or Windows notes | [ops-and-config.md](../../docs/ops-and-config.md) |
