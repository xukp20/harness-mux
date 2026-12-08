"""Stage 3 messaging runs through the CLI and RPC without a Codex runtime."""
import asyncio
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import pytest

from harness_mux import cli, inbox, presence, rpc, runtime
from harness_mux.harnesses import base as harness_base
from harness_mux.inbox import InboxDoorbell, InboxStore, doorbell_prefix, poke_doorbells
from harness_mux.state import FileLock, atomic_json, key
from harness_mux.tasks import Tasks


def _cli(capsys, args, expected=0):
    assert cli.main(args) == expected
    captured = capsys.readouterr()
    return json.loads(captured.out if expected in (0, 3) else captured.err)


@pytest.fixture
def isolated_bus(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    state = tmp_path / "state"
    bus = tmp_path / "bus"
    for path in (home, state, bus):
        path.mkdir()
    codex_config = home / "config.toml"
    codex_config.write_text("corrupt = [[}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HMUX_STATE_DIR", str(state))
    monkeypatch.setenv("HMUX_BUS_DIR", str(bus))
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(tmp_path / "hmux.json"))
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(tmp_path / "forbidden-runtime"))
    home.chmod(0o500)
    state.chmod(0o500)

    def forbidden(*_args, **_kwargs):
        pytest.fail("A bus command initialized the Codex runtime")

    monkeypatch.setattr(runtime, "discover_binary", forbidden)
    monkeypatch.setattr(runtime, "private_socket_directory", forbidden)
    monkeypatch.setattr(runtime.Runtime, "_read_config", forbidden)
    yield home, state, bus
    home.chmod(0o700)
    state.chmod(0o700)


def test_bus_only_cli_with_unwritable_state_and_broken_codex_config(isolated_bus, tmp_path, capsys, monkeypatch):
    home, state, bus = isolated_bus
    original_mkdir = Path.mkdir

    def only_bus(path, *args, **kwargs):
        assert path == bus or path.is_relative_to(bus), f"write attempted outside Layer 2 bus: {path}"
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", only_bus)
    assert _cli(capsys, ["config", "show"])["effectiveBusDir"] == str(bus)
    assert _cli(capsys, ["harness", "doctor", "dsh"])["bus"]["writable"]
    mail = ["--as", "a", "mail", "send", "--to", "b", "--new", "--subject", "Handoff", "--body", "hello"]
    assert _cli(capsys, mail)["message"]["id"] == "m-1"
    assert _cli(capsys, ["--as", "b", "mail", "check"])["unreadCount"] == 1
    request = ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "ready", "--request-id", "local-1"]
    assert _cli(capsys, request)["seq"] == 1
    assert _cli(capsys, request)["reusedReceipt"]
    result = _cli(capsys, ["wait", "--inbox", "coord", "--consumer", "lead", "--doorbell", "poll", "--peek"])
    token = result["commitToken"]
    assert (bus / "receipts" / f"{key('local-1')}.json").is_file()
    assert (bus / "commits" / f"{token}.json").is_file()
    assert _cli(capsys, ["commit", "--token", token])["committed"]
    assert _cli(capsys, ["commit", "--token", token])["alreadyCommitted"]
    gc = _cli(capsys, ["gc", "--bus-only", "--max-age-days", "0"])
    assert gc["receiptsFilesRemoved"] == gc["commitsFilesRemoved"] == 1
    assert gc["busOnly"] and not gc["watchesFilesRemoved"]
    assert not list(state.iterdir())
    assert sorted(path.name for path in home.iterdir()) == ["config.toml"]
    assert not (tmp_path / "forbidden-runtime").exists()


async def test_bus_only_rpc_with_broken_codex_config(isolated_bus):
    _, state, bus = isolated_bus

    async def call(op, args):
        return await rpc.dispatch_rpc_request({"protoVersion": rpc.PROTO_VERSION, "op": op, "args": args,
                                       "sender": "peer", "requestId": "rpc-1"})

    await call("inbox.push", {"channel": "coord", "kind": "done", "summary": "from SSH"})
    result = await call("wait", {"inbox": ["coord"], "consumer": "lead", "doorbell": "poll"})
    assert (await call("commit", {"token": result["commitToken"]}))["committed"]
    assert not list(state.iterdir())
    assert len(list((bus / "receipts").glob("*.json"))) == 1


