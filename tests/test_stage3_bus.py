"""Stage 3 messaging runs through the CLI and RPC without a Codex runtime."""
import asyncio
import errno
import json
import os
from pathlib import Path
import socket
import tempfile
import time

import pytest

from harness_mux import cli, inbox, presence, rpc, runtime
from harness_mux.inbox import InboxDoorbell, InboxStore, doorbell_prefix, poke_doorbells
from harness_mux.state import atomic_json, key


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
        atomic_json(root / "receipts" / "old.json", {"state": "succeeded"})
        atomic_json(root / "commits" / "cmt-old.json", {"committed": True})
    atomic_json(state / "watches" / "done.json", {"state": "finished"})
    result = _cli(capsys, ["gc", "--bus-only", "--max-age-days", "0"])
    assert result["receiptsFilesRemoved"] == result["commitsFilesRemoved"] == 1
    assert (state / "receipts/old.json").exists()
    assert (state / "commits/cmt-old.json").exists()
    result = _cli(capsys, ["gc", "--max-age-days", "0"])
    assert result["receiptsFilesRemoved"] == result["watchesFilesRemoved"] == result["commitsFilesRemoved"] == 1


def test_legacy_split_bus_retry_uses_retained_event(isolated_bus, capsys):
    _, state, bus = isolated_bus
    store = InboxStore(bus, bus / "unused")
    old = asyncio.run(store.push("coord", kind="done", summary="before upgrade", request_id="legacy"))
    retry = _cli(capsys, ["inbox", "push", "--channel", "coord", "--kind", "done",
                         "--summary", "before upgrade", "--request-id", "legacy"])
    assert retry["reusedReceipt"] and retry["id"] == old["id"]
    assert store.latest_seq("coord") == old["seq"]
    assert not list(state.iterdir())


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
    with tempfile.TemporaryDirectory(prefix="hmux-") as path:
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
    record["lastSeen"] = time.time() - 60
    atomic_json(path, record)
    assert not store.list_instances()[0]["armed"]
    assert store.prune_stale(0)[0] == 1
