import argparse
import asyncio
import base64
import json

import pytest

from harness_mux import history_search as search
from harness_mux.config import ConfigUsageError
from harness_mux.drivers.store import SessionOverlayStore
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.transport import RpcError


class Native:
    def __init__(self, pages, loaded=None):
        self.pages = pages
        self.loaded = loaded or {}
        self.calls = []

    async def request(self, method, params):
        self.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": list(self.loaded)}
        if method == "thread/read":
            assert not params["includeTurns"]
            return {"thread": self.loaded[params["threadId"]]}
        if isinstance(self.pages, Exception):
            raise self.pages
        return self.pages[params["cursor"]]


def thread(sid, provider="p", name="断线", updated=0):
    return dict(id=sid, modelProvider=provider, name=name, updatedAt=updated)


async def query(conn, *, op=search.SEARCH, supports=lambda c, field: field == "useStateDbOnly", **args):
    return await search.handle_rpc(op, dict(query="断线", **args), connection=conn, node_id="lab", supports=supports)


async def test_title_supplements_and_cursor():
    conn = Native({None: {"data": [thread("a", updated=2)], "nextCursor": "more"},
                   "more": {"data": [thread("b", updated=1)]}},
                  {"a": thread("a", updated=2), "new": thread("new", updated=3),
                   "hidden": thread("hidden", name="different"), "other": thread("other", "x")})
    first = await query(conn, limit=1, provider="p")
    assert [x["sessionId"] for x in first["items"]] == ["new"]
    assert first["items"][0]["coverage"] == "loadedTitle"
    assert first["nextCursor"] and first["partial"]
    second = await query(conn, limit=1, provider="p", cursor=first["nextCursor"])
    third = await query(conn, limit=1, provider="p", cursor=second["nextCursor"])
    assert [x["sessionId"] for x in second["items"] + third["items"]] == ["a", "b"]
    assert third["nextCursor"] is None
    method, args = conn.calls[0]
    assert method == "thread/list" and args["useStateDbOnly"] is True
    assert args["modelProviders"] == ["p"] and args["searchTerm"] == "断线"
    assert args["sortKey"] == "updated_at" and args["sourceKinds"]
    assert not any("turns" in method for method, _ in conn.calls)


async def test_initial_unmaterialized_paths(tmp_path):
    sessions = tmp_path / "sessions"
    rows = {"empty": dict(thread("empty"), path=str(sessions / "empty")),
            "old": dict(thread("old"), path=str(tmp_path / "archived_sessions" / "old"))}

    class WithInitial(Native):
        async def request(self, method, params):
            if method == "thread/read":
                return {"thread": rows[params["threadId"]]}
            return await super().request(method, params)

    result = await search.handle_rpc(search.SEARCH, dict(query="断线"), connection=WithInitial({None: {"data": []}}),
                                     node_id="lab", supports=lambda *_: True, initial_ids=rows, sessions_root=sessions)
    assert [r["sessionId"] for r in result["items"]] == ["empty"]


async def test_archived_and_unknown_build():
    conn = Native({None: {"data": [thread("archived"), dict(thread("active"), archived=False)]}})
    result = await query(conn, supports=lambda *_: 1)
    assert not conn.calls and not result["available"] and result["partial"]
    result = await query(conn, archived=True)
    assert [x["sessionId"] for x in result["items"]] == ["archived"]
    assert len(conn.calls) == 1 and conn.calls[0][1]["archived"] is True


async def test_text_filter_refills_without_provider_param():
    conn = Native({None: {"data": [{"thread": thread("a", "q"), "snippet": "a"}], "nextCursor": "more"},
                   "more": {"data": [{"thread": thread("b"), "snippet": "b\x1b[31m" + "x" * 1000}]}})
    result = await query(conn, scope="text", limit=1, provider="p")
    assert [x["sessionId"] for x in result["items"]] == ["b"]
    row = result["items"][0]
    assert row["turnId"] is None and len(row["snippet"]) == search.MAX_SNIPPET
    assert "\x1b" not in row["snippet"]
    assert len(conn.calls) == 2
    for method, args in conn.calls:
        assert method == "thread/search"
        assert "modelProviders" not in args


