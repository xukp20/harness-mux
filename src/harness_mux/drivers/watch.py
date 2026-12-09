"""Strictly read-only live stream (`hmux watch`) and human-friendly text/quiet formatters."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import datetime
import json
import sys
import time
from typing import Any, TextIO

from .base import ACTIVE_SESSION_STATUSES, UnsupportedCapabilityError
from .runner import inspect_session_liveness
from .store import SessionOverlayStore, decode_event_cursor, encode_event_cursor


def _format_ts(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "-"
    try:
        dt = datetime.datetime.fromtimestamp(float(ts))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, OverflowError):
        return "-"


def _extract_codex_turn_assistant_text(turn: Any) -> str:
    if not isinstance(turn, dict):
        return ""
    texts: list[str] = []
    for item in turn.get("items") or []:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "").lower()
        if itype in {"agentmessage", "agent_message", "assistant", "message"}:
            if isinstance(item.get("text"), str) and item["text"]:
                texts.append(item["text"])
            elif isinstance(item.get("content"), list):
                for blk in item["content"]:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str) and blk["text"]:
                        texts.append(blk["text"])
    return "\n".join(texts)


def extract_quiet_text(result: Any) -> str:
    """Extract only the final assistant text for `--format quiet`."""
    if not isinstance(result, dict):
        return ""
    # 1. Explicit terminal event text from detached driver create/send --wait or read
    events = result.get("events")
    if isinstance(events, list) and events:
        for ev in reversed(events):
            if isinstance(ev, dict) and ev.get("kind") in {
                "turn_completed",
                "turn_failed",
                "permission_denied",
                "waiting_for_input",
            }:
                if isinstance(ev.get("text"), str) and ev["text"].strip():
                    return ev["text"]
        # Fallback: concatenate assistant_message / assistant_delta from latest turn
        deltas = [
            str(e.get("text"))
            for e in events
            if isinstance(e, dict)
            and e.get("kind") in {"assistant_message", "assistant_delta"}
            and isinstance(e.get("text"), str)
            and e.get("text")
        ]
        if deltas:
            return "".join(deltas)

    # 2. Direct preview fields (detached driver create/send --wait or read)
    for key_name in ("lastAssistantPreview", "lastAgentMessage", "text", "response"):
        val = result.get(key_name)
        if isinstance(val, str) and val.strip():
            return val
    sess = result.get("session")
    if isinstance(sess, dict):
        val = sess.get("lastAssistantPreview")
        if isinstance(val, str) and val.strip():
            return val

    # 3. Single completed Codex turn (from `create --wait` / `send --wait` -> Tasks.wait)
    if isinstance(result.get("turn"), dict):
        turn_text = _extract_codex_turn_assistant_text(result["turn"])
        if turn_text:
            return turn_text

    # 4. Codex thread structure (from `read`)
    thread = result.get("thread")
    if isinstance(thread, dict):
        turns = thread.get("turns") or []
        for turn in reversed(turns):
            turn_text = _extract_codex_turn_assistant_text(turn)
            if turn_text:
                return turn_text
    return ""


def format_list_text(result: dict[str, Any]) -> str:
    """Compact human-readable session/thread table for `hmux list --format text`."""
    rows: list[dict[str, Any]] = []
    if isinstance(result.get("sessions"), list):
        for s in result["sessions"]:
            if isinstance(s, dict):
                rows.append({
                    "node": s.get("node"),
                    "harness": s.get("harness") or "?",
                    "agent": s.get("acpAgent"),
                    "id": s.get("sessionId") or s.get("id") or "?",
                    "status": s.get("status") or "idle",
                    "updated": _format_ts(s.get("updatedAt")),
                    "title": s.get("title") or s.get("name") or "(untitled)",
                })
    elif isinstance(result.get("threads"), list):
        for t in result["threads"]:
            if isinstance(t, dict):
                rows.append({
                    "node": t.get("node"),
                    "harness": "codex",
                    "agent": t.get("modelProvider"),
                    "id": t.get("id") or t.get("threadId") or "?",
                    "status": t.get("status") or "idle",
                    "updated": _format_ts(t.get("updatedAt")),
                    "title": t.get("name") or t.get("title") or "(untitled)",
                })

    if not rows:
        return "(no sessions)"

    has_node = any(r.get("node") for r in rows)
    lines: list[str] = []
    if has_node:
        lines.append(f"{'NODE':<14} {'HARNESS':<16} {'SESSION_ID':<20} {'STATUS':<12} {'UPDATED':<19} TITLE")
    else:
        lines.append(f"{'HARNESS':<16} {'SESSION_ID':<20} {'STATUS':<12} {'UPDATED':<19} TITLE")
    for r in rows:
        h_label = f"{r['harness']}({r['agent']})" if r.get("agent") else str(r["harness"])
        sid = str(r["id"])
        title = str(r["title"]).replace("\n", " ")[:64]
        if has_node:
            lines.append(
                f"{str(r.get('node') or 'local'):<14} {h_label:<16} {sid:<20} "
                f"{str(r['status']):<12} {r['updated']:<19} {title}"
            )
        else:
            lines.append(
                f"{h_label:<16} {sid:<20} {str(r['status']):<12} {r['updated']:<19} {title}"
            )
    warnings = result.get("harnessWarnings")
    if isinstance(warnings, dict) and warnings:
        w_str = ", ".join(f"{k}: {v}" for k, v in sorted(warnings.items()))
        lines.append(f"Warnings: {w_str}")
    return "\n".join(lines)


def format_status_text(result: dict[str, Any]) -> str:
    """Compact human-readable session/thread status summary for `hmux status --format text`."""
    harness = result.get("harness") or "codex"
    agent = result.get("acpAgent")
    h_label = f"{harness} ({agent})" if agent else str(harness)
    sid = result.get("sessionId") or result.get("threadId") or result.get("id") or "?"
    lines = [
        f"Session: {sid}  [{h_label}]",
        f"Status:  {result.get('status') or 'idle'}",
    ]
    if result.get("title"):
        lines.append(f"Title:   {result['title']}")
    if result.get("cwd"):
        lines.append(f"CWD:     {result['cwd']}")
    if result.get("nativeSessionId"):
        lines.append(f"Native:  {result['nativeSessionId']}")
    if result.get("provider"):
        lines.append(f"Provider:{result['provider']}")
    if result.get("model"):
        lines.append(f"Model:   {result['model']}")
    if result.get("singleTurnOnly") is True:
        lines.append("Mode:    single-turn only (adapter does not advertise loadSession)")
    if result.get("turnCount") is not None:
        lines.append(f"Turns:   {result['turnCount']} (active={result.get('activeTurnId') or '-'}, last={result.get('lastTurnId') or '-'})")
    if result.get("updatedAt"):
        lines.append(f"Updated: {_format_ts(result['updatedAt'])}")
    if result.get("lastError"):
        lines.append(f"Error:   {result['lastError']}")
    if result.get("lastAssistantPreview"):
        preview = str(result["lastAssistantPreview"]).strip().splitlines()
        snippet = preview[0][:160] if preview else ""
        lines.append(f"Preview: {snippet}")
    return "\n".join(lines)


def format_read_text(result: dict[str, Any]) -> str:
    """Compact human-readable transcript for `hmux read --format text`."""
    lines: list[str] = []
    if isinstance(result.get("session"), dict):
        sess = result["session"]
        harness = sess.get("harness") or "?"
        agent = sess.get("acpAgent")
        h_label = f"{harness}({agent})" if agent else str(harness)
        lines.append(
            f"=== {h_label} session {sess.get('sessionId')} | status={sess.get('status')} | cwd={sess.get('cwd') or '-'} ==="
        )
        events = result.get("events") or []
        delta_buf: list[str] = []

        def _flush_deltas() -> None:
            if delta_buf:
                lines.append("".join(delta_buf).rstrip("\n"))
                delta_buf.clear()

        for ev in events:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "")
            if kind == "assistant_delta":
                if isinstance(ev.get("text"), str):
                    delta_buf.append(ev["text"])
                continue
            _flush_deltas()
            if kind == "assistant_message":
                txt = str(ev.get("text") or "").strip()
                if txt:
                    lines.append(txt)
            elif kind == "tool_event":
                lines.append(f"[tool] {ev.get('summary') or ''}")
            elif kind == "system_event":
                lines.append(f"[system] {ev.get('summary') or ''}")
            elif kind == "turn_started":
                lines.append(f"--- {ev.get('summary') or 'turn started'} ---")
            elif kind in {"turn_completed", "turn_failed", "turn_interrupted", "permission_denied", "waiting_for_input"}:
                err = f" ({ev['error']})" if ev.get("error") else ""
                lines.append(f"[{kind}] status={ev.get('status') or kind}{err}")
                if not delta_buf and ev.get("text") and not any(
                    e.get("kind") in {"assistant_delta", "assistant_message"} and e.get("turnId") == ev.get("turnId")
                    for e in events
                    if isinstance(e, dict)
                ):
                    lines.append(str(ev["text"]).strip())
        _flush_deltas()
        if result.get("nextCursor"):
            lines.append(f"nextCursor: {result['nextCursor']}")
        return "\n".join(lines)

    # Codex thread transcript
    thread = result.get("thread")
    if isinstance(thread, dict):
        lines.append(
            f"=== codex thread {thread.get('id')} | provider={thread.get('modelProvider') or '-'} | name={thread.get('name') or '(untitled)'} ==="
        )
        for idx, turn in enumerate(thread.get("turns") or [], start=1):
            if not isinstance(turn, dict):
                continue
            lines.append(f"--- turn {idx} ({turn.get('id') or '-'}) status={turn.get('status') or '-'} ---")
            for item in turn.get("items") or []:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                txt = item.get("text")
                if not txt and isinstance(item.get("content"), list):
                    txt = "".join(
                        str(b.get("text") or "")
                        for b in item["content"]
                        if isinstance(b, dict)
                    )
                if txt:
                    lines.append(f"[{itype}] {str(txt).strip()}")
        return "\n".join(lines)

    return json.dumps(result, ensure_ascii=True, indent=2)


def format_doctor_text(result: dict[str, Any]) -> str:
    """Compact human-readable doctor summary for `hmux doctor --format text`."""
    if isinstance(result.get("nodes"), list):
        parts = []
        for entry in result["nodes"]:
            if not isinstance(entry, dict):
                continue
            node_name = entry.get("node") or "?"
            if not entry.get("ok", True):
                parts.append(f"[{node_name}] ERROR: {entry.get('error')}")
            else:
                parts.append(f"[{node_name}]\n" + format_doctor_text(entry))
        return "\n\n".join(parts)

    lines = [
        f"Harness Mux v{result.get('version') or '?'}  node={result.get('nodeId') or result.get('node') or 'local'}  bus={result.get('bus') or '(local)'}",
    ]
    if result.get("stateDir"):
        lines.append(f"  stateDir: {result['stateDir']}")
    if result.get("busDir"):
        lines.append(f"  busDir:   {result['busDir']}")
    if result.get("defaultProviderMode"):
        lines.append(f"  defaultProviderMode: {result['defaultProviderMode']}")
    servers = result.get("servers") or []
    if isinstance(servers, list) and servers:
        lines.append("  Codex servers:")
        for srv in servers:
            if isinstance(srv, dict):
                lines.append(
                    f"    - {srv.get('provider')}: reachable={srv.get('reachable')} kind={srv.get('kind')} pid={srv.get('pid') or '-'}"
                )
    if result.get("issues"):
        lines.append("  Issues:")
        for issue in result["issues"]:
            lines.append(f"    ! {issue}")
    return "\n".join(lines)


def format_turn_result_text(result: dict[str, Any]) -> str:
    """Human-readable summary for `create`/`send` with `--format text`."""
    harness = result.get("harness") or "codex"
    agent = result.get("agent") or result.get("acpAgent")
    h_label = f"{harness}({agent})" if agent else str(harness)
    sid = result.get("sessionId") or result.get("threadId") or "?"
    status = result.get("status") or "idle"
    lines = [f"[{h_label}] session={sid} status={status}"]
    if result.get("turnId"):
        lines[0] += f" turn={result['turnId']}"
    if result.get("warning"):
        lines.append(f"Warning: {result['warning']}")
    if result.get("error"):
        lines.append(f"Error: {result['error']}")
    txt = extract_quiet_text(result)
    if txt:
        lines.append(txt)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Strictly read-only live stream: `hmux watch`
# ---------------------------------------------------------------------------

def _emit_watch_event(
    ev: dict[str, Any],
    *,
    fmt: str,
    stream: TextIO,
    inline_state: dict[str, bool],
) -> None:
    if fmt == "json":
        stream.write(json.dumps({"type": "event", "event": ev}, ensure_ascii=True) + "\n")
        stream.flush()
        return

    kind = str(ev.get("kind") or "")
    text = ev.get("text")
    if fmt == "quiet":
        if kind == "assistant_delta" and isinstance(text, str) and text:
            stream.write(text)
            stream.flush()
            inline_state["wrote_delta"] = True
            inline_state["wrote_text"] = True
            inline_state["needs_nl"] = not text.endswith("\n")
        elif kind == "assistant_message" and isinstance(text, str) and text:
            if not inline_state.get("wrote_delta"):
                stream.write(text)
                if not text.endswith("\n"):
                    stream.write("\n")
                stream.flush()
            inline_state["wrote_delta"] = False
            inline_state["wrote_text"] = True
            inline_state["needs_nl"] = False
        elif kind in {"turn_completed", "turn_failed", "permission_denied", "waiting_for_input"}:
            if not inline_state.get("wrote_text") and isinstance(text, str) and text:
                stream.write(text)
                if not text.endswith("\n"):
                    stream.write("\n")
                stream.flush()
                inline_state["wrote_text"] = True
                inline_state["needs_nl"] = False
            inline_state["wrote_delta"] = False
        return

    # fmt == "text"
    if kind == "assistant_delta" and isinstance(text, str) and text:
        stream.write(text)
        stream.flush()
        inline_state["in_delta"] = True
        inline_state["wrote_delta"] = True
        inline_state["wrote_text"] = True
        inline_state["needs_nl"] = not text.endswith("\n")
        return

    if inline_state.get("in_delta") and inline_state.get("needs_nl"):
        stream.write("\n")
        inline_state["in_delta"] = False
        inline_state["needs_nl"] = False

    if kind == "assistant_message":
        if not inline_state.get("wrote_delta") and isinstance(text, str) and text.strip():
            stream.write(text.rstrip("\n") + "\n")
            stream.flush()
        inline_state["wrote_delta"] = False
        inline_state["wrote_text"] = True
    elif kind == "tool_event":
        stream.write(f"[tool] {ev.get('summary') or ''}\n")
        stream.flush()
    elif kind == "system_event":
        stream.write(f"[system] {ev.get('summary') or ''}\n")
        stream.flush()
    elif kind == "turn_started":
        inline_state["wrote_delta"] = False
        inline_state["wrote_text"] = False
        stream.write(f"--- {ev.get('summary') or 'turn started'} ---\n")
        stream.flush()
    elif kind in {"turn_completed", "turn_failed", "turn_interrupted", "permission_denied", "waiting_for_input", "delivery_unknown"}:
        if not inline_state.get("wrote_text") and isinstance(text, str) and text.strip():
            stream.write(text.rstrip("\n") + "\n")
        err = f" ({ev['error']})" if ev.get("error") else ""
        stream.write(f"[{kind}] status={ev.get('status') or kind}{err}\n")
        stream.flush()
        inline_state["wrote_delta"] = False
        inline_state["wrote_text"] = False


async def watch_local_driver_session(
    store: SessionOverlayStore,
    harness: str,
    session_id: str,
    *,
    cursor: str | None = None,
    fmt: str = "text",
    timeout: float = 0.0,
    follow: bool = False,
    poll_interval: float = 0.1,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Strictly read-only live watcher over a local non-Codex session's JSONL event stream.

    Zero CursorStore lease, zero cursor mutation, zero mail/inbox access.
    """
    out = stream or sys.stdout
    decoded = decode_event_cursor(cursor) if cursor else None
    after_seq = int(decoded["seq"]) if decoded else 0
    seg = decoded.get("seg") if decoded else None
    off = int(decoded.get("off") or 0) if decoded else 0
    sgen = decoded.get("sgen") if decoded else None

    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    inline_state: dict[str, bool] = {"in_delta": False, "wrote_text": False, "needs_nl": False}
    events_emitted = 0
    final_status = "idle"
    high_seq = after_seq
    log_gen = int(decoded["gen"]) if decoded else 1

    while True:
        rec = inspect_session_liveness(store, harness, session_id)
        if rec is None:
            final_status = "missing"
            break
        final_status = str(rec.get("status") or "idle")
        events, high_seq, log_gen, gaps, next_seg, next_off, next_sgen = store.read_events_incremental(
            harness,
            session_id,
            after_seq=after_seq,
            start_segment=seg,
            start_offset=off,
            start_generation=sgen,
            max_events=256,
        )
        if gaps and fmt == "json":
            out.write(json.dumps({"type": "gaps", "gaps": gaps}, ensure_ascii=True) + "\n")
            out.flush()
        for ev in events:
            _emit_watch_event(ev, fmt=fmt, stream=out, inline_state=inline_state)
            events_emitted += 1
            ev_seq = int(ev.get("seq") or 0)
            if ev_seq > after_seq:
                after_seq = ev_seq
        if next_seg is not None:
            seg = next_seg
            off = next_off
            sgen = next_sgen

        if events:
            # Drain immediately if more events are waiting
            continue

        if not follow and final_status not in ACTIVE_SESSION_STATUSES:
            break

        if deadline is not None and time.monotonic() >= deadline:
            final_status = "timeout"
            break

        sleep_s = poll_interval if deadline is None else min(poll_interval, max(0.02, deadline - time.monotonic()))
        await asyncio.sleep(sleep_s)

    if inline_state.get("needs_nl"):
        out.write("\n")
        out.flush()

    next_cursor = encode_event_cursor(
        seq=max(after_seq, high_seq),
        log_generation=log_gen,
        segment=seg,
        offset=off,
        segment_generation=sgen,
    )
    summary = {
        "harness": harness,
        "sessionId": session_id,
        "status": final_status,
        "eventsEmitted": events_emitted,
        "nextCursor": next_cursor,
    }
    if fmt == "json":
        out.write(json.dumps({"type": "done", **summary}, ensure_ascii=True) + "\n")
        out.flush()
    return summary


