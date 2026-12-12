"""One-way notification projection. Only stable routing metadata leaves this module."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import time

from .config import CANONICAL_HARNESSES
from .snapshot import identifier, number
from .state import key


KINDS = frozenset({"approval", "needs_input", "completed", "failed", "gap"})


def _event(frame, harness, sid, kind, turn=None):
    node = identifier(frame.get("routeNode"))
    stamp = number(frame.get("receivedAt")) or number(frame.get("sampledAt")) or 0
    identity = (node, harness, sid, kind, turn, frame.get("refresh"), stamp)
    return {"v": 1, "eventId": key(repr(identity)), "node": node, "harness": harness,
            "shortId": key(sid)[:8] if sid else None, "kind": kind,
            "observedAt": stamp, "locatorHint": "hmux ui"}


def _kind(row):
    if row.get("attention") in ("approval", "needs_input"):
        return row["attention"]
    if row.get("nativeStatus") == "systemError":
        return "failed"
    if identifier(row.get("turnId")):
        status = row.get("turnStatus")
        if status in ("failed", "permission_denied"):
            return "failed"
        if status == "completed":
            return "completed"
    return None


def _transitions(previous, current):
    route = current.get("routeNode")
    if (not previous or not identifier(route) or previous.get("routeNode") != route
            or previous.get("health") == "pending" or current.get("health", "ok") != "ok"):
        return
    if previous.get("health", "ok") != "ok":
        if previous.get("sampledAt") is not None:
            yield (route, None, None), None, _event(current, None, None, "gap")
        return
    old = {(r["harness"], r["sessionId"]): r for r in previous.get("sessions", [])}
    failed = set(current.get("failedSources", []))
    recovered = set(previous.get("failedSources", [])) - failed
    for h in sorted(recovered.intersection(CANONICAL_HARNESSES)):
        if any(k[0] == h for k in old):
            yield (route, h, None), None, _event(current, h, None, "gap")
    for row in current.get("sessions", []):
        h, sid = row.get("harness"), identifier(row.get("sessionId"))
        if not sid or h not in CANONICAL_HARNESSES or h in failed or h in recovered:
            continue
        before = old.get((h, sid))
        kind = _kind(row)
        if before is None or kind is None:
            continue
        turn = (row.get("turnId"), row.get("requestId"))
        if kind == _kind(before) and turn == (before.get("turnId"), before.get("requestId")):
            continue
        yield (route, h, sid), turn, _event(current, h, sid, kind, turn)


def diff(previous, current):
    return [event for _, _, event in _transitions(previous, current)]


class EventStream:
    """Per-process baselines and bounded output, coalescing a slow reader's backlog."""

    def __init__(self, *, capacity=128, cooldown=3, clock=time.monotonic):
        self.frames = {}
        self.pending = OrderedDict()
        self.seen = OrderedDict()
        self.terminals = set()
        self.ready = asyncio.Event()
        self.capacity, self.cooldown, self.clock = capacity, cooldown, clock
        self.lost = None

    def feed(self, frame):
        node = frame["routeNode"]
        old = self.frames.get(node)
        if old and frame.get("refresh", 0) and old.get("refresh", 0) >= frame["refresh"]:
            return
        now = self.clock()
        for target, turn, event in _transitions(old, frame):
            if turn and (target, turn[0], event["kind"]) in self.terminals:
                continue
            identity = target, turn, event["kind"]
            if now - self.seen.get(identity, -float("inf")) < self.cooldown:
                continue
            self.seen[identity] = now
            self.seen.move_to_end(identity)
            if len(self.seen) > 4096:
                self.seen.popitem(last=False)
            if target in self.pending or len(self.pending) >= self.capacity:
                dropped = self.pending.pop(target) if target in self.pending else self.pending.popitem(last=False)[1]
                self.lost = _event({**frame, "routeNode": dropped["node"]}, dropped["harness"], None, "gap")
            self.pending[target] = event
            self.ready.set()

        # Keep missing evidence out of the public snapshot. Only the next
        # comparison inherits the last complete turn from the same session.
        previous = {(r["harness"], r["sessionId"]): r for r in (old or {}).get("sessions", [])}
        baseline = []
        for row in frame.get("sessions", []):
            session = row["harness"], row["sessionId"]
            if row.get("turnId") and row.get("turnStatus"):
                kind = _kind(row)
                if kind in ("completed", "failed"):
                    # Include silent first observations. Terminal deduplication
                    # must outlive the cooldown for transient attention events.
                    self.terminals.add(((node, *session), row["turnId"], kind))
            elif session in previous:
                prior = previous[session]
                row = {**row, "turnId": prior.get("turnId"), "turnStatus": prior.get("turnStatus")}
            baseline.append(row)
        self.frames[node] = {**frame, "sessions": baseline}

    async def get(self):
        await self.ready.wait()
        if self.lost:
            event, self.lost = self.lost, None
            return event
        event = self.pending.popitem(last=False)[1]
        if not self.pending:
            self.ready.clear()
        return event
