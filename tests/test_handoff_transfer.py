import asyncio
import io
import json
import os

import pytest

from harness_mux import handoff as h, handoff_transfer as t
from harness_mux.config import ConfigUsageError
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.runtime import RuntimeFailure


def registry():
    return NodeRegistry(local_node_id="dest", local_bus="shared", shared_bus=True, nodes={
        "lab": NodeSpec("lab", target="example.invalid", bus="shared", state_dir="/never-forward",
                        remote_command=["hmux"], ssh_multiplex=True)})


def prepare(root, state):
    return h.prepare("H", dict(node="worker", harness="pi", sessionId="s"), {"goal": "verify"},
                     files=["source"], root=root, stage_for_fetch=True, state_dir=state)["refs"][0]


@pytest.fixture
def staged(tmp_path):
    if not t.supported():
        pytest.skip("secure POSIX handles required")
    (tmp_path / "source").write_bytes(b"abc")
    state = tmp_path / "state"
    dest = tmp_path / "dest"
    dest.mkdir(mode=0o700)
    return state, prepare(tmp_path, state), dest


def serve(state, ref, **kwargs):
    out = io.BytesIO()
    req = dict(protoVersion=1, op=t.OP, stream=t.STREAM, args=dict(t._identity(ref), **kwargs))
    rc = t.serve_stdio(req, state_dir=state, node_id="worker", stdout=out)
    return rc, out.getvalue()


def test_staging_explicit_and_supported_only(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "supported", lambda: False)
    with pytest.raises(ConfigUsageError, match="handles"):
        prepare(tmp_path, tmp_path / "state")
    assert not (tmp_path / "state").exists()
    for files in ([], ["a", "b"]):
        with pytest.raises(ConfigUsageError, match="one"):
            h.prepare("H", dict(node="a", harness="pi", sessionId="s"), {"goal": "x"},
                      root=tmp_path, files=files, stage_for_fetch=True, state_dir=tmp_path)
    out = io.BytesIO()
    assert t.serve_stdio({}, state_dir=tmp_path, node_id="a", stdout=out) != 0


@pytest.mark.parametrize("field", ["path", "root", "home", "stateDir", "configFile", "busDir", "filename"])
def test_fixed_root_no_overrides(staged, field):
    state, ref, _ = staged
    code, data = serve(state, ref, **{field: "/outside"})
    assert code and not json.loads(data)["ok"]


def test_snapshot_expiry_and_sweep(staged, tmp_path, monkeypatch):
    state, ref, _ = staged
    assert len(ref["exportId"]) == 32
    source = tmp_path / "source"
    source.write_bytes(b"new")
    code, wire = serve(state, ref)
    assert code == 0 and wire.partition(b"\n")[2] == b"abc"
    assert serve(tmp_path / "different", ref)[0]
    assert not (tmp_path / "different").exists()
    folder = state / "handoff" / "exports"
    (folder / "unrelated").write_text("safe")
    monkeypatch.setattr(t.time, "time", lambda: ref["expiresAt"])
    assert serve(state, ref)[0]
    assert (folder / ref["exportId"]).exists()
    second = prepare(tmp_path, state)
    assert second["exportId"] != ref["exportId"]
    assert not (folder / ref["exportId"]).exists()
    assert (folder / "unrelated").read_text() == "safe"


@pytest.mark.parametrize("quota,value", [("MAX_FILE", 3), ("MAX_TOTAL", 6), ("MAX_EXPORTS", 1)])
def test_quota_cleanup(staged, tmp_path, monkeypatch, quota, value):
    state, ref, _ = staged
    (tmp_path / "source").write_bytes(b"more")
    monkeypatch.setattr(t, quota, value)
    with pytest.raises(ConfigUsageError, match="quota"):
        prepare(tmp_path, state)
    assert os.listdir(state / "handoff" / "exports") == [ref["exportId"]]


def test_no_export_reuse_or_link(staged, tmp_path, monkeypatch):
    state, ref, _ = staged
    monkeypatch.setattr(t.secrets, "token_hex", lambda n: ref["exportId"])
    with pytest.raises(FileExistsError):
        prepare(tmp_path, state)
    export = state / "handoff" / "exports" / ref["exportId"]
    export.unlink()
    export.symlink_to(tmp_path / "source")
    code, wire = serve(state, ref)
    assert code and b"abc" not in wire


