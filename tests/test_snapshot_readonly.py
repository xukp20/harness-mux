import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_mux import observe, runtime, snapshot, socket_acl, state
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
        self.indexed = indexed
        self.calls = []

    async def request(self, method, params):
        self.calls.append(method)
        row = {"id": "tid", "sessionId": "wrong", "modelProvider": "p", "preview": "SECRET",
               "status": {"type": "active", "activeFlags": ["waitingOnApproval", "SECRET"]}}
        if method == "thread/list":
            assert self.indexed and params["useStateDbOnly"] is True
            return {"data": [row], "nextCursor": "more"}
        if method == "thread/loaded/list":
            return {"data": ["tid"]}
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


@pytest.mark.parametrize("agent,expected", [
    ("codex_cli_rs/0.177.3 (Linux)", True), ("old/0.1 client/0.177.3", False),
    ("codex/0.177.30", False), ("", False), (None, False),
])
async def test_handshake_only_uses_actual_server(monkeypatch, agent, expected):
    async def initialize(*a):
        return {"userAgent": agent}

    monkeypatch.setattr(observe.Rpc, "request", initialize)
    conn = observe._ExistingRpc("fake", "")
    await conn.request("initialize", {})
    assert conn.indexed is expected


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
    monkeypatch.setattr(observe, "_ExistingRpc", lambda *a: pytest.fail("connected"))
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

    monkeypatch.setattr(observe, "_ExistingRpc", Connection)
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
