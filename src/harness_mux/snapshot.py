"""Strictly observational local RPCs and per-query, memory-only node snapshots."""
from __future__ import annotations

import asyncio
from itertools import islice
from pathlib import Path
import re
import time

from . import observe
from .config import CANONICAL_HARNESSES, ConfigUsageError, normalize_harness_name, resolve_state_dir
from .drivers.runner import pid_matches_alive
from .drivers.store import SessionOverlayStore, validate_session_id
from .inbox import InboxStore
from .mail import MailStore
from .native_features import supports_use_state_db_only
from .presence import PresenceStore
from .state import key, read_json
from .tasks import SOURCE_KINDS


CAPABILITIES = {"readOnlySnapshotV1": True, "readOnlyTailV1": True}
BUS_FIELDS = ("inboxChannels", "mailScopes", "presence")
SOURCES = (*CANONICAL_HARNESSES, *BUS_FIELDS)
WARNINGS = {"unsafeEndpoint", "endpointUnavailable", "noEndpoint", "proxyUnsupported",
            "indexUnsupported", "truncated", "sourceUnavailable", "doubleLoaded",
            "invalidRecord", "incompleteCoverage", "clockJump", "invalidResponse"}
FLAGS = {"waitingOnApproval", "waitingOnUserInput"}
TURNS = {"completed", "failed", "interrupted", "inProgress", "permission_denied",
         "waitingForInput", "incomplete"}
STATES = TURNS | {"active", "idle", "systemError", "notLoaded", "starting", "running", "unknown"}


def identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[\w@+.-]{1,128}", value) and ".." not in value:
        return value
    return None


def number(value):
    if type(value) in (int, float) and -1e15 < value < 1e15:
        return value
    return None


def validate(op, args):
    fields = {"harness", "provider", "limit", "home", "binary", "stateDir", "busDir", "configFile", "appSocket"}
    if op == "snapshot.get":
        fields.update(("cursor", "previousActive"))
    elif op == "snapshot.tail":
        fields.update(("sessionId", "position", "waitSeconds"))
    else:
        raise ConfigUsageError("Unknown snapshot operation")
    if not isinstance(args, dict) or args.keys() - fields:
        raise ConfigUsageError("Invalid snapshot arguments")
    for name in fields - {"limit", "waitSeconds", "previousActive"}:
        value = args.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip()
                                  or len(value) > (32768 if name == "position" else 4096)):
            raise ConfigUsageError(f"Invalid {name}")
    result = dict(args)
    harness = normalize_harness_name(args.get("harness")) or "all"
    result["harness"] = harness
    if args.get("provider") is not None and not identifier(args["provider"]):
        raise ConfigUsageError("Invalid provider")
    tail = op == "snapshot.tail"
    limit = args.get("limit", 10 if tail else 50)
    if type(limit) is not int or not 1 <= limit <= (50 if tail else 200):
        raise ConfigUsageError("Invalid snapshot limit")
    result["limit"] = limit
    previous = args.get("previousActive", [])
    if not isinstance(previous, list) or len(previous) > limit or not all(identifier(sid) for sid in previous):
        raise ConfigUsageError("Invalid previousActive")
    if tail:
        sid = identifier(args.get("sessionId"))
        if not sid or sid == "last" or harness == "all":
            raise ConfigUsageError("Tail requires one harness and full session ID")
        validate_session_id(sid)
        wait = number(args.get("waitSeconds", 0))
        if wait is None or not 0 <= wait <= 3:
            raise ConfigUsageError("Invalid waitSeconds")
    return result


