import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from harness_mux import observe, snapshot, snapshot_watch as watch
from harness_mux.config import ConfigUsageError
from harness_mux.drivers.store import SessionOverlayStore
from harness_mux.inbox import CursorStore


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    directory = tmp_path / "sessions" / "pi" / "s"
    directory.mkdir(parents=True)
    meta = directory / "session.json"
    meta.write_text('{"sessionId":"s"}')
    path = directory / "events.jsonl"
    args = {"sessionId": "s", "harness": "pi", "limit": 2, "stateDir": str(tmp_path),
            "configFile": str(tmp_path / "config"), "home": str(tmp_path / "home")}

    async def read(token=None, **kw):
        return await snapshot.handle_rpc("snapshot.tail", {**args, "position": token, **kw})

    monkeypatch.setattr(CursorStore, "__init__", lambda *a, **kw: pytest.fail("consumption"))
    monkeypatch.setattr(SessionOverlayStore, "lock_session", lambda *a: pytest.fail("lock"))
    return read, path, meta


def line(seq, kind="assistant_delta"):
    return json.dumps(dict(seq=seq, turnId="t", kind=kind, text=str(seq), stderr="SECRET")) + "\n"


async def test_initial_10k_no_scan_or_high_water(overlay, monkeypatch):
    read, path, meta = overlay
    path.write_text("".join(line(i) for i in range(1, 10001)) + line(10001)[:-1])
    meta.write_text('{"sessionId":"s","lastSeq":10001}')
    monkeypatch.setattr(SessionOverlayStore, "read_events_incremental",
                        lambda *a, **kw: pytest.fail("unbounded rescan"))
    first = await read()
    assert [e["text"] for e in first["events"]] == ["9999", "10000"]
    assert first["gaps"] and "SECRET" not in json.dumps(first)
    with path.open("a") as file:
        file.write("\n")
    second = await read(first["nextPosition"])
    assert [e["text"] for e in second["events"]] == ["10001"]


async def test_rotation_partial_line_and_max_events(overlay, monkeypatch):
    read, path, meta = overlay
    path.write_text(line(1) + line(2)[:-1])
    first = await read()
    calls = []
    original = SessionOverlayStore.read_events_incremental

    def spy(self, *args, **kwargs):
        calls.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SessionOverlayStore, "read_events_incremental", spy)
    with path.open("a") as file:
        file.write("\n")
    path.rename(path.with_suffix(".jsonl.1"))
    path.write_text(line(3) + line(4) + line(5, "tool_event"))
    meta.write_text('{"sessionId":"s","logGeneration":2,"lastSeq":5}')
    second = await read(first["nextPosition"])
    assert calls[0]["start_generation"] == 1 and calls[0]["max_events"] == 2
    assert [e["text"] for e in second["events"]] == ["2", "3"]
    third = await read(second["nextPosition"])
    assert [e["text"] for e in third["events"]] == ["4"]
    assert not (await read(third["nextPosition"]))["events"]


async def test_independent_positions_and_cancel(overlay):
    read, path, meta = overlay
    path.write_text(line(1))
    a, b = await asyncio.gather(read(), read())
    assert a["nextPosition"] == b["nextPosition"]
    with pytest.raises(ConfigUsageError):
        await read(a["nextPosition"], sessionId="another")
    with pytest.raises(ConfigUsageError):
        await read("not-a-position")
    flag = asyncio.Event()
    flag.set()
    with pytest.raises(asyncio.CancelledError):
        await snapshot.handle_rpc("snapshot.tail", {"harness": "pi", "sessionId": "s"}, cancel_event=flag)
    assert meta.read_text() == '{"sessionId":"s"}'


class Native:
    def __init__(self):
        self.text = ""
        self.status = "inProgress"
        self.pages = []
        self.pending_requests = {}
        self.notifications = asyncio.Queue()

    async def request(self, method, params):
        if method == "thread/loaded/list":
            return {"data": ["T"]}
        if method == "thread/read":
            assert not params["includeTurns"]
            return {"thread": {"id": "T", "modelProvider": "p"}}
        if method == "thread/turns/list":
            assert params["itemsView"] == "full" and params["limit"] <= 10
            self.pages.append(params)
            return {"nextCursor": "older", "data": [
                {"id": "U", "status": self.status, "items": [
                    {"id": "1", "type": "reasoning", "text": "SECRET"},
                    {"id": "2", "type": "agentMessage", "text": self.text},
                ]}]}
        pytest.fail(method)


