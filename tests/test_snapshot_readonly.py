import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from harness_mux import observe, runtime, snapshot, socket_acl, state, ui
from harness_mux.config import ConfigUsageError
from harness_mux.drivers import runner
from harness_mux.drivers.store import SessionOverlayStore
from harness_mux.inbox import CursorStore
from harness_mux.mail import MailStore
from harness_mux.presence import PresenceStore


@pytest.fixture
def args(tmp_path, monkeypatch):
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(tmp_path / "runtime"))
    return {k: str(tmp_path / k) for k in ("home", "stateDir", "busDir", "appSocket", "configFile")}


def guard(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("observation performed a business write, probe or lock")

    for mod, names in (
        (runtime.Runtime, "__init__ _provider_locks _managed_endpoint endpoint_for_thread"),
        (runtime, "private_dir private_socket_directory locked"),
        (state.FileLock, "acquire"), (state, "atomic_json private_dir"),
        (runner, "inspect_session_liveness reconcile_session_liveness"),
        (SessionOverlayStore, "lock_session update_session lookup_receipt append_event"),
        (socket_acl, "ensure_private_socket_directory"), (PresenceStore, "touch refresh_listener"),
        (CursorStore, "__init__ lease apply_commit stage_commit ack_inbox"),
        (MailStore, "_register_reader_if_new ack"), (asyncio, "create_subprocess_exec"),
        (Path, "mkdir chmod write_text write_bytes touch unlink"),
    ):
        for name in names.split():
            monkeypatch.setattr(mod, name, forbidden)


def fingerprint(root):
    return {p.relative_to(root): (p.stat().st_mode, p.stat().st_mtime_ns,
                                 hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in root.rglob("*")}


async def test_empty_root_is_never_created(tmp_path, args, monkeypatch):
    guard(monkeypatch)
    result = await snapshot.handle_rpc("snapshot.get", args)
    assert result["sessions"] == [] and result["failedSources"] == ["codex"]
    assert not list(tmp_path.iterdir())


async def test_read_only_projection_and_no_repair(args, tmp_path, monkeypatch):
    secret = "SECRET_SENTINEL"
    for name, record in {
        "stateDir/sessions/pi/a/session.json": dict(sessionId="a", status="running", activeTurnId="t",
                                                    runnerPid=42, runnerPidCreated=3, acpEnv=secret,
                                                    title=secret, cwd=secret, lastAssistantPreview=secret),
        "stateDir/sessions/pi/a/session.lock": {},
        "stateDir/sessions/pi/a/events.jsonl": {"text": secret},
        "stateDir/receipts/old.json": {"status": "running"},
        "busDir/inboxes/a.meta.json": {"channel": "main", "detail": secret},
        "busDir/presence/a.json": {"instanceId": "id", "agent": "tester", "doorbell": secret},
        "busDir/mail/lab/readers.json": {"readers": ["existing"]},
        "busDir/cursors/user.json": {"seq": 31},
    }.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
        path.chmod(0o400)
    before = fingerprint(tmp_path)
    monkeypatch.setattr(snapshot, "pid_matches_alive", lambda *a: False)
    guard(monkeypatch)
    result = await snapshot.handle_rpc("snapshot.get", dict(args, harness="pi"))
    assert fingerprint(tmp_path) == before
    assert secret not in json.dumps(result)
    assert result["sessions"][0]["liveness"] == "unknown"
    assert result["sessions"][0]["turnStatus"] == "inProgress"
    assert result["inboxChannels"] == ["main"] and result["mailScopes"] == ["lab"]
    assert result["presence"][0]["instanceId"] == "id"


class Native:
    def __init__(self, indexed=True):
        self.server_user_agent = "codex_cli_rs/0.178.0" if indexed else None
        self.calls = []

    async def request(self, method, params):
        self.calls.append(method)
        row = {"id": "tid", "sessionId": "wrong", "modelProvider": "p", "preview": "SECRET",
               "status": {"type": "active", "activeFlags": ["waitingOnApproval", "SECRET"]}}
        if method == "thread/list":
            assert self.server_user_agent and params["useStateDbOnly"] is True
            return {"data": [row], "nextCursor": "more"}
        if method == "thread/loaded/list":
            return {"data": ["tid"]}
        if method == "thread/turns/list":
            return {"data": []}
        if method == "thread/read":
            assert params == {"threadId": "tid", "includeTurns": False}
            return {"thread": row}
        pytest.fail(method)


@pytest.mark.parametrize("count,indexed", [(1, True), (1, False), (2, True)])
async def test_verified_index_loaded_and_ambiguity(count, indexed, monkeypatch, args):
    clients = [Native(indexed) for _ in range(count)]

    @asynccontextmanager
    async def fake(*a, **kw):
        yield [(SimpleNamespace(provider="p"), c) for c in clients]

    monkeypatch.setattr(observe, "open_existing", fake)
    result = await snapshot.handle_rpc("snapshot.get", dict(args, harness="codex"))
    assert "SECRET" not in json.dumps(result)
    if count == 2:
        assert not result["sessions"] and "doubleLoaded" in result["warnings"]
    else:
        row, = result["sessions"]
        assert row["sessionId"] == "tid" and row["attention"] == "approval"
        assert ("thread/list" in clients[0].calls) == indexed
        assert ("indexUnsupported" in result["warnings"]) != indexed


@pytest.mark.parametrize("op,fields", [
    ("snapshot.get", {"node": "all"}), ("snapshot.get", {"limit": True}),
    ("snapshot.get", {"limit": 201}), ("snapshot.get", {"cursor": "a" * 4097}),
    ("snapshot.tail", {"sessionId": "../x"}), ("snapshot.tail", {"sessionId": "last"}),
    ("snapshot.tail", {"sessionId": "x", "waitSeconds": float("nan")}),
    ("snapshot.tail", {"sessionId": "x", "waitSeconds": -1}),
    ("snapshot.tail", {"sessionId": "x", "consumer": "ui"}),
    ("snapshot.tail", {"sessionId": "x", "cursor": "opaque"}),
    ("snapshot.tail", {"sessionId": "x", "harness": "all"}),
    ("snapshot.write", {}),
])
async def test_invalid_rpc_before_any_io(op, fields, monkeypatch):
    monkeypatch.setattr(observe, "on_disk", lambda *a: pytest.fail("unexpected IO"))
    with pytest.raises(ConfigUsageError):
        await snapshot.handle_rpc(op, {"harness": "pi", **fields})


async def test_unsafe_app_path_not_opened(args, monkeypatch):
    Path(args["appSocket"]).write_bytes(b"not a socket")
    monkeypatch.setattr(observe, "Rpc", lambda *a: pytest.fail("connected"))
    result = await snapshot.handle_rpc("snapshot.get", args)
    assert set(result["warnings"]) & {"unsafeEndpoint", "proxyUnsupported"}


@pytest.mark.skipif(not hasattr(observe.os, "getuid"), reason="Unix socket discovery")
async def test_managed_path_process_and_server_identity_must_agree(tmp_path, args, monkeypatch):
    resolved = snapshot.resolve_state_dir(**snapshot.paths(args))
    seed = f"{resolved['codexHome']}\0{resolved['effectiveStateDir']}\0{observe.os.getuid()}"
    root = tmp_path / "runtime" / (observe.RUNTIME_PREFIX + state.key(seed)[:12])
    root.mkdir(mode=0o700, parents=True)
    socket = root / (state.key("p")[:12] + ".sock")
    record = root / (state.key("p") + ".json")
    record.write_text(json.dumps({"socket": str(socket), "pid": 42, "provider": "p", "owned": True}))
    monkeypatch.setattr(observe, "_trusted_socket", lambda p: p == socket)
    monkeypatch.setattr(runtime.Runtime, "process_matches", staticmethod(lambda rec: rec["pid"] == 42))
    monkeypatch.delenv("HMUX_FORCE_PROXY", raising=False)
    monkeypatch.delenv("CPR_FORCE_PROXY", raising=False)
    closed = []
    provider = ["p"]

    class Connection:
        def __init__(self, path, binary, timeout):
            assert path == str(socket) and not binary

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closed.append(True)

        async def request(self, method, params):
            assert method == "config/read" and not params["includeLayers"]
            return {"config": {"model_provider": provider[0]}}

    monkeypatch.setattr(observe, "Rpc", Connection)
    guard(monkeypatch)
    for actual in ("p", "wrong"):
        provider[0] = actual
        async with observe.open_existing(resolved, app_socket=args["appSocket"]) as pairs:
            assert bool(pairs) == (actual == "p")
    assert len(closed) == 2


async def test_proxy_mode_fails_closed(monkeypatch, args):
    monkeypatch.setenv("HMUX_FORCE_PROXY", "1")
    guard(monkeypatch)
    result = await snapshot.handle_rpc("snapshot.get", args)
    assert "proxyUnsupported" in result["warnings"]


class NativeThread:
    """Native metadata has a thread status but no turn ID or turn status."""

    server_user_agent = "codex_cli_rs/0.177.3"

    def __init__(self, provider="p"):
        self.provider = provider
        self.status = "active"
        self.turn_status = "inProgress"
        self.loaded = ["T"]
        self.calls = []

    async def request(self, method, params):
        self.calls.append((method, params))
        row = {"id": "T", "modelProvider": self.provider, "status": {"type": self.status}}
        if method == "thread/loaded/list":
            return {"data": self.loaded}
        if method == "thread/list":
            return {"data": [row]}
        if method == "thread/read":
            assert params == {"threadId": "T", "includeTurns": False}
            return {"thread": row}
        if method == "thread/turns/list":
            assert params["threadId"] == "T" and params["limit"] == 1
            assert not params.get("cursor") and params["sortDirection"] == "desc"
            turn = {"id": "U", "status": self.turn_status, "items": [{"text": "SECRET"}]}
            return {"data": [turn] if self.turn_status else [], "nextCursor": "never-follow"}
        pytest.fail(method)


def native_endpoints(monkeypatch, *clients):
    @asynccontextmanager
    async def opened(*args, **kwargs):
        yield [(SimpleNamespace(provider=c.provider), c) for c in clients]

    monkeypatch.setattr(observe, "open_existing", opened)


@pytest.mark.parametrize("terminal", ["completed", "failed", None])
@pytest.mark.parametrize("still_loaded", [True, False])
async def test_native_turn_transition(monkeypatch, args, terminal, still_loaded):
    from harness_mux.snapshot_events import diff

    client = NativeThread()
    native_endpoints(monkeypatch, client)
    query = dict(args, harness="codex")
    old = dict(await snapshot.handle_rpc("snapshot.get", query), routeNode="lab")
    assert old["sessions"][0]["turnStatus"] == "inProgress"
    client.status, client.turn_status = "idle", terminal
    if not still_loaded:
        client.loaded = []
        query["previousActive"] = ["T"]
    current = dict(await snapshot.handle_rpc("snapshot.get", query), routeNode="lab")
    assert [e["kind"] for e in diff(old, current)] == ([terminal] if terminal else [])
    assert not diff(current, current) and "SECRET" not in json.dumps(current)
    assert sum(m == "thread/turns/list" for m, _ in client.calls) == 2


@pytest.mark.parametrize("cursor", [None, "next"])
@pytest.mark.parametrize("provider", [None, "p"])
async def test_double_loaded_precedes_filters(monkeypatch, args, provider, cursor):
    clients = NativeThread(), NativeThread("other")
    native_endpoints(monkeypatch, *clients)
    query = dict(args, harness="codex", provider=provider)
    result = await snapshot.handle_rpc("snapshot.get", dict(query, cursor=cursor))
    assert result["sessions"] == [] and "doubleLoaded" in result["warnings"]
    with pytest.raises(observe.Unsupported, match="doubleLoaded"):
        await snapshot.handle_rpc("snapshot.tail", dict(query, sessionId="T"))
    for client in clients:
        assert sum(m == "thread/loaded/list" for m, _ in client.calls) == 2
        assert not any(m in ("thread/read", "thread/turns/list") for m, _ in client.calls)


@pytest.mark.parametrize("exhausted", [True, False])
async def test_loaded_ownership_checks_later_pages_or_fails_closed(monkeypatch, args, exhausted):
    class Paged(NativeThread):
        async def request(self, method, params):
            if method == "thread/loaded/list" and (exhausted or not params["cursor"]):
                self.calls.append((method, params))
                return {"data": ["other-id"], "nextCursor": "page-2"}
            return await super().request(method, params)

    first, second = NativeThread(), Paged("second")
    native_endpoints(monkeypatch, first, second)
    query = dict(args, harness="codex", provider="p")
    result = await snapshot.handle_rpc("snapshot.get", dict(query, cursor="catalog-page"))
    reason = "incompleteCoverage" if exhausted else "doubleLoaded"
    assert not result["sessions"] and reason in result["warnings"]
    with pytest.raises(observe.Unsupported, match=reason):
        await snapshot.handle_rpc("snapshot.tail", dict(query, sessionId="T"))
    assert 4 <= len(second.calls) <= 6
    assert not any(m in ("thread/read", "thread/turns/list") for m, _ in first.calls + second.calls)


async def test_latest_turn_budget_and_no_cold_scan(monkeypatch, args):
    class Many(NativeThread):
        async def request(self, method, params):
            self.calls.append((method, params))
            if method == "thread/loaded/list":
                return {"data": [str(i) for i in range(50)]}
            if method == "thread/list":
                return {"data": [{"id": "cold", "status": {"type": "idle"}}]}
            if method == "thread/read":
                assert not params["includeTurns"]
                return {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}
            if method == "thread/turns/list":
                assert params["threadId"] != "cold" and params["limit"] == 1
                return {"data": [{"id": "U", "status": "completed"}], "nextCursor": "older"}
            pytest.fail(method)

    client = Many()
    native_endpoints(monkeypatch, client)
    result = await snapshot.handle_rpc("snapshot.get", dict(args, harness="codex", limit=51, previousActive=["49"]))
    requested = [params["threadId"] for method, params in client.calls if method == "thread/turns/list"]
    assert len(requested) == 16 and requested[0] == "49"
    assert "incompleteCoverage" in result["warnings"]


async def test_live_event_tracks_active_to_unloaded_idle(monkeypatch, args):
    client = NativeThread()
    native_endpoints(monkeypatch, client)
    events = []

    async def samples(routes, fetch, **kwargs):
        for i in (1, 2):
            result = await fetch("local")
            yield {"routeNode": "local", "refresh": i, "health": "ok", "result": result,
                   "receivedMono": i, "startedAt": i, "receivedAt": i, "rttMs": 0}
            client.loaded, client.status, client.turn_status = [], "idle", "completed"
        await asyncio.Future()

    def emit(event):
        events.append(event)
        raise BrokenPipeError

    monkeypatch.setattr(observe, "iter_node_results", samples)
    monkeypatch.setattr(ui, "_emit", emit)
    options = SimpleNamespace(command="snapshot", format="jsonl", events=True, timeout=2, harness="codex",
                              provider=None, limit=10, home=args["home"], config_file=args["configFile"],
                              state_dir=args["stateDir"], bus_dir=args["busDir"])
    assert await asyncio.wait_for(ui.run(options, node_arg="local"), 2) == 0
    assert [event["kind"] for event in events] == ["completed"]


@pytest.mark.parametrize("cause", ["budget", "read_failure"])
async def test_terminal_baseline_survives_missing_turns(monkeypatch, args, cause):
    from harness_mux.snapshot_events import EventStream

    idle = [f"idle-{i}" for i in range(16 if cause == "budget" else 1)]
    busy = [f"busy-{i}" for i in range(16)] if cause == "budget" else []

    class Threads(NativeThread):
        async def request(self, method, params):
            if method == "thread/list":
                return {"data": []}
            if method == "thread/loaded/list":
                return {"data": idle + busy if refresh == 2 else idle}
            sid = params["threadId"]
            if method == "thread/read":
                state = "active" if sid in busy else "idle"
                return {"thread": {"id": sid, "status": {"type": state}}}
            assert method == "thread/turns/list" and params["limit"] == 1
            if refresh == 2 and cause == "read_failure":
                raise TimeoutError
            tid = "new" if refresh == 4 and sid == idle[0] else "original"
            return {"data": [{"id": tid, "status": "inProgress" if sid in busy else "completed"}]}

    native_endpoints(monkeypatch, Threads())
    stream = EventStream(clock=lambda: refresh * 10)
    for refresh in range(1, 6):
        data = await snapshot.handle_rpc("snapshot.get", dict(args, harness="codex", limit=32))
        stream.feed(dict(data, routeNode="lab", refresh=refresh))
        if refresh == 2:
            assert "incompleteCoverage" in data["warnings"]
            assert len(data["sessions"]) == len(idle) + len(busy)
            assert all(r["turnId"] is None and r["turnStatus"] is None
                       for r in data["sessions"] if r["sessionId"] in idle)
            assert all((r["turnId"], r["turnStatus"]) == ("original", "completed")
                       for r in stream.frames["lab"]["sessions"] if r["sessionId"] in idle)
        if refresh == 4:
            assert list(stream.pending) == [("lab", "codex", idle[0])]
            assert (await stream.get())["kind"] == "completed"
        assert not stream.pending and not stream.lost


@pytest.mark.skipif(not hasattr(observe.os, "getuid"), reason="POSIX Unix socket discovery")
def test_trusted_app_socket_allows_private_symlink_and_rejects_untrusted_target():
    import socket as sockmod
    import tempfile

    with tempfile.TemporaryDirectory(prefix="hmux-s-") as td:
        base = Path(td)
        link_dir = base / "ctrl"
        link_dir.mkdir(mode=0o700)
        daemon_dir = base / "d"
        daemon_dir.mkdir(mode=0o700)
        target = daemon_dir / "a.sock"
        srv = sockmod.socket(sockmod.AF_UNIX, sockmod.SOCK_STREAM)
        try:
            srv.bind(str(target))
            link = link_dir / "app.sock"
            link.symlink_to(target)
            assert observe._trusted_app_socket(link) == target.resolve()

            # Non-private target directory must be rejected.
            daemon_dir.chmod(0o755)
            assert observe._trusted_app_socket(link) is None
            daemon_dir.chmod(0o700)

            # Non-private link parent directory must be rejected.
            link_dir.chmod(0o755)
            assert observe._trusted_app_socket(link) is None
            link_dir.chmod(0o700)

            # Symlink to a regular file must be rejected.
            regular = daemon_dir / "not-a-sock"
            regular.write_text("x", encoding="utf-8")
            bad_link = link_dir / "bad.sock"
            bad_link.symlink_to(regular)
            assert observe._trusted_app_socket(bad_link) is None
        finally:
            srv.close()


@pytest.mark.skipif(not hasattr(observe.os, "getuid"), reason="POSIX Unix socket discovery")
def test_discover_missing_managed_runtime_dir_has_no_spurious_unsafe_warning(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    state_dir = home / "provider-runtime"
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(tmp_path / "missing-rt"))
    warnings = []
    endpoints = observe._discover({"codexHome": home, "effectiveStateDir": state_dir}, None, warnings)
    assert endpoints == []
    assert "unsafeEndpoint" not in warnings


@pytest.mark.parametrize("field,values", [
    ("attention", ("approval", "needs_input")),
    ("nativeStatus", ("active", "running", "inProgress")),
    ("turnStatus", ("active", "running", "inProgress")),
])
def test_state_filters(field, values):
    for value in values:
        assert ui._matches_state({field: value}, "active")
    assert not ui._matches_state({field: "completed"}, "active")
    assert ui._matches_state({field: "idle"}, "loaded")
    if field != "attention":
        assert not ui._matches_state({field: "notLoaded"}, "loaded")


@pytest.mark.parametrize("mode,expected", [
    (None, ["cold", "idle", "busy", "waiting"]),
    ("all", ["cold", "idle", "busy", "waiting"]),
    ("loaded", ["idle", "busy", "waiting"]),
    ("active", ["busy", "waiting"]),
])
async def test_snapshot_and_piped_ui_state(mode, expected, monkeypatch, args, capsys):
    parser = argparse.ArgumentParser()
    ui.add_parser(parser.add_subparsers(dest="command"))
    sessions = [
        dict(harness="codex", sessionId="cold", nativeStatus="notLoaded"),
        dict(harness="pi", sessionId="idle", nativeStatus="idle"),
        dict(harness="pi", sessionId="busy", nativeStatus="running"),
        dict(harness="codex", sessionId="waiting", activeFlags=["waitingOnUserInput"]),
    ]

    async def fetch(op, params):
        assert op == "snapshot.get" and "state" not in params
        return dict(schemaVersion=1, sampledAt=1, sessions=sessions, inboxChannels=["demo"])

    monkeypatch.setattr(snapshot, "handle_rpc", fetch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    for command in (["snapshot"], ["snapshot", "--format", "jsonl"], ["snapshot", "--format", "text"], ["ui"]):
        options = parser.parse_args(command + (["--state", mode] if mode else []))
        assert options.state == mode
        options.home, options.config_file = args["home"], args["configFile"]
        assert await ui.run(options, node_arg="local") == 0
        output = capsys.readouterr().out
        assert "demo" in output and "filter:" not in output
        if getattr(options, "format", "text") == "text":
            assert [r["sessionId"] for r in sessions if ":" + r["sessionId"] in output] == expected
        else:
            if options.format == "jsonl":
                pending, frame = map(json.loads, output.splitlines())
                assert pending["health"] == "pending" and "sessions" not in pending
            else:
                frame, = json.loads(output)["nodes"]
            assert [r["sessionId"] for r in frame["sessions"]] == expected


@pytest.mark.parametrize("mode", ["loaded", "active"])
async def test_event_stream_rejects_filtered_state(mode):
    with pytest.raises(ConfigUsageError, match="--state all"):
        await ui.run(SimpleNamespace(command="snapshot", events=True, format="jsonl", state=mode, timeout=1))


@pytest.mark.skipif(os.name == "nt", reason="POSIX stdin")
def test_keys_drain_and_decode_split_sequences(monkeypatch):
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb", buffering=0) as send:
        monkeypatch.setattr(sys, "stdin", stdin)
        pending = bytearray()
        send.write(b"\x1b[A\x1b[B\x1b[5~\x1b[6~\x1b[H\x1b[F\x1b[1~\x1b[4~")
        send.write(b"\x1bOA\x1bOB\x1bOH\x1bOF\x1b[?25h\x1b[?3H\x1b[1;9q\x1b[15~\x1bOPjk")
        assert ui._keys(pending) == ["up", "down", "pgup", "pgdn", "home", "end", "home", "end",
                                     "up", "down", "home", "end", "j", "k"]
        assert ui._keys(pending) == []
        send.write(b"\x1b")
        assert ui._keys(pending) == []
        send.write(b"[12;")
        assert ui._keys(pending) == []
        send.write(b"34fj\xe4")
        assert ui._keys(pending) == ["j"]
        send.write(b"\xb8\xad\x1b")
        assert ui._keys(pending) == ["中"]
        assert ui._keys(pending) == ["\x1b"]


def test_windows_drain_extended_keys(monkeypatch):
    chars = list("\xe0H\0P\xe0I\0Q\xe0G\0O\0Kx")
    monkeypatch.setattr(ui, "os", SimpleNamespace(name="nt"))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: bool(chars), getwch=lambda: chars.pop(0)))
    assert ui._keys() == ["up", "down", "pgup", "pgdn", "home", "end", "x"]
    assert not chars


@pytest.mark.skipif(os.name == "nt", reason="POSIX stdin")
async def test_input_wakeup_and_fallback(monkeypatch):
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb", buffering=0) as send:
        monkeypatch.setattr(sys, "stdin", stdin)
        with ui._input_wakeup(wake) as timeout:
            assert timeout == .2
            send.write(b"j" * 4096)
            await asyncio.wait_for(wake.wait(), 1)
            assert ui._keys() == ["j"] * 4096
        assert not loop.remove_reader(reader)

        def unsupported(*args):
            raise PermissionError

        monkeypatch.setattr(loop, "add_reader", unsupported)
        with ui._input_wakeup(wake) as timeout:
            assert timeout == .02