def _session(row):
    """Re-project even remote data. Never merge an untrusted row into a result."""
    harness, sid = row.get("harness"), identifier(row.get("sessionId"))
    if harness not in CANONICAL_HARNESSES or not sid:
        raise ValueError
    state = row.get("nativeStatus")
    raw_flags = row.get("activeFlags")
    flags = [flag for flag in sorted(FLAGS) if isinstance(raw_flags, list) and flag in raw_flags]
    turn = identifier(row.get("turnId"))
    status = row.get("turnStatus") if turn and row.get("turnStatus") in TURNS else None
    attention = None
    if "waitingOnApproval" in flags:
        attention = "approval"
    elif "waitingOnUserInput" in flags or status == "waitingForInput":
        attention = "needs_input"
    name_key = row.get("nameKey")
    return {
        "harness": harness, "sessionId": sid, "provider": identifier(row.get("provider")),
        "nameKey": name_key if isinstance(name_key, str) and re.fullmatch("[0-9a-f]{24}", name_key) else None,
        "nativeSessionId": identifier(row.get("nativeSessionId")),
        "nativeStatus": state if state in STATES else "unknown", "activeFlags": flags,
        "turnId": turn, "turnStatus": status, "attention": attention,
        "updatedAt": number(row.get("updatedAt")),
        "liveness": "alive" if row.get("liveness") == "alive" else "unknown",
    }


def _overlay(row, harness):
    active = row.get("activeTurnId")
    alive = any(type(row.get(pid)) is int and number(row.get(pid + "Created")) is not None
                and pid_matches_alive(row[pid], row[pid + "Created"]) for pid in ("runnerPid", "childPid"))
    return _session({
        "harness": harness, "sessionId": row["sessionId"], "nativeSessionId": row.get("nativeSessionId"),
        "nameKey": key(row["title"]) if isinstance(row.get("title"), str) else None,
        "provider": row.get("provider"), "nativeStatus": row.get("status"),
        "turnId": active or row.get("lastTurnId"), "activeFlags": row.get("activeFlags"),
        "turnStatus": "inProgress" if active else row.get("status"),
        "updatedAt": row.get("updatedAt"), "liveness": "alive" if alive else "unknown",
    })


def _native(row):
    status = row.get("threadStatus", row.get("status"))
    if not isinstance(status, dict):
        status = {"type": status if status != "idle" else None}
    return _session({
        "harness": "codex", "sessionId": row["id"], "nativeSessionId": row["id"],
        "nameKey": key(row["name"]) if isinstance(row.get("name"), str) else None,
        "nativeStatus": status.get("type"), "activeFlags": status.get("activeFlags"),
        "turnId": row.get("latestTurnId") or row.get("lastTurnId"),
        "turnStatus": row.get("turnStatus"), "provider": row.get("modelProvider"),
        "updatedAt": row.get("updatedAt"),
    })


def _bus(field, values):
    if field != "presence":
        return [value for value in values if identifier(value)]
    return [{"instanceId": identifier(row["instanceId"]), "agent": identifier(row.get("agent")),
             "node": identifier(row.get("node")), "harness": identifier(row.get("harness")),
             "status": row.get("status") if row.get("status") in ("armed", "recent", "stale") else "unknown",
             "lastSeen": number(row.get("lastSeen"))}
            for row in values if identifier(row.get("instanceId"))]


def _metadata(resolved, args, out):
    store = SessionOverlayStore(resolved["effectiveStateDir"])
    bus, node = resolved["effectiveBusDir"], resolved["effectiveNodeId"]
    for harness in CANONICAL_HARNESSES[1:]:
        if args["harness"] not in ("all", harness):
            continue
        try:
            rows = []
            for i, path in enumerate(store.harness_dir(harness).glob("*/session.json")):
                if i >= 1000:
                    out["warnings"].append("truncated")
                    break
                if (path.is_symlink() or path.parent.is_symlink() or not path.is_file()
                        or path.stat().st_size > 262144):
                    out["warnings"].append("invalidRecord")
                    continue
                row = store.read_session(harness, path.parent.name)
                if not row or row.get("sessionId") != path.parent.name:
                    out["warnings"].append("invalidRecord")
                    continue
                if not args.get("provider") or row.get("provider") == args["provider"]:
                    rows.append(_overlay(store.public_session(row), harness))
            out["sessions"].extend(rows)
        except (ValueError, TypeError, KeyError, OSError):
            out["failedSources"].append(harness)
    readers = {
        "mailScopes": MailStore(bus).list_scopes,
        "presence": PresenceStore(bus, node).list_instances,
        "inboxChannels": InboxStore(bus, bus).known_channels,
    }
    for field, read in readers.items():
        try:
            values = read()
            if len(values) > args["limit"]:
                out["warnings"].append("truncated")
            out[field] = _bus(field, values[:args["limit"]])
        except (OSError, ValueError, TypeError):
            out["failedSources"].append(field)


