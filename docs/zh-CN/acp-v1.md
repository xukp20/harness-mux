# ACP v1 会话

本文介绍 v0.10 的驱动核心。共享 CLI、RPC、配置读取和 worker 尚待接线，示例展示接线后的用法。

## 新建和继续会话

```sh
hmux create --harness acp --agent local --model large --acp-mode edit \
  --effort high --acp-speed false --message "概括本次改动" --wait
hmux send --session acp:ID --message "哪些测试覆盖了它们？" --wait
hmux status --session acp:ID --format json
```

请使用目标适配器实际提供的选项值。无消息创建只做有超时限制的握手，偏好留待首次发送时应用。不加 `--wait` 仅确认已受理，配置或提示词发送是否失败需查看该轮回执。

| 适配器声明的能力 | 已有原生会话 ID 时的下一轮行为 |
| --- | --- |
| 两者皆有 | `session/resume` |
| 仅 `sessionCapabilities.resume`，包括空对象 `{}` | 无回放 `session/resume` |
| 仅 `loadSession: true` | `session/load` 并隔离历史 |
| 两者皆无 | 仅支持单轮。请新建会话或显式交接 |

只有尚未使用且没有原生 ID 的会话才能调用 `session/new`。恢复失败保留原 ID 和失败阶段。驱动先查已完成的回执，再检查可执行文件。已使用的会话若缓存为仅支持单轮，拒绝前会重新探测。worker 以本次握手为准。

准备期间只接受匹配会话的元数据。命令和配置列表均全量替换，空列表表示清空。命令仅供发现，斜杠输入按普通提示词发送。恢复期间回放的文本、工具、思考和 marker 不会唤醒等待者。若适配器在 prompt 开始后继续回放且不标来源，客户端无法可靠区分历史和实时输出。

## 会话设置

| CLI | RPC | ACP 类别 |
| --- | --- | --- |
| `--model` | `model` | `model` |
| `--acp-mode` | `acpMode` | `mode` |
| `--effort` | `effort` | `thought_level` |
| `--acp-speed` | `acpSpeed` | `speed` |

驱动按表格顺序逐项配置。分组和普通选择项均用协议值，布尔项只接受 `true` 或 `false`。当前值相同时跳过写入，每次都依据最新列表解析，发送提示词前复核所有目标。若切换模型后所需 effort 消失，结果包含 `applied`、`failedOption`、按选项 ID 列出的 `availableValues` 和 `promptSent: false`。已成功的设置可能持续生效，重试前请先检查。

状态展示最近一次的 `acpRecovery`、`acpConfigOptions`、`acpConfigSource` 和 `acpConfigObservedAt`。列表为 null 表示未知，空数组表示适配器明确没有选项。缓存只用于展示。未提供现代列表时，旧模式设置需要适配器声明可用模式，旧模型设置需要目标 profile 显式启用 `legacySetModel: true`。现代设置失败后不会改走旧接口。

## 权限审批与本地 stdio MCP

`--acp-mode` 控制代理模式，与投递 `--mode` 和客户端审批 `--permission-mode` 相互独立。`permission` 记录包含 `effective`、`source`、`profile`、`shadowed` 和 `warningCodes`。优先级依次为显式 CLI、已保存会话、profile、驱动默认、拒绝。内置或合并补入的 profile 拒绝策略可能遮蔽驱动默认值。旧记录显示为 `session/legacy`。

- deny、default 和 plan 拒绝。auto 和 allow-once 必须有一次性授权选项。
- workspace-write 和 accept-edits 只检查 read、search、edit、think 和 fetch 工具类别，不提供路径隔离。
- bypass 和 allow-always 可以授予长期权限。取消或会话准备阶段不放行审批。客户端不开放文件系统和终端回调。

目标机管理员可参考以下配置，路径应换成该机器上受信任的本地可执行文件。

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

带消息创建或发送时可传 `--mcp-profile docs`。每轮需要时都要重新选择，省略时发送 `mcpServers: []`。SSH 只传选择名。拒绝内联命令、环境覆盖、URL 和另指定的配置文件。请保护目标配置和可执行文件。适配器能接触被选中的凭据，只应授权受信任的适配器。

## 接线清单

1. 在 create 和 send 上调用 `acp_v1.add_parser`。将 `run` 的结果并入协议参数，在套用偏好前把 `fingerprint_fields` 并入既有指纹，保留原模型和策略字段。裸会话在接收端解析真实驱动，其他驱动继续使用原 effort 校验。
2. 对实际 ACP 目标检查 `required_features`。通过 `remote_op` 选操作名，交给原处理函数前用 `handle_rpc` 校验原始别名。`trusted_defaults` 只能来自目标机管理员。保留身份、请求 ID、超时和归属校验。`FEATURES` 四项能力分别在接通后公布。
3. 将未合并的驱动配置交给 `permission_info`。本地配置保留 `legacySetModel` 和已校验的 `mcpProfiles`，展示用 `redact_profile`。查回执后，凭受信任的配置路径和当前适配器命令调用 `mcp_spec`，worker 从同一可信来源重建 `McpServers`。使用 MCP 时禁止回退到旧会话保存的命令。stderr 经 `McpServers.stderr` 处理，丢弃空块。
4. 探测共用 `initialize_params` 和 `parse_initialize`。传给 `preflight_send` 的回调分别返回重放结果或 null、限时握手结果。每轮 worker 执行一次 `AcpTurn.execute`。runner 在启动前已递增轮数，应按预留前的轮数设置 `consumed`。传入取消检查回调，将 `AcpCancelled` 作为中断处理。同步请求回调负责超时和取消，返回解包后的 result 对象。通知交给 `update`，审批交给 `permission`。沿用当前轮归属校验，只持久化投影事件和最终 `snapshot()`。保留 worker 的停止原因、截断、回执和 wait 处理。禁止记录原始帧和适配器错误原文。
