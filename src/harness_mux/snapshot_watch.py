"""Finite reads for one expanded row. Positions carry no wait/commit authority."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
import unicodedata

from . import observe
from .config import ConfigUsageError
from .drivers.store import SessionOverlayStore, decode_event_cursor, encode_event_cursor
from .snapshot import TURNS, identifier
from .state import key


WINDOW = 256 * 1024
TEXT_LIMIT = 4096
_CONTROLS = re.compile(r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]", re.S)


def clean(value):
    if not isinstance(value, str):
        return ""
    text = _CONTROLS.sub("", value)
    return "".join(c if c.isprintable() else " " for c in text if unicodedata.category(c) != "Cf")


def _encode(target, state):
    raw = json.dumps([key(target), state], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode(target, token):
    if not token:
        return {}
    try:
        identity, state = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if identity != key(target) or not isinstance(state, dict):
            raise ValueError
        if target.startswith("codex:"):
            items = state.get("items")
            if (not isinstance(items, dict) or len(items) > 100 or any(
                    not isinstance(v, list) or len(v) != 2 or type(v[0]) is not int
                    or not 0 < v[0] <= TEXT_LIMIT or not identifier(v[1]) for v in items.values())):
                raise ValueError
        elif state.get("cursor") is not None:
            cursor = decode_event_cursor(state["cursor"])
            if not re.fullmatch(r"events\.jsonl(?:\.\d+)?", cursor.get("seg", "")):
                raise ValueError
        return state
    except (TypeError, ValueError, RecursionError):
        pass
    raise ConfigUsageError("Invalid observation position")


def _window(paths, generation, after, limit):
    """Read only complete records from the last WINDOW bytes across recent segments."""
    remaining, records = WINDOW, []
    for path in reversed(paths[-4:]):
        with path.open("rb") as file:
            end = file.seek(0, 2)
            start = max(0, end - remaining)
            file.seek(start)
            buf = file.read(remaining)
        remaining -= len(buf)
        lines = buf.split(b"\n")[:-1]
        offset = start
        seg_gen = generation if path.name == "events.jsonl" else int(path.suffix[1:])
        segment = []
        for i, line in enumerate(lines):
            offset += len(line) + 1
            if i == 0 and start:
                continue
            try:
                row = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if (isinstance(row, dict) and type(row.get("seq")) is int and row["seq"] > after
                    and row.get("logGeneration", seg_gen) == seg_gen):
                segment.append((row, path.name, offset, seg_gen))
        records = segment + records
        if len(records) >= limit or not remaining:
            break
    gaps = []
    if after == 0 or (records and records[0][0]["seq"] > after + 1):
        records = records[-limit:]
    else:
        records = records[:limit]
    events, cursor = [], None
    for row, name, off, gen in records:
        if row["seq"] > after + 1:
            gaps.append({"fromSeq": after + 1, "toSeq": row["seq"] - 1})
        after = row["seq"]
        events.append(row)
        cursor = encode_event_cursor(seq=after, log_generation=generation, segment=name,
                                     offset=off, segment_generation=gen)
    return events, cursor, gaps


def _overlay(store, args, position):
    h, sid, limit = args["harness"], args["sessionId"], args["limit"]
    path = store.meta_path(h, sid)
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or path.stat().st_size > WINDOW:
        raise ConfigUsageError("Selected session unavailable")
    meta = store.read_session(h, sid)
    if not meta or meta.get("sessionId") != sid or (args.get("provider") and meta.get("provider") != args["provider"]):
        raise ConfigUsageError("Selected session unavailable")
    gen = int(meta.get("logGeneration") or 1)
    token = position.get("cursor")
    previous = decode_event_cursor(token) if token else {}
    after = previous.get("seq", 0)
    active = store.events_path(h, sid)
    if (after and previous.get("seg") == active.name and previous.get("sgen") == gen
            and int(meta.get("lastSeq") or 0) <= after and active.is_file() and not active.is_symlink()
            and active.stat().st_size == previous.get("off")):
        return [], position, []
    paths = store._event_segment_paths(h, sid)
    if any(p.is_symlink() or not p.is_file() for p in paths):
        raise ConfigUsageError("Invalid observation log")
    # The existing reader can rescan on gaps. Cap even that fallback.
    if after and sum(p.stat().st_size for p in paths) <= WINDOW:
        rows, high, gen, gaps, seg, off, sgen = store.read_events_incremental(
            h, sid, after_seq=after, start_segment=previous.get("seg"),
            start_generation=previous.get("sgen"), start_offset=previous.get("off", 0), max_events=limit)
        if rows:
            token = encode_event_cursor(seq=rows[-1]["seq"], log_generation=gen, segment=seg,
                                        offset=off, segment_generation=sgen)
    else:
        rows, next_token, gaps = _window(paths, gen, after, limit)
        token = next_token or token
        high = int(meta.get("lastSeq") or 0)
        if not rows and high > after:
            gaps.append({"fromSeq": after + 1, "toSeq": high})
    if int((store.read_session(h, sid) or {}).get("logGeneration") or 1) != gen:
        return [], position, [{"kind": "rotation"}]
    events = []
    for row in rows:
        kind = row.get("kind")
        tid = identifier(row.get("turnId"))
        if kind in ("assistant_delta", "assistant_message") and isinstance(row.get("text"), str):
            text = clean(row["text"][-TEXT_LIMIT:])
            if len(row["text"]) > TEXT_LIMIT:
                gaps.append({"kind": "truncated"})
            if text:
                events.append({"turnId": tid, "kind": kind, "text": text,
                               "update": "append" if kind == "assistant_delta" else "replace"})
        elif kind in ("turn_completed", "turn_failed", "turn_interrupted", "permission_denied", "waitingForInput"):
            events.append({"kind": kind, "turnId": tid})
    return events, {"cursor": token}, gaps


async def _owner(pairs, sid, provider):
    candidates, owners = [], []
    for ep, conn in pairs:
        if provider and ep.provider != provider:
            continue
        candidates.append(conn)
        page = await conn.request("thread/loaded/list", {"limit": 100, "cursor": None})
        if sid in page["data"]:
            owners.append(conn)
        elif page.get("nextCursor"):
            raise observe.Unsupported
    if len(owners) > 1 or not candidates:
        raise observe.Unsupported
    conn = owners[0] if owners else candidates[0]
    row = (await conn.request("thread/read", {"threadId": sid, "includeTurns": False}))["thread"]
    if row.get("id") != sid or (provider and row.get("modelProvider") != provider):
        raise observe.Unsupported
    return conn


def _attention(conn, sid):
    pending = getattr(conn, "pending_requests", {})
    notifications = getattr(conn, "notifications", None)
    while notifications and not notifications.empty():
        message = notifications.get_nowait()
        params = message.get("params") or {}
        if message.get("method") == "serverRequest/resolved" and params.get("threadId") == sid:
            rid = params.get("requestId")
            request = pending.get(rid, {})
            if request.get("id") == rid and (request.get("params") or {}).get("threadId") == sid:
                pending.pop(rid, None)
    for rid, message in pending.items():
        if rid is None or message.get("id") != rid:
            continue
        if (message.get("params") or {}).get("threadId") != sid:
            continue
        method = message.get("method")
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                      "item/permissions/requestApproval"):
            return "approval"
        if method == "item/tool/requestUserInput":
            return "needs_input"
    return None


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


async def _recent(conn, sid, limit, position):
    anchor = identifier(position.get("turn"))
    cursor, turns, gaps = None, [], []
    for _ in range(3):
        page = await conn.request("thread/turns/list", {
            "threadId": sid, "limit": limit, "cursor": cursor, "itemsView": "full"})
        turns.extend(page["data"][:limit])
        if not anchor or any(t.get("id") == anchor for t in turns):
            break
        cursor = page.get("nextCursor")
        if not cursor:
            break
    if anchor and not any(t.get("id") == anchor for t in turns):
        gaps.append({"kind": "history"})
    previous = position.get("items", {})
    versions, events = {}, []
    for turn in reversed(turns):
        tid = identifier(turn.get("id"))
        if not tid:
            continue
        items = turn.get("items", [])
        if len(items) > 100:
            gaps.append({"kind": "budget"})
        for item in items[-100:]:
            iid = identifier(item.get("id"))
            if not iid or item.get("type") != "agentMessage" or not isinstance(item.get("text"), str):
                continue
            text = clean(item["text"][-TEXT_LIMIT:])
            if not text:
                continue
            ident = key(f"{tid}\0{iid}")
            before = previous.get(ident)
            versions[ident] = [len(text), _digest(text)]
            if versions[ident] == before:
                continue
            update = "replace" if before else "initial"
            if before and type(before[0]) is int and 0 < before[0] < len(text) and _digest(text[:before[0]]) == before[1]:
                update, text = "append", text[before[0]:]
            if len(item["text"]) > TEXT_LIMIT:
                gaps.append({"kind": "truncated"})
            events.append({"turnId": tid, "itemId": iid, "kind": "agentMessage", "text": text, "update": update})
    latest = turns[0] if turns else {}
    status, tid = latest.get("status"), identifier(latest.get("id"))
    if status not in TURNS:
        status = None
    if tid and status and (tid != anchor or status != position.get("status")):
        events.append({"kind": "turn", "turnId": tid, "turnStatus": status})
    if len(events) > limit or len(versions) > 100:
        gaps.append({"kind": "budget"})
    if (len(events) > limit and events[-1]["kind"] == "turn"
            and events[-2]["turnId"] == events[-1]["turnId"]):
        terminal = events.pop()
        events[-1]["turnStatus"] = terminal["turnStatus"]
    return events[-limit:], {"turn": tid, "status": status, "items": dict(list(versions.items())[-100:])}, gaps[:10]


async def tail(resolved, args, *, cancel_event=None):
    h, sid = args["harness"], args["sessionId"]
    target = f"{h}:{sid}:{args.get('provider') or ''}"
    position = _decode(target, args.get("position"))
    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError
    attention = None
    async def pause():
        delay = min(.35, max(0, deadline - time.monotonic()))
        if cancel_event:
            try:
                await asyncio.wait_for(cancel_event.wait(), delay)
                raise asyncio.CancelledError
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(delay)

    deadline = time.monotonic() + args.get("waitSeconds", 0)
    if h == "codex":
        async with observe.open_existing(resolved, app_socket=args.get("appSocket")) as pairs:
            conn = await _owner(pairs, sid, args.get("provider"))
            while True:
                events, state, gaps = await _recent(conn, sid, args["limit"], position)
                attention = _attention(conn, sid)
                if events or gaps or attention or time.monotonic() >= deadline:
                    break
                await pause()
    else:
        store = SessionOverlayStore(resolved["effectiveStateDir"])
        while True:
            events, state, gaps = await observe.on_disk(_overlay, store, args, position)
            if events or gaps or state != position or time.monotonic() >= deadline:
                break
            await pause()
    return {"events": events, "nextPosition": _encode(target, state), "gaps": gaps,
            "observedAt": time.time(), "mode": "poll", "attention": attention}