def _initial(state, limit):
    rows = []
    for path in islice((state / "initial").glob("*.json"), limit):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            continue
        record = read_json(path)
        if isinstance(record, dict) and identifier(record.get("threadId")):
            rows.append(record["threadId"])
    return rows


async def loaded_owners(pairs):
    """Establish ownership independently of the catalog page and provider filter."""
    owners, ambiguous = {}, set()
    for ep, conn in pairs:
        cursor = None
        seen = []
        for _ in range(3):
            try:
                page = await conn.request("thread/loaded/list", {"limit": 100, "cursor": cursor})
                ids = page["data"]
                if not isinstance(ids, list) or len(ids) > 100 or not all(identifier(sid) for sid in ids):
                    raise ValueError
                seen.extend(ids)
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            except Exception:
                raise observe.Unsupported("incompleteCoverage") from None
        else:
            raise observe.Unsupported("incompleteCoverage")
        for sid in dict.fromkeys(seen):
            if sid in owners:
                ambiguous.add(sid)
            else:
                owners[sid] = (ep, conn)
    return owners, ambiguous


async def _latest_turn(conn, sid, row):
    page = await conn.request("thread/turns/list", {
        "threadId": sid, "limit": 1, "cursor": None, "sortDirection": "desc"})
    turns = page["data"]
    if not turns:
        return
    turn, = turns
    tid, status = identifier(turn.get("id")), turn.get("status")
    if not tid or status not in TURNS:
        raise ValueError
    # A still-active thread can expose the preceding terminal turn during startup.
    if row["nativeStatus"] == "active" and status in ("completed", "failed", "interrupted"):
        return
    row.update(turnId=tid, turnStatus=status)


