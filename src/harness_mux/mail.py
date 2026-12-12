"""Pull-only offline agent mailbox with single-table scoped storage and per-reader acks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Iterable

from .state import append_jsonl, atomic_json, decode_jsonl, locked, private_dir, read_json


DEFAULT_SCOPE = "default"
BROADCAST = "*"
MAX_MAIL_BODY_BYTES = 64 * 1024
MAX_MAIL_RECORD_BYTES = 80 * 1024
MAX_SUBJECT_CHARS = 200
VALID_PRIORITIES = ("normal", "blocking")

_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$")


class MailUsageError(ValueError):
    """Semantic validation error for mail operations (maps to CLI exit code 2)."""


def validate_scope(scope: str | None) -> str:
    cleaned = (scope or DEFAULT_SCOPE).strip()
    if not _SCOPE_RE.match(cleaned) or ".." in cleaned:
        raise MailUsageError(
            "Invalid scope: use 1-64 characters matching [A-Za-z0-9._-], starting with alphanumeric and without '..'"
        )
    return cleaned


def validate_agent(name: str | None, label: str = "agent") -> str:
    cleaned = (name or "").strip()
    if not cleaned or cleaned == BROADCAST or not _AGENT_RE.match(cleaned) or ".." in cleaned:
        raise MailUsageError(
            f"Invalid {label}: use 1-64 non-whitespace characters starting with alphanumeric (not '*')"
        )
    return cleaned


def levenshtein(left: str, right: str) -> int:
    a = left.casefold()
    b = right.casefold()
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def closest_matches(target: str, candidates: Iterable[str], limit: int = 3) -> list[str]:
    unique = sorted({c for c in candidates if c and c != target})
    if not unique:
        return []
    t_low = target.casefold()
    max_dist = max(2, len(t_low) // 3)
    scored: list[tuple[int, int, str]] = []
    for cand in unique:
        c_low = cand.casefold()
        dist = levenshtein(t_low, c_low)
        substring_bonus = 0 if (t_low in c_low or c_low in t_low) else 1
        if dist <= max_dist or substring_bonus == 0:
            scored.append((substring_bonus, dist, cand))
    scored.sort()
    return [cand for _, _, cand in scored[:limit]]


def _canonical_payload(
    *,
    sender: str,
    recipients: list[str],
    priority: str,
    subject: str,
    body: str | None,
    refs: list[str],
    in_reply_to: str | None,
) -> dict:
    return {
        "from": sender,
        "to": recipients,
        "priority": priority,
        "subject": subject,
        "body": body or "",
        "refs": refs,
        "inReplyTo": in_reply_to,
    }


def _preview_text(body: str | None, max_chars: int = 120) -> str:
    if not body:
        return ""
    compact = " ".join(body.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def format_mail_check_text(data: dict) -> str:
    lines = [
        f"Mail Check | scope={data['scope']} | as={data['reader']} | node={data.get('mailNode', 'unknown')} | store={data['storePath']}",
        (
            f"Unread: {data['unreadCount']} total "
            f"({data['directUnreadCount']} direct, {data['broadcastUnreadCount']} broadcast, "
            f"{data['blockingUnreadCount']} blocking) | latestSeq={data['latestSeq']}"
        ),
    ]
    previews = data.get("previews") or []
    if not previews:
        lines.append("(previews omitted by --limit 0)" if data.get("unreadCount", 0) > 0 else "(no unread mail)")
        return "\n".join(lines)
    for item in previews:
        flags = []
        if item.get("priority") == "blocking":
            flags.append("BLOCKING")
        if item.get("broadcast"):
            flags.append("BROADCAST")
        tag = f"[{' '.join(flags)}] " if flags else ""
        lines.append(
            f"- {item['id']} (seq={item['seq']}, {_format_ts(item.get('ts'))}) "
            f"from={item['from']} {tag}{item['subject']}"
        )
        if item.get("preview"):
            lines.append(f"    {item['preview']}")
    return "\n".join(lines)


def format_mail_list_text(data: dict) -> str:
    lines = [
        f"Mail List | scope={data['scope']} | as={data['reader']} | node={data.get('mailNode', 'unknown')} | state={data['state']} | store={data['storePath']}",
        f"Showing {len(data['messages'])} of {data['totalMatching']} matching (latestSeq={data['latestSeq']})",
    ]
    if not data["messages"]:
        lines.append("(empty)")
        return "\n".join(lines)
    for item in data["messages"]:
        state_mark = "ACK" if item.get("acked") else "NEW"
        bcast = " *" if item.get("broadcast") else ""
        prio = " [BLOCKING]" if item.get("priority") == "blocking" else ""
        lines.append(
            f"- [{state_mark}] {item['id']} (seq={item['seq']}, {_format_ts(item.get('ts'))}) "
            f"from={item['from']} to={','.join(item['to'])}{bcast}{prio} | {item['subject']}"
        )
        if item.get("preview"):
            lines.append(f"    {item['preview']}")
    return "\n".join(lines)


def format_mail_read_md(data: dict) -> str:
    msg = data["message"]
    to_label = "broadcast (*)" if msg.get("to") == [BROADCAST] else ", ".join(msg.get("to") or [])
    lines = [
        f"# {msg['id']}: {msg['subject']}",
        "",
        f"- **Scope**: `{data['scope']}` (`{data['storePath']}`)",
        f"- **Seq**: `{msg['seq']}`",
        f"- **Time**: {_format_ts(msg.get('ts'))}",
        f"- **From**: `{msg['from']}`",
        f"- **To**: `{to_label}`",
        f"- **Priority**: `{msg['priority']}`",
    ]
    if msg.get("inReplyTo"):
        lines.append(f"- **In-Reply-To**: `{msg['inReplyTo']}`")
    if msg.get("refs"):
        lines.append("- **Refs**:")
        for ref in msg["refs"]:
            lines.append(f"  - `{ref}`")
    lines.append("")
    if msg.get("body"):
        lines.append(msg["body"].rstrip())
        lines.append("")
    acks = data.get("acks") or []
    lines.append(f"## Acknowledgements ({len(acks)})")
    if not acks:
        lines.append("- _(none)_")
    else:
        for ack in acks:
            note = f": {ack['note']}" if ack.get("note") else ""
            lines.append(f"- `{ack['reader']}` ({_format_ts(ack.get('ts'))}){note}")
    replies = data.get("replies") or []
    if replies:
        lines.append("")
        lines.append(f"## Replies ({len(replies)})")
        for rep in replies:
            lines.append(f"- `{rep['id']}` from `{rep['from']}` ({_format_ts(rep.get('ts'))}): {rep['subject']}")
    return "\n".join(lines).rstrip()


class MailStore:
    """Single-table scoped mailbox (messages.jsonl + acks.jsonl + readers.json + .lock)."""

    def __init__(self, state_dir: Path, *, shared_fs: bool = False):
        self.state_dir = state_dir
        self.shared_fs = bool(shared_fs)
        self.root = state_dir / "mail"

    def scope_dir(self, scope: str | None) -> Path:
        return self.root / validate_scope(scope)

    def messages_path(self, scope: str | None) -> Path:
        return self.scope_dir(scope) / "messages.jsonl"

    def acks_path(self, scope: str | None) -> Path:
        return self.scope_dir(scope) / "acks.jsonl"

    def readers_path(self, scope: str | None) -> Path:
        return self.scope_dir(scope) / "readers.json"

    def lock_path(self, scope: str | None) -> Path:
        return self.scope_dir(scope) / ".lock"

    def list_scopes(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and not p.name.startswith("."))

    def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        rows: list[dict] = []
        with path.open("rb") as stream:
            for raw in stream:
                parsed = decode_jsonl(raw)
                if parsed is not None:
                    rows.append(parsed)
        return rows

    def _load_messages(self, scope: str) -> list[dict]:
        rows = [r for r in self._read_jsonl(self.messages_path(scope)) if isinstance(r.get("seq"), int)]
        rows.sort(key=lambda r: r["seq"])
        return rows

    def _load_acks(self, scope: str) -> list[dict]:
        return [r for r in self._read_jsonl(self.acks_path(scope)) if r.get("id") and r.get("reader")]

    def _load_readers(self, scope: str) -> set[str]:
        doc = read_json(self.readers_path(scope), {}) or {}
        known = doc.get("known")
        return {str(x) for x in known if isinstance(x, str)} if isinstance(known, list) else set()

    def _save_readers(self, scope: str, known: set[str]) -> None:
        atomic_json(self.readers_path(scope), {"known": sorted(known), "updatedAt": time.time()})

    @staticmethod
    def _known_identities(messages: list[dict], acks: list[dict], registered: set[str]) -> set[str]:
        known = set(registered)
        for msg in messages:
            if msg.get("from"):
                known.add(msg["from"])
            for target in msg.get("to") or []:
                if target != BROADCAST:
                    known.add(target)
        for ack in acks:
            if ack.get("reader"):
                known.add(ack["reader"])
        return known

    @staticmethod
    def _ack_index(acks: list[dict]) -> dict[str, dict[str, dict]]:
        index: dict[str, dict[str, dict]] = {}
        for ack in acks:
            by_reader = index.setdefault(ack["id"], {})
            by_reader.setdefault(ack["reader"], ack)
        return index

    @staticmethod
    def _addressed_to(msg: dict, reader: str) -> bool:
        targets = msg.get("to") or []
        return BROADCAST in targets or reader in targets

    @staticmethod
    def _append_jsonl(path: Path, records: list[dict]) -> None:
        private_dir(path.parent)
        append_jsonl(path, (json.dumps(record, ensure_ascii=False, separators=(",", ":")) for record in records))

    async def _register_reader_if_new(self, scope: str, reader: str) -> None:
        if reader in self._load_readers(scope):
            return
        private_dir(self.scope_dir(scope))
        async with locked(self.lock_path(scope), timeout=30, shared_fs=self.shared_fs):
            known = self._load_readers(scope)
            if reader not in known:
                known.add(reader)
                self._save_readers(scope, known)

    async def send(
        self,
        *,
        scope: str | None = None,
        sender: str,
        to: list[str] | None = None,
        broadcast: bool = False,
        allow_new: bool = False,
        priority: str = "normal",
        subject: str | None = None,
        body: str | None = None,
        refs: list[str] | None = None,
        in_reply_to: str | None = None,
        reply_all: bool = False,
        request_id: str | None = None,
        notify_inbox: str | None = None,
        inbox_store=None,
    ) -> dict:
        resolved_scope = validate_scope(scope)
        resolved_sender = validate_agent(sender, "sender")
        if priority not in VALID_PRIORITIES:
            raise MailUsageError(f"Invalid priority '{priority}'; expected one of {', '.join(VALID_PRIORITIES)}")
        if broadcast and to:
            raise MailUsageError("Cannot combine --broadcast with --to")
        if reply_all and not in_reply_to:
            raise MailUsageError("--reply-all requires --in-reply-to")
        if reply_all and (to or broadcast):
            raise MailUsageError("Cannot combine --reply-all with explicit --to or --broadcast")

        cleaned_refs = [r.strip() for r in (refs or []) if r and r.strip()]
        cleaned_body = body if body is not None else ""
        if len(cleaned_body.encode("utf-8")) > MAX_MAIL_BODY_BYTES:
            raise MailUsageError(
                f"Mail body exceeds {MAX_MAIL_BODY_BYTES} bytes; write large content to a workspace file and pass --ref instead"
            )

        sdir = self.scope_dir(resolved_scope)
        private_dir(sdir)
        deduplicated = False
        async with locked(self.lock_path(resolved_scope), timeout=30, shared_fs=self.shared_fs):
            messages = self._load_messages(resolved_scope)
            acks = self._load_acks(resolved_scope)
            registered = self._load_readers(resolved_scope)

            parent = None
            if in_reply_to:
                parent = next((m for m in messages if m.get("id") == in_reply_to), None)
                if parent is None:
                    raise MailUsageError(f"Parent mail not found in scope '{resolved_scope}': {in_reply_to}")

            if broadcast:
                recipients = [BROADCAST]
            elif to:
                recipients = list(dict.fromkeys(validate_agent(target, "recipient") for target in to))
            elif parent is not None:
                if reply_all:
                    if BROADCAST in (parent.get("to") or []):
                        recipients = [BROADCAST]
                    else:
                        pool = [parent["from"], *(t for t in (parent.get("to") or []) if t != BROADCAST)]
                        recipients = list(dict.fromkeys(t for t in pool if t != resolved_sender))
                        if not recipients:
                            recipients = [parent["from"]]
                else:
                    recipients = [parent["from"]]
            else:
                raise MailUsageError("Specify at least one --to recipient, --broadcast, or --in-reply-to")

            resolved_subject = (subject or "").strip()
            if not resolved_subject and parent is not None:
                parent_subj = parent.get("subject") or ""
                auto_subj = parent_subj if parent_subj.startswith("Re: ") else f"Re: {parent_subj}"
                resolved_subject = auto_subj[:MAX_SUBJECT_CHARS]
            if not resolved_subject:
                raise MailUsageError("Mail --subject must be non-empty")
            if len(resolved_subject) > MAX_SUBJECT_CHARS:
                raise MailUsageError(f"Mail --subject exceeds {MAX_SUBJECT_CHARS} characters")

            desired_payload = _canonical_payload(
                sender=resolved_sender,
                recipients=recipients,
                priority=priority,
                subject=resolved_subject,
                body=cleaned_body,
                refs=cleaned_refs,
                in_reply_to=in_reply_to,
            )
            if request_id:
                for existing in messages:
                    if existing.get("from") == resolved_sender and existing.get("requestId") == request_id:
                        existing_payload = _canonical_payload(
                            sender=existing["from"],
                            recipients=existing.get("to") or [],
                            priority=existing.get("priority", "normal"),
                            subject=existing.get("subject", ""),
                            body=existing.get("body", ""),
                            refs=existing.get("refs") or [],
                            in_reply_to=existing.get("inReplyTo"),
                        )
                        if existing_payload != desired_payload:
                            raise MailUsageError(
                                f"Request ID '{request_id}' was already used by '{resolved_sender}' for a different mail message"
                            )
                        record = existing
                        deduplicated = True
                        break

            if not deduplicated:
                known = self._known_identities(messages, acks, registered) | {resolved_sender}
                if recipients != [BROADCAST] and not allow_new:
                    unknown = [r for r in recipients if r not in known]
                    if unknown:
                        hints = []
                        for name in unknown:
                            cands = closest_matches(name, known)
                            if cands:
                                hints.append(f"'{name}' (did you mean {', '.join(cands)}?)")
                            else:
                                hints.append(f"'{name}'")
                        known_list = ", ".join(sorted(known)) if known else "(none yet)"
                        raise MailUsageError(
                            f"Unknown recipient(s) in scope '{resolved_scope}': {'; '.join(hints)}. "
                            f"Known identities: {known_list}. Pass --new to register new recipient(s)."
                        )

                seq = (messages[-1]["seq"] if messages else 0) + 1
                record = {
                    "id": f"m-{seq}",
                    "seq": seq,
                    "ts": time.time(),
                    "from": resolved_sender,
                    "to": recipients,
                    "priority": priority,
                    "subject": resolved_subject,
                }
                if cleaned_body:
                    record["body"] = cleaned_body
                if cleaned_refs:
                    record["refs"] = cleaned_refs
                if in_reply_to:
                    record["inReplyTo"] = in_reply_to
                if request_id:
                    record["requestId"] = request_id

                serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                if len(serialized.encode("utf-8")) > MAX_MAIL_RECORD_BYTES:
                    raise MailUsageError(
                        f"Serialized mail record exceeds {MAX_MAIL_RECORD_BYTES} bytes; shorten body or move details to --ref files"
                    )
                self._append_jsonl(self.messages_path(resolved_scope), [record])

                updated_registered = set(registered) | {resolved_sender}
                for target in recipients:
                    if target != BROADCAST:
                        updated_registered.add(target)
                if updated_registered != registered:
                    self._save_readers(resolved_scope, updated_registered)

        notified_inbox = None
        notify_warning = None
        if notify_inbox and not deduplicated and inbox_store is not None:
            summary = f"[{priority}] {record['subject']}" if priority == "blocking" else record["subject"]
            try:
                notified_inbox = await inbox_store.push(
                    notify_inbox,
                    kind="mail",
                    summary=summary,
                    sender=resolved_sender,
                    payload={
                        "mailId": record["id"],
                        "seq": record["seq"],
                        "scope": resolved_scope,
                        "from": resolved_sender,
                        "to": record["to"],
                        "priority": record["priority"],
                        "subject": record["subject"],
                    },
                    request_id=f"mail:{resolved_scope}:{record['id']}",
                )
                if notified_inbox.get("warning"):
                    notify_warning = notified_inbox["warning"]
            except Exception as error:
                notify_warning = f"Mail saved as {record['id']}, but --notify-inbox '{notify_inbox}' failed: {error}"

        out = {
            "scope": resolved_scope,
            "storePath": str(sdir),
            "deduplicated": deduplicated,
            "message": record,
        }
        if notified_inbox is not None:
            out["notifiedInbox"] = {
                "channel": notified_inbox["channel"],
                "id": notified_inbox["id"],
                "seq": notified_inbox["seq"],
                "notifiedListeners": notified_inbox["notifiedListeners"],
            }
        if notify_warning is not None:
            out["warning"] = notify_warning
        return out

    async def check(self, *, scope: str | None = None, reader: str, limit: int = 20) -> dict:
        resolved_scope = validate_scope(scope)
        resolved_reader = validate_agent(reader, "reader")
        if limit < 0:
            raise MailUsageError("--limit must be nonnegative")
        await self._register_reader_if_new(resolved_scope, resolved_reader)

        sdir = self.scope_dir(resolved_scope)
        messages = self._load_messages(resolved_scope)
        acks = self._ack_index(self._load_acks(resolved_scope))
        latest_seq = messages[-1]["seq"] if messages else 0

        unread = [
            msg
            for msg in messages
            if self._addressed_to(msg, resolved_reader) and resolved_reader not in acks.get(msg["id"], {})
        ]
        direct_unread = [m for m in unread if BROADCAST not in m["to"]]
        broadcast_unread = [m for m in unread if BROADCAST in m["to"]]
        blocking_unread = [m for m in unread if m.get("priority") == "blocking"]

        shown = unread[-limit:] if limit > 0 else []
        previews = [
            {
                "id": msg["id"],
                "seq": msg["seq"],
                "ts": msg.get("ts"),
                "from": msg["from"],
                "to": msg["to"],
                "broadcast": BROADCAST in msg["to"],
                "priority": msg.get("priority", "normal"),
                "subject": msg["subject"],
                "preview": _preview_text(msg.get("body")),
                "hasBody": bool(msg.get("body")),
                "refCount": len(msg.get("refs") or []),
                "inReplyTo": msg.get("inReplyTo"),
            }
            for msg in shown
        ]
        return {
            "scope": resolved_scope,
            "storePath": str(sdir),
            "reader": resolved_reader,
            "latestSeq": latest_seq,
            "unreadMaxSeq": unread[-1]["seq"] if unread else 0,
            "unreadCount": len(unread),
            "directUnreadCount": len(direct_unread),
            "broadcastUnreadCount": len(broadcast_unread),
            "blockingUnreadCount": len(blocking_unread),
            "previews": previews,
        }

    async def list_mail(
        self,
        *,
        scope: str | None = None,
        reader: str,
        state: str = "unread",
        priority: str | None = None,
        broadcast_only: bool = False,
        limit: int = 20,
    ) -> dict:
        resolved_scope = validate_scope(scope)
        resolved_reader = validate_agent(reader, "reader")
        if state not in ("unread", "archived", "all"):
            raise MailUsageError(f"Invalid mail state '{state}'; expected unread, archived, or all")
        if priority is not None and priority not in VALID_PRIORITIES:
            raise MailUsageError(f"Invalid priority '{priority}'; expected one of {', '.join(VALID_PRIORITIES)}")
        if limit < 0:
            raise MailUsageError("--limit must be nonnegative")

        await self._register_reader_if_new(resolved_scope, resolved_reader)
        sdir = self.scope_dir(resolved_scope)
        messages = self._load_messages(resolved_scope)
        acks = self._ack_index(self._load_acks(resolved_scope))
        latest_seq = messages[-1]["seq"] if messages else 0

        matched: list[dict] = []
        for msg in messages:
            if not self._addressed_to(msg, resolved_reader):
                continue
            if broadcast_only and BROADCAST not in msg["to"]:
                continue
            if priority is not None and msg.get("priority", "normal") != priority:
                continue
            ack = acks.get(msg["id"], {}).get(resolved_reader)
            is_acked = ack is not None
            if state == "unread" and is_acked:
                continue
            if state == "archived" and not is_acked:
                continue
            item = {
                "id": msg["id"],
                "seq": msg["seq"],
                "ts": msg.get("ts"),
                "from": msg["from"],
                "to": msg["to"],
                "broadcast": BROADCAST in msg["to"],
                "priority": msg.get("priority", "normal"),
                "subject": msg["subject"],
                "preview": _preview_text(msg.get("body")),
                "hasBody": bool(msg.get("body")),
                "refCount": len(msg.get("refs") or []),
                "inReplyTo": msg.get("inReplyTo"),
                "acked": is_acked,
            }
            if ack is not None:
                item["ack"] = ack
            matched.append(item)

        total = len(matched)
        shown = matched[-limit:] if limit > 0 else []
        return {
            "scope": resolved_scope,
            "storePath": str(sdir),
            "reader": resolved_reader,
            "state": state,
            "latestSeq": latest_seq,
            "totalMatching": total,
            "messages": shown,
        }

    def read_mail(self, *, scope: str | None = None, mail_id: str) -> dict:
        resolved_scope = validate_scope(scope)
        sdir = self.scope_dir(resolved_scope)
        messages = self._load_messages(resolved_scope)
        msg = next((m for m in messages if m.get("id") == mail_id), None)
        if msg is None:
            raise MailUsageError(f"Mail not found in scope '{resolved_scope}': {mail_id}")
        acks_by_id = self._ack_index(self._load_acks(resolved_scope))
        acks = sorted((acks_by_id.get(mail_id) or {}).values(), key=lambda a: (a.get("ts", 0), a.get("reader", "")))
        replies = [
            {
                "id": m["id"],
                "seq": m["seq"],
                "ts": m.get("ts"),
                "from": m["from"],
                "subject": m["subject"],
            }
            for m in messages
            if m.get("inReplyTo") == mail_id
        ]
        return {
            "scope": resolved_scope,
            "storePath": str(sdir),
            "message": msg,
            "acks": acks,
            "replies": replies,
        }

    async def ack(
        self,
        *,
        scope: str | None = None,
        reader: str,
        mail_id: str | None = None,
        through_seq: int | None = None,
        broadcast_only: bool = False,
        note: str | None = None,
    ) -> dict:
        resolved_scope = validate_scope(scope)
        resolved_reader = validate_agent(reader, "reader")
        if (mail_id is None) == (through_seq is None):
            raise MailUsageError("Specify exactly one of --id or --through")
        if through_seq is not None and through_seq < 0:
            raise MailUsageError("--through must be nonnegative")
        if broadcast_only and through_seq is None:
            raise MailUsageError("--broadcast-only requires --through")

        cleaned_note = (note or "").strip() or None
        sdir = self.scope_dir(resolved_scope)
        private_dir(sdir)
        async with locked(self.lock_path(resolved_scope), timeout=30, shared_fs=self.shared_fs):
            messages = self._load_messages(resolved_scope)
            ack_index = self._ack_index(self._load_acks(resolved_scope))
            registered = self._load_readers(resolved_scope)

            to_append: list[dict] = []
            already_acked: list[str] = []
            now = time.time()

            if mail_id is not None:
                msg = next((m for m in messages if m.get("id") == mail_id), None)
                if msg is None:
                    raise MailUsageError(f"Mail not found in scope '{resolved_scope}': {mail_id}")
                if not self._addressed_to(msg, resolved_reader):
                    raise MailUsageError(
                        f"Reader '{resolved_reader}' is not a recipient of {mail_id} (addressed to {', '.join(msg['to'])})"
                    )
                if resolved_reader in ack_index.get(mail_id, {}):
                    already_acked.append(mail_id)
                else:
                    entry = {"id": msg["id"], "seq": msg["seq"], "reader": resolved_reader, "ts": now}
                    if cleaned_note:
                        entry["note"] = cleaned_note
                    to_append.append(entry)
            else:
                for msg in messages:
                    if msg["seq"] > through_seq:
                        break
                    if not self._addressed_to(msg, resolved_reader):
                        continue
                    if broadcast_only and BROADCAST not in msg["to"]:
                        continue
                    if resolved_reader in ack_index.get(msg["id"], {}):
                        continue
                    entry = {"id": msg["id"], "seq": msg["seq"], "reader": resolved_reader, "ts": now}
                    if cleaned_note:
                        entry["note"] = cleaned_note
                    to_append.append(entry)

            if to_append:
                self._append_jsonl(self.acks_path(resolved_scope), to_append)
            if resolved_reader not in registered:
                registered.add(resolved_reader)
                self._save_readers(resolved_scope, registered)

        out = {
            "scope": resolved_scope,
            "storePath": str(sdir),
            "reader": resolved_reader,
            "ackedCount": len(to_append),
            "ackedIds": [a["id"] for a in to_append],
            "alreadyAcked": already_acked,
        }
        if through_seq is not None:
            out["throughSeq"] = through_seq
            out["broadcastOnly"] = broadcast_only
        return out
