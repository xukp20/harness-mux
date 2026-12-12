# ACP v1 sessions

Use the ACP driver for adapters that support protocol version 1. Each turn starts a fresh adapter process and negotiates the session again.

## Start or continue a session

```sh
hmux create --harness acp --agent local --model large --acp-mode edit \
  --effort high --acp-speed false --message "Summarize the changes" --wait
hmux send --session acp:ID --message "Which tests cover them?" --wait
hmux status --session acp:ID --format json
```

Use the agent's actual option values. A create without a message runs only a bounded handshake. It saves preferences as pending until the first send. A response without `--wait` confirms acceptance. Check the turn receipt for configuration or prompt failures.

| Adapter advertises | Next turn with a native session ID |
| --- | --- |
| Both capabilities | `session/resume` |
| Only `sessionCapabilities.resume`, including `{}` | `session/resume` without replay |
| Only `loadSession: true` | `session/load` with history isolated |
| Neither | Single turn only. Start a new session or hand off explicitly |

Only an unused session without a native ID can call `session/new`. A failed recovery retains the ID and failure phase. The driver checks finalized receipts before trying the binary again. A cached single-turn restriction on a used session gets a fresh probe. The worker decides from its own handshake.

During setup, only matching session metadata passes through. Command and option lists replace previous lists, including when empty. Commands are for discovery. Slash input goes to the adapter as ordinary prompt text. Replayed text, tools, thoughts and markers cannot wake waiters during recovery. An adapter that sends unmarked history after the prompt starts cannot be distinguished reliably from live output.

## Session settings

| CLI | RPC | ACP category |
| --- | --- | --- |
| `--model` | `model` | `model` |
| `--acp-mode` | `acpMode` | `mode` |
| `--effort` | `effort` | `thought_level` |
| `--acp-speed` | `acpSpeed` | `speed` |

The driver applies these in table order. Select values use the wire value, including within groups. Boolean values require `true` or `false`. The driver skips unchanged settings, resolves each selection against the newest list and checks every target again before the prompt. If a model change removes the requested effort, the result includes `applied`, `failedOption`, `availableValues` by option ID and `promptSent: false`. Earlier writes can persist. Inspect them before retrying.

Status shows the latest `acpRecovery`, `acpConfigOptions`, `acpConfigSource` and `acpConfigObservedAt`. A null list means unknown. An empty list means the adapter advertised no options. Cached values are display-only. With no modern list, legacy mode changes require advertised modes. Legacy model changes require the target profile's explicit `legacySetModel: true`. A failed modern setter never triggers a legacy retry.

## Approval and local stdio MCP

`--acp-mode` controls the agent. Delivery `--mode` and client `--permission-mode` are independent. The `permission` record gives `effective`, `source`, `profile`, `shadowed` and `warningCodes`. Priority runs from explicit CLI to saved session, profile, driver and finally deny. Built-in or automatically filled profile deny can shadow the driver. Old records appear as `session/legacy`.

- Deny, default and plan reject. Auto and allow-once require an allow-once choice.
- Workspace-write and accept-edits check only read, search, edit, think and fetch tool kinds. They provide no path isolation.
- Bypass and allow-always can grant remembered access. Cancellation and setup block approval. The client exposes neither filesystem nor terminal callbacks.

Example target administrator configuration, with paths replaced by trusted local binaries on that target.

```json
{
  "drivers": {
    "acp": {
      "profiles": {
        "local": {
          "command": ["/opt/agents/local", "acp"],
          "permissionPolicy": "deny",
          "mcpProfiles": {
            "docs": [
              {"name": "index", "command": "/opt/tools/docs-index", "args": [], "env": {}}
            ]
          }
        }
      }
    }
  }
}
```

Use `--mcp-profile docs` on a create with a message or on a send. Repeat the selection for every turn that needs it. Otherwise the adapter receives `mcpServers: []`. Only a profile name crosses SSH. No inline commands, environment overrides, URLs or alternate configuration files are accepted. Protect the target configuration and executables. Only grant access to trusted adapters because the adapter receives the selected credentials.

## Remote writes

The target advertises `acpResumeV1`, `acpConfigOptionsV1`, `acpPolicyInfoV1` and `acpMcpProfileV1`. These describe driver support. The selected adapter still has to advertise recovery and session options.

For `--acp-mode`, `--acp-speed`, custom effort values outside the traditional list and `--mcp-profile`, the client checks the target’s capabilities once and sends a `v1.strict` envelope. The target validates the required capabilities before dispatch. If a capability is missing, upgrade the node. The client never retries by dropping a setting. Existing requests without these fields retain the original operation and receipt fingerprint.

The target resolves bare session IDs and rechecks driver-specific options. When selecting MCP, use the target’s own configuration. The worker checks the profile and file revision again before sending the server list. If configuration changes, the turn fails. Raw adapter stderr and non-protocol stdout are discarded on MCP turns.