async def _codex(resolved, args, out):
    warnings = out["warnings"]
    provider, limit = args.get("provider"), args["limit"]
    rows, from_initial = {}, set()
    indexed = None
    async with observe.open_existing(resolved, app_socket=args.get("appSocket"), warnings=warnings) as pairs:
        try:
            owners, ambiguous = await loaded_owners(pairs)
        except observe.Unsupported:
            warnings.append("incompleteCoverage")
            if len(pairs) > 1:
                out["failedSources"].append("codex")
                return
            owners, ambiguous = {}, set()
        if ambiguous:
            warnings.append("doubleLoaded")
        for ep, conn in pairs:
            if supports_use_state_db_only(getattr(conn, "server_user_agent", None)):
                try:
                    page = await conn.request("thread/list", {
                        "useStateDbOnly": True, "archived": False, "sourceKinds": SOURCE_KINDS,
                        "modelProviders": [provider] if provider else [], "sortKey": "updated_at",
                        "limit": limit, "cursor": args.get("cursor")})
                    for row in page["data"][:limit]:
                        if (row["id"] not in ambiguous and not row.get("archived")
                                and (not provider or row.get("modelProvider") == provider)):
                            rows[row["id"]] = _native(row)
                    out["nextCursor"] = page.get("nextCursor")
                    indexed = conn
                    break
                except Exception:
                    warnings.append("endpointUnavailable")
        if indexed is None:
            warnings.append("indexUnsupported")
        loaded = {sid: conn for sid, (ep, conn) in owners.items()
                  if sid not in ambiguous and (not provider or ep.provider == provider)
                  and (not args.get("cursor") or sid in rows)}
        if indexed and not args.get("cursor"):
            initial = await observe.on_disk(_initial, resolved["effectiveStateDir"], limit + 1)
            if len(initial) > limit:
                warnings.append("truncated")
            for sid in initial:
                if sid not in rows and sid not in owners:
                    loaded[sid] = indexed
                    from_initial.add(sid)
        if len(loaded) > limit:
            warnings.append("truncated")
        for sid, conn in islice(loaded.items(), limit):
            try:
                row = (await conn.request("thread/read", {"threadId": sid, "includeTurns": False}))["thread"]
                path = row.get("path")
                if (row["id"] != sid or row.get("archived") or (sid in from_initial and not path)
                        or (path and (".." in Path(path).parts or
                                      not Path(path).is_relative_to(resolved["codexHome"] / "sessions")))
                        or (provider and row.get("modelProvider") != provider)):
                    continue
                rows[sid] = _native(row)
            except Exception:
                warnings.append("incompleteCoverage")
        previous = set(args.get("previousActive", []))
        targets = [sid for sid, row in rows.items()
                   if (sid in loaded and sid not in from_initial)
                   or (sid in previous and sid not in owners and row["nativeStatus"] == "idle")]
        targets.sort(key=lambda sid: (sid in previous, rows[sid]["nativeStatus"] == "active",
                                      rows[sid]["updatedAt"] or 0), reverse=True)
        budget = min(16, limit)
        if len(targets) > budget:
            warnings.append("incompleteCoverage")
        for sid in targets[:budget]:
            try:
                await _latest_turn(loaded.get(sid, indexed), sid, rows[sid])
            except Exception:
                warnings.append("incompleteCoverage")
    if not indexed and not rows:
        out["failedSources"].append("codex")
    out["coverage"] = ("indexed" if args.get("cursor") else "indexed+loaded") if indexed else "loaded"
    out["sessions"].extend(rows.values())


async def _collect(resolved, args):
    out = {"schemaVersion": 1, "reportedNode": resolved["effectiveNodeId"],
           "sessions": [], "failedSources": [], "warnings": [], "nextCursor": None,
           "coverage": "overlay", **{k: [] for k in BUS_FIELDS}}
    await observe.on_disk(_metadata, resolved, args, out)
    if args["harness"] in ("all", "codex"):
        try:
            async with asyncio.timeout(2.8):
                await _codex(resolved, args, out)
        except Exception:
            out["failedSources"].append("codex")
    if out["failedSources"]:
        out["warnings"].append("sourceUnavailable")
    rows = sorted(out["sessions"], key=lambda r: r["updatedAt"] or 0, reverse=True)
    if len(rows) > args["limit"] or out["nextCursor"]:
        out["warnings"].append("truncated")
    out.update(sessions=rows[:args["limit"]], partial=bool(out["warnings"]),
               warnings=sorted(set(out["warnings"])), sampledAt=time.time())
    return out


def paths(args):
    return dict(home=args.get("home"), state_dir=args.get("stateDir"),
                bus_dir=args.get("busDir"), config_path=args.get("configFile"))


async def handle_rpc(op, args, *, cancel_event=None):
    """Dispatch before Runtime construction. Only the receiving node is sampled."""
    args = validate(op, args)
    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError
    try:
        resolved = await observe.on_disk(lambda: resolve_state_dir(**paths(args), inspect_config=True))
        if op == "snapshot.get":
            return await _collect(resolved, args)
        from .snapshot_watch import tail
        return await tail(resolved, args, cancel_event=cancel_event)
    except observe.Unsupported:
        raise
    except ConfigUsageError:
        raise ConfigUsageError("Invalid observation target or position") from None
    except Exception:
        raise RuntimeError("Observation unavailable") from None