def test_malformed_stream_request(tmp_path):
    req = dict(protoVersion=1, op=t.OP, stream=t.STREAM,
               args=dict(exportId="../a", size=0, sha256="0" * 64))
    for patch in ({}, {"stream": "other"}, {"op": "ping"}, {"protoVersion": True}, {"root": "x"}):
        assert t.serve_stdio(dict(req, **patch), state_dir=tmp_path, node_id="a", stdout=io.BytesIO()) == 1


class Process:
    def __init__(self, wire, rc=0, *, stall=False):
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.stdout.feed_data(wire)
        if not stall:
            self.stdout.feed_eof()
        self.returncode = None
        self.rc = rc
        self.killed = False
        self.waited = False

    def write(self, data):
        self.req = json.loads(data)

    async def drain(self):
        pass

    def close(self):
        pass

    def kill(self):
        self.killed = True

    async def wait(self):
        self.waited = True
        self.returncode = self.rc
        return self.rc


class SSH:
    def __init__(self, wire, *, node="worker", capable=True, rc=0, stall=False):
        ping = {"ok": True, "result": {"node": node, "capabilities": {"handoffFetchV1": capable}}}
        self.streams = [Process(t._line(ping)), Process(wire, rc, stall=stall)]
        self.argv = []

    async def __call__(self, *argv, **kwargs):
        self.argv.append(argv)
        return self.streams[len(self.argv) - 1]


async def test_fetch_shared_bus_still_uses_layer_one(staged):
    state, ref, dest = staged
    ssh = SSH(serve(state, ref)[1])
    result = await t.fetch(registry(), "lab", ref, dest, spawn=ssh)
    assert result["status"] == "fetched"
    assert (dest / ref["exportId"]).read_bytes() == b"abc"
    assert os.listdir(dest) == [ref["exportId"]]
    assert ssh.argv[0] == ssh.argv[1]
    assert "StrictHostKeyChecking=yes" in ssh.argv[0]
    assert "ControlPath=none" in ssh.argv[0]
    assert ref["exportId"] not in str(ssh.argv)
    assert ssh.streams[0].req["args"] == {}
    assert ssh.streams[1].req["args"] == t._identity(ref)
    assert all(p.waited for p in ssh.streams)
    assert (await t.fetch(registry(), "lab", ref, dest, spawn=ssh))["status"] == "existing"
    (dest / ref["exportId"]).write_bytes(b"bad")
    assert (await t.fetch(registry(), "lab", ref, dest, spawn=ssh))["status"] == "conflict"
    assert len(ssh.argv) == 2


@pytest.mark.parametrize("fault", ["banner", "short", "extra", "digest", "size", "header", "exit", "id"])
async def test_protocol_rejects_and_cleans(staged, fault):
    state, ref, dest = staged
    wire = serve(state, ref)[1]
    wire = {"banner": b"hi\n" + wire, "short": wire[:-1], "extra": wire + b"a",
            "digest": wire[:-1] + b"x", "size": wire.replace(b'"size":3', b'"size":4'),
            "id": wire.replace(ref["exportId"].encode(), b"0" * 32),
            "header": b" " * 1024 + wire}.get(fault, wire)
    ssh = SSH(wire, rc=255 if fault == "exit" else 0)
    with pytest.raises((RuntimeFailure, ValueError)):
        await t.fetch(registry(), "lab", ref, dest, name="out", spawn=ssh)
    assert not os.listdir(dest)
    assert ssh.streams[-1].waited


@pytest.mark.parametrize("options", [{"capable": 1}, {"capable": False}, {"node": "other"}])
async def test_ping_before_fetch(staged, options):
    _, ref, dest = staged
    ssh = SSH(b"", **options)
    with pytest.raises(ConfigUsageError):
        await t.fetch(registry(), "lab", ref, dest, spawn=ssh)
    assert len(ssh.argv) == 1 and not os.listdir(dest)


async def test_untrusted_destination(staged):
    _, ref, dest = staged
    ssh = SSH(b"")
    for name in ("a/b", "..", "CON", "/absolute", "a:stream"):
        with pytest.raises(ConfigUsageError):
            await t.fetch(registry(), "lab", ref, dest, name=name, spawn=ssh)
    dest.chmod(0o755)
    with pytest.raises(h.UnsafePath):
        await t.fetch(registry(), "lab", ref, dest, spawn=ssh)
    assert not ssh.argv


