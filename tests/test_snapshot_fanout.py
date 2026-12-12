import asyncio
from contextlib import aclosing
import json
import threading

import pytest

from harness_mux import observe, rpc, snapshot
from harness_mux.nodes import NodeRegistry, NodeSpec


async def test_pending_before_io_and_fast_before_slow():
    gate = asyncio.Event()
    active = peak = 0
    calls = []

    async def fetch(route):
        nonlocal active, peak
        calls.append(route)
        active += 1
        peak = max(peak, active)
        try:
            if route == "slow":
                await gate.wait()
            elif route == "offline":
                raise OSError("/SECRET")
            else:
                await asyncio.sleep(.05)
            return {"routeNode": "spoof"}
        finally:
            active -= 1

    routes = ["slow", "offline", "fast", "fast"]
    async with aclosing(observe.iter_node_results(routes, fetch, concurrency=2)) as samples:
        first = [await anext(samples) for _ in range(3)]
        assert all(f["health"] == "pending" for f in first) and not calls
        offline = await anext(samples)
        assert offline["health"] == "offline" and "SECRET" not in json.dumps(offline)
        fast = await asyncio.wait_for(anext(samples), 1)
        assert fast["routeNode"] == "fast" and not gate.is_set()
        assert peak == 2 and len(calls) == 3
        gate.set()
        assert (await anext(samples))["routeNode"] == "slow"
    assert active == 0


async def test_slow_local_disk_does_not_block_loop_or_exit():
    gate = threading.Event()

    async def fetch(node):
        if node == "local":
            await observe.on_disk(gate.wait, 3)
        return {}

    try:
        frames = [f async for f in observe.iter_node_results(["local", "remote"], fetch, timeout=.1)]
        assert frames[2]["routeNode"] == "remote" and frames[3]["reason"] == "timeout"
    finally:
        gate.set()


@pytest.mark.parametrize("cap", [False, None, "true", 1, True])
async def test_ping_boolean_only_and_independent_capabilities(monkeypatch, cap):
    calls = []

    async def exchange(spec, envelope):
        calls.append(envelope)
        return {"capabilities": {"readOnlySnapshotV1": cap}}

    monkeypatch.setattr(observe, "_exchange", exchange)
    spec = NodeSpec("lab", target="lab", state_dir="/test")
    if cap is True:
        await observe.remote(spec, "snapshot.get", {})
        assert [e["op"] for e in calls] == ["ping", "snapshot.get"]
        assert calls[-1]["args"]["stateDir"] == "/test"
    else:
        with pytest.raises(observe.Unsupported):
            await observe.remote(spec, "snapshot.get", {})
        assert len(calls) == 1
    with pytest.raises(observe.Unsupported):
        await observe.remote(spec, "snapshot.tail", {})
    assert calls[-1]["op"] == "ping"


def test_control_path_never_computed_and_policy_wins(monkeypatch):
    monkeypatch.setattr(rpc, "_control_path_for", lambda *a: pytest.fail("mkdir"))
    spec = NodeSpec("lab", target="ssh-host", ssh_multiplex=True,
                    ssh_options=("ControlMaster=auto", "StrictHostKeyChecking=no",
                                 "CheckHostIP=yes", "UpdateHostKeys=yes"))
    argv = observe.ssh_argv(spec)
    assert "ControlPath=none" in argv and "ControlPersist=no" in argv
    assert "ClearAllForwardings=yes" in argv
    assert argv.index("UpdateHostKeys=no") < argv.index("UpdateHostKeys=yes")
    assert argv.index("CheckHostIP=no") < argv.index("CheckHostIP=yes")
    assert argv.index("StrictHostKeyChecking=yes") < argv.index("StrictHostKeyChecking=no")
    assert argv.index("ControlMaster=no") < argv.index("ControlMaster=auto")


@pytest.mark.parametrize("during_probe", [True, False])
async def test_cancelling_exchange_kills_and_reaps(monkeypatch, during_probe):
    entered = asyncio.Event()

    class Process:
        returncode = None
        reaped = False

        def __init__(self):
            self.stdin = self.stdout = self

        def write(self, data):
            assert data.endswith(b"\n")

        def close(self):
            pass

        async def drain(self):
            pass

        async def readline(self):
            entered.set()
            await asyncio.Future()

        def kill(self):
            self.returncode = -9

        async def read(self, n):
            return b""

        async def wait(self):
            self.reaped = True

    proc = Process()

    async def spawn(*a, **kw):
        if "-G" in a and not during_probe:
            finished = Process()
            finished.returncode = 0

            async def eof():
                return b""

            async def success():
                return 0

            finished.readline = eof
            finished.wait = success
            return finished
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(observe._exchange(NodeSpec("lab"), {}))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.returncode == -9 and proc.reaped


