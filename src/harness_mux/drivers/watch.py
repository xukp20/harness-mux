"""Strictly read-only live stream (`hmux watch`) and human-friendly text/quiet formatters."""
from __future__ import annotations

import asyncio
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


def _item_text(item: dict[str, Any]) -> str:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text
    return "".join(
        block["text"] for block in item.get("content") or []
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


def _extract_codex_turn_assistant_text(turn: dict[str, Any]) -> str:
    final = None
    fallback = ""
    for item in turn.get("items") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").lower()
        if kind not in {"agentmessage", "agent_message", "assistant"} and not (
            kind == "message" and item.get("role") == "assistant"
        ):
            continue
        text = _item_text(item)
        if item.get("phase") == "final_answer":
            # An empty explicit final may still be materializing. Never substitute a draft.
            final = text if text.strip() else (final or "")
        elif not item.get("phase") and text.strip():
            fallback = text
    return fallback if final is None else final


_ACTIVE_CODEX_STATUSES = {"active", "inProgress", "running", "starting", "queued", "pending"}
_TERMINAL_EVENTS = {
    "turn_completed", "turn_failed", "turn_interrupted", "permission_denied", "waiting_for_input", "delivery_unknown",
}


def _codex_thread_active(thread: dict[str, Any]) -> bool:
    status = thread.get("status")
    if isinstance(status, dict):
        if status.get("activeFlags"):
            return True
        status = status.get("type")
    return bool(thread.get("activeTurnId")) or status in _ACTIVE_CODEX_STATUSES


def extract_quiet_text(result: Any, *, last: bool = False) -> str:
    """Extract the final answer without crossing the requested history window."""
    if not isinstance(result, dict):
        return ""
    thread = result.get("thread")
    if isinstance(thread, dict):
        turns = thread.get("turns") or []
        if last:
            if (not turns or turns[-1].get("status") != "completed" or _codex_thread_active(thread)
                    or any(t.get("status") in _ACTIVE_CODEX_STATUSES for t in turns)):
                return ""
            return _extract_codex_turn_assistant_text(turns[-1])
        for turn in reversed(turns):
            if turn.get("status") not in (None, "completed"):
                continue
            answer = _extract_codex_turn_assistant_text(turn)
            if answer:
                return answer
        return ""
    if not last and isinstance(result.get("turn"), dict):
        answer = _extract_codex_turn_assistant_text(result["turn"])
        if answer:
            return answer

    session = result.get("session") or {}
    events = [e for e in result.get("events") or [] if isinstance(e, dict)]
    if last:
        if session.get("activeTurnId") or session.get("status") not in (None, "idle", "completed"):
            return ""
        tid = session.get("lastTurnId") or next((e["turnId"] for e in reversed(events) if e.get("turnId")), None)
        events = [e for e in events if e.get("turnId") == tid]
        terminal = next((e for e in reversed(events) if e.get("kind") in _TERMINAL_EVENTS), None)
        if (not terminal or terminal["kind"] != "turn_completed"
                or terminal.get("status", "completed") != "completed"):
            return ""
        text = terminal.get("text") or ""
        if session.get("harness") == "acp" or result.get("harness") == "acp" or "stopReason" in terminal:
            reason = terminal.get("stopReason", session.get("lastStopReason"))
            if not isinstance(reason, str) or reason.strip().lower() != "end_turn":
                return ""
            # ACP's terminal text is a bounded, stripped tail of the stream.
            deltas = "".join(e.get("text") or "" for e in events if e.get("kind") == "assistant_delta")
            if len(deltas) > len(text) and deltas.strip() and (
                deltas.rstrip().endswith(text.strip()) or terminal.get("textTruncated") or terminal.get("truncated")
            ):
                return deltas
        if text.strip():
            return text
    else:
        for ev in reversed(events):
            if ev.get("kind") in _TERMINAL_EVENTS and str(ev.get("text") or "").strip():
                return ev["text"]
    if events:
        tid = events[-1].get("turnId")
        messages = [e for e in events if e.get("turnId") == tid and isinstance(e.get("text"), str)]
        for ev in reversed(messages):
            if ev.get("kind") == "assistant_message" and ev["text"].strip():
                return ev["text"]
        deltas = "".join(e["text"] for e in messages if e.get("kind") == "assistant_delta")
        if deltas.strip():
            return deltas
    # A read can be empty due to a cursor, retention gap or an unanswered turn.
    if last or "session" in result:
        return ""
    for key in ("lastAssistantPreview", "lastAgentMessage", "text", "response"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _completion_text(record: dict[str, Any]) -> str:
    reason = record.get("stopReason", record.get("lastStopReason"))
    if reason:
        reason = " ".join(reason.split())
    warning = record.get("completionWarning") or record.get("lastCompletionWarning")
    if warning:
        return f"Warning: ACP stopReason={reason or '?'} {warning}"
    return f"ACP stopReason={reason}" if reason else ""


def quiet_warnings(result: dict[str, Any], *, last: bool = False) -> list[str]:
    """Each selected ACP turn may appear in events, the receipt and the session."""
    warnings: dict[str | None, str] = {}
    session = result.get("session") or {}
    events = result.get("events") or []
    for ev in [*events, result]:
        if isinstance(ev, dict) and ev.get("completionWarning"):
            warnings[ev.get("turnId")] = _completion_text(ev)
    if session.get("lastCompletionWarning") and not session.get("activeTurnId") and (last or any(
        ev.get("kind") in _TERMINAL_EVENTS and ev.get("turnId") == session.get("lastTurnId") for ev in events
    )):
        warnings.setdefault(session.get("lastTurnId"), _completion_text(session))
    return list(warnings.values())


def format_codex_status(value: Any) -> str:
    """Render ThreadStatus without changing its wire representation."""
    if not isinstance(value, dict):
        return value if isinstance(value, str) and value else "unknown"
    status = " ".join(str(value.get("type") or "unknown").split())
    aliases = {"waitingOnApproval": "approval", "waitingOnUserInput": "input"}
    flags = []
    for flag in value.get("activeFlags") or []:
        if isinstance(flag, str):
            flag = " ".join(flag.split())
            name = aliases.get(flag, flag)
            if name and name not in flags:
                flags.append(name)
    return f"{status}[{','.join(flags)}]" if flags else status


def format_list_text(result: dict[str, Any]) -> str:
    """Render one authoritative row set, retaining diagnostics even for an empty list."""
    sessions = [s for s in result.get("sessions") or [] if isinstance(s, dict)]
    rows = []
    for row in sessions or result.get("threads") or []:
        if not isinstance(row, dict):
            continue
        harness = row.get("harness") or ("?" if sessions else "codex")
        if harness == "codex":
            agent = row.get("provider") or row.get("modelProvider")
            status = format_codex_status(row.get("status"))
        else:
            agent = row.get("acpAgent")
            status = row.get("status") or "idle"
        sid = (row.get("sessionId") if sessions else None) or row.get("id") or row.get("threadId") or "?"
        title = str(row.get("title") or row.get("name") or "(untitled)").replace("\n", " ")[:64]
        rows.append((row.get("node"), f"{harness}({agent})" if agent else harness, str(sid), status,
                     _format_ts(row.get("updatedAt")), title))

    lines: list[str] = []
    if rows:
        has_node = any(row[0] for row in rows)
        rows.insert(0, ("NODE", "HARNESS", "SESSION_ID", "STATUS", "UPDATED", "TITLE"))
        id_width = max(20, max(len(row[2]) for row in rows))
        width = max(12, max(len(row[3]) for row in rows))
        for node, harness, sid, status, updated, title in rows:
            prefix = f"{node or 'local':<14} " if has_node else ""
            lines.append(f"{prefix}{harness:<16} {sid:<{id_width}} {status:<{width}} {updated:<19} {title}")
    else:
        lines.append("(no sessions)")
    seen = set()
    for entry in [result, *(result.get("nodes") or [])]:
        node = entry.get("requestedNode") or entry.get("node") or "local"
        if entry.get("ok") is False:
            lines.append(f"[{node}] ERROR: {entry.get('error') or 'unavailable'}")
        for harness, reason in sorted((entry.get("harnessWarnings") or {}).items()):
            key = (node, harness, str(reason))
            if key not in seen:
                lines.append(f"[{node}] Warning: {harness}: {reason}")
                seen.add(key)
    return "\n".join(lines)


def format_models_text(result: dict[str, Any], *, endpoint_default: bool = False) -> str:
    context = "endpoint default" if endpoint_default else "requested provider"
    lines = [f"Codex models | provider={result.get('provider') or '?'} ({context})"]

    def field(model, key, subkey=None):
        if key not in model:
            return "?"
        value = model[key]
        if value is None:
            return "-"
        if subkey:
            return "[" + ",".join(str(entry.get(subkey, "?")) for entry in value if isinstance(entry, dict)) + "]"
        return str(value)

    for model in result.get("models") or []:
        name = model.get("id") or model.get("model") or "?"
        marker = " (default)" if model.get("isDefault") else ""
        lines.append(
            f"{name}{marker}  tiers={field(model, 'serviceTiers', 'id')} "
            f"defaultTier={field(model, 'defaultServiceTier')}  "
            f"efforts={field(model, 'supportedReasoningEfforts', 'reasoningEffort')} "
            f"defaultEffort={field(model, 'defaultReasoningEffort')}"
        )
    if not result.get("models"):
        lines.append("(no models)")
    return "\n".join(lines)


def format_status_text(result: dict[str, Any]) -> str:
    """Compact human-readable session/thread status summary for `hmux status --format text`."""
    harness = result.get("harness") or "codex"
    agent = result.get("acpAgent")
    h_label = f"{harness} ({agent})" if agent else str(harness)
    sid = result.get("sessionId") or result.get("threadId") or result.get("id") or "?"
    lines = [f"Session: {sid}  [{h_label}]"]
    if harness == "codex":
        if "threadStatus" in result:
            lines.append(f"Status:  {format_codex_status(result['threadStatus'])}")
            lines.append(f"Turn:    {result.get('turnStatus') or '-'}")
        else:
            lines.append(f"Status:  {format_codex_status(result.get('status'))} (legacy status)")
    else:
        lines.append(f"Status:  {result.get('status') or 'idle'}")
    if completion := _completion_text(result):
        lines.append(completion)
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
        lines.append("Mode:    single-turn only (no resume or loadSession)")
    if harness == "acp" and result.get("permission"):
        from .acp_mcp import format_permission
        lines.append(format_permission(result["permission"]))
    latest = result.get("latestTurnId") or result.get("lastTurnId")
    if result.get("turnCount") is not None or latest or result.get("activeTurnId"):
        lines.append(f"Turns:   {result.get('turnCount', '?')} (active={result.get('activeTurnId') or '-'}, last={latest or '-'})")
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
    """Render the selected turns or events, retaining indentation and cursor information."""
    lines: list[str] = []
    if isinstance(result.get("session"), dict):
        sess = result["session"]
        harness = sess.get("harness") or "?"
        agent = sess.get("acpAgent")
        h_label = f"{harness}({agent})" if agent else str(harness)
        lines.append(
            f"=== {h_label} session {sess.get('sessionId')} | status={sess.get('status')} "
            f"| provider={sess.get('provider') or '-'} | cwd={sess.get('cwd') or '-'} ==="
        )
        for gap in result.get("gaps") or []:
            lines.append(f"[gap] missing events {gap.get('fromSeq')}–{gap.get('toSeq')}")
        events = result.get("events") or []
        deltas: list[str] = []
        shown: list[str] = []
        current = None

        def flush_deltas() -> None:
            if deltas:
                text = "".join(deltas)
                shown.append(text)
                lines.append(text.rstrip("\n"))
                deltas.clear()

        for ev in events:
            if not isinstance(ev, dict):
                continue
            tid = ev.get("turnId")
            if tid != current:
                flush_deltas()
                shown.clear()
                current = tid
                if tid:
                    lines.append(f"--- turn {tid} ---")
            kind = ev.get("kind")
            text = ev.get("text") or ""
            if kind == "assistant_delta":
                deltas.append(text)
                continue
            flush_deltas()
            if kind == "assistant_message" or kind in _TERMINAL_EVENTS:
                if text.strip() and text.rstrip("\n") != "".join(shown).rstrip("\n"):
                    lines.append(text.rstrip("\n"))
                    shown.append(text)
                if kind in _TERMINAL_EVENTS:
                    err = f" ({ev['error']})" if ev.get("error") else ""
                    lines.append(f"[{kind}] status={ev.get('status') or kind}{err}")
                    if completion := _completion_text(ev):
                        lines.append(completion)
            elif kind == "tool_event":
                lines.append(f"[tool] {ev.get('summary') or ''}")
            elif kind == "system_event":
                lines.append(f"[system] {ev.get('summary') or ''}")
            elif kind == "turn_started":
                lines.append(f"--- {ev.get('summary') or 'turn started'} ---")
        flush_deltas()
        if not events:
            lines.append("(no events)")
        if result.get("nextCursor"):
            lines.append(f"nextCursor: {result['nextCursor']}")
        return "\n".join(lines)

    thread = result.get("thread")
    if isinstance(thread, dict):
        lines.append(
            f"=== codex thread {thread.get('id')} | provider={thread.get('modelProvider') or '-'} "
            f"| status={format_codex_status(thread.get('status'))} | name={thread.get('name') or '(untitled)'} ==="
        )
        if not thread.get("turns"):
            lines.append("(no turns)")
        for idx, turn in enumerate(thread.get("turns") or [], start=1):
            lines.append(f"--- turn {idx} ({turn.get('id') or '-'}) status={turn.get('status') or '-'} ---")
            if not turn.get("items"):
                lines.append("(no items)")
            for item in turn.get("items") or []:
                if not isinstance(item, dict):
                    continue
                kind = item.get("type") or "item"
                if kind in {"userMessage", "agentMessage", "agent_message", "assistant"} or (
                    kind == "message" and item.get("role") in {"assistant", "user"}
                ):
                    text = _item_text(item)
                    if text.strip():
                        lines.append(f"[{kind}] " + text.rstrip("\n"))
                else:
                    lines.append(f"[{kind}]")
            error = turn.get("error")
            if error:
                reason = (error.get("message") or "unknown") if isinstance(error, dict) else error
                lines.append(f"Error: {reason}")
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
    if completion := _completion_text(result):
        lines.append(completion)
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
    inline_state: dict[str, Any],
) -> None:
    if fmt == "json":
        stream.write(json.dumps({"type": "event", "event": ev}, ensure_ascii=True) + "\n")
        stream.flush()
        return

    kind = str(ev.get("kind") or "")
    text = ev.get("text")
    if fmt == "quiet":
        if ev.get("completionWarning"):
            warned = inline_state.setdefault("warned", set())
            if ev.get("turnId") not in warned:
                print(_completion_text(ev), file=sys.stderr)
                warned.add(ev.get("turnId"))
        if kind == "turn_started" or kind in _TERMINAL_EVENTS:
            if inline_state.get("needs_nl"):
                stream.write("\n")
                stream.flush()
                inline_state["needs_nl"] = False
        if kind == "turn_started":
            inline_state["wrote_delta"] = False
            inline_state["wrote_text"] = False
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
            elif inline_state.get("needs_nl"):
                stream.write("\n")
                stream.flush()
            inline_state["wrote_delta"] = False
            inline_state["wrote_text"] = True
            inline_state["needs_nl"] = False
        elif kind in _TERMINAL_EVENTS:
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
    elif kind in _TERMINAL_EVENTS:
        if not inline_state.get("wrote_text") and isinstance(text, str) and text.strip():
            stream.write(text.rstrip("\n") + "\n")
        err = f" ({ev['error']})" if ev.get("error") else ""
        stream.write(f"[{kind}] status={ev.get('status') or kind}{err}\n")
        if completion := _completion_text(ev):
            stream.write(completion + "\n")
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
    inline_state: dict[str, Any] = {"in_delta": False, "wrote_text": False, "needs_nl": False}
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
    inline_state: dict[str, Any] = {"in_delta": False, "wrote_text": False, "needs_nl": False}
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
    visible: dict[tuple[str, str], str] = {}
    settled: set[str] = set()
    confirming = None
    first = True
    awaiting_turns = False
    open_item = None
    needs_newline = False
    events_emitted = 0
    final_status = "idle"

    while True:
        remaining = deadline - time.monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            final_status = "timeout"
            break
        # An upstream transport timeout is an error unless our own deadline expired.
        budget = asyncio.timeout(remaining)
        try:
            async with budget:
                thread = await read_thread_fn()
        except TimeoutError:
            if not budget.expired():
                raise
            final_status = "timeout"
            break
        if deadline is not None and time.monotonic() >= deadline:
            final_status = "timeout"
            break

        turns = [
            (str(turn.get("id") or f"t{i}"), turn)
            for i, turn in enumerate(thread.get("turns") or []) if isinstance(turn, dict)
        ]
        thread_active = _codex_thread_active(thread)
        if first and not turns:
            awaiting_turns = awaiting_turns or thread_active
            if follow:
                # The empty snapshot is the baseline. Every subsequent turn is new.
                first = False
            elif not awaiting_turns:
                break
        if first and turns:
            # The server can mark the thread active before materializing its new turn.
            settled.update(tid for tid, _ in turns[:-1])
            if thread_active and turns[-1][1].get("status") not in _ACTIVE_CODEX_STATUSES:
                settled.add(turns[-1][0])
            first = False

        if fmt != "quiet":
            for tid, turn in turns:
                for i, item in enumerate(turn.get("items") or []):
                    if not isinstance(item, dict):
                        continue
                    iid = str(item.get("id") or f"{tid}:{i}")
                    key = (tid, iid)
                    text = _item_text(item)
                    previous = visible.get(key)
                    if not text.strip() or text == previous:
                        continue
                    visible[key] = text
                    if previous is None:
                        update = "initial"
                    elif text.startswith(previous):
                        update = "append"
                        text = text[len(previous):]
                    else:
                        update = "replace"
                    kind = item.get("type") or "item"
                    if fmt == "json":
                        event = {
                            "harness": "codex", "sessionId": thread_id, "turnId": tid, "itemId": iid,
                            "kind": kind, "text": text, "update": update,
                        }
                        out.write(json.dumps({"type": "event", "event": event}, ensure_ascii=True) + "\n")
                    else:
                        if key != open_item or update != "append":
                            if needs_newline:
                                out.write("\n")
                            label = kind if update == "initial" else f"{update} {iid}"
                            out.write(f"[{label}] ")
                        out.write(text)
                        open_item = key
                        needs_newline = not text.endswith("\n")
                    events_emitted += 1
                    out.flush()

        finished = False
        for tid, turn in turns:
            if tid in settled:
                continue
            final_status = turn.get("status") or "idle"
            if final_status in _ACTIVE_CODEX_STATUSES:
                break
            if final_status == "completed":
                answer = _extract_codex_turn_assistant_text(turn)
                if not answer and confirming != tid:
                    # Confirm once from a fresh snapshot; never reuse a cached partial item.
                    confirming = tid
                    break
                if answer and fmt == "quiet":
                    out.write(answer if answer.endswith("\n") else answer + "\n")
                    out.flush()
                    events_emitted += 1
            settled.add(tid)
            confirming = None
            if not follow:
                finished = True
                break
        if finished:
            break
        delay = poll_interval
        if deadline is not None:
            remaining = max(0, deadline - time.monotonic())
            delay = min(delay, remaining / 2 if confirming else remaining)
        await asyncio.sleep(delay)

    if needs_newline:
        out.write("\n")
        out.flush()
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
