---
name: codex-provider-tasks
description: Let Codex manage local or remote Codex threads when explicit provider routing, per-task model/effort/context-window overrides, or operations missing from built-in App tools are required. Do NOT use for ordinary default-provider tasks, peer mail/inbox (use `agent-mailbox`), or non-Codex/ACP CLI sessions (use `hmux-sessions`).
---

Invoke `hmux` from the owning wheel environment or `PATH`; for tool-sources installs, resolve this skill dir (following symlinks/junctions) and run `python <skill_dir>/../../scripts/run.py`.

## Guardrails

- Use App tools for ordinary default-provider tasks and `codex-delegation` for native subagents.
- Threads keep their provider. Conflicts fail. hmux never stops or replaces the App.
- Full access and no approvals are fixed. Codex rejects `--permission-mode`. Report unanswered native requests as waiting.
- Report acceptance and completion separately. Get human authorization for `--reply-to`. Inspect thread/receipt before retrying the same `--request-id`.

## Fast-Path Commands

```bash
# create/fork/resume or idle send support --service-tier fast|default and --effort persistent
hmux doctor --format text
hmux models --format text
hmux find --name "Task title"  # never guess ambiguous titles
hmux read --thread THREAD_ID --last --format quiet
hmux create --provider PROVIDER_ID --title "Review" --cwd /abs/repo --model MODEL --effort high --context-window 100000 --request-id REQ1
hmux send --thread THREAD_ID --message "Brief" --mode followup --request-id REQ2 --wait  # check exit code and status
hmux fork --thread SOURCE_ID --provider TARGET_PROVIDER --title "Branch" --request-id REQ3
```

## Read ONLY When Needed

| Condition | Reference |
| --- | --- |
| `--mode` (`followup`/`start`/`steer`/`queue`), `resume`, `interrupt`, `archive`, `unarchive`, `compact`, `--reply-to`/`reply`, or `defaultProviderMode` | [codex-threads.md](../../docs/codex-threads.md) |
| Multi-target `wait`, `--consumer` cursors, `--wake-on-marker`, or full exit codes | [inbox-wait.md](../../docs/inbox-wait.md) |
| Remote SSH `--node NAME` Codex routing or `NODE:THREAD_ID` waiting | [multi-node.md](../../docs/multi-node.md) |
| Persistent config, `gc`, `hmux upgrade`, or Windows notes | [ops-and-config.md](../../docs/ops-and-config.md) |