async def test_utf16_occurrence_preserves_cursor():
    snippet = "😀\x1b断线"
    item = dict(turnId="u", itemId="i", turnCursor="anchor", snippet=snippet, snippetMatchRange=dict(start=3, end=5))
    conn = Native({None: {"data": [item]}})
    result = await query(conn, op=search.OCCURRENCES, threadId="t")
    row = result["items"][0]
    assert row["turnCursor"] == "anchor" and row["turnId"] == "u"
    assert row["snippet"] == "😀 断线"
    a, b = search.utf16_range(row["snippet"], **row["snippetMatchRange"])
    assert row["snippet"][a:b] == "断线"
    assert conn.calls == [("thread/searchOccurrences", dict(threadId="t", searchTerm="断线", cursor=None, limit=20))]


@pytest.mark.parametrize("start,end", [(-1, 2), (1, 2), (0, 1), (3, 2), (0, 5), (True, 2)])
def test_invalid_utf16(start, end):
    with pytest.raises(ValueError):
        search.utf16_range("😀好", start, end)


@pytest.mark.parametrize("op,code,reason", [
    (search.SEARCH, -32601, "textUnsupported"), (search.OCCURRENCES, -32601, "locationUnknown"),
    (search.SEARCH, -32000, "nativeUnavailable"),
])
async def test_no_silent_fallback_or_leak(op, code, reason):
    conn = Native(RpcError("search", {"code": code, "message": "断线 private context"}))
    result = await query(conn, op=op, scope="text", threadId="t" if op == search.OCCURRENCES else None)
    assert not result["items"] and not result["available"] and result["warnings"] == [reason]
    assert "private" not in str(result) and "断线" not in str(result)
    assert len(conn.calls) == 1


def overlay(tmp_path, *, rotate=False):
    store = SessionOverlayStore(tmp_path, max_events_bytes=1 if rotate else 1000000)
    store.create_session("pi", session_id="s", title="title", provider="p")
    return store


def append(store, text, turn="u", kind="assistant_delta", **kwargs):
    store.append_event("pi", "s", dict(kind=kind, text=text, turnId=turn, **kwargs))


async def retained(store, term="断线", **options):
    return await search.handle_rpc(search.SEARCH, dict(harness="pi", scope="text", query=term, **options),
                                   store=store, node_id="lab")


async def test_rotated_retained_events_and_gaps(tmp_path):
    store = overlay(tmp_path, rotate=True)
    append(store, "断")
    append(store, "线")
    result = await retained(store)
    assert result["items"][0]["turnId"] == "u"
    assert result["coverage"]["assistantOnly"] and result["coverage"]["scannedBytes"] > 0
    assert result["coverage"]["coverage"] == "retainedEvents"
    store.events_path("pi", "s").with_name("events.jsonl.1").unlink()
    result = await retained(store)
    assert not result["items"] and result["partial"] and result["coverage"]["gaps"] == 1


async def test_only_visible_text_and_adjacent_deltas(tmp_path):
    store = overlay(tmp_path)
    append(store, "断")
    append(store, "线", turn="other")
    append(store, "断")
    for kind in ("tool_event", "system_event", "stderr", "thinking", "env"):
        append(store, "断线", kind=kind)
    append(store, "线")
    append(store, "断线", hidden=True)
    append(store, "断线", visibility="private")
    assert not (await retained(store))["items"]
    append(store, "断线", kind="user_message", env="SECRET", arguments="SECRET")
    result = await retained(store)
    assert result["items"] and not result["coverage"]["assistantOnly"]
    assert "SECRET" not in json.dumps(result)


async def test_retained_cursor_cross_page_no_context(tmp_path, monkeypatch):
    store = overlay(tmp_path)
    for i in range(63):
        append(store, "private")
    append(store, "断")
    append(store, "线")
    monkeypatch.setattr(search, "MAX_PAGES", 1)
    first = await retained(store)
    token = first["nextCursor"]
    assert first["partial"] and first["coverage"]["truncated"]
    raw = base64.urlsafe_b64decode(token).decode()
    assert "private" not in raw and "断" not in raw
    second = await retained(store, cursor=token)
    assert second["items"] and not second["nextCursor"]
    with pytest.raises(ConfigUsageError):
        await retained(store, term="other", cursor=token)