async def test_no_clobber_at_publish(staged, monkeypatch):
    state, ref, dest = staged
    ssh = SSH(serve(state, ref)[1])
    link = os.link

    def race(*args, **kwargs):
        (dest / "out").write_bytes(b"winner")
        return link(*args, **kwargs)

    monkeypatch.setattr(t, "supported", lambda: True)
    monkeypatch.setattr(os, "link", race)
    result = await t.fetch(registry(), "lab", ref, dest, name="out", spawn=ssh)
    assert result["status"] == "conflict"
    assert os.listdir(dest) == ["out"] and (dest / "out").read_bytes() == b"winner"


async def test_timeout_reaps_process(staged, monkeypatch):
    _, ref, dest = staged
    ssh = SSH(b"", stall=True)
    monkeypatch.setattr(t, "TIMEOUT", 0.1)
    with pytest.raises(TimeoutError):
        await t.fetch(registry(), "lab", ref, dest, spawn=ssh)
    assert ssh.streams[-1].killed and ssh.streams[-1].waited
    assert not os.listdir(dest)


def test_replaced_source_aborts_staging(staged, tmp_path, monkeypatch):
    state, ref, _ = staged
    write = t._write

    def replace(fd, data):
        write(fd, data)
        if data == b"abc":
            (tmp_path / "source").rename(tmp_path / "moved")
            (tmp_path / "source").write_bytes(b"xyz")

    monkeypatch.setattr(t, "_write", replace)
    with pytest.raises(h.Changed):
        prepare(tmp_path, state)
    assert os.listdir(state / "handoff" / "exports") == [ref["exportId"]]


def test_raw_stdio_pipe_and_duplicate_keys(staged):
    state, ref, _ = staged
    wire = t._line(dict(protoVersion=1, op=t.OP, stream=t.STREAM, args=t._identity(ref)))
    read, write = os.pipe()
    with os.fdopen(write, "wb") as out:
        assert t.serve_stdio(wire, state_dir=state, node_id="worker", stdout=out) == 0
    with os.fdopen(read, "rb") as inp:
        assert json.loads(inp.readline())["size"] == 3
        assert inp.read() == b"abc"
    for bad in (wire.replace(b'"size":3', b'"size":1,"size":3'), wire * 5, wire[:-1]):
        assert t.serve_stdio(bad, state_dir=state, node_id="worker", stdout=io.BytesIO()) != 0


async def test_cancel_pending_bytes(staged):
    _, ref, dest = staged
    ready = asyncio.Event()
    ssh = SSH(b"", stall=True)

    async def started():
        ready.set()

    ssh.streams[-1].drain = started
    task = asyncio.create_task(t.fetch(registry(), "lab", ref, dest, spawn=ssh))
    await asyncio.wait_for(ready.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ssh.streams[-1].killed and ssh.streams[-1].waited
    assert not os.listdir(dest)


async def test_stderr_limit_aborts_stalled_transfer(staged):
    _, ref, dest = staged
    ssh = SSH(b"", stall=True)
    stderr = ssh.streams[-1].stderr = asyncio.StreamReader()
    stderr.feed_data(b"x" * 65537)
    with pytest.raises(RuntimeFailure, match="diagnostics"):
        await asyncio.wait_for(t.fetch(registry(), "lab", ref, dest, spawn=ssh), 2)
    assert ssh.streams[-1].killed and ssh.streams[-1].waited
    assert not os.listdir(dest)


async def test_temp_substitution_does_not_delete_foreign_file(staged, monkeypatch):
    state, ref, dest = staged
    ssh = SSH(serve(state, ref)[1])
    receive = t._receive

    async def swap(reader, args, fd):
        await receive(reader, args, fd)
        path, = dest.iterdir()
        path.unlink()
        path.write_bytes(b"other")

    monkeypatch.setattr(t, "_receive", swap)
    with pytest.raises(h.Changed):
        await t.fetch(registry(), "lab", ref, dest, name="out", spawn=ssh)
    foreign, = dest.iterdir()
    assert foreign.name != "out" and foreign.read_bytes() == b"other"


async def test_expired_or_oversize_rejected_before_ping(staged):
    _, ref, dest = staged
    ssh = SSH(b"")
    assert (await t.fetch(registry(), "lab", dict(ref, expiresAt=1), dest, spawn=ssh))["status"] == "expired"
    with pytest.raises(ConfigUsageError):
        await t.fetch(registry(), "lab", dict(ref, size=t.MAX_FILE + 1), dest, spawn=ssh)
    assert not ssh.argv and not os.listdir(dest)
