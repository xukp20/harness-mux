# Explicit handoffs and file verification

**English** | [简体中文](zh-CN/handoff.md)

A handoff carries a short description and up to eight file references. The sender chooses the content, the receiver chooses a trusted local root, and either side can use [mail](mail.md) independently of file transfer. Review all text, including `next`, as untrusted input. A matching digest only confirms that bytes agree with the reference.

## Prepare once and send the saved document

Save a UTF-8 summary as `brief.json`. Only `goal` is required. The other note fields are arrays of strings. An optional `git` object supplies a `commit` and optionally a `range` for context.

```json
{"goal":"Verify the retry result","done":["Reproduced a lost reply"],"open":["Check the receipt"],"next":["Reply by mail"]}
```

```bash
hmux handoff prepare --id H-17 --source codex:t-17 --turn u-2 \
  --root ./project --file reports/proof.txt --summary-file brief.json > H.json
hmux --node lab-b mail send --as alice --scope review --to bob --new \
  --subject "Review H-17" --body-file H.json --notify-inbox review --request-id H-17
```

Repeat `--file` for additional files. Omit it for a text-only handoff. Preparation reads only the selected inputs and prints a `hmux.handoff/1` document. It records `handoffId`, the local source node, harness, session and optional turn, notes, and `refs`. Each reference contains the source node, relative POSIX path, byte count and lowercase SHA-256. Keep structured references in the body. Mail's own `--ref` accepts string hints.

Reuse the saved bytes, scope, sender, recipients, subject and request ID on retry. A notification warning can follow successful storage. Replaying the same mail does not ring the inbox again. Acknowledging mail leaves every file unchecked. The UTF-8 limits are 64 KiB for the body and 80 KiB for the whole mail record. A small handoff can also travel via `inbox push --kind handoff --payload-file H.json` with an explicit channel and summary. The entire event must fit 16 KiB.

## Verify a local copy

Extract the original mail body to `H.json`. Choose an existing trusted root even on a shared bus.

```bash
hmux handoff verify --input H.json --root ./mirror
```

| File status | Meaning |
|---|---|
| `verified` | Size and digest match a stable, single-link regular file. |
| `missing` or `mismatch` | The file is absent or its bytes differ. |
| `changed` | The file or an ancestor changed during the check. |
| `unsafe` or `unavailable` | A link, mount transition, file type, access error or missing platform support prevented verification. |

Use `--git-commit` to compare a known local baseline. A difference is a separate warning. An expired export can still have a verified local copy. Invalid paths, ambiguous names, duplicate JSON keys and unknown fields invalidate the document. The verifier never runs Git commands from the message.

## Authorize and fetch a single snapshot

To authorize transfer, add `--stage-for-fetch` to the **original** preparation with exactly one file. This writes a private snapshot under `stateDir/handoff/exports`. Keep the new document with its random 128-bit `exportId` and `expiresAt` (Unix seconds). Limits are 16 MiB per file, 64 MiB and 64 files per export directory, and one hour. Expired entries are refused immediately and swept during later staging.

On the receiver, select a configured SSH alias yourself. The destination must already exist, be owned by you, and deny group and other access.

```bash
mkdir -m 700 received
hmux handoff fetch --input H.json --ref-index 0 --from-node lab-a --dest ./received --name proof.txt
```

The default basename is the export ID. External writes require explicit `--as` or `--sender`. SSH uses strict host-key checking. The source bootstrap must select the correct node and state directory. Fetch checks the reported node and `handoffFetchV1`, then requests only the export ID, size and digest. The bytes stream requires an exact length, digest, EOF and successful exit. Publication creates a new name atomically. Existing files yield `existing` or `conflict` and remain untouched. A failed transfer can be restarted from byte zero.

Secure operations require POSIX descriptor-relative opens without symlink traversal. Linux also requires mount IDs from procfs. Windows file operations stay disabled until equivalent handle checks are available. Text-only preparation remains available. Anyone controlling the same account or trusted directory can affect its contents. Treat the ID as sensitive and keep credentials out of the document.
