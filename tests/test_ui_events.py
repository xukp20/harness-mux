import argparse
import asyncio
from contextlib import nullcontext
import json
import sys

import pytest

from harness_mux import observe, snapshot, ui
from harness_mux.config import ConfigUsageError
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.snapshot_events import EventStream, diff
from harness_mux.snapshot_watch import clean


def frame(refresh, state, **patch):
    row = {"sessionId": "long-session-SECRET", "harness": "pi", "turnId": "turn-SECRET",
           "turnStatus": state, "title": "SECRET", "error": "/tmp/file", "text": "SECRET",
           "env": {"KEY": "SECRET"}, **patch}
    return {"refresh": refresh, "receivedAt": 100 + refresh, "sampledAt": 100 + refresh,
            "health": "ok", "routeNode": "lab", "sessions": [row]}


@pytest.mark.parametrize("state,fields,kind", [
    ("completed", {}, "completed"), ("failed", {}, "failed"),
    ("inProgress", {"attention": "approval"}, "approval"),
    ("inProgress", {"attention": "needs_input"}, "needs_input"),
    ("completed", {"turnId": None}, None), ("idle", {}, None),
])
def test_transition_allowlist(state, fields, kind):
    old, new = frame(1, "inProgress"), frame(2, state, **fields)
    assert not diff(None, new) and not diff(new, new)
    events = diff(old, new)
    if not kind:
        assert not events
        return
    event, = events
    assert set(event) == {"v", "eventId", "node", "harness", "shortId", "kind", "observedAt", "locatorHint"}
    assert event["kind"] == kind and event["locatorHint"] == "hmux ui"
    assert "SECRET" not in json.dumps(event) and "/tmp" not in json.dumps(event)


def test_reconnect_gap_rebaseline_and_new_source():
    current = frame(2, "completed")
    assert not diff({"routeNode": "lab", "health": "offline"}, current)
    assert not diff(dict(frame(1, "inProgress"), sessions=[]), current)
    for old in (dict(frame(1, "inProgress"), health="stale"),
                dict(frame(1, "inProgress"), failedSources=["pi"])):
        assert [e["kind"] for e in diff(old, current)] == ["gap"]
    assert not diff(frame(1, "inProgress"), dict(current, failedSources=["pi"]))


async def test_cooldown_and_bounded_coalescing():
    now = [0]
    stream = EventStream(clock=lambda: now[0], capacity=1)
    stream.feed(frame(1, "inProgress"))
    stream.feed(frame(2, "inProgress", attention="approval"))
    assert (await stream.get())["kind"] == "approval"
    stream.feed(frame(3, "inProgress"))
    stream.feed(frame(4, "inProgress", attention="approval"))
    assert not stream.pending
    now[0] = 10
    stream.feed(frame(5, "inProgress"))
    stream.feed(frame(6, "inProgress", attention="approval"))
    stream.feed(frame(7, "completed"))
    assert len(stream.pending) == 1
    assert (await stream.get())["kind"] == "gap"
    assert (await stream.get())["kind"] == "completed"


def test_terminal_injection_width_and_narrow_resize():
    value = "\033]52;c;bad\007中\033[31m文\033[0m\x9b2J\u202e\na"
    assert clean(value) == "中文 a"
    assert ui.fit(value, 3) == "中"
    assert ui.fit("a\u0301中文", 3) == "a\u0301中"
    rendered = ui.render([frame(1, "running", provider=value)], width=120, height=6, details=[value])
    assert "\033" not in rendered and "bad" not in rendered and "\u202e" not in rendered
    assert len(ui.render([frame(1, "running")], width=1, height=1)) <= 1


async def test_selection_cancels_old_and_ignores_late_result():
    active = set()
    started = asyncio.Queue()

    async def fetch(route, op, args):
        assert op == "snapshot.tail" and not active
        sid = args["sessionId"]
        active.add(sid)
        started.put_nowait(sid)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return {"events": [{"kind": "assistant_delta", "text": "wrong"}],
                    "nextPosition": "pos", "gaps": []}
        finally:
            active.remove(sid)

    panel = ui.Panel(fetch)
    for sid in ("a", "b"):
        await panel.select(f"local:pi:{sid}")
        await panel.expand({})
        await panel.expand({})
        assert await started.get() == sid and not panel.text
    await panel.collapse()
    assert not active and not panel.text


