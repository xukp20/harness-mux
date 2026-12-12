# CLI Usage & Topic Index

**English** | [简体中文](zh-CN/usage.md)

Use the installed `hmux` entry point (`cpr` remains a compatible alias in `v0.x`). Global options precede the command:

```text
hmux [-V|--version] [--config-file PATH] [--home PATH] [--state-dir PATH] [--bus-dir PATH] [--node NAME] [--binary PATH] [--app-socket PATH] [--external] [--as NAME | --sender NAME] COMMAND
```

Set `HMUX_NODE=<name>` to target a default remote SSH node (`--node local` overrides back to local; local-only commands `config`, `tunnel`, `node`, `harness`, and `gc` ignore `HMUX_NODE`). Command results are JSON by default (pass `--format text|quiet` where supported); pass `--request-id` for idempotent writes and inspect state before retrying.

## Focused Task References

| If you need... | Read |
| --- | --- |
| Codex threads (`doctor`, `server`, `models`, `read --last`, `archive/unarchive/compact`, `create/fork/resume`, `send --mode`, `--service-tier fast`, `--effort persistent`, `--reply-to`, `--external`) | [codex-threads.md](codex-threads.md) |
| Non-Codex & ACP drivers (`--harness claude\|pi\|agy\|dsh\|acp`, `--ephemeral`, `watch`) | [drivers.md](drivers.md) |
| Offline pull-only mailbox (`mail send/check/list/read/ack`) | [mail.md](mail.md) |
| Online doorbells (`inbox`) & single/multi-target `wait` (leases, markers, exit codes `0`–`130`) | [inbox-wait.md](inbox-wait.md) |
| Multi-node SSH routing (`node add/inventory`, shared-FS `busDir`) | [multi-node.md](multi-node.md) |
| Reverse SSH tunnels (`tunnel setup/up/down/autostart`) | [tunnel.md](tunnel.md) |
| Persistent config, `cpr` migration, `gc`, `hmux upgrade`, `codex-delegation` | [ops-and-config.md](ops-and-config.md) |
| Windows Codex Desktop coexistence & Win32 ACLs | [windows.md](windows.md) |
| Per-harness setup (`codex`, `claude`, `gemini`, `dsh`, `pi`) | [harnesses/README.md](harnesses/README.md) |

## Quick Anchor Index (Legacy Links)

### Inspect and connect
See [codex-threads.md#inspect--connect](codex-threads.md#inspect--connect).

### Create, fork and resume
See [codex-threads.md#create-fork--resume](codex-threads.md#create-fork--resume).

### Send, wait and interrupt
See [codex-threads.md#send-interrupt--single-thread-wait](codex-threads.md#send-interrupt--single-thread-wait) and [inbox-wait.md#canonical-wait-exit-codes](inbox-wait.md#canonical-wait-exit-codes).

### CLI Ergonomics & Read-Only `watch` (`v0.9.0+`)
See [drivers.md#everyday-usage--cli-ergonomics](drivers.md#everyday-usage--cli-ergonomics) and [drivers.md#read-only-live-stream-hmux-watch-vs-hmux-wait](drivers.md#read-only-live-stream-hmux-watch-vs-hmux-wait).

### Multi-target wait and structured inboxes
See [inbox-wait.md](inbox-wait.md).

### Inbox commands
See [inbox-wait.md#common-path-inbox-push---wait---inbox---ack](inbox-wait.md#common-path-inbox-push---wait---inbox---ack).

### Offline pull-only mail, custom state directory, and state GC
See [mail.md](mail.md) and [ops-and-config.md](ops-and-config.md).

### Persistent configuration
See [ops-and-config.md#persistent-configuration--directory-resolution](ops-and-config.md#persistent-configuration--directory-resolution).

### Reply delivery
See [codex-threads.md#reply-delivery---reply-to--reply](codex-threads.md#reply-delivery---reply-to--reply).

### External agents
See [codex-threads.md#external-agents---external](codex-threads.md#external-agents---external).

### Upgrading (`hmux upgrade`)
See [ops-and-config.md#explicit-upgrading-hmux-upgrade](ops-and-config.md#explicit-upgrading-hmux-upgrade).

### Native delegation
See [ops-and-config.md#native-codex-subagent-delegation](ops-and-config.md#native-codex-subagent-delegation).