async def test_retained_titles_and_byte_budget(tmp_path, monkeypatch):
    store = overlay(tmp_path)
    result = await search.handle_rpc(search.SEARCH, dict(query="TiT", harness="all"), store=store, node_id="lab")
    assert result["items"][0]["title"] == "title" and result["partial"]
    append(store, "断线")
    monkeypatch.setattr(search, "MAX_BYTES", 10)
    result = await retained(store)
    assert not result["items"] and "overlayTruncated" in result["warnings"]


@pytest.mark.parametrize("bad", [{"limit": True}, {"limit": 0}, {"query": " "}, {"archived": 1}, {"scope": "mail"},
                                 {"cursor": "invalid"}, {"timeout": float("nan")}, {"timeout": -1},
                                 {"timeout": float("inf")}, {"threadId": "t"}, {"send": True}])
async def test_rpc_validation(bad):
    with pytest.raises(ConfigUsageError):
        await search.handle_rpc(search.SEARCH, {"query": "q", **bad}, node_id="lab")


def cli(*argv):
    parser = argparse.ArgumentParser()
    search.add_parser(parser.add_subparsers())
    return parser.parse_args(["search", "断线", *argv])


async def test_multinode_order_aliases_and_old_peer(tmp_path):
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False,
                            nodes={n: NodeSpec(n) for n in ("fast", "slow", "old", "offline")})
    calls, frames = [], []
    released = asyncio.Event()

    class Remote:
        def __init__(self, spec):
            self.name = spec.name

        async def call(self, op, args, **kwargs):
            calls.append((self.name, op))
            if self.name == "offline":
                raise OSError("private")
            if op == "ping":
                caps = {"historySearchV1": self.name != "old"}
                return {"node": "reported", "capabilities": caps}
            if self.name == "slow":
                await asyncio.wait_for(released.wait(), 1)
            return dict(reportedNode="reported", routeNode="wrong", partial=False, warnings=[], available=True,
                        coverage={}, items=[dict(routeNode="wrong", sessionId="same", updatedAt=1)], nextCursor="more")

    def emit(frame):
        frames.append(frame["routeNode"])
        if frame["routeNode"] == "fast":
            released.set()

    result = await search.run(cli(), node_arg="all", registry=registry, transport=Remote, on_result=emit,
                              connection=Native({None: {"data": []}}), supports=lambda *_: True)
    assert frames.index("fast") < frames.index("slow")
    assert ("old", search.SEARCH) not in calls
    assert {row["routeNode"] for row in result["items"]} == {"fast", "slow"}
    assert all(row["reportedNode"] == "reported" for row in result["items"])
    assert result["nextCursorByNode"] == {"fast": "more", "slow": "more"}
    assert result["partial"] and "private" not in str(result)


async def test_cli_defaults_and_all_unavailable(monkeypatch):
    monkeypatch.setenv("HMUX_SCOPE", "mail")
    assert cli().scope == "title"
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={})
    result = await search.run(cli(), registry=registry)
    assert result["status"] == "incomplete"
    with pytest.raises(ConfigUsageError):
        await search.run(cli("--cursor", "token"), node_arg="all", registry=registry)


async def test_no_overlay_continuation_into_different_session(tmp_path):
    store = overlay(tmp_path)
    store.create_session("pi", session_id="s2", title="title 2", provider="p")
    args = dict(query="title", scope="title", harness="pi", limit=1)
    first = await search.handle_rpc(search.SEARCH, args, store=store, node_id="lab")
    store.create_session("pi", session_id="s3", title="title 3", provider="p")
    second = await search.handle_rpc(search.SEARCH, dict(args, cursor=first["nextCursor"]), store=store, node_id="lab")
    assert second["warnings"] == ["overlayOrderChanged"] and not second["items"]


async def test_native_page_budget_continuation(monkeypatch):
    conn = Native({None: {"data": [], "nextCursor": "b"}, "b": {"data": [thread("b", name="断线")]}})
    monkeypatch.setattr(search, "MAX_PAGES", 1)
    first = await query(conn, archived=True)
    assert first["partial"] and "nativeTruncated" in first["warnings"]
    second = await query(conn, archived=True, cursor=first["nextCursor"])
    assert [row["sessionId"] for row in second["items"]] == ["b"]


async def test_cancel_before_read():
    cancel = asyncio.Event()
    cancel.set()
    conn = Native({})
    with pytest.raises(asyncio.CancelledError):
        await search.handle_rpc(search.SEARCH, {"query": "q", "scope": "text"}, node_id="lab",
                                connection=conn, cancel_event=cancel)
    assert not conn.calls


