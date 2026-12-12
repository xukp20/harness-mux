# ACP v1 会话

ACP 驱动适用于支持协议版本 1 的适配器。每轮都会启动新的适配器进程，重新协商会话能力。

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

## 跨节点写入

目标节点公布 `acpResumeV1`、`acpConfigOptionsV1`、`acpPolicyInfoV1` 和 `acpMcpProfileV1`，表示驱动支持相应功能。恢复能力和会话选项仍需由当前适配器声明。

使用 `--acp-mode`、`--acp-speed`、传统枚举之外的自定义 effort 或 `--mcp-profile` 时，客户端先一次性检查目标能力，再发送 `v1.strict` 信封。接收端分派前复验所需能力。若能力缺失，请升级目标节点。客户端不会删掉设置重试。未带这些字段的原有请求沿用旧操作名和回执指纹。

裸会话 ID 由目标节点解析，再按实际驱动校验选项。选用 MCP 时应使用目标节点自己的配置。worker 在发送服务列表前再次核对 profile 和配置文件版本，配置变动会导致该轮失败。使用 MCP 的轮次会丢弃适配器原始 stderr 和非协议 stdout。
