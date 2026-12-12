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
    keys = iter(["c", "o", "q"])
    copied = []

    async def copy(address):
        copied.append(address)
        return False

    monkeypatch.setattr(ui, "_key", lambda: next(keys))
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