async def watch_remote_driver_session(
    transport,
    *,
    harness: str | None,
    session_id: str | None,
    name: str | None,
    origin_node: str,
    cursor: str | None = None,
    fmt: str = "text",
    timeout: float = 0.0,
    follow: bool = False,
    wait_slice: float = 2.5,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Strictly read-only remote live watcher reusing `driver.read` with incremental opaque cursor."""
    out = stream or sys.stdout
    # Start a single overall deadline BEFORE preflight `ping` so `--timeout` bounds every RPC!
    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    cur_cursor = cursor
    inline_state: dict[str, bool] = {"in_delta": False, "wrote_text": False, "needs_nl": False}
    events_emitted = 0
    final_status = "idle"
    resolved_harness = harness
    resolved_sid = session_id

    def _remaining() -> float | None:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    def _finish_timeout() -> dict[str, Any]:
        if inline_state.get("needs_nl"):
            out.write("\n")
            out.flush()
        summary = {
            "harness": resolved_harness,
            "sessionId": resolved_sid,
            "status": "timeout",
            "eventsEmitted": events_emitted,
            "nextCursor": cur_cursor,
        }
        if fmt == "json":
            out.write(json.dumps({"type": "done", **summary}, ensure_ascii=True) + "\n")
            out.flush()
        return summary

    # Pre-flight non-mutating capability check via `ping` so we NEVER send a `driver.read`
    # that could trigger liveness reconciliation mutations on a pre-v0.9.0 remote node.
    ping_rem = _remaining()
    if ping_rem is not None and ping_rem <= 0:
        return _finish_timeout()
    ping_timeout = min(20.0, max(0.05, ping_rem)) if ping_rem is not None else 20.0
    try:
        ping = await asyncio.wait_for(
            transport.call("ping", {}, origin_node=origin_node, timeout=ping_timeout),
            timeout=ping_timeout,
        )
    except (asyncio.TimeoutError, TimeoutError):
        if deadline is not None:
            return _finish_timeout()
        raise
    except Exception as exc:
        if deadline is not None and (time.monotonic() >= deadline or "timed out" in str(exc).lower()):
            return _finish_timeout()
        raise
    remote_caps = ping.get("capabilities") if isinstance(ping, dict) else None
    if not isinstance(remote_caps, dict) or not remote_caps.get("readOnlyWatch"):
        raise UnsupportedCapabilityError(
            harness or "driver",
            "remote_watch_readonly",
            "Remote node does not advertise `readOnlyWatch` capability; upgrade remote harness-mux to v0.9.0+ for strictly read-only remote `watch`.",
        )

    first_poll = True
    while True:
        rem = _remaining()
        if rem is not None and rem <= 0:
            final_status = "timeout"
            break
        slice_s = 0.0 if first_poll else (min(wait_slice, rem) if rem is not None else wait_slice)
        first_poll = False
        t_call = time.monotonic()
        rpc_args: dict[str, Any] = {
            "harness": resolved_harness,
            "sessionId": resolved_sid,
            "name": name if not resolved_sid else None,
            "cursor": cur_cursor,
            "waitSeconds": slice_s,
            "readOnly": True,
        }
        rpc_timeout = min(max(30.0, slice_s + 15.0), max(0.05, rem)) if rem is not None else max(30.0, slice_s + 15.0)
        try:
            res = await asyncio.wait_for(
                transport.call(
                    "driver.read",
                    rpc_args,
                    origin_node=origin_node,
                    timeout=rpc_timeout,
                ),
                timeout=rpc_timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            if deadline is not None:
                final_status = "timeout"
                break
            raise
        except Exception as exc:
            if deadline is not None and (time.monotonic() >= deadline or "timed out" in str(exc).lower()):
                final_status = "timeout"
                break
            raise
        call_elapsed = time.monotonic() - t_call
        sess = res.get("session") or {}
        if isinstance(sess, dict):
            resolved_harness = sess.get("harness") or resolved_harness
            resolved_sid = sess.get("sessionId") or resolved_sid
            final_status = str(sess.get("status") or "idle")
        has_cursor = bool(res.get("nextCursor"))
        if has_cursor:
            cur_cursor = str(res["nextCursor"])
        events = res.get("events") or []
        for ev in events:
            if isinstance(ev, dict):
                _emit_watch_event(ev, fmt=fmt, stream=out, inline_state=inline_state)
                events_emitted += 1
        if not has_cursor:
            # Pre-v0.9.0 remote node returned full transcript without `nextCursor`: never loop and re-print!
            if follow or final_status in ACTIVE_SESSION_STATUSES:
                raise UnsupportedCapabilityError(
                    resolved_harness or "driver",
                    "remote_watch_cursor",
                    "Remote node does not support incremental read cursors (`nextCursor`); upgrade remote harness-mux to v0.9.0+ for live remote `watch`.",
                )
            break
        if events:
            continue
        if not follow and final_status not in ACTIVE_SESSION_STATUSES:
            break
        if deadline is not None and time.monotonic() >= deadline:
            final_status = "timeout"
            break
        # Back off when an idle session returns immediately (e.g. --follow on a completed session)
        # so we never hammer the remote node with tight back-to-back SSH calls.
        min_interval = 0.5
        if call_elapsed < min_interval:
            sleep_s = min_interval - call_elapsed
            if deadline is not None:
                sleep_s = min(sleep_s, max(0.02, deadline - time.monotonic()))
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)

    if inline_state.get("needs_nl"):
        out.write("\n")
        out.flush()

    summary = {
        "harness": resolved_harness,
        "sessionId": resolved_sid,
        "status": final_status,
        "eventsEmitted": events_emitted,
        "nextCursor": cur_cursor,
    }
    if fmt == "json":
        out.write(json.dumps({"type": "done", **summary}, ensure_ascii=True) + "\n")
        out.flush()
    return summary


async def watch_codex_thread(
    read_thread_fn,
    *,
    thread_id: str,
    fmt: str = "text",
    timeout: float = 0.0,
    follow: bool = False,
    poll_interval: float = 0.35,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Strictly read-only live watcher for a Codex thread (local or remote)."""
    out = stream or sys.stdout
    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    seen_items: set[str] = set()
    events_emitted = 0
    final_status = "idle"
    active_codex_statuses = {"inProgress", "running", "starting", "queued", "pending"}

    while True:
        thread = await read_thread_fn()
        turns = thread.get("turns") or []
        latest_status = "idle"
        for t_idx, turn in enumerate(turns):
            if not isinstance(turn, dict):
                continue
            tid = str(turn.get("id") or f"t{t_idx}")
            latest_status = str(turn.get("status") or "idle")
            for i_idx, item in enumerate(turn.get("items") or []):
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or f"{tid}:{i_idx}")
                if iid in seen_items:
                    continue
                seen_items.add(iid)
                itype = str(item.get("type") or "item")
                txt = item.get("text")
                if not txt and isinstance(item.get("content"), list):
                    txt = "".join(
                        str(b.get("text") or "")
                        for b in item["content"]
                        if isinstance(b, dict)
                    )
                if not txt:
                    continue
                events_emitted += 1
                if fmt == "json":
                    out.write(
                        json.dumps(
                            {
                                "type": "event",
                                "event": {
                                    "harness": "codex",
                                    "sessionId": thread_id,
                                    "turnId": tid,
                                    "itemId": iid,
                                    "kind": itype,
                                    "text": str(txt),
                                },
                            },
                            ensure_ascii=True,
                        )
                        + "\n"
                    )
                    out.flush()
                elif fmt == "quiet":
                    if itype.lower() in {"agentmessage", "agent_message", "assistant", "message"}:
                        out.write(str(txt).rstrip("\n") + "\n")
                        out.flush()
                else:
                    out.write(f"[{itype}] {str(txt).rstrip()}\n")
                    out.flush()

        final_status = latest_status
        if not follow and final_status not in active_codex_statuses:
            break
        if deadline is not None and time.monotonic() >= deadline:
            final_status = "timeout"
            break
        sleep_s = poll_interval if deadline is None else min(poll_interval, max(0.05, deadline - time.monotonic()))
        await asyncio.sleep(sleep_s)

    summary = {
        "harness": "codex",
        "sessionId": thread_id,
        "status": final_status,
        "eventsEmitted": events_emitted,
    }
    if fmt == "json":
        out.write(json.dumps({"type": "done", **summary}, ensure_ascii=True) + "\n")
        out.flush()
    return summary