def parse(*args):
    parser = argparse.ArgumentParser()
    ui.add_parser(parser.add_subparsers(dest="command"))
    return parser.parse_args(args)


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.delenv("HMUX_NODE", raising=False)
    monkeypatch.delenv("CPR_NODE", raising=False)
    registry = NodeRegistry(local_node_id="host", local_bus=None, shared_bus=False,
                            nodes={"lab": NodeSpec("lab")})
    monkeypatch.setattr(ui.NodeRegistry, "load", lambda **kw: registry)

    async def fake(op, args):
        assert op == "snapshot.get"
        return {"schemaVersion": 1, "sessions": [], "sampledAt": 1, "reportedNode": "host"}

    async def legacy(*args, **kwargs):
        raise observe.Unsupported

    monkeypatch.setattr(snapshot, "handle_rpc", fake)
    monkeypatch.setattr(observe, "remote", legacy)
    return registry


async def test_non_tty_ui_defaults_and_once(registry, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert await ui.run(parse("ui")) == 0
    output = capsys.readouterr().out
    assert "[lab] unsupported" in output and output.count("[local]") == 1 and "\033" not in output
    monkeypatch.setenv("HMUX_NODE", "lab")
    assert await ui.run(parse("ui")) == 2
    assert "[local]" not in capsys.readouterr().out
    assert await ui.run(parse("snapshot"), node_arg="local") == 0
    assert json.loads(capsys.readouterr().out)["nodes"][0]["sessions"] == []


async def test_jsonl_order_and_broken_pipe(registry, capsys, monkeypatch):
    args = parse("snapshot", "--format", "jsonl")
    assert await ui.run(args, node_arg="all") == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [f["health"] for f in lines[:2]] == ["pending", "pending"]
    assert len(lines) == 4

    def broken(*args):
        raise BrokenPipeError

    monkeypatch.setattr(ui, "_emit", broken)
    assert await ui.run(args) == 0


async def test_event_pipe_closure_reclaims_producer(registry, monkeypatch):
    closed = asyncio.Event()

    async def samples(*a, **kw):
        try:
            for i, state in enumerate(("inProgress", "completed"), 1):
                yield {"routeNode": "local", "refresh": i, "receivedAt": i, "receivedMono": i,
                       "startedAt": i, "rttMs": 0, "health": "ok", "result": {
                           "schemaVersion": 1, "sampledAt": i, "sessions": frame(i, state)["sessions"]}}
            await asyncio.Future()
        finally:
            closed.set()

    def broken(event):
        assert event["kind"] == "completed"
        raise BrokenPipeError

    monkeypatch.setattr(observe, "iter_node_results", samples)
    monkeypatch.setattr(ui, "_emit", broken)
    assert await asyncio.wait_for(ui.run(parse("snapshot", "--events", "--format", "jsonl")), 1) == 0
    assert closed.is_set()


@pytest.mark.parametrize("options", [("--events",), ("--limit", "0"), ("--timeout", "nan"), ("--timeout", "-1")])
async def test_bad_cli_before_registry(options):
    with pytest.raises(ConfigUsageError):
        await ui.run(parse("snapshot", *options))


async def test_tty_copy_and_quit_only_local_controls(registry, monkeypatch):
    cache = snapshot.SnapshotCache()
    cache.frames["local"] = dict(frame(1, "running"), routeNode="local")
    copied = []

    async def copy(address):
        copied.append(address)
        return False

    monkeypatch.setattr(ui, "_keys", lambda pending: ["c", "o", "q"])
    monkeypatch.setattr(ui, "_terminal", nullcontext)
    monkeypatch.setattr(ui, "_copy", copy)
    assert await ui._interactive(cache, registry, lambda *args: pytest.fail("unexpected RPC")) == 0
    assert copied == ["local:pi:long-session-SECRET"]


def test_first_selection_and_wrapped_final_line():
    rows = {"lab:pi:abc": {"sessionId": "abc", "updatedAt": 1, "nameKey": ui.key("项目")},
            "lab:pi:abd": {"sessionId": "abd", "updatedAt": 2}}
    assert ui._select(rows, "last", None) == "lab:pi:abd"
    assert ui._select(rows, None, "项目") == "lab:pi:abc"
    assert ui._select(rows, "abc", None) == "lab:pi:abc"
    with pytest.raises(ConfigUsageError):
        ui._select(rows, "ab", None)
    assert list(ui._wrap("中文答复", 4)) == ["中文", "答复"]


async def test_conflict_before_probe(registry):
    with pytest.raises(ConfigUsageError):
        await ui.run(parse("ui", "--session", "lab:pi:abc"), node_arg="local")
    with pytest.raises(ConfigUsageError):
        await ui.run(parse("ui", "--session", "local:pi:abc", "--harness", "codex"))


async def test_cooldown_does_not_hide_a_different_turn():
    stream = EventStream(clock=lambda: 0)
    stream.feed(frame(1, "inProgress"))
    stream.feed(frame(2, "completed"))
    first = await stream.get()
    stream.feed(frame(3, "completed", turnId="different"))
    assert stream.pending
    assert (await stream.get())["eventId"] != first["eventId"]


@pytest.mark.parametrize("kind", ["completed", "failed"])
async def test_notified_terminal_stays_silent_after_cooldown(kind):
    stream = EventStream(cooldown=0)
    stream.feed(frame(1, "inProgress"))
    stream.feed(frame(2, kind))
    assert (await stream.get())["kind"] == kind
    stream.feed(frame(3, "inProgress", turnId="another"))
    stream.feed(frame(4, kind, requestId="different-request"))
    assert not stream.pending
    stream.feed(frame(5, kind, turnId="another"))
    assert list(stream.pending) == [("lab", "pi", "long-session-SECRET")]


@pytest.fixture
def tty(monkeypatch, registry, capsys):
    sessions = {
        "local": [
            dict(harness="pi", sessionId="idle", nativeStatus="idle", provider="Cloud"),
            dict(harness="codex", sessionId="cold", nativeStatus="notLoaded", nameKey=ui.key("历史")),
        ],
        "lab": [dict(harness="codex", sessionId="busy", nativeStatus="active")],
    }

    async def samples(routes, fetch, **kwargs):
        assert kwargs["repeat"]
        for route in routes:
            yield dict(routeNode=route, refresh=1, health="ok", receivedMono=1, receivedAt=1, startedAt=1,
                       rttMs=0, result=dict(schemaVersion=1, sampledAt=1, sessions=sessions[route]))
        await asyncio.Future()

    def unexpected(*args):
        pytest.fail("filtering attempted an RPC or clipboard operation")

    monkeypatch.setattr(observe, "iter_node_results", samples)
    monkeypatch.setattr(snapshot, "handle_rpc", unexpected)
    monkeypatch.setattr(observe, "remote", unexpected)
    monkeypatch.setattr(ui, "_copy", unexpected)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(ui, "_terminal", nullcontext)
    monkeypatch.setattr(ui, "_input_wakeup", lambda wake: nullcontext(0))
    monkeypatch.setattr(ui.shutil, "get_terminal_size", lambda: ui.os.terminal_size((120, 12)))

    async def play(batches, *options, code=0):
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        events = iter([*batches, ["q"]])
        monkeypatch.setattr(ui, "_keys", lambda pending: next(events))
        assert await ui.run(parse("ui", *options)) == code
        output = capsys.readouterr().out
        assert "\033[2J" not in output
        screens = output.split("\033[H")[1:]
        for screen in screens:
            assert screen.endswith("\033[K\033[J")
            assert all(line.endswith("\033[K") for line in screen.splitlines()[:-1])
        return screens

    return play


async def test_tty_default_and_initial_selection(tty):
    default, = await tty([[]])
    assert "state=loaded (1 hidden)" in default and "codex:cold" not in default
    assert "local:pi:idle" in default and "lab:codex:busy" in default
    for option, value in (("--session", "local:codex:cold"), ("--name", "历史")):
        screen, = await tty([[]], option, value)
        assert "state=all (0 hidden)" in screen and "> notLoaded" in screen and "local:codex:cold" in screen
    with pytest.raises(ConfigUsageError, match="exactly one"):
        await tty([[]], "--session", "cold", "--state", "loaded")
    active, = await tty([[]], "--state", "active")
    assert "state=active (2 hidden)" in active and "> active" in active and "local:pi:idle" not in active


async def test_tty_filter_cycles_and_reset(tty):
    active, full, loaded, codex, pi, both, local, lab, all_nodes, narrowed, reset = await tty(
        ["f", "f", "f", "h", "h", "h", "n", "n", "n", "fhn/xyz\r", "x"], "--state", "loaded")
    assert "state=active (2 hidden)" in active and "local:pi:idle" not in active
    assert "state=all (0 hidden)" in full and "local:codex:cold" in full
    assert "state=loaded (1 hidden)" in loaded and "codex:cold" not in loaded
    assert "harness=codex" in codex and "pi:idle" not in codex
    assert "harness=pi" in pi and "codex:busy" not in pi
    assert "harness=all" in both
    assert "node=local" in local and "[lab]" not in local
    assert "node=lab" in lab and "[local]" not in lab
    assert "node=all" in all_nodes
    assert "0 matching" in narrowed and "/xyz " in narrowed
    assert "state=loaded (1 hidden)  harness=all  node=all" in reset and "xyz" not in reset
    reset, = await tty(["fhhn/miss\rx"], "--state", "all")
    assert "state=all (0 hidden)  harness=all  node=all" in reset


async def test_tty_query_mode(tty):
    typing, edited, kept, cleared, provider, route, status, address = await tty(
        ["/qfhnjkcox", "\b\x7f", "\r", "/\x1b", "/CloUD\r", "/\x1b/LAB\r",
         "/\x1b/AcTiVe\r", "/\x1b/pi:ID\r"])
    assert "/qfhnjkcox_" in typing and "0 matching; 3 hidden" in typing
    assert "state=loaded (3 hidden)  harness=all  node=all" in typing
    assert "/qfhnjkc_" in edited and "/qfhnjkc " in kept and "0 matching" in kept
    assert "qfhn" not in cleared and "state=loaded (1 hidden)" in cleared
    for screen in (provider, address):
        assert "local:pi:idle" in screen and "lab:codex:busy" not in screen
    for screen in (route, status):
        assert "lab:codex:busy" in screen and "local:pi:idle" not in screen
    await tty(["/qf\x03"], code=130)


async def test_tty_coalesces_navigation_once_per_batch(tty, monkeypatch):
    selections = []
    select = ui.Panel.select

    async def record(self, address):
        selections.append(address)
        await select(self, address)

    monkeypatch.setattr(ui.Panel, "select", record)
    burst = ["down"] * 500 + ["up", "j", "k", "pgdn", "pgup", "\x04", "\x15"]
    screens = await tty([burst, ["end"], ["home"], "G", "g", ["pgdn"], ["\x15"]], "--state", "all")
    assert len(screens) == 7
    assert selections == ["local:codex:cold", "lab:codex:busy", "local:pi:idle", "lab:codex:busy",
                          "local:pi:idle", "lab:codex:busy", "local:pi:idle"]


async def test_page_equal_to_session_count_stops_at_ends(tty, monkeypatch):
    monkeypatch.setattr(ui.shutil, "get_terminal_size", lambda: ui.os.terminal_size((120, 5)))
    last, first = await tty([["\x04"], ["pgup"]], "--state", "all")
    assert "> active" in last and "> idle" in first


async def test_cache_update_wakes_waiting_ui(tty, monkeypatch):
    ready = asyncio.Event()

    async def samples(routes, fetch, **kwargs):
        yield dict(routeNode="local", refresh=0, health="pending")
        await ready.wait()
        yield dict(routeNode="local", refresh=1, health="ok", receivedMono=1, receivedAt=1, startedAt=1,
                   rttMs=0, result=dict(schemaVersion=1, sampledAt=1, sessions=[]))
        await asyncio.Future()

    def wait_for_cache(wake):
        ready.set()
        return nullcontext(60)

    monkeypatch.setattr(observe, "iter_node_results", samples)
    monkeypatch.setattr(ui, "_input_wakeup", wait_for_cache)
    pending, = await asyncio.wait_for(tty([[]]), 2)
    assert "[local] pending" in pending