async def test_codex_only_recent_append_rewrite_and_terminal(monkeypatch):
    client = Native()

    @asynccontextmanager
    async def fake(*a, **kw):
        yield [(SimpleNamespace(provider="p"), client)]

    monkeypatch.setattr(observe, "open_existing", fake)
    args = {"harness": "codex", "sessionId": "T", "provider": "p", "limit": 10}
    for value, expected in [("", []), ("he", [("initial", "he")]), ("hello", [("append", "llo")]),
                            ("hello", []), ("Hi!", [("replace", "Hi!")])]:
        client.text = value
        result = await watch.tail({}, args)
        assert "SECRET" not in json.dumps(result)
        assert [(e["update"], e["text"]) for e in result["events"] if "text" in e] == expected
        args["position"] = result["nextPosition"]
    assert len(client.pages) == 5 and all(p["cursor"] is None for p in client.pages)
    client.status = "completed"
    result = await watch.tail({}, args)
    assert result["events"] == [{"kind": "turn", "turnId": "U", "turnStatus": "completed"}]


async def test_codex_gap_backfill_and_double_loaded():
    client = Native()
    _, _, gaps = await watch._recent(client, "T", 10, {"turn": "missing"})
    assert len(client.pages) == 3 and gaps == [{"kind": "history"}]
    with pytest.raises(observe.Unsupported):
        await watch._owner([(SimpleNamespace(provider="p"), client)] * 2, "T", "p")


def test_approval_has_connection_thread_and_request_identity():
    client = Native()
    client.pending_requests[42] = {"method": "item/commandExecution/requestApproval",
                                   "params": {"threadId": "T"}, "id": 42}
    assert watch._attention(client, "other") is None
    assert watch._attention(client, "T") == "approval"
    client.notifications.put_nowait({"method": "serverRequest/resolved",
                                     "params": {"threadId": "T", "requestId": 42}})
    assert watch._attention(client, "T") is None


async def test_two_observers_concurrent_with_real_wait(tmp_path):
    from harness_mux.tasks import Tasks

    store = SessionOverlayStore(tmp_path)
    store.create_session("pi", session_id="s")
    store.append_event("pi", "s", {"kind": "turn_completed", "turnId": "t", "status": "completed"})
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    args = {"harness": "pi", "sessionId": "s", "limit": 10}
    resolved = {"effectiveStateDir": tmp_path}
    callbacks = []
    a, b, wait = await asyncio.gather(
        watch.tail(resolved, args), watch.tail(resolved, args),
        tasks.wait_multi([], driver_sessions=[args], consumer="waiter", timeout=1, commit_callbacks=callbacks))
    assert a["events"] == b["events"] == [{"kind": "turn_completed", "turnId": "t"}]
    assert wait["status"] == "events" and not tasks.cursors.load("waiter")["sessions"]
    commit, = callbacks
    commit()
    assert tasks.cursors.load("waiter")["sessions"]["local:pi:s"]["lastSeq"] == 1
    assert set((tmp_path / "cursors").glob("*.json")) == {
        tasks.cursors.path("waiter"), tasks.cursors.lease_meta_path("waiter")}


async def test_limit_one_keeps_final_answer():
    client = Native()
    client.text = "final"
    client.status = "completed"
    events, _, _ = await watch._recent(client, "T", 1, {})
    assert events[0]["text"] == "final" and events[0]["turnStatus"] == "completed"


async def test_idle_position_skips_even_bounded_window(overlay, monkeypatch):
    read, path, meta = overlay
    path.write_text(line(1))
    first = await read()
    monkeypatch.setattr(watch, "_window", lambda *a: pytest.fail("reread"))
    monkeypatch.setattr(SessionOverlayStore, "read_events_incremental", lambda *a: pytest.fail("reread"))
    assert not (await read(first["nextPosition"]))["events"]