def sample(i, *, skew=0, jump=0):
    return {"routeNode": "alias", "health": "ok", "refresh": i, "receivedMono": i * 5,
            "receivedAt": 101 + jump, "startedAt": 100, "rttMs": 1000,
            "result": {"schemaVersion": 1, "routeNode": "wrong", "reportedNode": "host",
                       "sampledAt": 100.5 + skew, "sessions": [{"sessionId": "s", "harness": "pi",
                                                                "cwd": "/SECRET", "updatedAt": 0}],
                       "detail": "SECRET", "mailScopes": ["a"]}}


@pytest.mark.parametrize("skew", [-300, 300])
def test_age_is_monotonic_stale_and_jump(skew):
    cache = snapshot.SnapshotCache()
    first = cache.update(sample(1, skew=skew))
    assert first["clockOffsetMs"] == skew * 1000 and first["clockErrorMs"] == 500
    assert first["routeNode"] == "alias" and first["reportedNode"] == "host"
    assert "SECRET" not in json.dumps(first)
    stale = cache.update(dict(sample(2), health="offline", reason="timeout"))
    assert stale["health"] == "stale" and stale["ageSeconds"] == 5
    assert stale["sessions"] == first["sessions"]
    assert cache.view("alias", 1)["ageSeconds"] == 0
    assert cache.update(sample(1)) is None
    recovered = cache.update(sample(3, jump=10))
    assert recovered["clockOffsetMs"] is None and "clockJump" in recovered["warnings"]


def test_freeze_one_source_and_clear_on_empty():
    cache = snapshot.SnapshotCache()
    cache.update(sample(1))
    next_sample = sample(2)
    next_sample["result"].update(failedSources=["pi"], sessions=[], mailScopes=[])
    frame = cache.update(next_sample)
    assert frame["sessions"] and not frame["mailScopes"] and frame["staleSources"] == {"pi": 5}
    last = sample(3)
    last["result"].update(sessions=[], warnings=["truncated", "/SECRET"])
    frame = cache.update(last)
    assert not frame["sessions"] and frame["warnings"] == ["truncated"]


def test_shared_bus_dedup_never_merges_sessions():
    registry = NodeRegistry(local_node_id="host", local_bus="shared", shared_bus=True,
                            nodes={"a": NodeSpec("a", bus="shared"), "b": NodeSpec("b")})
    frames = [{"routeNode": name, "mailScopes": ["same"], "inboxChannels": ["same"],
               "presence": [{"instanceId": "i"}], "sessions": [{"sessionId": "same"}]}
              for name in ["local", "a", "b"]]
    result = snapshot.deduplicate_bus(frames, registry)
    for field in snapshot.BUS_FIELDS:
        assert [len(f[field]) for f in result] == [1, 0, 1]
    assert all(f["sessions"] for f in result)


@pytest.mark.parametrize("jump", [None, "gateway"])
async def test_ssh_effective_proxyjump_never_dials_direct_or_starts_unprotected_child(monkeypatch, jump):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    spec = NodeSpec("lab", target="ordinary", ssh_config_file="isolated.conf", ssh_multiplex=True)
    monkeypatch.setattr(rpc, "_control_path_for", lambda *a: pytest.fail("control directory"))
    calls = []

    @asynccontextmanager
    async def process(argv):
        calls.append(argv)
        assert argv[argv.index("-F") + 1] == "isolated.conf"
        stdout = asyncio.StreamReader()
        if "-G" in argv:
            stdout.feed_data(b"hostname ordinary\n")
            if jump:
                stdout.feed_data(b"proxyjump gateway\n")
        else:
            assert not jump
            assert {"CheckHostIP=no", "UpdateHostKeys=no", "StrictHostKeyChecking=yes", "ProxyJump=none",
                    "ControlPath=none", "ControlPersist=no", "ClearAllForwardings=yes"} <= set(argv)
            stdout.feed_data(b'{"ok":true,"result":{"connected":true}}\n')
        stdout.feed_eof()
        yield SimpleNamespace(stdout=stdout, stdin=Mock(drain=AsyncMock()), wait=AsyncMock(return_value=0))

    monkeypatch.setattr(observe, "_ssh_process", process)
    if jump:
        with pytest.raises(observe.Unsupported, match="proxyUnsupported"):
            await observe._exchange(spec, {})
        assert len(calls) == 1
    else:
        assert await observe._exchange(spec, {}) == {"connected": True}
        assert len(calls) == 2
    assert "-G" in calls[0]
    ordinary = rpc.build_ssh_argv(NodeSpec("lab", target="ordinary", ssh_options=("ProxyJump=gateway",)),
                                  multiplex=False)
    assert "ProxyJump=gateway" in ordinary and "ProxyJump=none" not in ordinary
