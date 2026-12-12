"""Bounded discovery over existing Codex endpoints and retained overlay events."""
from __future__ import annotations

import asyncio
import base64
from contextlib import AsyncExitStack
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import time

from . import native_features, observe, snapshot
from .config import ConfigUsageError, normalize_harness_name, resolve_state_dir
from .drivers.store import SessionOverlayStore
from .nodes import NodeRegistry
from .rpc import SshTransport
from .tasks import SOURCE_KINDS
from .transport import RpcError, TransportError

MAX_PAGES = 32
MAX_BYTES = 4 << 20
MAX_SNIPPET = 256
MAX_CURSOR = 32768
SEARCH = "history.search"
OCCURRENCES = "history.occurrences"


def add_parser(commands):
    parser = commands.add_parser("search")
    parser.add_argument("query")
    parser.add_argument("--scope", choices=["title", "text"], default="title")
    parser.add_argument("--harness", default="codex")
    parser.add_argument("--provider")
    parser.add_argument("--archived", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--cursor")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--thread", help="Locate occurrences in one Codex thread with --scope text")
    target.add_argument("--occurrences", metavar="THREAD", help="Find text occurrences in one Codex thread")
    parser.add_argument("--timeout", type=float, default=10)


def _string(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def _options(op, args):
    if op not in (SEARCH, OCCURRENCES) or not isinstance(args, dict):
        raise ConfigUsageError("Invalid history operation")
    allowed = {"query", "scope", "harness", "provider", "archived", "limit", "cursor", "timeout",
               "threadId", "home", "stateDir", "busDir", "configFile", "appSocket", "binary"}
    if args.keys() - allowed:
        raise ConfigUsageError("Unsupported search arguments")
    query, scope = args.get("query"), args.get("scope", "text" if op == OCCURRENCES else "title")
    if not _string(query) or len(query) > MAX_SNIPPET or scope not in ("title", "text"):
        raise ConfigUsageError("Use a printable search term of 1–256 characters and title or text scope")
    harness = args.get("harness", "codex")
    if not _string(harness):
        raise ConfigUsageError("Invalid search harness")
    harness = normalize_harness_name(harness)
    limit, timeout = args.get("limit", 20), args.get("timeout", 10)
    if (type(limit) is not int or not 1 <= limit <= 100 or type(timeout) not in (int, float)
            or not 0 < timeout <= 120 or not math.isfinite(timeout)):
        raise ConfigUsageError("Expected --limit 1–100 and --timeout in (0, 120]")
    archived, provider, thread = args.get("archived", False), args.get("provider"), args.get("threadId")
    if type(archived) is not bool or (provider is not None and not _string(provider)):
        raise ConfigUsageError("Invalid search filter")
    if op == OCCURRENCES:
        if harness != "codex" or scope != "text" or not _string(thread) or archived or provider:
            raise ConfigUsageError("Occurrences require one Codex thread and text scope without catalog filters")
    elif thread is not None:
        raise ConfigUsageError("Use history.occurrences for a specific thread")
    cursor = args.get("cursor")
    if cursor is not None and (not _string(cursor) or len(cursor) > MAX_CURSOR):
        raise ConfigUsageError("Invalid search cursor")
    return dict(query=query, scope=scope, harness=harness, provider=provider, archived=archived,
                threadId=thread, limit=limit, timeout=timeout, cursor=cursor)


def _bytes(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _hash(value):
    return hashlib.sha256(_bytes(value)).hexdigest()[:32]


def _resume(token, binding):
    if token is None:
        return {}
    try:
        obj = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if obj.pop("binding") != binding or obj.keys() - {
            "native", "done", "seen", "loaded", "index", "seq", "overlap", "adjacent", "user", "session",
        }:
            raise ValueError
        for key in ("index", "seq", "overlap"):
            if type(obj.get(key, 0)) is not int or obj.get(key, 0) < 0:
                raise ValueError
        for key in ("done", "loaded", "user"):
            if type(obj.get(key, False)) is not bool:
                raise ValueError
        for key in ("native", "adjacent", "session"):
            if key in obj and not _string(obj[key]):
                raise ValueError
        if not isinstance(obj.get("seen", []), list) or not all(_string(x) for x in obj.get("seen", [])):
            raise ValueError
        return obj
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise ConfigUsageError("Invalid cursor or changed search filters") from None


def _clean(text):
    return "".join(c if c.isprintable() else " " for c in text[:MAX_SNIPPET])


def utf16_range(text, start, end):
    """Convert a half-open UTF-16 range, rejecting offsets inside surrogate pairs."""
    raw = text.encode("utf-16-le")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(raw) // 2:
        raise ValueError("Invalid UTF-16 offsets")
    return tuple(len(raw[:2 * offset].decode("utf-16-le")) for offset in (start, end))


def _occurrence(item):
    text, offsets = item["snippet"], item["snippetMatchRange"]
    start, end = utf16_range(text, offsets["start"], offsets["end"])
    if end - start > MAX_SNIPPET or not all(_string(item.get(k)) for k in ("turnId", "itemId", "turnCursor")):
        raise ValueError("Invalid occurrence")
    offset = max(0, end - MAX_SNIPPET, start - 80)
    snippet = _clean(text[offset:])
    # Cropping and control removal can change the original UTF-16 offsets.
    positions = [len(snippet[:idx - offset].encode("utf-16-le")) // 2 for idx in (start, end)]
    return dict(turnId=item["turnId"], itemId=item["itemId"], turnCursor=item["turnCursor"],
                snippet=snippet, snippetMatchRange=dict(zip(("start", "end"), positions)))


class _Limit(Exception):
    pass


@dataclass
class _Budget:
    deadline: float
    cancel: object = None
    pages: int = 0
    size: int = 0

    def check(self):
        if self.cancel and self.cancel.is_set():
            raise asyncio.CancelledError
        if self.pages >= MAX_PAGES or self.size >= MAX_BYTES or time.monotonic() >= self.deadline:
            raise _Limit

    def charge(self, obj):
        size = len(_bytes(obj))
        if self.size + size > MAX_BYTES or time.monotonic() >= self.deadline:
            raise _Limit
        self.size += size

    async def call(self, conn, method, params):
        self.check()
        self.pages += 1
        async with asyncio.timeout(self.deadline - time.monotonic()):
            data = await conn.request(method, params)
        self.charge(data)
        return data


def _row(harness, sid, provider, updated, kind, coverage, **fields):
    if (not _string(sid) or type(updated) not in (int, float) or not math.isfinite(updated)
            or (provider is not None and not _string(provider))):
        raise ValueError("Invalid session metadata")
    return dict(harness=harness, sessionId=sid, provider=provider, updatedAt=updated,
                matchKind=kind, coverage=coverage, **fields)


def _codex_row(row, opts, coverage, snippet=None):
    provider = row.get("modelProvider")
    if opts["provider"] and provider != opts["provider"]:
        return
    if row.get("archived", opts["archived"]) is not opts["archived"]:
        return
    name = row.get("name") or ""
    if opts["scope"] == "title" and opts["query"].casefold() not in name.casefold():
        return
    hit = _row("codex", row["id"], provider, row.get("updatedAt", 0), opts["scope"], coverage,
               title=_clean(name))
    if snippet is not None:
        hit.update(snippet=_clean(snippet), turnId=None)
    return hit


async def _supplement(connections, initial_ids, sessions_root, opts, budget, hits, seen, warnings):
    async def read(conn, sid, initial):
        response = await budget.call(conn, "thread/read", {"threadId": sid, "includeTurns": False})
        row = response["thread"]
        path = row.get("path")
        if row["id"] != sid:
            return
        hit = _codex_row(row, opts, "initialTitle" if initial else "loadedTitle")
        if not hit or (path and "archived_sessions" in Path(path).parts):
            # A stale index entry may also appear on a later page.
            hits.pop(sid, None)
            seen.add(_hash(sid))
            return
        if initial and (not path or not sessions_root):
            return
        if path and sessions_root and (".." in Path(path).parts or not Path(path).is_relative_to(sessions_root)):
            return
        hits[sid] = hit

    for conn in connections:
        cursor = None
        try:
            while True:
                page = await budget.call(conn, "thread/loaded/list", {"cursor": cursor, "limit": 50})
                for sid in page["data"]:
                    try:
                        await read(conn, sid, False)
                    except (RpcError, TransportError, OSError):
                        warnings.add("loadedIncomplete")
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except (RpcError, TransportError, OSError):
            warnings.add("loadedIncomplete")
    for sid in initial_ids:
        budget.check()
        if sid not in hits:
            try:
                await read(connections[0], sid, True)
            except (RpcError, TransportError, OSError):
                warnings.add("initialIncomplete")


async def _native(conn, supports, opts, state, budget, warnings, *, extra_connections, initial_ids, sessions_root):
    title, thread = opts["scope"] == "title", opts["threadId"]
    if title and not (native_features.supports_use_state_db_only(getattr(conn, "server_user_agent", None))
                      if supports is None else supports(conn, "useStateDbOnly") is True):
        raise ConfigUsageError("indexedTitleUnsupported")
    method = "thread/searchOccurrences" if thread else "thread/list" if title else "thread/search"
    params = dict(searchTerm=opts["query"])
    if thread:
        params.update(threadId=thread)
    else:
        params.update(sourceKinds=SOURCE_KINDS, archived=opts["archived"])
        if title:
            params.update(modelProviders=[opts["provider"]] if opts["provider"] else [],
                          sortKey="updated_at", useStateDbOnly=True)
    hits, seen = {}, set(state.get("seen", []))
    start = cursor = state.get("native")
    exhausted = False
    supplemented = False
    page_limited = False
    try:
        while len(hits) < opts["limit"] and budget.pages < MAX_PAGES:
            page = await budget.call(conn, method, dict(params, cursor=cursor, limit=opts["limit"] - len(hits)))
            if not isinstance(page["data"], list) or len(page["data"]) > opts["limit"] - len(hits):
                raise ValueError
            for i, item in enumerate(page["data"]):
                if thread:
                    hit = _row("codex", thread, None, 0, "occurrence", "occurrences", **_occurrence(item))
                    hits[cursor, i] = hit
                else:
                    hit = (_codex_row(item, opts, "indexedTitle") if title else
                           _codex_row(item["thread"], opts, "nativeText", item["snippet"]))
                    if hit and _hash(hit["sessionId"]) not in seen:
                        hits[hit["sessionId"]] = hit
            nxt = page.get("nextCursor")
            if nxt is None:
                exhausted = True
                break
            if not _string(nxt) or nxt == cursor:
                raise ValueError
            cursor = nxt
        if not exhausted and len(hits) < opts["limit"]:
            # All pages were read successfully, but filtering left room for more.
            page_limited = True
            warnings.add("nativeTruncated")
        elif title and not opts["archived"] and not state.get("loaded"):
            await _supplement([conn, *extra_connections], initial_ids, sessions_root, opts, budget, hits, seen, warnings)
            supplemented = True
    except (_Limit, TimeoutError):
        warnings.add("nativeTruncated")
    rows = [row for row in hits.values() if _hash(row["sessionId"]) not in seen]
    if not thread:
        rows.sort(key=lambda row: -row["updatedAt"])
    overflow = len(rows) > opts["limit"]
    rows = rows[:opts["limit"]]
    if overflow:
        # Replay the same native position for displaced rows. Keep only ID hashes.
        cursor = start
    elif supplemented:
        state["loaded"] = True
    if title:
        seen.update(_hash(row["sessionId"]) for row in rows if overflow or row["coverage"] != "indexedTitle")
        state["seen"] = sorted(seen)
    if cursor:
        state["native"] = cursor
    state["done"] = exhausted and not overflow
    return rows, page_limited


def _event_hit(event, opts, state):
    kind, text = event.get("kind"), event.get("text")
    adjacent = state.pop("adjacent", None)
    overlap = state.pop("overlap", 0)
    if (kind not in ("user_message", "assistant_message", "assistant_delta")
            or not isinstance(text, str) or event.get("hidden") or event.get("visible", True) is not True
            or event.get("visibility", "public") != "public"):
        return
    if kind == "user_message":
        state["user"] = True
    query = opts["query"].casefold()
    turn = event.get("turnId")
    if kind == "assistant_delta" and _string(turn):
        key = _hash([turn, event.get("itemId")])
        if adjacent == key:
            text = query[:overlap] + text
        state["adjacent"] = key
    folded = text.casefold()
    pos = folded.find(query)
    if pos >= 0:
        # A Unicode case fold can expand one character into several.
        if len(folded) != len(text):
            units = 0
            for index, char in enumerate(text):
                units += len(char.casefold())
                if units > pos:
                    pos = index
                    break
        start = max(0, pos - max(0, min(80, MAX_SNIPPET - len(query))))
        return dict(snippet=_clean(text[start:]), turnId=turn if _string(turn) else None,
                    itemId=event.get("itemId") if _string(event.get("itemId")) else None)
    if state.get("adjacent"):
        # Only the length of a matching prefix goes in a continuation token.
        state["overlap"] = next((n for n in range(len(query) - 1, 0, -1) if folded.endswith(query[:n])), 0)


def _overlay(store, opts, state, budget, warnings, info, hits):
    title = opts["scope"] == "title"
    budget.check()
    rows = store.list_sessions(opts["harness"], provider=opts["provider"])
    info["coverage"] = "retainedTitles" if title else "retainedEvents"
    if "session" in state:
        index = state["index"]
        if index >= len(rows) or _hash([rows[index]["harness"], rows[index]["sessionId"]]) != state["session"]:
            warnings.add("overlayOrderChanged")
            return False
    for i in range(state.get("index", 0), len(rows)):
        budget.check()
        row = rows[i]
        harness, sid = row["harness"], row["sessionId"]
        state.update(index=i, session=_hash([harness, sid]))
        name = row.get("title") or ""
        hit = None
        if title:
            budget.charge(name)
            if opts["query"].casefold() in name.casefold():
                hit = {}
        else:
            seek = {}
            while True:
                budget.check()
                events, high, _, gaps, segment, offset, generation = store.read_events_incremental(
                    harness, sid, after_seq=state.get("seq", 0), max_events=64, **seek)
                seek = dict(start_segment=segment, start_offset=offset, start_generation=generation)
                budget.pages += 1
                if gaps:
                    info["gaps"] += len(gaps)
                    warnings.add("eventGaps")
                for event in events:
                    budget.charge(event)
                    if event["seq"] != state.get("seq", 0) + 1:
                        state.pop("adjacent", None)
                    state["seq"] = event["seq"]
                    hit = _event_hit(event, opts, state)
                    if hit:
                        break
                if hit or not events or state.get("seq", 0) >= high:
                    break
            if not state.get("user"):
                info["assistantOnly"] = True
        if hit is not None:
            hits.append(_row(harness, sid, row.get("provider"), row.get("updatedAt", 0),
                             opts["scope"], info["coverage"], title=_clean(name), **hit))
        for key in ("seq", "overlap", "adjacent", "user"):
            state.pop(key, None)
        state["index"] = i + 1
        state.pop("session", None)
        if i + 1 < len(rows):
            following = rows[i + 1]
            state["session"] = _hash([following["harness"], following["sessionId"]])
        if len(hits) == opts["limit"]:
            break
    return state.get("index", 0) < len(rows)


async def handle_rpc(op, args, *, connection=None, supports=None, extra_connections=(), initial_ids=(),
                     sessions_root=None, store=None, node_id=None, cancel_event=None):
    """Open existing endpoints only. Injected connections are already scoped to node_id."""
    opts = _options(op, args)
    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError
    deadline = time.monotonic() + opts["timeout"]
    discover = node_id is None and connection is None and opts["harness"] in ("codex", "all")
    if node_id is None or (store is None and opts["harness"] != "codex"):
        cfg = await observe.on_disk(lambda: resolve_state_dir(**snapshot.paths(args), inspect_config=True))
        node_id = node_id or cfg["effectiveNodeId"]
        store = store or SessionOverlayStore(cfg["effectiveStateDir"])
    binding = _hash([node_id, op, {k: v for k, v in opts.items() if k not in ("cursor", "timeout")}])
    state = _resume(opts["cursor"], binding)
    warnings = set()
    hits, info = [], {}
    more = False
    available = False
    page_limited = False
    native = opts["harness"] in ("codex", "all")
    overlay = opts["harness"] != "codex"
    if native and not state.get("done"):
        budget = _Budget(deadline, cancel_event)
        coverage = "occurrences" if opts["threadId"] else "indexedTitle" if opts["scope"] == "title" else "nativeText"
        try:
            async with AsyncExitStack() as stack:
                if discover:
                    notes = []
                    pairs = await stack.enter_async_context(observe.open_existing(
                        cfg, app_socket=args.get("appSocket"), warnings=notes))
                    warnings.update(notes)
                    conns = [conn for _, conn in pairs]
                    if opts["scope"] == "title":
                        conns.sort(key=lambda conn: not native_features.supports_use_state_db_only(
                            getattr(conn, "server_user_agent", None)))
                        if conns and not opts["archived"] and not state.get("loaded"):
                            initial_ids = await observe.on_disk(snapshot._initial, cfg["effectiveStateDir"], MAX_PAGES + 1)
                            if len(initial_ids) > MAX_PAGES:
                                warnings.add("initialIncomplete")
                            sessions_root = cfg["codexHome"] / "sessions"
                    if conns:
                        connection, *extra_connections = conns
                if connection is None:
                    raise ConfigUsageError("endpointUnavailable")
                hits, page_limited = await _native(
                    connection, supports, opts, state, budget, warnings, extra_connections=extra_connections,
                    initial_ids=initial_ids, sessions_root=sessions_root)
            more = not state.get("done")
            available = bool(hits) or "nativeTruncated" not in warnings
            info["codex"] = coverage
        except ConfigUsageError:
            warnings.add("endpointUnavailable" if connection is None else "indexedTitleUnsupported")
        except RpcError as exc:
            if exc.error.get("code") == -32601:
                warnings.add({"nativeText": "textUnsupported", "occurrences": "locationUnknown",
                              "indexedTitle": "indexedTitleUnsupported"}[coverage])
            else:
                warnings.add("nativeUnavailable")
        except Exception:
            warnings.add("nativeUnavailable")
        info["nativeBytes"] = budget.size
    if overlay:
        if opts["archived"]:
            warnings.add("overlayArchiveUnsupported")
        elif len(hits) == opts["limit"]:
            more = True
        else:
            budget = _Budget(deadline, cancel_event)
            info.update(gaps=0, assistantOnly=False)
            try:
                more = await observe.on_disk(_overlay, store, opts, state, budget, warnings, info, hits) or more
                available = True
            except _Limit:
                warnings.add("overlayTruncated")
                more = True
                available = True
            except Exception:
                warnings.add("overlayUnavailable")
            info["scannedBytes"] = budget.size
    token = None
    if more:
        token = base64.urlsafe_b64encode(_bytes(dict(state, binding=binding))).decode()
        if len(token) > MAX_CURSOR or token == opts["cursor"]:
            warnings.add("cursorUnavailable")
            token = None
        elif page_limited:
            available = True
    for row in hits:
        row.update(reportedNode=node_id, routeNode=node_id)
    info["truncated"] = bool(more or {"nativeTruncated", "overlayTruncated"} & warnings)
    return dict(reportedNode=node_id, items=sorted(hits, key=lambda r: -r["updatedAt"]), coverage=info,
                partial=bool(warnings or more), warnings=sorted(warnings), nextCursor=token, available=available)


async def run(args, *, node_arg=None, registry=None, transport=None, on_result=None, **local):
    """Emit completed node frames through on_result, preserving local routing aliases."""
    thread = args.occurrences if args.occurrences is not None else args.thread
    op = OCCURRENCES if thread is not None else SEARCH
    scope = "text" if args.occurrences is not None else args.scope
    opts = _options(op, dict(query=args.query, scope=scope, harness=args.harness, limit=args.limit,
                             timeout=args.timeout, archived=args.archived, threadId=thread,
                             cursor=args.cursor, provider=args.provider))
    node_arg = node_arg or getattr(args, "node", None)
    if node_arg == "all" and (opts["cursor"] is not None or op == OCCURRENCES):
        raise ConfigUsageError("Select one node for cursors or occurrences")
    paths = {k: getattr(args, k, None) for k in ("home", "state_dir", "bus_dir")}
    paths["config_path"] = getattr(args, "config_file", None)
    registry = registry or NodeRegistry.load(**paths)
    targets = [None, *registry.list_nodes()] if node_arg == "all" else [registry.resolve_layer1(node_arg)]

    async def query(spec):
        route = spec.name if spec else registry.local_node_id
        reported = None
        reason = "unsupported"
        try:
            async with asyncio.timeout(opts["timeout"]):
                if spec is None:
                    wire = dict(opts, home=paths["home"], stateDir=paths["state_dir"],
                                busDir=paths["bus_dir"], configFile=paths["config_path"],
                                appSocket=getattr(args, "app_socket", None))
                    result = await handle_rpc(op, wire, node_id=route if local else None, **local)
                    reported = result["reportedNode"]
                else:
                    client = (transport or SshTransport)(spec)

                    async def call(method, params):
                        if transport is not None:
                            return await client.call(method, params, timeout=opts["timeout"])
                        envelope = client._build_envelope(method, params, origin_node=registry.local_node_id,
                                                          external=getattr(args, "external", False))
                        return await observe._exchange(spec, envelope)

                    ping = await call("ping", {})
                    reported = ping.get("node")
                    caps = ping.get("capabilities")
                    if (ping.get("protoVersion", 1) != 1 or not _string(reported) or not isinstance(caps, dict)
                            or caps.get("historySearchV1") is not True):
                        raise ConfigUsageError("Target lacks historySearchV1")
                    if op == OCCURRENCES and caps.get("codexSearchOccurrencesV1") is not True:
                        reason = "locationUnknown"
                        raise ConfigUsageError(reason)
                    if (op == SEARCH and opts["scope"] == "text" and opts["harness"] in ("all", "codex")
                            and caps.get("codexTextSearchV1") is not True):
                        reason = "textUnsupported"
                        raise ConfigUsageError(reason)
                    result = await call(op, opts)
                    if result.get("reportedNode") != reported:
                        raise ValueError
                rows = []
                for item in result["items"][:opts["limit"]]:
                    row = {key: item[key] for key in (
                        "harness", "sessionId", "provider", "updatedAt", "title", "matchKind", "coverage",
                        "turnId", "itemId", "turnCursor", "snippet", "snippetMatchRange") if key in item}
                    if spec is not None and op == OCCURRENCES:
                        if row["sessionId"] != thread:
                            raise ValueError
                        row.update(_occurrence(item))
                    for key in ("title", "snippet"):
                        if key in row:
                            row[key] = _clean(row[key])
                    if type(row["updatedAt"]) not in (int, float) or not math.isfinite(row["updatedAt"]):
                        raise ValueError
                    rows.append(dict(row, routeNode=route, reportedNode=reported))
                return dict(items=rows, routeNode=route, reportedNode=reported, coverage=result["coverage"],
                            nextCursor=result["nextCursor"], warnings=result["warnings"],
                            available=result["available"] is True, partial=result["partial"] is True)
        except ConfigUsageError:
            if node_arg != "all":
                raise
        except Exception:
            reason = "unavailable"
        return dict(routeNode=route, reportedNode=reported, items=[], partial=True, warnings=[reason],
                    nextCursor=None, available=False, coverage={})

    if node_arg == "all":
        routes = {spec.name if spec else registry.local_node_id: spec for spec in targets}
        frames = []
        async for sample in observe.iter_node_results(routes, lambda route: query(routes[route]),
                                                      timeout=opts["timeout"]):
            if sample["health"] == "pending":
                continue
            frame = sample.get("result") or dict(routeNode=sample["routeNode"], reportedNode=None, items=[],
                                                 partial=True, warnings=[sample["reason"]], available=False,
                                                 nextCursor=None, coverage={})
            frames.append(frame)
            if on_result:
                on_result(frame)
    else:
        frames = [await query(targets[0])]
        if on_result:
            on_result(frames[0])
    rows = sorted((row for frame in frames for row in frame["items"]), key=lambda row: -row["updatedAt"])
    return dict(items=rows, status="completed" if any(f["available"] for f in frames) else "incomplete",
                partial=any(f["partial"] for f in frames),
                warnings={f["routeNode"]: f["warnings"] for f in frames if f["warnings"]},
                coverageByNode={f["routeNode"]: f["coverage"] for f in frames},
                nextCursorByNode={f["routeNode"]: f["nextCursor"] for f in frames if f["nextCursor"]})
