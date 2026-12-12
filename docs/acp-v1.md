# ACP v1 sessions

This guide covers the v0.10 driver core. The shared CLI, RPC, configuration reader and worker still need integration. Examples show the intended interface after that step.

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

## Integration checklist

1. Call `acp_v1.add_parser` on create and send. Merge `run` fields into wire arguments and `fingerprint_fields` into existing fingerprints before applying preferences. Keep the existing model and policy fields. Resolve bare session harnesses on the receiver. Keep other drivers' effort rules.
2. Check `required_features` on the actual ACP target. Use `remote_op` and validate the original alias via `handle_rpc` before dispatch to the existing handler. Supply only target-owned `trusted_defaults`. Keep attribution, request IDs, timeouts and ownership checks. Advertise each of the four `FEATURES` only after wiring it.
3. Pass the unmerged driver config to `permission_info`. Preserve `legacySetModel` and validated `mcpProfiles` in local config. Use `redact_profile` for display. Call `mcp_spec` after receipt lookup with the trusted config path and current adapter command. Reconstruct `McpServers` in the worker from the same trusted source. Never use a saved command fallback for MCP. Drain stderr through `McpServers.stderr` and discard empty chunks.
4. Use `initialize_params` and `parse_initialize` for probes. For `preflight_send`, pass callbacks returning the replayed result or null, and the bounded initialize result. Run one `AcpTurn.execute` per worker. Set `consumed` from the pre-reservation turn count because the runner increments it before launch. Pass the cancellation predicate and handle `AcpCancelled` as an interruption. Its synchronous request callback returns unwrapped result objects and owns deadlines and cancellation. Route notifications through `update` and approval through `permission`. Persist only projected events and the final `snapshot()` under the existing turn ownership check. Keep the worker's stop reason, truncation, receipt and wait handling. Never log raw frames or adapter errors.