async def test_casefold_does_not_lowercase_results(tmp_path):
    store = overlay(tmp_path)
    append(store, "Straße EXAMPLE", kind="assistant_message")
    result = await retained(store, "STRASSE")
    assert result["items"][0]["snippet"] == "Straße EXAMPLE"


@pytest.mark.parametrize("extra,reason", [([], "textUnsupported"), (["--thread", "t"], "locationUnknown")])
async def test_missing_remote_experimental_feature(extra, reason):
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={"lab": NodeSpec("lab")})
    calls = []

    class Old:
        def __init__(self, spec):
            pass

        async def call(self, op, args, **kwargs):
            calls.append(op)
            return {"node": "other", "capabilities": {"historySearchV1": True, "codexTextSearchV1": 1}}

    with pytest.raises(ConfigUsageError, match=reason):
        await search.run(cli("--scope", "text", *extra), node_arg="lab", registry=registry, transport=Old)
    assert calls == ["ping"]


@pytest.mark.parametrize("live", [{"archived": True}, {"path": "/home/archived_sessions/a"}, {"name": "renamed"}])
async def test_live_exclusion_survives_stale_index_pages(live):
    conn = Native({None: {"data": [thread("a")], "nextCursor": "more"},
                   "more": {"data": [thread("a")], "nextCursor": "last"},
                   "last": {"data": [thread("b")]}}, {"a": dict(thread("a"), **live)})
    first = await query(conn, limit=1)
    assert first["items"] == [] and first["nextCursor"]
    second = await query(conn, limit=1, cursor=first["nextCursor"])
    assert [row["sessionId"] for row in second["items"]] == ["b"]
    assert second["nextCursor"] is None


async def test_archived_full_page_has_no_overlay_continuation(tmp_path):
    conn = Native({None: {"data": [thread("a")], "nextCursor": "more"},
                   "more": {"data": [thread("b")]}})
    args = dict(query="断线", harness="all", limit=1, archived=True)
    local = dict(connection=conn, store=overlay(tmp_path), node_id="lab", supports=lambda *_: True)
    first = await search.handle_rpc(search.SEARCH, args, **local)
    assert first["nextCursor"]
    second = await search.handle_rpc(search.SEARCH, dict(args, cursor=first["nextCursor"]), **local)
    assert second["available"] and second["items"][0]["sessionId"] == "b"
    assert "overlayArchiveUnsupported" in second["warnings"] and second["nextCursor"] is None


async def test_title_page_budget_defers_live_supplement():
    pages = {str(i) if i else None: {"data": [], "nextCursor": str(i + 1)} for i in range(32)}
    pages["32"] = {"data": []}
    conn = Native(pages, {"live": thread("live")})
    first = await query(conn)
    assert first["nextCursor"] and not first["items"] and len(conn.calls) == 32
    second = await query(conn, cursor=first["nextCursor"])
    assert [(r["sessionId"], r["coverage"]) for r in second["items"]] == [("live", "loadedTitle")]
    assert second["nextCursor"] is None


async def test_text_page_budget_returns_usable_cursor():
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={})
    pages = {str(i) if i else None: {"data": [{"thread": thread(str(i), "other"), "snippet": "x"}],
                                     "nextCursor": str(i + 1)} for i in range(32)}
    pages["32"] = {"data": [{"thread": thread("match"), "snippet": "断线"}]}
    conn = Native(pages)
    flags = ["--scope", "text", "--provider", "p"]
    first = await search.run(cli(*flags), registry=registry, connection=conn)
    assert first["status"] == "completed" and first["partial"] and not first["items"]
    assert len(conn.calls) == 32 and first["coverageByNode"]["here"]["truncated"]
    args = cli(*flags, "--cursor", first["nextCursorByNode"]["here"])
    second = await search.run(args, registry=registry, connection=conn)
    assert second["items"][0]["sessionId"] == "match" and not second["nextCursorByNode"]


async def test_page_budget_requires_valid_continuation(monkeypatch):
    monkeypatch.setattr(search, "MAX_PAGES", 1)
    conn = Native({None: {"data": [], "nextCursor": "x" * search.MAX_CURSOR}})
    result = await query(conn, scope="text")
    assert not result["available"] and result["nextCursor"] is None
    assert "cursorUnavailable" in result["warnings"]