def _project(data):
    if (data.get("schemaVersion") != 1 or number(data.get("sampledAt")) is None
            or not isinstance(data.get("sessions"), list)):
        raise ValueError
    cursor = data.get("nextCursor")
    if cursor is not None and (not isinstance(cursor, str) or not re.fullmatch(r"[\w=+:.-]{1,4096}", cursor)):
        cursor = None
    rows = {}
    for record in data["sessions"][:200]:
        row = _session(record)
        rows[row["harness"], row["sessionId"]] = row
    return {
        "schemaVersion": 1, "sampledAt": data["sampledAt"], "reportedNode": identifier(data.get("reportedNode")),
        "coverage": data.get("coverage") if data.get("coverage") in ("indexed", "indexed+loaded", "loaded", "overlay") else "unknown",
        "sessions": list(rows.values()),
        "warnings": sorted(WARNINGS.intersection(data.get("warnings", []))),
        "failedSources": sorted(set(SOURCES).intersection(data.get("failedSources", []))),
        "partial": data.get("partial") is True, "nextCursor": cursor,
        **{field: _bus(field, data.get(field, [])[:200]) for field in BUS_FIELDS},
    }


class SnapshotCache:
    """Create one per filter set. Never persist these frames or observation positions."""

    def __init__(self):
        self.frames = {}
        self.success = {}
        self.source_times = {}

    def update(self, sample):
        route, refresh = sample["routeNode"], sample["refresh"]
        old = self.frames.get(route, {})
        if old.get("refresh", -1) >= refresh:
            return None
        if sample["health"] == "pending":
            self.frames[route] = dict(sample)
            return self.frames[route]
        mono = sample["receivedMono"]
        health, reason = sample["health"], sample.get("reason")
        if health == "ok":
            try:
                frame = _project(sample["result"])
            except (ValueError, AttributeError, KeyError, TypeError):
                health, reason = "offline", "invalidResponse"
        if health == "ok":
            self.success[route] = mono
            failed = frame["failedSources"]
            for field in BUS_FIELDS:
                if field in failed:
                    frame[field] = old.get(field, [])
            frame["sessions"] = [r for r in frame["sessions"] if r["harness"] not in failed] + [
                r for r in old.get("sessions", []) if r["harness"] in failed]
            for field in SOURCES:
                if field not in failed:
                    self.source_times[route, field] = mono
            t0, t1, rtt = sample["startedAt"], sample["receivedAt"], sample["rttMs"]
            offset = (frame["sampledAt"] - (t0 + t1) / 2) * 1000
            if abs((t1 - t0) * 1000 - rtt) > 100:
                frame["warnings"].append("clockJump")
                offset = None
            frame.update(clockOffsetMs=offset, clockErrorMs=rtt / 2)
            frame["partial"] |= bool(failed or frame["warnings"])
        else:
            frame = {**old, "partial": True, "warnings": [reason]}
            if route in self.success:
                health = "stale"
        frame.update(routeNode=route, refresh=refresh, health=health, reason=reason,
                     receivedAt=sample["receivedAt"], rttMs=sample["rttMs"])
        self.frames[route] = frame
        return self.view(route, mono)

    def view(self, route, now=None):
        now = time.monotonic() if now is None else now
        frame = self.frames[route]
        return {**frame, "ageSeconds": max(0, now - self.success[route]) if route in self.success else None,
                "staleSources": {field: max(0, now - self.source_times[route, field])
                                 if (route, field) in self.source_times else None
                                 for field in frame.get("failedSources", [])}}


def deduplicate_bus(frames, registry):
    """Keep L1 rows intact. Merge only L2 items with explicitly identical bus names."""
    seen, result = set(), []
    for frame in frames:
        route = frame["routeNode"]
        bus = (registry.local_bus if registry.shared_bus else None) if registry.is_local_name(route) else registry.get(route).bus
        owner = ("bus", bus) if bus else ("node", route)
        copy = dict(frame)
        for field in BUS_FIELDS:
            copy[field] = []
            for item in frame.get(field, []):
                identity = item if isinstance(item, str) else item["instanceId"]
                key = owner, field, identity
                if key not in seen:
                    copy[field].append(item)
                    seen.add(key)
        result.append(copy)
    return result
