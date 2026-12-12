# 历史检索与指定回合分叉

[English](../history-search.md) | **简体中文**

用 `search` 查找候选会话。`find` 和按名称唯一解析的行为保持不变。执行后续操作前，请明确选择节点、harness 和完整 ID。

```bash
hmux --node all search "断线" --harness all --scope title --limit 20
hmux --node lab-a search "断线" --scope text --provider review
hmux --node lab-a search "断线" --occurrences T
```

## 查看覆盖范围

默认按 `title` 检索 Codex。正文检索需显式指定 `--scope text`。检索忽略邮件 scope。用 `--archived` 查询 Codex 归档。每项命中包含本地路由别名（`routeNode`）、对端身份（`reportedNode`）、harness、会话 ID、provider、更新时间、匹配类型和覆盖范围。Codex 的 `sessionId` 为原生线程 ID。

| 覆盖标记 | 实际范围 |
|---|---|
| `indexedTitle` | 在已确认支持仅查索引的连接上检索 Codex 标题。 |
| `loadedTitle`、`initialTitle` | 已加载和新建线程的元数据，含空线程。归档查询跳过这两类补集。 |
| `nativeText` | 实验性 Codex 全文检索。逐页按 provider 过滤。只有片段时无法确定回合 ID。 |
| `occurrences` | 在单节点选定线程中定位命中。使用 `--occurrences T`（或 `--scope text --thread T`），省略 provider 和归档过滤。 |
| `retainedTitles`、`retainedEvents` | hmux 在本地保留的会话标题或可见的用户、助手事件。每个会话返回首个保留命中。 |

定位命中时，`turnCursor` 锚定对应回合。`snippetMatchRange` 采用 [Codex 的 UTF-16 偏移](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/thread.rs)，针对显示片段，包含起点、不含终点。例如 `😀OK` 中 `OK` 的范围是 2–4。`textUnsupported` 或 `locationUnknown` 表示原生方法缺失。端点故障另列告警。

其他 harness 的相邻助手增量可跨事件页匹配。遇到缺口时中断拼接。`assistantOnly` 表示扫描范围内没有保留用户输入。检索排除隐藏思考、工具参数、stderr、环境信息和宿主私有历史。已清理的临时会话历史无法恢复。

## 继续有限范围的检索

即使结果为空，也要查看 `partial`、`warnings`、`coverageByNode` 和 `nextCursorByNode`。结果数量按节点限制。每次查询中每个来源预算为 32 页或 32 次请求，以及 4 MiB 序列化数据。默认时限为 10 秒。`--limit` 接受 1–100，`--timeout` 接受不超过 120 的正数秒。跨节点按更新时间排序仅供参考。

```bash
hmux --node lab-a search "断线" --harness all --scope title --limit 20 --cursor TOKEN
```

续页时只选一个节点，保持检索词、过滤条件和数量上限一致。会话顺序变化可能导致保留事件位置失效。覆盖不完整且没有可用续页时，请重新检索。成功但无命中时退出码为零，所有来源都失败时返回非零。

## 从已结束回合分叉

```bash
hmux --node lab-a fork --thread T --last-turn U --request-id F --title "从 U 继续"
```

传入**精确**的原生回合 ID。子线程保留 U，排除之后的回合。两个线程必须位于同一节点。可选的 `--provider` 选择目标 provider。源线程必须持久化且静止。目标端必须确认支持边界字段和延迟目标续跑。省略 `--last-turn` 时沿用已有分叉行为。

分叉响应或子线程元数据中至少一处须通过 `forkedFromId` 确认来源，两处都有值时必须一致。核验失败后，请根据 `childId` 检查父子线程。核验通过后，改名被拒时回执标明 `renameFailed`，改名响应丢失时标明 `renameUnknown`。两者均保留 `childId` 和 `boundaryVerified=true`。核验或改名未完成时，`blocked=true` 阻止首次执行和重放发送首条消息。

远端回执缺失或不匹配时返回 `delivery_unknown`（退出码 `7`，`retryable=false`）。指定 `--message` 时，回执还须确认对应的 `:send` 请求。请保留原请求 ID，继续操作前先核查回执。

父线程可以继续使用。文件、设置及当前目标不会随历史回退。后续显式回合可能恢复继承的目标。检查期间其他客户端仍可写入，边界重要时请协调各写入者。
