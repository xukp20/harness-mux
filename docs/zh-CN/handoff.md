# 显式交接与文件核验

[English](../handoff.md) | **简体中文**

交接对象包含简短说明和最多八个文件引用。发送者选择内容，接收者指定可信本地根目录。包括 `next` 在内的所有文字都需要人工审阅。摘要匹配仅表示文件字节与引用一致。

## 准备一次，发送已保存的对象

先将 UTF-8 摘要保存为 `brief.json`。只有 `goal` 必填，其余说明字段为字符串数组。可选的 `git` 对象包含 `commit`，也可附带 `range`，用于说明基线。

```json
{"goal":"核对重试结果","done":["复现回包丢失"],"open":["确认回执"],"next":["通过邮件回复"]}
```

```bash
hmux handoff prepare --id H-17 --source codex:t-17 --turn u-2 \
  --root ./project --file reports/proof.txt --summary-file brief.json > H.json
hmux --node lab-b mail send --as alice --scope review --to bob --new \
  --subject "核对 H-17" --body-file H.json --notify-inbox review --request-id H-17
```

可重复传入 `--file`，纯文字交接可以省略。准备操作仅读取选定的输入，向标准输出写入 `hmux.handoff/1` 对象，记录 `handoffId`、本机节点、harness、会话、可选回合、说明和 `refs`。每项引用包含来源节点、相对 POSIX 路径、字节数和小写 SHA-256。结构化引用放在正文中，邮件自己的 `--ref` 只接受字符串提示。

重试时复用保存的内容、scope、发送者、收件人、主题和请求 ID。通知告警可能发生在邮件保存成功后，重复发送相同邮件不会再次通知。签收邮件后文件仍待核验。按 UTF-8 字节计，正文上限 64 KiB，整封邮件记录上限 80 KiB。短交接也可通过 `inbox push --kind handoff --payload-file H.json` 加显式频道和摘要发送，整条事件上限 16 KiB。

## 核验本地副本

把邮件原始正文提取为 `H.json`。即使双方共享总线，也要指定已存在的可信根目录。

```bash
hmux handoff verify --input H.json --root ./mirror
```

| 文件状态 | 含义 |
|---|---|
| `verified` | 普通文件只有一个硬链接，读取期间稳定，大小和摘要一致。 |
| `missing` 或 `mismatch` | 文件缺失或内容不匹配。 |
| `changed` | 核验期间文件或上级目录发生变化。 |
| `unsafe` 或 `unavailable` | 链接、跨挂载、文件类型、访问错误或平台能力限制阻止了核验。 |

传入 `--git-commit` 可对照已知本地基线。差异单列为告警。非法路径、名称冲突、重复 JSON 键和未知字段会导致整个对象被拒绝。核验不会运行消息中的 Git 命令。

## 跨节点交付

通过[邮件](mail.md)或 [inbox](inbox-wait.md) 发送已保存的交接对象。接收者还需要通过现有共享工作区或另行安排的传输获得文件副本。共享消息总线无法证明双方挂载了相同文件。使用文件前，请在接收端执行 `handoff verify`。

跨机原始二进制取件已延后。本版仅开放 `handoff prepare` 和 `handoff verify`，不暂存导出、不声明 `handoffFetchV1`，也不通过单行 JSON RPC 接收二进制流。`handoffRefsV1` 仅表示支持交接引用对象。

文件核验依赖 POSIX 目录描述符和逐段禁跟随链接。Linux 还需通过 procfs 读取挂载 ID。Windows 在具备等效句柄校验前关闭文件核验，仍可准备纯文字交接。
