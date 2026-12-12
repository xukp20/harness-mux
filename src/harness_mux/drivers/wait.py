"""Lease-safe WaitSource for non-Codex SessionDrivers (standalone and multiplexed with Codex/inboxes)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import copy
from pathlib import Path
import time
from typing import Any

from ..config import normalize_harness_name
from ..inbox import CursorStore, match_markers
from .base import ACTIVE_SESSION_STATUSES, TERMINAL_SESSION_STATUSES
from .runner import acp_completion_fields, reconcile_session_liveness
from .store import SessionOverlayStore

_SEVERITY_RANK = {"info": 0, "warning": 1, "error": 2}

_ABNORMAL_TERMINAL_KINDS = frozenset({
    "turn_failed",
    "turn_interrupted",
    "permission_denied",
    "waiting_for_input",
    "delivery_unknown",
})

_TERMINAL_EVENT_KINDS = frozenset({"turn_completed", *_ABNORMAL_TERMINAL_KINDS})


def session_cursor_key(node_id: str, harness: str, session_id: str) -> str:
    return f"{node_id}:{normalize_harness_name(harness)}:{session_id}"


def _scan_incremental_lines(
    text: str,
    markers: list[str],
    *,
    mode: str,
    pending_line: str,
    pending_fence: str | None,
    flush: bool,
    start_line_idx: int = 0,
) -> tuple[list[tuple[str, str, int]], str, str | None, int]:
    """Incrementally scan streaming text for markers while preserving partial lines, fence state, and stable line indices."""
    chunk = pending_line + text
    if not chunk:
        return ([], "", pending_fence, start_line_idx)

    if flush:
        norm = chunk.replace("\r\n", "\n").replace("\r", "\n")
        complete_lines = norm[:-1].split("\n") if norm.endswith("\n") else norm.split("\n")
        new_pending = ""
    else:
        if "\n" in chunk:
            parts = chunk.split("\n")
            complete_lines = [p[:-1] if p.endswith("\r") else p for p in parts[:-1]]
            new_pending = parts[-1][-4096:]
        else:
            complete_lines = []
            new_pending = chunk[-4096:]

    matches: list[tuple[str, str, int]] = []
    fence = pending_fence
    line_idx = start_line_idx
    for raw_line in complete_lines:
        stripped = raw_line.lstrip()
        if fence is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                line_idx += 1
                continue
            for m_tok, m_ln in match_markers(raw_line, markers, mode=mode):
                matches.append((m_tok, m_ln, line_idx))
        elif stripped.startswith(fence):
            fence = None
        line_idx += 1

    if not flush and mode == "substring" and new_pending and fence is None:
        for m_tok, m_ln in match_markers(new_pending, markers, mode=mode):
            matches.append((m_tok, m_ln, line_idx))

    return (matches, new_pending, fence, line_idx)


def evaluate_driver_sessions(
    store: SessionOverlayStore,
    targets: list[dict[str, str]],
    *,
    node_id: str,
    working_sessions: dict[str, Any],
    markers: list[str] | None = None,
    marker_mode: str = "line",
    consumer: str | None = None,
    idle_timeout: float = 0.0,
    idle_since: dict[str, tuple[float | None, int]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Scan local driver sessions incrementally across rotated segments against `working_sessions`.

    - Reads all retained rotated segments (`events.jsonl.<gen>` + `events.jsonl`) in order.
    - Emits `session_cursor_gap` if GC pruned unconsumed sequences before `after_seq`.
    - Buffers incremental assistant text per turn so markers split across delta frames are never missed
      and duplicate text in terminal frames never double-triggers markers.
    - When `markers` are configured, suppresses normal `turn_completed` wakes (matching Codex semantics)
      while still waking on abnormal terminal states (`turn_failed`, `turn_interrupted`, etc.).
    """
    marker_list = [m for m in (markers or []) if m]
    emitted: list[dict[str, Any]] = []
    snapshots: dict[str, dict[str, Any]] = {}
    if idle_since is None:
        idle_since = {}

    for target in targets:
        harness = normalize_harness_name(target["harness"])
        session_id = target["sessionId"]
        skey = session_cursor_key(node_id, harness, session_id)
        rec = reconcile_session_liveness(store, harness, session_id)
        if rec is None:
            snapshots[skey] = {
                "harness": harness,
                "sessionId": session_id,
                "status": "missing",
            }
            continue

        status = str(rec.get("status") or "idle")
        cur_seq = int(rec.get("lastSeq") or 0)
        cur_gen = int(rec.get("logGeneration") or 1)
        snapshots[skey] = {
            "harness": harness,
            "sessionId": session_id,
            "nativeSessionId": rec.get("nativeSessionId"),
            "status": status,
            "activeTurnId": rec.get("activeTurnId"),
            "lastTurnId": rec.get("lastTurnId"),
            "lastSeq": cur_seq,
            "logGeneration": cur_gen,
            **{k: rec[k] for k in ("lastStopReason", "lastTruncated", "lastCompletionWarning") if k in rec},
        }

        state = working_sessions.get(skey)
        if not isinstance(state, dict):
            state = {
                "node": node_id,
                "harness": harness,
                "sessionId": session_id,
                "lastSeq": 0,
                "logGeneration": cur_gen,
                "ackedTurnId": None,
            }
            working_sessions[skey] = state

        after_seq = int(state.get("lastSeq") or 0)
        raw_events, high_seq, gen, cursor_gaps, next_seg, next_off, next_seg_gen = store.read_events_incremental(
            harness,
            session_id,
            after_seq=after_seq,
            start_segment=state.get("readSegment"),
            start_offset=int(state.get("readOffset") or 0),
            start_generation=state.get("readGeneration"),
            max_events=512,
        )
        max_contiguous_seq = after_seq

        acked_gaps_list: list[str] = list(state.get("ackedGaps") or [])
        if state.get("ackedGap") and state["ackedGap"] not in acked_gaps_list:
            acked_gaps_list.append(str(state["ackedGap"]))
        acked_gaps_set = set(acked_gaps_list)

        for gap in cursor_gaps:
            gap_key = f"{gap['fromSeq']}:{gap['toSeq']}"
            if gap_key not in acked_gaps_set:
                acked_gaps_set.add(gap_key)
                acked_gaps_list.append(gap_key)
                emitted.append({
                    "id": f"drv:{harness}:{session_id}:gap:{gap_key}",
                    "source": "session",
                    "harness": harness,
                    "sessionId": session_id,
                    "node": node_id,
                    "kind": "session_cursor_gap",
                    "severity": "warning",
                    "ts": time.time(),
                    "fromSeq": gap["fromSeq"],
                    "toSeq": gap["toSeq"],
                    "summary": (
                        f"Session {harness}:{session_id} skipped missing/pruned event sequences "
                        f"{gap['fromSeq']}..{gap['toSeq']}"
                    ),
                })

        if acked_gaps_list:
            state["ackedGaps"] = acked_gaps_list[-32:]
            state["ackedGap"] = acked_gaps_list[-1]

        # Bounded O(delta) incremental marker matcher preserving partial-line prefix, fence state, and line index across commits.
        pending_turn: str | None = state.get("pendingMarkerTurnId")
        pending_line: str = str(state.get("pendingMarkerLine") or "")[-4096:]
        pending_fence: str | None = state.get("pendingMarkerFence")
        if pending_fence not in {"```", "~~~"}:
            pending_fence = None
        pending_line_idx: int = int(state.get("pendingMarkerLineIndex") or 0)
        pending_msg_idx: int = int(state.get("pendingMarkerMsgIndex") or 0)
        seen_marker_keys: set[str] = set(state.get("matchedMarkers") or [])
        marker_keys_order: list[str] = list(state.get("matchedMarkers") or [])
        matched_marker_lines: dict[str, str] = (
            dict(state.get("matchedMarkerLines"))
            if isinstance(state.get("matchedMarkerLines"), dict)
            else {}
        )
        had_stream_text_turns: set[str] = set()

        for ev in raw_events:
            seq = int(ev.get("seq") or 0)
            kind = str(ev.get("kind") or "")
            text = ev.get("text")
            turn_key = str(ev.get("turnId") or "_default")
            ev_id = ev.get("id") or f"drv:{harness}:{session_id}:{gen}:{seq}"

            # 1. Bounded incremental marker check on assistant text/deltas
            if marker_list and isinstance(text, str) and text and kind in {
                "assistant_delta",
                "assistant_message",
                "turn_completed",
            }:
                if pending_turn != turn_key:
                    pending_turn = turn_key
                    pending_line = ""
                    pending_fence = None
                    pending_line_idx = 0
                    pending_msg_idx = 0

                active_msg_idx = pending_msg_idx
                if kind == "assistant_delta":
                    had_stream_text_turns.add(turn_key)
                    matches, pending_line, pending_fence, pending_line_idx = _scan_incremental_lines(
                        text,
                        marker_list,
                        mode=marker_mode,
                        pending_line=pending_line,
                        pending_fence=pending_fence,
                        flush=False,
                        start_line_idx=pending_line_idx,
                    )
                elif kind == "assistant_message":
                    had_stream_text_turns.add(turn_key)
                    if pending_line and not pending_line.endswith("\n"):
                        prefix_matches, _, pending_fence, pending_line_idx = _scan_incremental_lines(
                            "",
                            marker_list,
                            mode=marker_mode,
                            pending_line=pending_line,
                            pending_fence=pending_fence,
                            flush=True,
                            start_line_idx=pending_line_idx,
                        )
                        pending_line = ""
                    else:
                        prefix_matches = []
                    # Complete assistant message frames (e.g. Pi `message_end` repeating `message_update` deltas)
                    # scan from line index 0 and reconcile against `matched_marker_lines` so identical streamed
                    # lines never double-wake, while genuinely distinct messages still wake cleanly.
                    msg_matches, _, _, _ = _scan_incremental_lines(
                        text,
                        marker_list,
                        mode=marker_mode,
                        pending_line="",
                        pending_fence=None,
                        flush=True,
                        start_line_idx=0,
                    )
                    pending_line = ""
                    pending_fence = None
                    pending_line_idx = 0
                    pending_msg_idx = active_msg_idx + 1
                    matches = prefix_matches + msg_matches
                else:
                    # Terminal summary text: flush any trailing partial delta line, AND scan summary text
                    # starting from line index 0 (deduplicated against `seen_marker_keys` so streamed prefix
                    # matches in substring mode share stable identity with the full terminal line).
                    matches = []
                    if pending_line:
                        tail_matches, _, pending_fence, pending_line_idx = _scan_incremental_lines(
                            "",
                            marker_list,
                            mode=marker_mode,
                            pending_line=pending_line,
                            pending_fence=pending_fence,
                            flush=True,
                            start_line_idx=pending_line_idx,
                        )
                        matches.extend(tail_matches)
                    summary_matches, _, _, _ = _scan_incremental_lines(
                        text,
                        marker_list,
                        mode=marker_mode,
                        pending_line="",
                        pending_fence=None,
                        flush=True,
                        start_line_idx=0,
                    )
                    matches.extend(summary_matches)
                    pending_turn = None
                    pending_line = ""
                    pending_fence = None
                    pending_line_idx = 0
                    pending_msg_idx = 0

                for idx, (matched_marker, matched_line, m_line_idx) in enumerate(matches):
                    exact_key = f"{turn_key}:{matched_marker}:{matched_line}"
                    if marker_mode == "substring":
                        if kind == "assistant_delta":
                            # Scoped strictly to the current assistant message `M{active_msg_idx}` so
                            # streaming continuations update in place (O(1), never self-evicting) and
                            # never collide with subsequent messages in the same turn.
                            msg_pos_key = f"{turn_key}:{matched_marker}:M{active_msg_idx}:L{m_line_idx}"
                            if msg_pos_key in seen_marker_keys:
                                matched_marker_lines[msg_pos_key] = matched_line
                                continue
                            seen_marker_keys.add(msg_pos_key)
                            marker_keys_order.append(msg_pos_key)
                            matched_marker_lines[msg_pos_key] = matched_line
                        elif kind == "assistant_message":
                            # Reconcile completed message frame (e.g. Pi `message_end`) strictly against
                            # the same message `M{active_msg_idx}` that was just streamed.
                            msg_pos_key = f"{turn_key}:{matched_marker}:M{active_msg_idx}:L{m_line_idx}"
                            if msg_pos_key in seen_marker_keys:
                                prev_line = matched_marker_lines.get(msg_pos_key)
                                if prev_line is not None and (
                                    matched_line == prev_line or matched_line.startswith(prev_line)
                                ):
                                    matched_marker_lines[msg_pos_key] = matched_line
                                    continue
                            seen_marker_keys.add(msg_pos_key)
                            marker_keys_order.append(msg_pos_key)
                            matched_marker_lines[msg_pos_key] = matched_line
                        else:
                            # Terminal summary (`turn_completed.text`): reconcile against all messages
                            # emitted during this turn by exact line or line-position prefix match.
                            if exact_key in seen_marker_keys:
                                continue
                            turn_prefix = f"{turn_key}:{matched_marker}:M"
                            line_suffix = f":L{m_line_idx}"
                            already_covered = False
                            for k, prev_line in matched_marker_lines.items():
                                if not k.startswith(turn_prefix):
                                    continue
                                if prev_line == matched_line or (
                                    k.endswith(line_suffix) and matched_line.startswith(prev_line)
                                ):
                                    already_covered = True
                                    break
                            if already_covered:
                                continue
                            seen_marker_keys.add(exact_key)
                            marker_keys_order.append(exact_key)
                    else:
                        if exact_key in seen_marker_keys:
                            continue
                        seen_marker_keys.add(exact_key)
                        marker_keys_order.append(exact_key)
                    emitted.append({
                        "id": f"{ev_id}:marker:{idx}",
                        "source": "session",
                        "harness": harness,
                        "sessionId": session_id,
                        "node": node_id,
                        "kind": "session_marker",
                        "marker": matched_marker,
                        "severity": "info",
                        "ts": ev.get("ts") or time.time(),
                        "turnId": ev.get("turnId"),
                        "seq": seq,
                        "summary": matched_line[:200],
                    })
                # Advance watermark safely because partial line, fence state & line index are persisted.
                max_contiguous_seq = max(max_contiguous_seq, seq)

            # 2. Terminal / actionable turn events
            if kind in _TERMINAL_EVENT_KINDS:
                suppress_normal_complete = (
                    bool(marker_list) and kind == "turn_completed"
                    and not ev.get("completionWarning") and ev.get("severity") not in {"warning", "error"}
                )
                if not suppress_normal_complete:
                    severity = ev.get("severity") or (
                        "info"
                        if kind == "turn_completed"
                        else ("warning" if kind in {"turn_interrupted", "waiting_for_input", "permission_denied"} else "error")
                    )
                    emitted.append({
                        "id": ev_id,
                        "source": "session",
                        "harness": harness,
                        "sessionId": session_id,
                        "node": node_id,
                        "kind": f"session_{kind}",
                        "status": ev.get("status") or status,
                        "severity": severity,
                        "ts": ev.get("ts") or time.time(),
                        "turnId": ev.get("turnId"),
                        "seq": seq,
                        "summary": ev.get("summary") or kind,
                        **({"text": text} if text else {}),
                        **({"error": ev["error"]} if ev.get("error") else {}),
                        **acp_completion_fields(ev),
                    })
                max_contiguous_seq = max(max_contiguous_seq, seq)
                state["ackedTurnId"] = ev.get("turnId")
                if pending_turn == turn_key:
                    pending_turn = None
                    pending_line = ""
                    pending_fence = None
                    pending_line_idx = 0
                    pending_msg_idx = 0
            elif not marker_list:
                max_contiguous_seq = max(max_contiguous_seq, seq)

        if marker_keys_order:
            state["matchedMarkers"] = marker_keys_order[-128:]
        if matched_marker_lines:
            # Keep bounded to the most recent 64 entries.
            keys_keep = list(matched_marker_lines.keys())[-64:]
            state["matchedMarkerLines"] = {k: matched_marker_lines[k] for k in keys_keep}
        if pending_line or pending_fence or pending_line_idx > 0 or pending_msg_idx > 0:
            state["pendingMarkerTurnId"] = pending_turn
            state["pendingMarkerLine"] = pending_line
            state["pendingMarkerLineIndex"] = pending_line_idx
            state["pendingMarkerMsgIndex"] = pending_msg_idx
            if pending_fence:
                state["pendingMarkerFence"] = pending_fence
            else:
                state.pop("pendingMarkerFence", None)
        else:
            state.pop("pendingMarkerTurnId", None)
            state.pop("pendingMarkerLine", None)
            state.pop("pendingMarkerFence", None)
            state.pop("pendingMarkerLineIndex", None)
            state.pop("pendingMarkerMsgIndex", None)

        if max_contiguous_seq > after_seq or state.get("logGeneration") != gen:
            state["lastSeq"] = max_contiguous_seq
            state["logGeneration"] = gen
        if next_seg is not None:
            state["readSegment"] = next_seg
            state["readOffset"] = next_off
            if next_seg_gen is not None:
                state["readGeneration"] = next_seg_gen

        # 3. Idle timeout check
        is_active = status in ACTIVE_SESSION_STATUSES
        prev_idle = idle_since.get(skey)
        if is_active:
            idle_since[skey] = (None, high_seq)
        elif prev_idle is None or prev_idle[1] != high_seq or prev_idle[0] is None:
            idle_since[skey] = (time.monotonic(), high_seq)
        elif idle_timeout > 0:
            elapsed = time.monotonic() - prev_idle[0]
            if elapsed >= idle_timeout:
                idle_marker_key = f"idle:{high_seq}"
                if state.get("ackedIdle") != idle_marker_key:
                    emitted.append({
                        "id": f"drv:{harness}:{session_id}:idle:{high_seq}",
                        "source": "session",
                        "harness": harness,
                        "sessionId": session_id,
                        "node": node_id,
                        "kind": "session_idle_timeout",
                        "severity": "warning",
                        "ts": time.time(),
                        "seq": high_seq,
                        "summary": f"Session {harness}:{session_id} idle for {elapsed:.1f}s",
                    })
                    state["ackedIdle"] = idle_marker_key

    return emitted, snapshots


