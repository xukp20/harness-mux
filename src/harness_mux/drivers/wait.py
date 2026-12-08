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
from .runner import reconcile_session_liveness
from .store import SessionOverlayStore

_SEVERITY_RANK = {"info": 0, "warning": 1, "error": 2}

_TERMINAL_EVENT_KINDS = frozenset({
    "turn_completed",
    "turn_failed",
    "turn_interrupted",
    "permission_denied",
    "waiting_for_input",
    "delivery_unknown",
})


def session_cursor_key(node_id: str, harness: str, session_id: str) -> str:
    return f"{node_id}:{normalize_harness_name(harness)}:{session_id}"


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
    """Scan local driver sessions incrementally against `working_sessions` watermarks.

    Mutates `working_sessions` ONLY up to the highest `seq` of events emitted or initialized,
    preserving strict at-least-once semantics with stable event IDs.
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
        raw_events, high_seq, gen = store.read_events(harness, session_id, after_seq=after_seq)
        max_emitted_seq = after_seq

        for ev in raw_events:
            seq = int(ev.get("seq") or 0)
            kind = str(ev.get("kind") or "")
            text = ev.get("text")
            ev_id = ev.get("id") or f"drv:{harness}:{session_id}:{gen}:{seq}"

            # 1. Marker wake check on assistant text/deltas
            if marker_list and isinstance(text, str) and text:
                matches = match_markers(text, marker_list, mode=marker_mode)
                for idx, (matched_marker, matched_line) in enumerate(matches):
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
                    max_emitted_seq = max(max_emitted_seq, seq)

            # 2. Terminal / actionable turn events
            if kind in _TERMINAL_EVENT_KINDS:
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
                })
                max_emitted_seq = max(max_emitted_seq, seq)
                state["ackedTurnId"] = ev.get("turnId")
            else:
                # Non-wake intermediate event (e.g. turn_started, assistant_delta without marker)
                # Advance watermark only past non-wake events if we aren't dropping a later wake event.
                if not marker_list:
                    max_emitted_seq = max(max_emitted_seq, seq)

        if max_emitted_seq > after_seq or state.get("logGeneration") != gen:
            state["lastSeq"] = max_emitted_seq
            state["logGeneration"] = gen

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
            async with cursors.lease(consumer, epoch=lease_epoch) as lease_id:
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
