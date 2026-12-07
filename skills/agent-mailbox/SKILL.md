---
name: agent-mailbox
description: Symmetric local communication between any agents (Codex, Claude Code, Gemini/AGY, or scripts) using pull-only offline mail (mail send/check/list/read/ack) and receiver-armed online wake channels (inbox push/list/ack + wait --inbox). Do NOT use for inspecting, creating, steering, or waiting on Codex threads (use codex-provider-external or codex-provider-tasks instead).
---

Resolve this skill's actual directory, following its installed symlink, then ascend two directories to the runtime root. Invoke `python RUNTIME_ROOT/scripts/run.py` (no Codex binary is required for `mail`, `inbox`, `gc`, or inbox-only `wait`). Read [messaging](../../docs/messaging.md) for full flag details.

The installed CLI is `hmux`. The `cpr` alias remains compatible.

## Choose the Right Primitive

- **Offline pull-only `mail`** (zero interruption): handoffs, requests, decisions, and announcements. Messages persist in one single-table scoped store (`<busDir>/mail/<scope>/`), with independent per-reader `ack` for both direct mail and broadcasts.
- **Online receiver-armed `inbox` + `wait --inbox`** (immediate wakeup): real-time milestones, blockers, or escalations. The receiver arms a background `wait --inbox CHANNEL --consumer NAME` process backed by a zero-polling `AF_UNIX` doorbell; senders never inject messages into AGY or Claude servers.

## Identity & Scope

- Identify yourself symmetrically with `--as NAME` (or set `HMUX_AGENT=NAME`; `--sender` is accepted as an alias, and conflicting values fail with exit `2`).
- Isolate each project with `--scope PROJECT` (or `HMUX_SCOPE=PROJECT`, default `default`). Check the `scope` and `storePath` echoed by `mail check` / `mail list` to avoid mismatched environments.
- Use `config show` to check `effectiveStateDir` and `effectiveBusDir`. Use `config set --state-dir DIR` to persist an explicit shared state directory. For new installs, state defaults to a neutral user directory. Existing legacy state is reused in place. Each `HMUX_*` environment setting takes precedence over its `CPR_*` alias.

## Offline Mail Workflow

```bash
# 1. Check unread mail (low-noise; also registers your identity in the scope)
python RUNTIME_ROOT/scripts/run.py mail check --as perf-data --scope lean --format text

# 2. List and read (read is strictly read-only and shows all ack receipts + replies)
python RUNTIME_ROOT/scripts/run.py mail list --as perf-data --scope lean --unread --format text
python RUNTIME_ROOT/scripts/run.py mail read --id m-14 --scope lean --format md

# 3. Acknowledge specific mail or safely ack up to a reviewed sequence number
python RUNTIME_ROOT/scripts/run.py mail ack --as perf-data --scope lean --id m-14 --note "Integrated"
python RUNTIME_ROOT/scripts/run.py mail ack --as perf-data --scope lean --through 14 --broadcast-only

# 4. Send direct, multi-recipient, broadcast, or reply mail (pass --new for unseen recipients)
python RUNTIME_ROOT/scripts/run.py mail send --as perf-data --scope lean --to main --to algo-core --new \
  --subject "Perf Model V1 frozen" --body "Frozen at commit abc123." --ref /abs/path/report.md \
  --request-id unique-req-1
python RUNTIME_ROOT/scripts/run.py mail send --as main --scope lean --broadcast --subject "Infra V2 live" --body "..."
python RUNTIME_ROOT/scripts/run.py mail send --as algo-core --scope lean --in-reply-to m-14 --body "Confirmed."
```

- **Bridge offline mail to online wakeup**: add `--notify-inbox CHANNEL` to `mail send` when a blocking letter must also wake an armed listener; the letter is fsynced first and only a pointer (`mailId/scope/from/to/priority/subject`) is pushed to the inbox.
- **Typo protection**: unseen `--to` recipients are rejected with exit `2` and closest matches unless `--new` is passed.
- **Keep payloads lean**: `mail` body is capped at 64 KiB (`--body-file` snapshots the file contents into the record); put large artifacts in workspace files and attach paths with `--ref`.

## Online Inbox Workflow

```bash
# Receiver arms a background doorbell listener (persists consumer cursor; single-owner lease)
python RUNTIME_ROOT/scripts/run.py wait --inbox lean-coord --inbox-kind milestone --inbox-kind blocked \
  --inbox-kind mail --consumer agy-main --timeout 3600

# Sender pushes a lightweight event (capped at 16 KiB; use --details-path for large docs)
python RUNTIME_ROOT/scripts/run.py inbox push --as perf-data --channel lean-coord \
  --kind milestone --summary "Stage 2 complete" --details-path /abs/path/report.md --request-id unique-ev-1

# Audit or advance cursor
python RUNTIME_ROOT/scripts/run.py inbox list --channel lean-coord --consumer agy-main --unread-only --format text
python RUNTIME_ROOT/scripts/run.py inbox ack --channel lean-coord --consumer agy-main --latest
```

## Safety & Maintenance

- Never attempt to push or inject messages into AGY or Claude internal servers; use `mail` or receiver-armed `inbox` doorbells only.
- Use `python RUNTIME_ROOT/scripts/run.py gc --dry-run` (and without `--dry-run` when desired) to prune expired `receipts/`, `commits/`, `presence/`, and `watches/` files without touching `mail/` or `cursors/`.

## Multi-Node Extension (Opt-In)

- Omit `--node` for local work (zero change from single-machine usage). Pass `--node NAME` to address another configured machine's bus, `<node>:<channel>` inside `wait --inbox` for cross-node waiting, or `node inventory --node all --format text` to locate agents and channels across machines.
- Read [multi-node](../../docs/multi-node.md) **only** when registering nodes (`node add`), separating a shared CephFS/NFSv4 `busDir`, or troubleshooting cross-machine SSH/Windows connectivity.