async def wait_driver_sessions(
    store: SessionOverlayStore,
    cursors: CursorStore,
    targets: list[dict[str, str]],
    *,
    node_id: str = "local",
    markers: list[str] | None = None,
    marker_mode: str = "line",
    consumer: str | None = None,
    no_advance: bool = False,
    peek_only: bool = False,
    lease_epoch: int | None = None,
    fanout_group: str | None = None,
    cancel_event: asyncio.Event | None = None,
    timeout: float = 3600.0,
    idle_timeout: float = 0.0,
    poll_interval: float = 0.15,
    commit_callbacks: list | None = None,
    delivery_checks: list | None = None,
    local_state_dir: Path | None = None,
) -> dict[str, Any]:
    """Standalone lease-safe wait for one or more non-Codex driver sessions (zero Codex dependency)."""
    deadline = time.monotonic() + timeout if timeout else None
    state_root = local_state_dir or store.state_dir

    @asynccontextmanager
    async def maybe_lease():
        if consumer:
            async with cursors.lease(consumer, epoch=lease_epoch, fanout_group=fanout_group) as lease_id:
                yield lease_id
        else:
            yield None

    async with maybe_lease() as lease_id:
        baseline = cursors.load(consumer) if consumer else {"consumer": None, "inboxes": {}, "threads": {}, "sessions": {}}
        working = copy.deepcopy(baseline)
        working.setdefault("sessions", {})
        idle_since: dict[str, tuple[float | None, int]] = {}
        events: list[dict[str, Any]] = []
        snapshots: dict[str, dict[str, Any]] = {}

        while True:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "status": "cancelled",
                    "worst": "info",
                    "node": node_id,
                    "events": [],
                    "sessions": snapshots,
                    "cursor": {"consumer": consumer, "advanced": False},
                }

            batch, snapshots = evaluate_driver_sessions(
                store,
                targets,
                node_id=node_id,
                working_sessions=working["sessions"],
                markers=markers,
                marker_mode=marker_mode,
                consumer=consumer,
                idle_timeout=idle_timeout,
                idle_since=idle_since,
            )
            if batch:
                events.extend(batch)
                break

            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                step = min(poll_interval, rem)
            else:
                step = poll_interval

            if cancel_event is not None:
                wait_task = asyncio.create_task(cancel_event.wait())
                try:
                    await asyncio.wait_for(wait_task, timeout=step)
                except asyncio.TimeoutError:
                    pass
                finally:
                    if not wait_task.done():
                        wait_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await wait_task
            else:
                await asyncio.sleep(step)

        if not events:
            return {
                "status": "timeout",
                "worst": "info",
                "node": node_id,
                "events": [],
                "sessions": snapshots,
                "cursor": {"consumer": consumer, "advanced": False},
            }

        worst = "info"
        for ev in events:
            sev = ev.get("severity", "info")
            if _SEVERITY_RANK.get(sev, 0) > _SEVERITY_RANK.get(worst, 0):
                worst = sev

        commit_token: str | None = None
        advanced = False
        if consumer and not no_advance:
            assert lease_id is not None
            if peek_only:
                commit_token = cursors.stage_commit(state_root, consumer, lease_id, baseline, working)
            else:
                def _verify():
                    cursors.verify_lease(consumer, lease_id)

                def _commit():
                    cursors.commit_changes(consumer, lease_id, baseline, working)

                if delivery_checks is not None:
                    delivery_checks.append(_verify)
                else:
                    _verify()
                if commit_callbacks is not None:
                    commit_callbacks.append(_commit)
                else:
                    _commit()
                advanced = True

        out: dict[str, Any] = {
            "status": "events",
            "worst": worst,
            "node": node_id,
            "events": events,
            "sessions": snapshots,
            "cursor": {
                "consumer": consumer,
                "advanced": advanced,
                **({"peek": True} if peek_only else {}),
            },
        }
        if commit_token is not None:
            out["commitToken"] = commit_token
        return out