def test_full_gc_removes_layer1_and_bus_records(isolated_bus, capsys):
    _, state, bus = isolated_bus
    state.chmod(0o700)
    for root in (state, bus):
        fields = {"storage": "bus"} if root == bus else {}
        atomic_json(root / "receipts" / "old.json", {"state": "succeeded", **fields})
        token = "cmt-bus-old.json" if root == bus else "cmt-old.json"
        atomic_json(root / "commits" / token, {"committed": True})
    atomic_json(state / "watches" / "done.json", {"state": "finished"})
    result = _cli(capsys, ["gc", "--bus-only", "--max-age-days", "0"])
    assert result["receiptsFilesRemoved"] == result["commitsFilesRemoved"] == 1
    assert (state / "receipts/old.json").exists()
    assert (state / "commits/cmt-old.json").exists()
    result = _cli(capsys, ["gc", "--max-age-days", "0"])
    assert result["receiptsFilesRemoved"] == result["watchesFilesRemoved"] == result["commitsFilesRemoved"] == 1


@pytest.mark.parametrize("symlink", [False, True])
def test_gc_bus_only_keeps_task_records_when_roots_share_a_directory(isolated_bus, tmp_path, capsys, symlink):
    _, _, bus = isolated_bus
    state = bus
    if symlink:
        state = tmp_path / "state-alias"
        try:
            state.symlink_to(bus, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                harness_base.create_skill_link(state, bus)
            else:
                raise
    atomic_json(bus / "receipts/task.json", {"state": "succeeded"})
    atomic_json(bus / "receipts/bus.json", {"state": "succeeded", "storage": "bus"})
    atomic_json(bus / "commits/cmt-task.json", {"committed": True})
    atomic_json(bus / "commits/cmt-bus-test.json", {"committed": True})
    result = _cli(capsys, ["--state-dir", str(state), "gc", "--bus-only", "--max-age-days", "0"])
    assert result["receiptsFilesRemoved"] == result["commitsFilesRemoved"] == 1
    assert sorted(path.name for path in (bus / "receipts").glob("*.json")) == ["task.json"]
    assert sorted(path.name for path in (bus / "commits").glob("*.json")) == ["cmt-task.json"]


@pytest.mark.parametrize("directory_flag", ["--bus-dir", "--state-dir", "HMUX_BUS_DIR"])
def test_explicit_layer2_directory_never_resolves_codex_home(isolated_bus, tmp_path, capsys, monkeypatch, directory_flag):
    _, _, bus = isolated_bus
    loop = tmp_path / "codex-loop"
    try:
        loop.symlink_to(loop.name, target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            real_resolve = Path.resolve

            def guard_resolve(self, strict=False):
                if self == loop:
                    raise RuntimeError("Symlink loop")
                return real_resolve(self, strict=strict)

            monkeypatch.setattr(Path, "resolve", guard_resolve)
        else:
            raise
    monkeypatch.setenv("CODEX_HOME", str(loop))
    if directory_flag == "HMUX_BUS_DIR":
        base = []
    else:
        monkeypatch.delenv("HMUX_BUS_DIR")
        base = [directory_flag, str(bus)]
    assert _cli(capsys, base + ["inbox", "list", "--channel", "coord"])["messages"] == []
    assert _cli(capsys, base + ["mail", "check", "--as", "reader"])["unreadCount"] == 0


def test_legacy_split_bus_retry_uses_retained_event(isolated_bus, capsys):
    _, state, bus = isolated_bus
    store = InboxStore(bus, bus / "unused")
    old = asyncio.run(store.push("coord", kind="done", summary="before upgrade", request_id="legacy"))
    retry = _cli(capsys, ["inbox", "push", "--channel", "coord", "--kind", "done",
                         "--summary", "before upgrade", "--request-id", "legacy"])
    assert retry["reusedReceipt"] and retry["id"] == old["id"]
    assert store.latest_seq("coord") == old["seq"]
    assert not list(state.iterdir())


def test_shared_directory_receipts_and_event_recovery_survive_rollback(isolated_bus, capsys):
    _, _, bus = isolated_bus
    push = ["--state-dir", str(bus), "inbox", "push", "--channel", "coord",
            "--kind", "done", "--request-id", "mixed-release"]
    first = _cli(capsys, push + ["--summary", "one delivery"])
    receipt = bus / "receipts" / f"{key('mixed-release')}.json"
    expected = {"command": "inbox.push", "channel": "coord", "kind": "done", "summary": "one delivery",
                "sender": None, "thread": None, "phase": None, "detailsPath": None, "payload": None}
    # v0.4.2 reads this same state-root receipt and computes the same fingerprint.
    stored = json.loads(receipt.read_bytes())
    assert stored["fingerprint"] == hashlib.sha256(json.dumps(expected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert stored["state"] == "succeeded" and stored["result"]["id"] == first["id"]
    # With just the durable log left, reject a mismatch without poisoning the ID.
    receipt.unlink()
    result = _cli(capsys, push + ["--summary", "different"], expected=2)
    assert "different inbox event" in result["error"]
    assert not receipt.exists()
    retry = _cli(capsys, push + ["--summary", "one delivery"])
    assert retry["reusedReceipt"] and retry["id"] == first["id"]
    assert InboxStore(bus, bus / "unused").latest_seq("coord") == 1


def test_retained_event_distinguishes_json_types_after_receipt_gc(isolated_bus, capsys):
    _, state, bus = isolated_bus
    push = ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "typed payload",
            "--request-id", "typed", "--payload-json"]
    initial = _cli(capsys, push + ['{"value":true,"other":2}'])
    assert _cli(capsys, ["gc", "--bus-only", "--max-age-days", "0"])["receiptsFilesRemoved"] == 1
    rejected = _cli(capsys, push + ['{"other":2,"value":1}'], expected=2)
    assert "different inbox event" in rejected["error"]
    assert not (bus / "receipts" / f"{key('typed')}.json").exists()
    retry = _cli(capsys, push + ['{"other":2, "value":true}'])
    assert retry["reusedReceipt"] and retry["id"] == initial["id"]
    assert InboxStore(bus, bus / "unused").latest_seq("coord") == 1
    assert not list(state.iterdir())


@pytest.mark.skipif(sys.platform not in ("linux",), reason="Linux independent flock and POSIX lock protocols")
async def test_shared_bus_receipt_excludes_legacy_and_shared_writers(isolated_bus, monkeypatch):
    _, state, bus = isolated_bus
    monkeypatch.setenv("HMUX_BUS", "lock-test")
    rt = runtime.Runtime(bus_only=True)
    assert rt.shared_bus and rt.state == state
    tasks = Tasks(rt)
    request_id = "concurrent"
    lock_path = bus / "receipts" / f"{key(request_id)}.lock"
    probe = """
import fcntl
import json
import sys

acquired = []
with open(sys.argv[1], "r+b") as record:
    for name in ("flock", "lockf"):
        lock = getattr(fcntl, name)
        try:
            lock(record.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        acquired.append(name)
        lock(record.fileno(), fcntl.LOCK_UN)
print(json.dumps(acquired))
"""

    async def competing_locks():
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", probe, str(lock_path)],
                                         capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    async def append():
        assert await competing_locks() == []
        return await tasks.inboxes.push("coord", kind="done", summary="delivered", request_id=request_id)

    result = await tasks.mutate(request_id, {"summary": "delivered"}, append, bus_only=True)
    assert result["seq"] == 1
    assert await competing_locks() == ["flock", "lockf"]
    assert not list(state.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux legacy receipt flock")
def test_bus_gc_respects_legacy_flock_on_shared_receipt(isolated_bus, capsys, monkeypatch):
    _, _, bus = isolated_bus
    monkeypatch.setenv("HMUX_BUS", "lock-test")
    _cli(capsys, ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "ready", "--request-id", "locked"])
    receipt = bus / "receipts" / f"{key('locked')}.json"
    args = ["gc", "--bus-only", "--max-age-days", "0"]
    with FileLock(receipt.with_suffix(".lock")):
        result = _cli(capsys, args)
        assert result["receiptsFilesRemoved"] == 0 and result["skippedActive"] == 1
        assert receipt.is_file()
    assert _cli(capsys, args)["receiptsFilesRemoved"] == 1


def test_doorbell_config_and_environment_precedence(isolated_bus, tmp_path, capsys, monkeypatch):
    configured, override = tmp_path / "configured", tmp_path / "override"
    _cli(capsys, ["config", "set", "--socket-dir", str(configured), "--doorbell-mode", "poll"])
    monkeypatch.setenv("HMUX_SOCKET_DIR", str(override))
    result = _cli(capsys, ["config", "show"])
    assert result["configuredSocketDir"] == str(configured)
    assert result["effectiveSocketDir"] == str(override)
    assert result["doorbellMode"] == "poll"
    _cli(capsys, ["config", "unset", "--socket-dir", "--doorbell-mode"])
    result = _cli(capsys, ["config", "show"])
    assert result["configuredSocketDir"] is None and result["doorbellMode"] == "auto"


@pytest.fixture
def short_dir():
    base = "/tmp" if os.name != "nt" and Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="hmux-", dir=base) as path:
        yield Path(path).resolve()


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
async def test_bus_local_declarations_and_legacy_sender(short_dir, monkeypatch):
    bus, legacy = short_dir / "bus", short_dir / "legacy"
    store = presence.PresenceStore(bus, "host")
    async with InboxDoorbell(legacy, bus, ["x", "y"], poll_interval=5) as bell:
        declaration = bell.declaration("host")
        assert declaration["kind"] == "unix"
        assert Path(declaration["path"]).parent == bus / ".sock"
        store.touch("receiver", armed=True, channels=["x", "y"], doorbell=declaration, socket_paths=bell.socket_paths)
        assert list(store.doorbell_paths("y")) == [Path(declaration["path"])]
        assert not list(store.doorbell_paths("other"))
        assert not list(presence.PresenceStore(bus, "other-host").doorbell_paths("x"))
        # An old sender only scans the legacy directory. Ring the second channel alias.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old_sender:
            old_sender.sendto(b"1", str(next(legacy.glob(f"{doorbell_prefix('y')}*.sock"))))
        assert await bell.wait(0.1)
        # New sender finds the listener even if its own legacy directory is different.
        sender = InboxStore(bus, short_dir / "sender-legacy", node_id="host")
        assert (await sender.push("x", kind="done", summary="ready"))["notifiedListeners"] == 1
        assert await bell.wait(0.1)
        assert poke_doorbells(legacy, "x", bus_dir=bus, node_id="host") == 1
        assert await bell.wait(0.1)
        # A PID outside this namespace is still armed when its socket is reachable.
        monkeypatch.setattr(presence, "pid_namespace", lambda: "another-ns")
        monkeypatch.setattr(presence.psutil, "pid_exists", lambda _pid: pytest.fail("cross-namespace PID lookup"))
        assert store.list_instances()[0]["armed"]
    assert not list(legacy.glob("*.sock"))
    assert not list((bus / ".sock").glob("*.sock"))


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
async def test_v041_and_current_doorbells_wake_in_both_directions(short_dir, monkeypatch):
    bus, base = short_dir / "bus", short_dir / "run"
    monkeypatch.setenv("CPR_RUNTIME_DIR", str(base))
    rt = runtime.Runtime(home=short_dir / "unread-home", bus_dir=bus, config_path=short_dir / "cfg", bus_only=True)
    user = str(os.getuid())
    old_dir = base / ("cpr-" + key(str(bus) + user)[:12])
    assert rt.legacy_run == old_dir and old_dir != rt.doorbell_dir
    old_dir.mkdir(parents=True, mode=0o700)
    old_path = old_dir / f"{doorbell_prefix('old')}999999-f0a111.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old_socket:
        old_socket.bind(str(old_path))
        old_socket.setblocking(False)
        sent = await Tasks(rt).inboxes.push("old", kind="done", summary="current to old")
        assert sent["notifiedListeners"] == 1
        assert old_socket.recv(1) == b"1"
    async with InboxDoorbell(rt.doorbell_dir, bus, ["new"], legacy_dir=rt.legacy_run, poll_interval=10) as bell:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old_sender:
            # v0.4.1 discovers the socket solely by its channel prefix in Runtime.run.
            alias, = old_dir.glob(f"{doorbell_prefix('new')}*.sock")
            old_sender.sendto(b"1", str(alias))
        assert await bell.wait(0.2)


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
async def test_old_presence_socket_paths_and_multiple_listeners(short_dir):
    bus = short_dir / "bus"
    store = presence.PresenceStore(bus, "host")
    legacy_socket = short_dir / "old.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old:
        old.bind(str(legacy_socket))
        atomic_json(store.path("old"), {"instanceId": "old", "node": "host", "armed": True,
                                        "channels": ["old"], "socketPaths": [str(legacy_socket)],
                                        "lastSeen": time.time()})
        assert poke_doorbells(short_dir / "unrelated", "old", bus_dir=bus, node_id="host") == 1
        assert old.recv(1) == b"1"
        assert poke_doorbells(short_dir / "unrelated", "old", bus_dir=bus, node_id="other") == 0
    async with InboxDoorbell(short_dir / "legacy", bus, ["a"], poll_interval=10) as first:
        a = store.touch("pi", instance_id="pi:host:s1", armed=True, channels=["a"],
                        doorbell=first.declaration("host"), socket_paths=first.socket_paths)
        async with InboxDoorbell(short_dir / "legacy", bus, ["b"], poll_interval=10) as second:
            b = store.touch("pi", instance_id=a["instanceId"], armed=True, channels=["b"],
                            doorbell=second.declaration("host"), socket_paths=second.socket_paths)
            assert len(json.loads(store.path(a["instanceId"]).read_text())["listeners"]) == 2
            assert poke_doorbells(short_dir / "unrelated", "b", bus_dir=bus, node_id="host") == 1
            assert await second.wait(0.2)
            store.disarm(b["instanceId"], listener_id=b["listenerId"])
        assert not list(store.doorbell_paths("b"))
        assert poke_doorbells(short_dir / "unrelated", "a", bus_dir=bus, node_id="host") == 1
        assert await first.wait(0.2)
        store.disarm(a["instanceId"], listener_id=a["listenerId"])
        assert not list(store.doorbell_paths("a"))


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
async def test_auto_downgrades_when_path_too_long_and_dgram_explains(short_dir, monkeypatch):
    monkeypatch.setattr(inbox.sys, "platform", "darwin")
    bus = short_dir / "bus"
    filename = doorbell_prefix("x") + f"{os.getpid()}-000000.sock"
    # Exercise the 104-byte Darwin boundary, including UTF-8 byte accounting.
    base_bytes = len(os.fsencode(short_dir / filename)) + 1
    long_path = short_dir / ("é" + "a" * (104 - base_bytes - 2))
    assert len(os.fsencode(long_path / filename)) == 104
    async with InboxDoorbell(short_dir / "legacy", bus, ["x"], socket_dir=long_path) as bell:
        assert bell.declaration("host") == {"kind": "poll", "host": "host"}
        assert not long_path.exists()
    with pytest.raises(OSError, match="path is too long"):
        async with InboxDoorbell(short_dir / "legacy", bus, ["x"], socket_dir=long_path, mode="dgram"):
            pass


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
async def test_bind_and_reader_failures_downgrade_and_remove_socket(short_dir, monkeypatch):
    bus, legacy = short_dir / "bus", short_dir / "legacy"
    original_bind = socket.socket.bind

    def denied_bind(sock, address):
        if sock.family == socket.AF_UNIX:
            raise PermissionError(errno.EACCES, "sandbox denied bind")
        return original_bind(sock, address)

    with monkeypatch.context() as patch:
        patch.setattr(socket.socket, "bind", denied_bind)
        async with InboxDoorbell(legacy, bus, ["x"], poll_interval=0.01) as bell:
            assert bell.declaration("host")["kind"] == "poll"
            await InboxStore(bus, legacy).push("x", kind="done", summary="file-only delivery")
            assert await bell.wait(0.1)
        with pytest.raises(OSError, match="sandbox denied bind"):
            async with InboxDoorbell(legacy, bus, ["x"], mode="dgram"):
                pass

    def denied_reader(*_args):
        raise OSError("reader unavailable")

    monkeypatch.setattr(asyncio.get_running_loop(), "add_reader", denied_reader)
    async with InboxDoorbell(legacy, bus, ["x"]) as bell:
        assert bell.socket_paths == []
    assert not list((bus / ".sock").glob("*.sock"))


@pytest.mark.skipif(not inbox.UNIX_DGRAM_SUPPORTED, reason="Unix datagram sockets")
@pytest.mark.parametrize(("filesystem", "shared"), [("ceph", False), (None, True)])
async def test_network_auto_never_binds(short_dir, monkeypatch, filesystem, shared):
    monkeypatch.setattr(inbox, "detect_network_fs", lambda *_args, **_kwargs: filesystem)
    bus, legacy = short_dir / "bus", short_dir / "legacy"
    async with InboxDoorbell(legacy, bus, ["x"], hybrid_poll=shared) as bell:
        assert bell.declaration("host")["kind"] == "poll"
    assert not bus.exists() and not legacy.exists()


async def test_cli_wait_poll_declares_listener_and_poll_delivers(isolated_bus):
    _, _, bus = isolated_bus
    args = cli.parser().parse_args(["--as", "receiver", "wait", "--inbox", "x", "--consumer", "p",
                                    "--timeout", "2", "--doorbell", "poll"])
    waiter = asyncio.create_task(cli.run(args))
    try:
        for _ in range(50):
            records = list((bus / "presence").glob("*.json"))
            if records:
                break
            await asyncio.sleep(0.01)
        record = json.loads(records[0].read_text())
        assert record["doorbell"] == {"kind": "poll", "host": record["node"]}
        await InboxStore(bus, bus / "unused").push("x", kind="done", summary="poll delivery")
        assert (await waiter)["events"][0]["summary"] == "poll delivery"
        assert not json.loads(records[0].read_text())["armed"]
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


def test_unknown_pid_namespace_preserves_poll_listener_until_ttl(tmp_path, monkeypatch):
    store = presence.PresenceStore(tmp_path, "host")
    monkeypatch.setattr(presence, "pid_namespace", lambda: "sandbox")
    listener = store.touch("pi", armed=True, channels=["x"], doorbell={"kind": "poll", "host": "host"}, ttl=10)
    monkeypatch.setattr(presence, "pid_namespace", lambda: None)
    monkeypatch.setattr(presence.psutil, "pid_exists", lambda _pid: pytest.fail("unknown namespace PID lookup"))
    store.touch("pi", instance_id=listener["instanceId"])
    assert store.list_instances()[0]["armed"]
    assert store.prune_stale(0)[0] == 0
    path = store.path(listener["instanceId"])
    record = json.loads(path.read_text())
    record["listeners"][listener["listenerId"]]["listenerSeen"] = time.time() - 60
    record["lastSeen"] = time.time() - 60
    atomic_json(path, record)
    assert not store.list_instances()[0]["armed"]
    assert store.prune_stale(0)[0] == 1


def test_activity_does_not_extend_cross_namespace_listener_ttl(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(presence.time, "time", lambda: now)
    store = presence.PresenceStore(tmp_path, "host")
    monkeypatch.setattr(presence, "pid_namespace", lambda: "sandbox")
    listener = store.touch("pi", armed=True, channels=["x"], doorbell={"kind": "poll", "host": "host"}, ttl=10)
    now += 5
    store.refresh_listener(listener)
    monkeypatch.setattr(presence, "pid_namespace", lambda: "outside")
    monkeypatch.setattr(presence.psutil, "pid_exists", lambda _pid: pytest.fail("cross-namespace PID lookup"))
    now += 6
    activity = store.touch("pi", instance_id=listener["instanceId"])
    assert activity["lastSeen"] == 111
    assert activity["listeners"][listener["listenerId"]]["listenerSeen"] == 105
    assert store.list_instances()[0]["status"] == "armed"
    assert store.list_instances(now=116)[0]["status"] == "recent"
    now = 117
    assert not store.touch("pi", instance_id=listener["instanceId"])["listeners"]


def test_legacy_presence_heartbeats_survive_ordinary_activity(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(presence.time, "time", lambda: now)
    monkeypatch.setattr(presence, "pid_namespace", lambda: "outside")
    monkeypatch.setattr(presence.psutil, "pid_exists", lambda _pid: pytest.fail("cross-namespace PID lookup"))
    store = presence.PresenceStore(tmp_path, "host")
    instance = "pi:host:legacy"
    path = store.path(instance)
    old_sock = tmp_path / "old.sock"
    atomic_json(path, {
        "instanceId": instance, "node": "host", "armed": True, "pid": 42, "pidNamespace": "old-sandbox",
        "listenerId": "old-listener", "channels": ["coord"], "socketPaths": [str(old_sock)],
        "armedAt": 550, "lastSeen": 950, "ttl": 300,
    })
    assert store.list_instances()[0]["armed"]
    for heartbeat in (1_220, 1_490, 1_760):
        # The old waiter refreshes its original header after prior activity.
        now = heartbeat
        atomic_json(path, {**json.loads(path.read_bytes()), "lastSeen": heartbeat})
        now = heartbeat + 60
        touched = store.touch("pi", instance_id=instance)
        assert "listeners" not in touched
        assert touched["lastSeen"] == heartbeat and touched["activitySeen"] == now
        assert store.list_instances()[0]["armed"]
        assert list(store.doorbell_paths("coord")) == [old_sock]

    now = 2_061
    touched = store.touch("pi", instance_id=instance)
    assert touched["lastSeen"] == 1_760 and touched["activitySeen"] == now
    assert store.list_instances()[0]["status"] == "recent"
    assert store.prune_stale(100)[0] == 0


def test_converted_legacy_presence_preserves_owner_heartbeats_without_activity_extension(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(presence.time, "time", lambda: now)
    monkeypatch.setattr(presence, "pid_namespace", lambda: "outside")
    monkeypatch.setattr(presence.psutil, "pid_exists", lambda _pid: pytest.fail("cross-namespace PID lookup"))
    store = presence.PresenceStore(tmp_path, "host")
    instance = "pi:host:converted-legacy"
    path = store.path(instance)
    old_sock = tmp_path / "old.sock"
    # Record converted into nested listeners format while an older waiter still owns it.
    atomic_json(path, {
        "instanceId": instance, "node": "host", "armed": True, "pid": 42, "pidNamespace": "old-sandbox",
        "listenerId": "old-listener", "channels": ["coord"], "socketPaths": [str(old_sock)],
        "armedAt": 550, "lastSeen": 960, "ttl": 300,
        "listeners": {
            "old-listener": {
                "node": "host", "pid": 42, "pidNamespace": "old-sandbox", "ttl": 300,
                "armedAt": 550, "listenerSeen": 950, "listenerChannels": ["coord"],
                "socketPaths": [str(old_sock)],
            },
        },
    })
    # Legacy waiter refreshes top-level lastSeen without touching nested listenerSeen or activitySeen.
    now = 1_200.0
    atomic_json(path, {**json.loads(path.read_bytes()), "lastSeen": 1_200.0})
    now = 1_260.0
    assert store.list_instances()[0]["status"] == "armed"
    touched = store.touch("pi", instance_id=instance)
    assert touched["listeners"]["old-listener"]["listenerSeen"] == 1_200.0
    assert touched["activitySeen"] == 1_260.0
    assert store.list_instances()[0]["status"] == "armed"
    assert list(store.doorbell_paths("coord")) == [old_sock]
    # Subsequent ordinary activity without any legacy heartbeat must NOT extend TTL past 1200 + 300.
    now = 1_450.0
    store.touch("pi", instance_id=instance)
    now = 1_501.0
    assert store.list_instances()[0]["status"] == "recent"
    assert not store.touch("pi", instance_id=instance)["listeners"]
