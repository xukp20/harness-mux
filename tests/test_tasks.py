import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_mux import cli, rpc, runtime as runtime_mod
from harness_mux.config import ConfigUsageError
from harness_mux.drivers import UnsupportedCapabilityError
from harness_mux.drivers.codex import CodexDriver
from harness_mux.nodes import NodeRegistry, NodeSpec

from codex_provider_runtime.cli import parser, run, status_code
from codex_provider_runtime.runtime import RuntimeFailure, Runtime
from codex_provider_runtime.state import FileLock, atomic_json, key, read_json
from codex_provider_runtime.tasks import Tasks, select_name
from codex_provider_runtime.transport import RpcError, TransportError


def test_exact_name_and_ambiguity():
    rows = [{"id": "1", "name": "Review", "modelProvider": "a"},
            {"id": "2", "name": "Review followup", "modelProvider": "b"}]
    assert select_name(rows, "Review")["id"] == "1"
    assert select_name(rows, "FOLLOWUP")["id"] == "2"
    with pytest.raises(RuntimeFailure, match="exactly one"):
        select_name(rows, "rev")
    with pytest.raises(RuntimeFailure, match="exactly one"):
        select_name(rows, "missing")


@pytest.fixture
def legacy_provider(tmp_path, monkeypatch):
    home, state, run_root = tmp_path / "codex", tmp_path / "custom-state", tmp_path / "run"
    home.mkdir()
    (home / "config.toml").write_text("[model_providers.fixture]\nname='fixture'\n")
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(run_root))
    monkeypatch.setenv("CPR_RUNTIME_DIR", str(run_root))
    service = Runtime(home=home, binary=sys.executable, state_dir=state, config_path=tmp_path / "config.json")
    service._app_checked = True
    user = str(os.getuid() if hasattr(os, "getuid") else Path.home())
    legacy = run_root / ("cpr-" + key(str(state) + user)[:12])
    socket_path = legacy / (key("fixture")[:12] + ".sock")
    pid = 321
    record_path = legacy / (key("fixture") + ".json")
    atomic_json(record_path,
                {"owned": True, "pid": pid, "created": 123.0, "provider": "fixture",
                 "socket": str(socket_path), "binary": sys.executable})
    fixture_process = SimpleNamespace(
        create_time=lambda: 123.0, cmdline=lambda: ["codex", "app-server", f"unix://{socket_path}"],
        environ=lambda: {"CODEX_HOME": str(home)},
    )
    monkeypatch.setattr(runtime_mod.psutil, "pid_exists", lambda value: value == pid)
    monkeypatch.setattr(runtime_mod.psutil, "Process", lambda value: fixture_process)
    monkeypatch.setattr(runtime_mod.subprocess, "Popen", lambda *a, **kw: pytest.fail("A second provider server was started"))
    monkeypatch.setattr(service, "app", AsyncMock(side_effect=TransportError("isolated App is offline")))
    assert service.legacy_run == legacy and service.run != legacy
    return service, record_path, socket_path, pid, fixture_process


@pytest.mark.parametrize("outcome", ["reuse", "foreign-home", "provider-mismatch"])
async def test_v041_provider_endpoint_reused_only_with_verified_identity(legacy_provider, monkeypatch, outcome):
    service, _, socket_path, pid, fixture_process = legacy_provider
    if outcome == "foreign-home":
        fixture_process.environ = lambda: {"CODEX_HOME": str(service.home.with_name("other"))}

    async def probe(endpoint):
        assert endpoint.socket == str(socket_path)
        if outcome == "provider-mismatch":
            raise RuntimeFailure("Endpoint provider mismatch")
        return endpoint

    monkeypatch.setattr(service, "_probe", probe)
    if outcome == "reuse":
        result = await service.endpoint("fixture")
        assert result.owned and result.pid == pid and result.socket == str(socket_path)
    else:
        with pytest.raises(RuntimeFailure, match=r"v0\.4\.1 managed provider fixture"):
            await service.endpoint("fixture")
    assert not service.record_path("fixture").exists()


@pytest.mark.parametrize("start", [False, True])
async def test_healthy_current_provider_skips_contended_legacy_lock(legacy_provider, monkeypatch, start):
    service, legacy_record, _, pid, fixture_process = legacy_provider
    current_record = service.record_path("fixture")
    current_socket = current_record.with_name(key("fixture")[:12] + ".sock")
    atomic_json(current_record, {
        "provider": "fixture", "socket": str(current_socket), "binary": sys.executable,
        "owned": True, "pid": pid, "created": 123.0,
    })
    fixture_process.cmdline = lambda: ["codex", "app-server", f"unix://{current_socket}"]
    real_locked = runtime_mod.locked
    probed = []

    def nonblocking_lock(path):
        return real_locked(path, timeout=0)

    async def probe(endpoint):
        assert endpoint.socket == str(current_socket)
        probed.append(endpoint.socket)
        with pytest.raises(TimeoutError):
            with FileLock(current_record.with_suffix(".lock"), timeout=0):
                pytest.fail("Current record lock was released before probing")
        return endpoint

    monkeypatch.setattr(runtime_mod, "locked", nonblocking_lock)
    monkeypatch.setattr(service, "_probe", probe)
    with FileLock(legacy_record.with_suffix(".lock"), timeout=0):
        endpoint = await service.endpoint("fixture", start=start)
    assert endpoint.socket == str(current_socket) and endpoint.owned
    assert probed == [str(current_socket)]


@pytest.mark.parametrize("reachable", [True, False])
async def test_legacy_status_catalog_and_safe_stop(legacy_provider, monkeypatch, reachable):
    service, record_path, socket_path, pid, fixture_process = legacy_provider
    socket_path.touch()
    current_path = service.record_path("fixture")
    atomic_json(current_path, {"owned": False})
    terminated = []

    async def probe(endpoint):
        assert endpoint.socket == str(socket_path)
        if not reachable:
            raise TransportError("isolated legacy endpoint is offline")
        return endpoint

    @asynccontextmanager
    async def rpc(endpoint, **_):
        assert endpoint.socket == str(socket_path)
        yield SimpleNamespace(request=AsyncMock(return_value={"data": []}))

    def terminate():
        with pytest.raises(TimeoutError):
            with FileLock(record_path.with_suffix(".lock"), timeout=0):
                pytest.fail("Legacy stop did not retain the legacy provider lock")
        terminated.append(pid)

    fixture_process.terminate = terminate
    fixture_process.wait = lambda timeout: None
    monkeypatch.setattr(service, "_probe", probe)
    monkeypatch.setattr(runtime_mod.Endpoint, "rpc", rpc)

    rows = await service.status()
    assert [(row["kind"], row["reachable"]) for row in rows] == [("app", False), ("managed", reachable)]
    assert rows[1]["owned"] and rows[1]["pid"] == pid
    if reachable:
        assert (await service.catalog()).socket == str(socket_path)
        assert [ep.socket for ep in await Tasks(service).catalogs()] == [str(socket_path)]
        assert (await service.stop("fixture"))["stopped"]
        assert terminated == [pid]
        assert not record_path.exists() and not socket_path.exists()
    else:
        with pytest.raises(RuntimeFailure, match="No reachable catalog endpoint"):
            await service.catalog()
        with pytest.raises(RuntimeFailure, match="unreachable; cannot check active tasks"):
            await service.stop("fixture")
        assert not terminated and record_path.exists() and socket_path.exists()
    assert current_path.exists()


@pytest.mark.parametrize("old_socket", ["missing", "unreachable", "responding"])
async def test_reused_legacy_pid_blocks_only_if_old_endpoint_responds(legacy_provider, monkeypatch, old_socket):
    service, record_path, socket_path, _, fixture_process = legacy_provider
    fixture_process.create_time = lambda: 456.0
    if old_socket != "missing":
        socket_path.touch()

    class StartRequested(Exception):
        pass

    def start(*_args, **_kwargs):
        raise StartRequested()

    async def probe(endpoint):
        if endpoint.socket == str(socket_path):
            assert old_socket != "missing"
            if old_socket == "responding":
                return endpoint
        raise TransportError("isolated endpoint is unavailable")

    monkeypatch.setattr(service, "_probe", probe)
    monkeypatch.setattr(runtime_mod.subprocess, "Popen", start)
    if old_socket == "responding":
        with pytest.raises(RuntimeFailure, match="endpoint responded without matching process ownership"):
            await service.endpoint("fixture")
    else:
        with pytest.raises(StartRequested):
            await service.endpoint("fixture")
    assert record_path.exists()  # The new runtime never deletes the old process's record.


async def test_receipt_reuses_success_and_rejects_different_body(tmp_path):
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    operation = AsyncMock(return_value={"threadId": "one", "turnId": "turn"})
    a = await tasks.mutate("request", {"message": "first"}, operation)
    b = await tasks.mutate("request", {"message": "first"}, operation)
    assert a["turnId"] == b["turnId"] and b["reusedReceipt"]
    assert operation.await_count == 1
    with pytest.raises(RuntimeFailure, match="different operation"):
        await tasks.mutate("request", {"message": "second"}, operation)
    assert operation.await_count == 1


async def test_receipt_does_not_retry_uncertain_write(tmp_path):
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    operation = AsyncMock(side_effect=TransportError("response lost after send"))
    with pytest.raises(TransportError):
        await tasks.mutate("request", {"message": "one"}, operation)
    with pytest.raises(RuntimeFailure, match="uncertain"):
        await tasks.mutate("request", {"message": "one"}, operation)
    assert operation.await_count == 1


async def test_simultaneous_receipt_only_executes_once(tmp_path):
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    operation = AsyncMock(return_value={"accepted": True})
    results = await asyncio.gather(*(tasks.mutate("same", {"x": 1}, operation) for _ in range(3)))
    assert operation.await_count == 1
    assert sum(bool(r.get("reusedReceipt")) for r in results) == 2


async def test_external_checks_command_after_parsing_and_before_runtime():
    p = parser()
    for tail in [["send", "--thread", "some", "--message", "hello"], ["server", "ensure", "--provider", "a"]]:
        args = p.parse_args(["--external", *tail])
        with pytest.raises(RuntimeFailure, match="sender"):
            await run(args)


async def test_queue_wait_is_rejected_before_any_delivery():
    args = parser().parse_args(["send", "--thread", "some", "--message", "hello", "--mode", "queue", "--wait"])
    with pytest.raises(RuntimeFailure, match="no turn ID"):
        await run(args)


def test_owned_process_identity_cannot_be_a_pid_only():
    import os
    assert Runtime.process_matches({"owned": True, "pid": os.getpid(), "created": 0, "socket": "foreign"}) is False
    assert Runtime.process_matches({"owned": False, "pid": os.getpid()}) is False


def test_terminal_exit_codes():
    assert [status_code({"status": s}) for s in ["completed", "failed", "interrupted", "timeout", "waitingForInput"]] == [0, 3, 4, 5, 6]


def test_json_error_roundtrips_unicode_in_gbk_console(tmp_path):
    import os
    import subprocess
    import sys
    missing = tmp_path/"不存在\u00a0\U0001f9ea.txt"
    result = subprocess.run([sys.executable, "-m", "codex_provider_runtime.cli", "send", "--thread", "unused",
        "--message-file", str(missing)], capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "gbk"})
    assert result.returncode == 1
    error = json.loads(result.stderr.decode("ascii"))["error"]
    assert "不存在" in error and "\U0001f9ea" in error


def test_json_result_roundtrips_unicode_in_gbk_console():
    import io
    from unittest.mock import patch
    from codex_provider_runtime import cli
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="gbk")
    result = {"name": "中文\u00a0\U0001f9ea"}
    with patch.object(cli, "run", AsyncMock(return_value=result)), patch.object(cli.sys, "stdout", stream):
        assert cli.main(["doctor"]) == 0
        stream.flush()
        assert json.loads(buffer.getvalue().decode("ascii")) == result


async def test_managed_start_failure_before_record_reaps_launched_child(tmp_path, monkeypatch):
    import subprocess
    import sys

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text('[model_providers.fixture]\nname="Fixture"\n', encoding="utf-8")
    runtime = Runtime(home=home, binary=sys.executable, app_socket=str(tmp_path / "unused.sock"))
    monkeypatch.setattr(runtime, "app", AsyncMock(side_effect=TransportError("isolated fixture")))
    monkeypatch.setattr(runtime, "_probe", AsyncMock(side_effect=TransportError("isolated fixture")))
    start_child = subprocess.Popen
    children = []

    def spawn_fixture(*args, **kwargs):
        child = start_child([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        children.append(child)
        return child

    def version_timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "Popen", spawn_fixture)
    monkeypatch.setattr(subprocess, "run", version_timeout)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            await runtime.endpoint("fixture")
        assert len(children) == 1 and children[0].returncode is not None
        assert runtime.record("fixture") is None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def test_watcher_launch_failure_is_recorded_and_retryable(tmp_path, monkeypatch):
    import subprocess

    runtime = SimpleNamespace(state=tmp_path, home=tmp_path, binary="fixture", app_socket="fixture.sock")
    tasks = Tasks(runtime)
    attempts = []

    def spawn_fixture(*args, **kwargs):
        attempts.append(args[0])
        if len(attempts) == 1:
            raise OSError("fixture spawn failed")
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(subprocess, "Popen", spawn_fixture)
    args = ({"id": "source"}, "turn", {"id": "destination"}, "request")
    with pytest.raises(OSError, match="fixture spawn failed"):
        tasks.launch_watcher(*args)
    path, = (tmp_path / "watches").glob("*.json")
    failed = read_json(path)
    assert failed["state"] == "failed" and failed["launchFailed"] is True
    assert "fixture spawn failed" in failed["error"]
    retried = tasks.launch_watcher(*args)
    assert retried["watchFile"] == str(path) and retried["watchPid"] == 123
    assert read_json(path)["state"] == "pending"
    assert "launchFailed" not in read_json(path)
    assert len(attempts) == 2


@pytest.fixture
def codex_server(tmp_path, monkeypatch):
    """Exercise the real task/receipt paths with an isolated App Server transcript."""
    row = {"id": "t", "modelProvider": "p", "model": "m", "reasoningEffort": "medium"}
    snapshot = {"thread": row, "model": "m", "reasoningEffort": "medium", "serviceTier": "priority"}
    replies = {
        "thread/loaded/list": {"data": ["t"]},
        "thread/read": {"thread": row},
        "thread/turns/list": {"data": []},
        "thread/start": snapshot,
        "thread/fork": snapshot,
        "thread/settings/update": {},
        "thread/resume": snapshot,
        "turn/start": {"turn": {"id": "turn"}},
    }
    calls = []

    async def request(method, params):
        calls.append((method, params))
        reply = replies[method]
        if method == "thread/read" and params["includeTurns"]:
            reply = replies.get("read_with_turns", reply)
        if isinstance(reply, Exception):
            raise reply
        return dict(reply)

    @asynccontextmanager
    async def connect():
        yield SimpleNamespace(request=request)

    endpoint = SimpleNamespace(provider="p", rpc=connect)
    runtime = SimpleNamespace(state=tmp_path, home=tmp_path, node_id="other", bus_name=None,
                              shared_bus=False, bus_dir=tmp_path, endpoint=AsyncMock(return_value=endpoint))
    tasks = Tasks(runtime)
    tasks.resolve = AsyncMock(return_value=row)
    for module in (cli, rpc):
        monkeypatch.setattr(module, "Runtime", lambda *a, **kw: runtime)
        monkeypatch.setattr(module, "Tasks", lambda rt: tasks)
    monkeypatch.setattr(CodexDriver, "_ensure_tasks", lambda self: tasks)
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("HMUX_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("HMUX_NODE", raising=False)
    monkeypatch.delenv("CPR_NODE", raising=False)
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False,
                            nodes={"other": NodeSpec(name="other", target="other")})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)
    wire, options = [], []

    async def loopback(self, op, args, **kwargs):
        wire.append((op, args))
        options.append(kwargs)
        fields = {k: v for k, v in kwargs.items() if k in {"request_id", "sender", "origin_node", "external"}}
        return await rpc.dispatch_rpc_request(self._build_envelope(op, args, **fields))

    monkeypatch.setattr(rpc.SshTransport, "call", loopback)
    return SimpleNamespace(tasks=tasks, row=row, replies=replies, calls=calls, wire=wire, options=options)


async def test_fork_empty_thread_omits_parent_tier(codex_server):
    s = codex_server
    await s.tasks.create(service_tier="fast")
    assert dict(s.calls)["thread/start"]["serviceTier"] == "fast"
    assert read_json(s.tasks.initial_path("t"))["serviceTier"] == "priority"
    s.row.pop("model")
    s.replies["thread/turns/list"] = RpcError("thread/turns/list", {"message": "list_turns unavailable"})
    assert "serviceTier" not in await s.tasks.resume(s.row)
    assert "thread/resume" not in dict(s.calls)
    s.replies["read_with_turns"] = RpcError("thread/read", {"message": "not materialized"})
    s.replies["thread/fork"] = {"thread": {"id": "child"}, "serviceTier": "flex"}
    child = await s.tasks.create(source=s.row)
    params = dict(s.calls)["thread/fork"]
    assert "serviceTier" not in params and "service_tier" not in params["config"]
    assert params["model"] == "m" and params["config"] == {"model_reasoning_effort": "medium"}
    assert child["serviceTier"] == read_json(s.tasks.initial_path("child"))["serviceTier"] == "flex"


@pytest.mark.parametrize("tier", ["fast", "priority"])
async def test_loaded_resume_updates_only_overrides_then_reads_snapshot(codex_server, tier):
    s = codex_server
    s.tasks.save_context("t", {"model_context_window": 5000})
    result = await s.tasks.resume(s.row, service_tier=tier)
    assert s.calls[-2:] == [
        ("thread/settings/update", {"threadId": "t", "serviceTier": tier}),
        ("thread/resume", {"threadId": "t", "excludeTurns": True}),
    ]
    assert result["serviceTier"] == "priority" and "warning" not in result
    with pytest.raises(RuntimeFailure, match="context limit"):
        await s.tasks.resume(s.row, model="new", context={"model_context_window": 6000})
    assert sum(op == "thread/settings/update" for op, _ in s.calls) == 1


@pytest.mark.parametrize("message", ["not materialized", "list_turns", "no rollout found for thread id t"])
async def test_loaded_resume_without_snapshot(codex_server, message):
    s = codex_server
    s.replies["thread/resume"] = RpcError("thread/resume", {"message": message})
    result = await s.tasks.resume(s.row, effort="persistent", service_tier="fast")
    assert s.calls[-2][1] == {"threadId": "t", "effort": "persistent", "serviceTier": "fast"}
    assert result["settingsUpdated"] and "serviceTier" not in result
    assert result["model"] == "m" and result["effort"] == "persistent"


@pytest.mark.parametrize("option", [{"model": "new"}, {"effort": "custom"}])
async def test_loaded_resume_without_tier_propagates_readback_errors(codex_server, option):
    s = codex_server
    s.replies["thread/resume"] = RpcError("thread/resume", {"code": -32601, "message": "method not found"})
    with pytest.raises(RpcError, match="method not found"):
        await s.tasks.resume(s.row, **option)
    assert s.calls[-2:] == [
        ("thread/settings/update", {"threadId": "t", **option}),
        ("thread/resume", {"threadId": "t", "excludeTurns": True}),
    ]


@pytest.mark.parametrize("code,message,fallback", [
    (-32601, "unsupported", True), (-32600, "unknown variant thread/settings/update", True),
    (-32600, "METHOD NOT FOUND", True), (-32600, "unknown method", True),
    (-32600, "bad params", False), (-32600, "thread not found", False), (-32602, "invalid effort", False),
    (-32600, "unknown variant 'persistent', expected high or low", False),
    (-32600, "thread/settings/update: unknown variant 'persistent', expected high or low", False),
    (-32600, "unknown variant `thread/settings/update`, expected thread/resume", True),
])
async def test_loaded_resume_legacy_fallback(codex_server, code, message, fallback):
    s = codex_server
    s.replies["thread/settings/update"] = RpcError("thread/settings/update", {"code": code, "message": message})
    if not fallback:
        with pytest.raises(RpcError, match=message):
            await s.tasks.resume(s.row, model="new")
        assert "thread/resume" not in dict(s.calls)
        return
    result = await s.tasks.resume(s.row, model="new", effort="high", service_tier="fast")
    assert "thread/settings/update" in result["warning"]
    assert dict(s.calls)["thread/settings/update"] == {
        "threadId": "t", "model": "new", "effort": "high", "serviceTier": "fast"}
    params = dict(s.calls)["thread/resume"]
    assert params["serviceTier"] == "fast" and params["model"] == "new"
    assert params["config"] == {"model_reasoning_effort": "high"}


@pytest.mark.parametrize("tier", [None, "default", "flex"])
@pytest.mark.parametrize("op", ["start", "fork", "resume"])
async def test_cold_tier_and_null_snapshot_warning(codex_server, op, tier):
    s = codex_server
    s.replies["thread/loaded/list"] = {"data": []}
    s.replies["thread/" + op]["serviceTier"] = None
    if op == "resume":
        result = await s.tasks.resume(s.row, service_tier=tier)
    else:
        result = await s.tasks.create(source=s.row if op == "fork" else None, service_tier=tier)
    params = dict(s.calls)["thread/" + op]
    assert ("serviceTier" in params) == (tier is not None)
    assert params.get("serviceTier") == tier and result["serviceTier"] is None
    assert ("warning" in result) == (tier == "flex")


@pytest.mark.parametrize("mode", ["followup", "steer", "queue"])
@pytest.mark.parametrize("option", [{"model": "m"}, {"effort": "high"}, {"service_tier": "fast"}])
async def test_active_send_rejects_overrides(codex_server, mode, option):
    s = codex_server
    s.row["turns"] = [{"id": "busy", "status": "inProgress"}]
    with pytest.raises(RuntimeFailure, match="cannot change"):
        await s.tasks.send(s.row, "hi", mode=mode, **option)
    assert not any(op.startswith("turn/") for op, _ in s.calls)


async def test_idle_send_without_tier_omits_it_from_turn_and_receipt(codex_server):
    s = codex_server
    receipt = await s.tasks.send(s.row, "hi", mode="start")
    assert "serviceTier" not in dict(s.calls)["turn/start"]
    assert "serviceTier" not in receipt


@pytest.mark.parametrize("node", [[], ["--node", "other"]])
@pytest.mark.parametrize("flag", ["--model", "--effort", "--service-tier"])
async def test_resume_message_rejects_before_settings_write(codex_server, node, flag):
    s = codex_server
    s.replies["read_with_turns"] = {"thread": {"turns": [{"id": "busy", "status": "inProgress"}]}}
    with pytest.raises(RuntimeFailure, match="active turn"):
        await run(parser().parse_args([*node, "resume", "--session", "codex:t", "--message", "hi", flag, "custom"]))
    assert s.calls == [("thread/read", {"threadId": "t", "includeTurns": value}) for value in (False, True)]


@pytest.mark.parametrize("node", [[], ["--node", "other"]])
@pytest.mark.parametrize("op", ["create", "fork", "resume", "send"])
async def test_tier_roundtrip_and_receipt_conflicts(codex_server, node, op):
    s = codex_server
    target = [] if op == "create" else ["--session", "codex:t"]
    argv = [*node, op, *target, "--message", "hi", "--request-id", "req", "--effort", "persistent", "--service-tier"]
    result = await run(parser().parse_args([*argv, "fast"]))
    if op != "create":
        assert s.tasks.resolve.await_args.args[0] == "t"
    if node:
        assert [name for name, _ in s.wire] == ["ping", op]
        assert s.wire[-1][1]["serviceTier"] == "fast"
    params = dict(s.calls)["turn/start"]
    assert params["serviceTier"] == "fast" and params["effort"] == "persistent"
    if op == "send":
        assert "serviceTier" not in result
    else:
        method = {"create": "thread/start", "fork": "thread/fork", "resume": "thread/settings/update"}[op]
        assert dict(s.calls)[method]["serviceTier"] == "fast"
        assert result["serviceTier"] == "priority"
    s.row["turns"] = [{"id": "turn", "status": "inProgress"}]
    assert (await run(parser().parse_args([*argv, "fast"])))["reusedReceipt"]
    with pytest.raises(RuntimeFailure, match="different operation"):
        await run(parser().parse_args([*argv, "priority"]))
    if op != "send":
        # Verify the second receipt independently of the create/fork/resume fingerprint.
        retry = [*node, "send", "--thread", "t", "--message", "hi", "--request-id", "req:send",
                 "--effort", "persistent", "--service-tier"]
        assert (await run(parser().parse_args([*retry, "fast"])))["reusedReceipt"]
        with pytest.raises(RuntimeFailure, match="different operation"):
            await run(parser().parse_args([*retry, "priority"]))
    assert sum(method == "turn/start" for method, _ in s.calls) == 1


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("op", ["create", "fork", "resume", "send"])
async def test_reuse_v090_receipts_without_tier(codex_server, tmp_path, remote, op):
    # SHA-256 values captured from the v0.9.0 local and SSH dispatchers for the argv below.
    fingerprints = {
        "create": ("abe73d4ecb8d31cf2a399996122959e19474224d7bb958ff4e92bc2c8949ba0a",
                   "6ba3f1c785269501e7a34d6b7b151b494fc7ef1b57564130431a5c4b83940f40"),
        "fork": ("af59e066a164f1dc117d295c3a57f748aff99ba0f6ddfee0b8ac92ddfb0fbe07",
                 "5fda2b52ca640e2f373323047727c5063ee47814b7f01fd72ccb3bc5a19c4824"),
        "resume": ("19148a2e16661c4320652d608bc980715465c14ff4d467d03416d087aa6e88ff",
                   "3400fb160bb1f705ddc84d8985412f34019cae4bc23a1266e5cceb897e432b84"),
    }
    send_hash = "c93da03de03b474c4ae92b8516904b7d3c974bb45116088d65ecf03048de7253"
    receipt = {"state": "succeeded", "result": {"threadId": "t", "provider": "p"}}
    if op != "send":
        atomic_json(tmp_path/"receipts"/(key(op)+".json"), {**receipt, "fingerprint": fingerprints[op][remote]})
    send_id = op if op == "send" else op + ":send"
    atomic_json(tmp_path/"receipts"/(key(send_id)+".json"), {**receipt, "fingerprint": send_hash})
    node = ["--node", "other"] if remote else []
    target = [] if op == "create" else ["--thread", "t"]
    argv = ["--as", "a", *node, op, *target, "--message", "hi", "--request-id", op]
    assert (await run(parser().parse_args(argv)))["reusedReceipt"]
    assert not codex_server.calls
    if remote:
        assert [name for name, _ in codex_server.wire] == [op]
        assert "serviceTier" not in codex_server.wire[0][1]


@pytest.mark.parametrize("ping", [{}, {"capabilities": {}}, {"capabilities": {"codexServiceTier": False}}])
async def test_old_node_gets_only_ping(codex_server, monkeypatch, ping):
    call = AsyncMock(return_value=ping)
    monkeypatch.setattr(rpc.SshTransport, "call", call)
    args = parser().parse_args(["--node", "other", "create", "--service-tier", "fast"])
    with pytest.raises(rpc.RemoteRpcError, match=r"v0\.9\.1\+") as caught:
        await run(args)
    assert caught.value.exit_code == 2 and caught.value.error_type == "UnsupportedRemoteCapability"
    assert call.await_count == 1 and call.await_args.args == ("ping", {})
    assert not call.await_args.kwargs.get("mutating")


@pytest.mark.parametrize("flag,field", [("--service-tier", "serviceTier"), ("--effort", "effort")])
async def test_blank_codex_option_rejected(codex_server, flag, field):
    with pytest.raises(cli.UsageFailure, match=flag):
        await run(parser().parse_args(["create", flag, " \t"]))
    for op in ("create", "driver.create"):
        with pytest.raises(ConfigUsageError, match=field):
            await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": {"harness": "codex", field: " "}})
    assert not codex_server.calls


@pytest.mark.parametrize("target", [["--harness", "pi", "--thread", "t"], ["--session", "agy:t"]])
async def test_resume_rejects_non_codex_before_dispatch(codex_server, target):
    for node in ([], ["--node", "other"]):
        with pytest.raises(UnsupportedCapabilityError, match="resume"):
            await run(parser().parse_args([*node, "resume", *target]))
    assert not codex_server.wire and not codex_server.calls


@pytest.mark.parametrize("op", ["create", "fork", "send"])
async def test_non_codex_rejects_tier_before_driver_lookup(codex_server, op):
    target = [] if op == "create" else ["--session", "s"]
    for node in ([], ["--node", "other"]):
        argv = [*node, op, "--harness", "pi", *target, "--message", "hi", "--service-tier", "fast"]
        with pytest.raises(UnsupportedCapabilityError) as rejected:
            await run(parser().parse_args(argv))
        assert (rejected.value.harness, rejected.value.capability) == ("pi", "service_tier")
    with pytest.raises(UnsupportedCapabilityError, match="--service-tier"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver." + op,
                                        "args": {"harness": "pi", "serviceTier": "fast", "sessionId": "s"}})
    assert not codex_server.wire


@pytest.mark.parametrize("harness", ["pi", "agy"])
async def test_detached_effort_remains_restricted(codex_server, harness, tmp_path):
    driver = cli.DriverRegistry(tmp_path).get(harness)
    for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        driver._validate_options(effort=effort)
    for effort in ("persistent", "model-specific"):
        with pytest.raises(ConfigUsageError, match="--effort"):
            driver._validate_options(effort=effort)
        with pytest.raises(ConfigUsageError, match="--effort"):
            await run(parser().parse_args(["create", "--harness", harness, "--effort", effort]))
        with pytest.raises(ConfigUsageError, match="--effort"):
            await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver.create",
                                            "args": {"harness": harness, "effort": effort}})


@pytest.mark.parametrize("op", ["create", "fork", "send"])
async def test_codex_driver_forwards_custom_settings(codex_server, op):
    s = codex_server
    result = await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver." + op, "args": {
        "harness": "codex", "sessionId": "t", "message": "hi", "effort": "custom", "serviceTier": "fast"}})
    params = dict(s.calls)["turn/start"]
    assert params["serviceTier"] == "fast" and params["effort"] == "custom"
    if op != "send":
        method = "thread/start" if op == "create" else "thread/fork"
        assert dict(s.calls)[method]["serviceTier"] == "fast" and result["serviceTier"] == "priority"


@pytest.mark.parametrize("mode", ["steer", "queue"])
async def test_codex_driver_send_preserves_mode(codex_server, mode):
    args = parser().parse_args(["send", "--session", "t", "--mode", mode, "--message", "hi", "--service-tier", "fast"])
    with pytest.raises(RuntimeFailure, match="(?i)" + mode):
        await cli._run_local_driver_command(args, effective_harness="codex", actor=None, body="hi", request_id="id")
    with pytest.raises(RuntimeFailure, match="(?i)" + mode):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver.send", "args": {
            "harness": "codex", "sessionId": "t", "message": "hi", "mode": mode, "serviceTier": "fast"}})
    assert "turn/start" not in dict(codex_server.calls)


@pytest.mark.parametrize("op", ["send", "fork"])
@pytest.mark.parametrize("effort", ["persistent", "model-specific"])
async def test_remote_session_validates_effort_for_target(codex_server, tmp_path, op, effort):
    argv = ["--node", "other", op, "--session", "s", "--message", "hi", "--effort", effort]
    with pytest.raises(ConfigUsageError, match="--effort"):
        await run(parser().parse_args([*argv, "--harness", "pi"]))
    assert not codex_server.wire

    # A bare send can target ACP. Resolve it on the receiving node before enforcing Pi's enum.
    store = cli.DriverRegistry(tmp_path).store
    store.create_session("pi", session_id="s")
    with pytest.raises(ConfigUsageError, match="--effort"):
        await run(parser().parse_args(argv))
    expected = ["ping", "v1.strict"] if op == "send" else []
    assert [method for method, _ in codex_server.wire] == expected
    assert not list(store.receipts_root.glob("*.json"))


@pytest.mark.parametrize("op", ["create", "fork", "resume", "send"])
async def test_native_rpc_rejects_non_codex_without_tier(codex_server, op):
    with pytest.raises(ConfigUsageError, match="resume" if op == "resume" else "driver[.]"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op,
                                        "args": {"harness": "Pi", "thread": "t", "message": "hi"}})
    codex_server.tasks.resolve.assert_not_awaited()
    assert not codex_server.calls


@pytest.mark.parametrize("session", ["codex:t", "other:codex:t"])
async def test_explicit_harness_conflicts_with_session(codex_server, session):
    argv = ["resume", "--harness", "pi", "--session", session, "--service-tier", "fast"]
    with pytest.raises(cli.UsageFailure, match="Conflicting harness"):
        await run(parser().parse_args(argv))
    assert not codex_server.wire and not codex_server.calls


@pytest.mark.parametrize("op", ["create", "fork", "send"])
@pytest.mark.parametrize("tier", [None, "fast"])
async def test_codex_driver_receipts_and_tier_conflicts(codex_server, op, tier):
    s = codex_server
    s.tasks.mutate = AsyncMock(wraps=s.tasks.mutate)
    args = {"harness": "codex", "message": "hi", "sessionId": "t"}
    if tier is not None:
        args["serviceTier"] = tier
    request = {"protoVersion": 1, "op": "driver." + op, "requestId": "r", "args": args}
    first = await rpc.dispatch_rpc_request(request)
    for call in s.tasks.mutate.await_args_list:
        description = call.args[1]
        assert ("serviceTier" in description) == (tier is not None)
        assert description.get("serviceTier") == tier
    replay = await rpc.dispatch_rpc_request(request)
    assert replay["reusedReceipt"] and replay["turnId"] == first["turnId"]
    send_id = "r" if op == "send" else "r:send"
    assert first["clientUserMessageId"] == send_id
    send = {**request, "op": "driver.send", "requestId": send_id}
    assert (await rpc.dispatch_rpc_request(send))["reusedReceipt"]
    for attempt in (request, send):
        with pytest.raises(RuntimeFailure, match="different operation"):
            await rpc.dispatch_rpc_request({**attempt, "args": {**args, "serviceTier": "flex"}})
    assert sum(method == "turn/start" for method, _ in s.calls) == 1
    assert sum(method in {"thread/start", "thread/fork"} for method, _ in s.calls) == int(op != "send")


@pytest.mark.parametrize("op", ["create", "fork", "send"])
async def test_codex_driver_without_request_id_skips_receipt(codex_server, op):
    s = codex_server
    s.tasks.mutate = AsyncMock(side_effect=AssertionError("no request ID"))
    driver = CodexDriver(tasks=s.tasks)
    target = [] if op == "create" else ["t"]
    result = await getattr(driver, op)(*target, message="hi", service_tier="fast")
    assert result["turnId"] == "turn" and "requestId" not in result
    s.tasks.mutate.assert_not_awaited()


@pytest.mark.parametrize("include_turns", [False, True])
async def test_resume_message_detects_active_status_without_turn_id(codex_server, include_turns):
    s = codex_server
    s.replies["read_with_turns" if include_turns else "thread/read"] = {"thread": {"status": {"type": "active"}}}
    with pytest.raises(RuntimeFailure, match="active turn"):
        await s.tasks.resume(s.row, service_tier="fast", with_message=True)
    reads = [False, True] if include_turns else [False]
    assert s.calls == [("thread/read", {"threadId": "t", "includeTurns": value}) for value in reads]


@pytest.mark.parametrize("message", [
    "ephemeral threads do not support includeTurns", "ephemeral thread not materialized", "invalid includeTurns",
])
async def test_resume_message_fails_closed_on_unreadable_turns(codex_server, message):
    s = codex_server
    s.replies["read_with_turns"] = RpcError("thread/read", {"message": message})
    with pytest.raises(RpcError, match=message):
        await s.tasks.resume(s.row, service_tier="fast", with_message=True)
    assert all(method == "thread/read" for method, _ in s.calls)


@pytest.mark.parametrize("op", ["create", "fork", "resume", "send"])
@pytest.mark.parametrize("mode,options", [
    ("queue", {"wait": True}), ("queue", {"serviceTier": "fast"}),
    ("steer", {"model": "m"}), ("steer", {"effort": "high"}),
])
async def test_native_rpc_rejects_invalid_delivery_before_mutation(codex_server, op, mode, options):
    s = codex_server
    s.tasks.mutate = AsyncMock(side_effect=AssertionError("invalid delivery must not create receipts"))
    error = "no turn ID" if options.get("wait") else "cannot change"
    if mode == "steer" and op in {"create", "fork"}:
        error = "Steer requires an active turn"
    with pytest.raises(RuntimeFailure, match=error):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": {
            "thread": "t", "message": "hi", "mode": mode, **options}})
    s.tasks.resolve.assert_not_awaited()
    assert not s.calls


async def test_driver_queue_wait_rejected_by_driver_and_rpc(codex_server, monkeypatch):
    s = codex_server
    s.tasks.send = AsyncMock(return_value={"turnId": None})
    s.tasks.wait = AsyncMock(return_value={"turnId": "previous"})
    with pytest.raises(RuntimeFailure, match="no turn ID"):
        await CodexDriver(tasks=s.tasks).send("t", "hi", mode="queue", wait=True)
    s.tasks.resolve.assert_not_awaited()
    s.tasks.send.assert_not_awaited()
    s.tasks.wait.assert_not_awaited()
    driver_send = AsyncMock()
    monkeypatch.setattr(CodexDriver, "send", driver_send)
    with pytest.raises(RuntimeFailure, match="no turn ID"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver.send", "args": {
            "harness": "codex", "sessionId": "t", "message": "hi", "mode": "queue", "wait": True}})
    driver_send.assert_not_awaited()


@pytest.mark.parametrize("argv", [
    ["--node", "other", "resume", "--session", "last"],
    ["resume", "--session", "other:last"],
])
async def test_remote_resume_rejects_bare_session_before_ping(codex_server, argv):
    with pytest.raises(cli.UsageFailure, match="--session"):
        await run(parser().parse_args([*argv, "--service-tier", "fast", "--message", "hi"]))
    assert not codex_server.wire and not codex_server.calls


@pytest.mark.parametrize("target", [
    ["--thread", "last"], ["--name", "work"], ["--session", "codex:last"],
    ["--harness", "codex", "--session", "last"],
])
async def test_remote_resume_accepts_explicit_codex_targets(codex_server, target):
    result = await run(parser().parse_args(["--node", "other", "resume", *target, "--service-tier", "fast"]))
    assert [op for op, _ in codex_server.wire] == ["ping", "resume"]
    assert result["resumed"] and result["serviceTier"] == "priority"


@pytest.mark.parametrize("view", ["active", "missing ID", "empty", "no rollout"])
@pytest.mark.parametrize("action", ["fork", "followup", "start", "steer", "queue"])
async def test_active_thread_without_visible_turn_id(codex_server, view, action):
    s = codex_server
    status = {"type": "active", "activeFlags": []}
    if view == "active":
        s.replies["read_with_turns"] = {"thread": {"status": status, "turns": []}}
    elif view == "missing ID":
        s.replies["read_with_turns"] = {"thread": {"status": status, "turns": [{"status": "inProgress"}]}}
    else:
        s.row["status"] = status
        s.replies["read_with_turns"] = ({"thread": {"turns": []}} if view == "empty"
                                        else RpcError("thread/read", {"message": "no rollout found"}))
    s.tasks._queue = AsyncMock(return_value={"delivery": "queue", "turnId": None})
    if action == "fork":
        with pytest.raises(RuntimeFailure, match="completed turn boundary"):
            await s.tasks.create(source=s.row)
    elif action == "queue":
        assert (await s.tasks.send(s.row, "hi", mode=action, consumer="test"))["delivery"] == "queue"
        s.tasks._queue.assert_awaited_once()
    else:
        with pytest.raises(RuntimeFailure, match="active"):
            await s.tasks.send(s.row, "hi", mode=action)
    assert not {"turn/start", "turn/steer", "thread/fork"}.intersection(dict(s.calls))


@pytest.mark.parametrize("op", ["create", "fork", "resume", "send", "driver.create", "driver.fork", "driver.send"])
@pytest.mark.parametrize("mode", [None, "invalid"])
async def test_rpc_rejects_unknown_mode_before_mutation(codex_server, op, mode):
    s = codex_server
    s.tasks.mutate = AsyncMock(side_effect=AssertionError("must validate before opening a receipt"))
    with pytest.raises(RuntimeFailure, match="Unknown delivery mode"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": {
            "harness": "codex", "thread": "t", "message": "hi", "mode": mode, "serviceTier": "fast"}})
    s.tasks.resolve.assert_not_awaited()
    assert not s.calls


@pytest.mark.parametrize("op", ["create", "fork", "driver.create", "driver.fork"])
@pytest.mark.parametrize("mode,options,error", [
    ("steer", {}, "Steer requires an active turn"),
    ("queue", {"wait": True}, "no turn ID"),
    ("queue", {"serviceTier": "fast"}, "cannot change"),
])
async def test_rpc_rejects_inapplicable_first_message_mode(codex_server, op, mode, options, error):
    s = codex_server
    s.tasks.mutate = AsyncMock(side_effect=AssertionError("must validate before opening a receipt"))
    with pytest.raises(RuntimeFailure, match=error):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": {
            "harness": "codex", "thread": "t", "message": "hi", "mode": mode, **options}})
    s.tasks.resolve.assert_not_awaited()
    assert not s.calls


@pytest.mark.parametrize("op", ["create", "fork"])
@pytest.mark.parametrize("mode,options,error", [
    (None, {}, "Unknown delivery mode"), ("invalid", {}, "Unknown delivery mode"),
    ("steer", {}, "Steer requires an active turn"), ("queue", {"wait": True}, "no turn ID"),
    ("queue", {"model": "m"}, "cannot change"), ("queue", {"effort": "high"}, "cannot change"),
    ("queue", {"service_tier": "fast"}, "cannot change"),
])
async def test_driver_validates_first_message_before_create_or_fork(codex_server, op, mode, options, error):
    s = codex_server
    target = [] if op == "create" else ["t"]
    with pytest.raises(RuntimeFailure, match=error):
        await getattr(CodexDriver(tasks=s.tasks), op)(*target, message="hi", mode=mode, request_id="req", **options)
    s.tasks.resolve.assert_not_awaited()
    assert not s.calls and not (s.tasks.runtime.state / "receipts").exists()


@pytest.mark.parametrize("op", ["driver.create", "driver.fork"])
async def test_driver_first_message_queue_is_delivered_once(codex_server, op):
    s = codex_server
    s.tasks._queue = AsyncMock(return_value={"delivery": "queue", "turnId": None})
    request = {"protoVersion": 1, "op": op, "requestId": "queue-id", "args": {
        "harness": "codex", "sessionId": "t", "message": "hi", "mode": "queue"}}
    first = await rpc.dispatch_rpc_request(request)
    assert first["delivery"] == "queue" and first["turnId"] is None
    assert (await rpc.dispatch_rpc_request(request))["reusedReceipt"]
    with pytest.raises(RuntimeFailure, match="different operation"):
        await rpc.dispatch_rpc_request({**request, "args": {**request["args"], "mode": "start"}})
    s.tasks._queue.assert_awaited_once()
    assert "turn/start" not in dict(s.calls)


@pytest.mark.parametrize("op", ["create", "send", "fork"])
@pytest.mark.parametrize("route", ["default", "explicit", "qualified", "remote", "env"])
def test_permission_mode_rejected_before_dispatch(codex_server, op, route, monkeypatch, capsys, tmp_path):
    def unexpected(*a, **kw):
        pytest.fail("Codex permission mode reached dispatch")

    monkeypatch.setattr(cli, "Runtime", unexpected)
    monkeypatch.setattr(cli, "SshTransport", unexpected)
    argv = ["--node", "other"] if route == "remote" else []
    if route == "env":
        monkeypatch.setenv("HMUX_NODE", "other")
    argv += [op, "--permission-mode", "plan", "--request-id", "previous"]
    if route == "explicit":
        argv += ["--harness", "codex"]
    if route != "default":
        argv += ["--service-tier", "fast"]
    if op != "create":
        argv += {"qualified": ["--session", "other:codex:t"], "explicit": ["--session", "codex:t"],
                 "env": ["--name", "name"]}.get(route, ["--thread", "t"])
    if op == "send":
        argv += ["--message", "hello", "--consumer", "foo"]
    before = list(tmp_path.rglob("*"))
    assert cli.main(argv) == 2
    io = capsys.readouterr()
    assert not io.out and json.loads(io.err)["errorType"] == "UnsupportedCapabilityError"
    assert "permission_mode" in io.err and not codex_server.calls and not codex_server.wire
    assert list(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("op", ["create", "fork", "resume", "send", "driver.create", "driver.send", "driver.fork"])
@pytest.mark.parametrize("field,value", [("permissionMode", "plan"), ("permission_mode", False), ("permissionMode", "")])
async def test_rpc_permission_mode_before_runtime(op, field, value, monkeypatch):
    def unexpected(*a, **kw):
        pytest.fail("permission mode reached Runtime or driver lookup")

    monkeypatch.setattr(rpc, "Runtime", unexpected)
    monkeypatch.setattr(rpc, "DriverRegistry", unexpected)
    args = {"harness": "Codex", "name": "n", "permissionMode": None, field: value}
    with pytest.raises(UnsupportedCapabilityError, match="permission_mode"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": args})


class _QueryEndpoint:
    def __init__(self, reply, provider="p"):
        self.provider = provider
        self.reply = reply
        self.calls = []

    @asynccontextmanager
    async def rpc(self, timeout=15):
        yield self

    async def request(self, method, params):
        self.calls.append((method, params))
        return self.reply(method, params)

    def requests(self, method):
        return [params for op, params in self.calls if op == method]


def _query_tasks(root, primary, *others):
    runtime = SimpleNamespace(state=root, home=root, catalog=AsyncMock(return_value=primary),
                              endpoint=AsyncMock(return_value=primary))
    tasks = Tasks(runtime)
    tasks.catalogs = AsyncMock(return_value=[primary, *others])
    return tasks


def _threads():
    return [{"id": f"00000000-0000-7000-8000-{i:012d}", "updatedAt": 635 - i,
             "name": f"{'Straße' if i % 103 == 0 else 'task'} {i}", "modelProvider": "p"}
            for i in range(635)]


def _catalog_page(rows, params):
    start = int(params["cursor"] or 0)
    end = start + params["limit"]
    return {"data": rows[start:end], "nextCursor": str(end) if end < len(rows) else None}


@pytest.mark.parametrize("limit,pages", [(0, 0), (1, 1), (10, 1), (99, 1), (100, 2),
                                         (101, 2), (635, 7), (800, 7), (None, 7)])
async def test_catalog_top_n(tmp_path, limit, pages):
    rows = _threads()

    def reply(method, params):
        if method == "thread/loaded/list":
            return {"data": []}
        assert method == "thread/list"
        assert params["modelProviders"] == ["p"] and params["sortKey"] == "updated_at"
        assert params["sourceKinds"] and params["limit"] == 100 and not params["archived"]
        return _catalog_page(rows, params)

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    assert await tasks.list("p", limit=limit) == rows[:limit]
    assert len(ep.requests("thread/list")) == pages
    assert len(ep.requests("thread/loaded/list")) == int(limit != 0)
    with pytest.raises(ConfigUsageError):
        await tasks.list(limit=-1)
    if limit == 0:
        tasks.catalogs.assert_not_awaited()


async def test_catalog_supplements_before_filter_and_cutoff(tmp_path):
    rows = _threads()
    rows[100]["updatedAt"] = rows[99]["updatedAt"]
    rows.insert(100, rows[99])
    extra = {"modelProvider": "p", "id": "hot", "updatedAt": 636, "name": "straße hot"}
    loaded = {rows[0]["id"]: dict(rows[0], name="renamed", updatedAt=1),
              "hot": extra, "other": dict(extra, id="other", modelProvider="q"),
              "arch": dict(extra, id="arch", path=str(tmp_path / "archived_sessions" / "a"))}

    def primary(method, params):
        if method == "thread/list":
            if params["cursor"] == "100":
                return {"data": [], "nextCursor": "0100"}
            return _catalog_page(rows, params)
        assert method == "thread/loaded/list"
        return {"data": []}

    def secondary(method, params):
        if method == "thread/loaded/list":
            if params["cursor"] is None:
                return {"data": ["hot", "hot"], "nextCursor": "more"}
            return {"data": list(loaded)}
        assert method == "thread/read" and not params["includeTurns"]
        return {"thread": loaded[params["threadId"]]}

    def offline(*_):
        raise TransportError("offline")

    ep, second = _QueryEndpoint(primary), _QueryEndpoint(secondary)
    tasks = _query_tasks(tmp_path, ep, _QueryEndpoint(offline), second)
    assert await tasks.list("p", limit=99) == [extra] + rows[1:99]
    assert len(ep.requests("thread/list")) == 3
    assert len(second.requests("thread/read")) == len(loaded)
    assert await tasks.list("p", name="STRASSE", limit=3) == [extra, rows[104], rows[207]]
    second.calls.clear()
    assert await tasks.list("p", True, name="STRASSE", limit=2) == [rows[0], rows[104]]
    assert not second.calls


@pytest.mark.parametrize("batch", ["supported", "recent-empty", "unsupported", "ignored"])
async def test_catalog_dense_initial_uses_index_only_to_exclude_old_members(tmp_path, batch):
    rows = _threads()
    empty = dict(rows[0], id="00000000-0000-7000-8000-000000000999", updatedAt=2 if batch == "supported" else 900,
                 path=str(tmp_path / "sessions" / "empty"))
    metadata = {empty["id"]: empty, "invalid": dict(empty, id="invalid", path=str(tmp_path / "outside")),
                "wrong": dict(empty, id="wrong", modelProvider="q")}

    def reply(method, params):
        if method == "thread/loaded/list":
            return {"data": []}
        if method == "thread/read":
            assert not params["includeTurns"]
            return {"thread": metadata[params["threadId"]]}
        assert method == "thread/list"
        if "includedThreadIds" in params:
            ids = params["includedThreadIds"]
            assert 0 < len(ids) <= 100 and params["modelProviders"] == ["p"]
            if batch == "unsupported":
                raise RpcError(method, {"code": -32602, "message": "unknown field includedThreadIds"})
            if batch in {"supported", "recent-empty"}:
                return _catalog_page([row for row in rows if row["id"] in ids], params)
        return _catalog_page(rows, params)

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    for tid in [r["id"] for r in rows] + list(metadata):
        atomic_json(tasks.initial_path(tid), {"threadId": tid})
    expected = rows[:10] if batch == "supported" else [empty] + rows[:9]
    assert await tasks.list("p", limit=10) == expected
    calls = ep.requests("thread/list")
    assert sum("includedThreadIds" in p for p in calls) == (6 if batch in {"supported", "recent-empty"} else 1)
    assert sum("includedThreadIds" not in p for p in calls) == (1 if batch == "supported" else 7)
    assert len(ep.requests("thread/read")) == len(metadata)


@pytest.mark.parametrize("method", ["model/list", "thread/list", "thread/turns/list", "thread/loaded/list"])
async def test_query_repeated_cursor_fails(tmp_path, method):
    row = {"id": "t", "modelProvider": "p"}

    def reply(op, params):
        if op == "thread/read":
            return {"thread": row}
        return {"data": [], "nextCursor": "loop" if method == op else None}

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    with pytest.raises(RuntimeFailure, match="cursor"):
        if method == "model/list":
            await tasks.models()
        elif method == "thread/turns/list":
            await tasks.read(row, limit=1)
        else:
            await tasks.list(limit=5)
    assert len(ep.requests(method)) == 2


@pytest.mark.parametrize("limit,expected", [(0, []), (1, ["4"]), (3, ["2", "3", "4"]),
                                           (10, ["1", "2", "3", "4"]), (None, ["1", "2", "3", "4"])])
async def test_read_turn_window_preserves_metadata_and_item_order(tmp_path, limit, expected):
    row = {"id": "t", "modelProvider": "p", "sessionId": "tree", "historyMode": "paginated"}
    turns = [{"id": str(i), "status": "inProgress" if i == 4 else "completed",
              "items": [{"text": str(i)}, {"text": "reply"}]} for i in range(1, 5)]
    pages = {None: ([turns[3]], "empty"), "empty": ([], "older"),
             "older": ([turns[3], *reversed(turns[:3])], None)}

    def reply(method, params):
        if method == "thread/read":
            assert params == {"threadId": "t", "includeTurns": False}
            return {"thread": {**row, "turns": [{"id": "old"}]}}
        assert method == "thread/turns/list"
        assert params["itemsView"] == "full" and params["sortDirection"] == "desc"
        assert params["threadId"] == "t"
        data, cursor = pages[params.get("cursor")]
        return {"data": data, "nextCursor": cursor, "backwardsCursor": "wrong"}

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    assert await tasks.read(row, limit=limit) == {**row, "turns": [t for t in turns if t["id"] in expected]}
    sizes = [p["limit"] for p in ep.requests("thread/turns/list")]
    assert sizes == {0: [], 1: [1], 3: [3, 2, 2], 10: [10, 9, 9], None: [100] * 3}[limit]
    tasks.runtime.endpoint.assert_awaited_once_with("p", start=False)


@pytest.mark.parametrize("data", [None, "bad", [None], [{"id": "t", "itemsView": "summary", "items": []}],
                                  [{"id": "t", "itemsView": "notLoaded", "items": []}]])
async def test_incomplete_turn_page_is_not_a_full_answer(codex_server, data):
    s = codex_server
    s.replies["thread/turns/list"] = {"data": data}
    with pytest.raises(RuntimeFailure):
        await s.tasks.read(s.row, limit=1)


@pytest.mark.parametrize("limit", [None, 1])
async def test_read_unmaterialized_preserves_metadata(codex_server, limit):
    s = codex_server
    s.row["status"] = {"type": "notLoaded"}
    method = "thread/read" if limit is None else "thread/turns/list"
    key = "read_with_turns" if limit is None else method
    s.replies[key] = RpcError(method, {"message": "no rollout found for thread id t"})
    assert await s.tasks.read(s.row, limit=limit) == dict(s.row, turns=[])
    s.replies[key] = RpcError(method, {"message": "permission denied for list_turns"})
    with pytest.raises(RpcError, match="permission denied"):
        await s.tasks.read(s.row, limit=limit)


@pytest.mark.parametrize("method", ["model/list", "thread/turns/list"])
@pytest.mark.parametrize("code,message,missing", [
    (-32601, "unsupported", True), (-32600, "unknown method", True),
    (-32600, "unknown variant `{method}`", True), (-32600, "unknown variant 'full'", False),
    (-32602, "unknown method", False), (-32600, "invalid parameters for list_turns", False),
])
async def test_query_errors_do_not_downgrade(codex_server, method, code, message, missing):
    s = codex_server
    s.tasks.runtime.catalog = AsyncMock(return_value=s.tasks.runtime.endpoint.return_value)
    s.replies[method] = RpcError(method, {"code": code, "message": message.format(method=method)})
    with pytest.raises(UnsupportedCapabilityError if missing else RpcError):
        if method == "model/list":
            await s.tasks.models("custom")
        else:
            await s.tasks.read(s.row, limit=1)
    assert len([m for m, _ in s.calls if m == method]) == 1
    assert not any(p.get("includeTurns") for _, p in s.calls)


@pytest.mark.parametrize("provider", [None, "custom"])
async def test_models_uses_only_catalog_and_preserves_native_fields(tmp_path, provider):
    first = {"id": "a", "isDefault": True, "serviceTiers": [{"id": "fast", "name": "Fast"}],
             "defaultServiceTier": None, "supportedReasoningEfforts": [{"reasoningEffort": "future"}]}
    second = {"id": "b", "more": [1, 2]}

    def reply(method, params):
        assert method == "model/list"
        assert params["limit"] == 100 and params["includeHidden"] is False
        assert "modelProviders" not in params
        assert ("modelProvider" in params) == (provider is not None)
        assert params.get("modelProvider") == provider
        return {None: {"data": [first], "nextCursor": "2"}, "2": {"data": [], "nextCursor": "3"},
                "3": {"data": [second]}}[params.get("cursor")]

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    assert await tasks.models(provider) == {"harness": "codex", "provider": provider or "p", "models": [first, second]}
    tasks.runtime.endpoint.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("op,cap,args", [
    ("models", "codexModels", []),
    ("archive", "codexArchive", ["--thread", "t"]),
    ("unarchive", "codexUnarchive", ["--thread", "t"]),
    ("compact", "codexCompact", ["--thread", "t"]),
    ("read", "codexReadLimit", ["--thread", "t", "--limit", "0"]),
    ("read", "codexReadLimit", ["--session", "codex:t", "--last"]),
    ("read", "driverReadLast", ["--session", "t", "--last"]),
])
@pytest.mark.parametrize("capabilities", [None, [], False, "true", {}])
async def test_window_and_management_require_exact_capability(codex_server, monkeypatch, op, cap, args, capabilities):
    async def old(self, method, params, **kwargs):
        assert method == "ping" and params == {} and kwargs == {"origin_node": "here", "timeout": 30.0}
        codex_server.wire.append(method)
        if isinstance(capabilities, (str, bool)):
            return {"capabilities": {cap: capabilities}}
        return {"capabilities": capabilities}
    monkeypatch.setattr(rpc.SshTransport, "call", old)
    with pytest.raises(rpc.RemoteRpcError, match="0.9.2") as exc:
        await run(parser().parse_args(["--node", "other", op, *args]))
    assert exc.value.exit_code == 2 and exc.value.error_type == "UnsupportedRemoteCapability"
    assert codex_server.wire == ["ping"]


@pytest.mark.parametrize("op", ["archive", "unarchive", "compact"])
@pytest.mark.parametrize("remote", [False, True])
async def test_management_replay_after_move(codex_server, op, remote, monkeypatch):
    s = codex_server
    s.row.update(status={"type": "idle"}, name="unique")
    s.tasks.list = AsyncMock(return_value=[s.row])
    method = "thread/" + ("compact/start" if op == "compact" else op)
    s.replies[method] = {"thread": s.row} if op == "unarchive" else {}
    argv = (["--node", "other"] if remote else []) + [
        "--external", "--sender", "alice", op, "--name", "unique", "--request-id", "req"]
    result = await run(parser().parse_args(argv))
    assert result["actor"] == ("alice@here" if remote else "alice") and result["external"]
    assert result["threadId"] == "t" and result["provider"] == "p" and result["operation"] == op
    assert result["requestId"] == "req" and "status" not in result and "turnId" not in result
    if op == "compact":
        assert result["accepted"] and result["completion"] == "unknown"
    else:
        assert result["archived"] == (op == "archive")
    assert [args for m, args in s.calls if m == method] == [{"threadId": "t"}]
    s.tasks.list.assert_awaited_once_with(None, archived=op == "unarchive", lookup_errors=[])
    s.tasks.list.side_effect = AssertionError("replay must not re-resolve a moved thread")
    calls = s.calls.copy()
    assert await run(parser().parse_args(argv)) == {**result, "reusedReceipt": True}
    with pytest.raises(RuntimeFailure, match="different operation"):
        await run(parser().parse_args([*argv, "--provider", "p"]))
    assert s.calls == calls
    if remote:
        assert s.wire[:2] == [("ping", {}), (op, {"name": "unique"})]
        assert s.options[1] == dict(request_id="req", sender="alice@here", origin_node="here",
                                    external=True, mutating=True, timeout=60.0)


async def test_catalog_rechecks_initial_in_ranking_and_orders_unseen_loaded_ties(tmp_path):
    rows = _threads()
    supplemental = {rows[i]["id"]: dict(rows[i], path=str(tmp_path / "sessions" / str(i)), updatedAt=900)
                    for i in (300, 305, 450)}

    def reply(method, params):
        if method == "thread/list":
            return _catalog_page(rows, params)
        if method == "thread/loaded/list":
            return {"data": [rows[305]["id"], rows[300]["id"]]}
        assert method == "thread/read" and not params["includeTurns"]
        return {"thread": supplemental[params["threadId"]]}

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    tid = rows[450]["id"]
    atomic_json(tasks.initial_path(tid), {"threadId": tid})
    # Later pages determine the live tie order. The catalog also outranks a
    # conflicting initial/metadata-only candidate that could reach the top 3.
    assert await tasks.list(limit=3) == [supplemental[rows[i]["id"]] for i in (300, 305)] + rows[:1]
    assert len(ep.requests("thread/list")) == 5


@pytest.mark.parametrize("bad", [None, {}, {"data": "bad"}, {"data": [[]]}, {"data": [], "nextCursor": 5}])
async def test_models_malformed_page_fails(tmp_path, bad):
    ep = _QueryEndpoint(lambda *_: bad)
    tasks = _query_tasks(tmp_path, ep)
    with pytest.raises(RuntimeFailure):
        await tasks.models()
    assert len(ep.calls) == 1


async def test_read_legacy_history_and_midstream_failure(tmp_path):
    row = {"id": "t", "modelProvider": "p"}
    turn = {"id": "one", "status": "completed", "items": []}

    def reply(method, params):
        if method == "thread/read":
            return {"thread": dict(row, turns=[turn] if params["includeTurns"] else [])}
        if params["cursor"]:
            raise RpcError(method, {"message": "no rollout found for thread id t"})
        return {"data": [turn], "nextCursor": "older"}

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    assert await tasks.read(row) == dict(row, turns=[turn])
    assert ep.calls == [("thread/read", {"threadId": "t", "includeTurns": True})]
    with pytest.raises(RpcError):
        await tasks.read(row, limit=2)


@pytest.mark.parametrize("argv", [["--node", "other", "models"], ["models", "--node", "other"]])
async def test_models_remote_node_position_and_context(codex_server, argv):
    s = codex_server
    s.tasks.runtime.catalog = AsyncMock(return_value=s.tasks.runtime.endpoint.return_value)
    s.replies["model/list"] = {"data": []}
    result = await run(parser().parse_args([*argv, "--provider", "custom"]))
    assert result == {"harness": "codex", "node": "other", "provider": "custom", "models": []}
    assert s.wire == [("ping", {}), ("models", {"provider": "custom"})]
    assert s.options[1] == {"origin_node": "here", "mutating": False, "timeout": 45.0}
    assert len(s.calls) == 1 and s.calls[0][1]["modelProvider"] == "custom"
    s.tasks.runtime.endpoint.assert_not_awaited()


@pytest.mark.parametrize("tail,limit", [([], None), (["--limit", "0"], 0), (["--last"], 1), (["--limit", "2"], 2)])
async def test_remote_read_exact_limit_and_legacy_wire(codex_server, tail, limit):
    s = codex_server
    turns = [{"id": str(i), "items": [], "status": "completed"} for i in (1, 2, 3)]
    s.replies["read_with_turns"] = {"thread": dict(s.row, turns=turns)}
    s.replies["thread/turns/list"] = {"data": turns[::-1]}
    result = await run(parser().parse_args(["--node", "other", "read", "--session", "codex:t", *tail]))
    assert result["thread"]["turns"] == (turns if limit is None else turns[len(turns)-limit:])
    assert [op for op, _ in s.wire] == (["read"] if limit is None else ["ping", "read"])
    args = s.wire[-1][1]
    assert args["thread"] == "t" and "last" not in args
    assert ("limit" in args) == (limit is not None) and args.get("limit") == limit
    assert s.calls[0] == ("thread/read", {"threadId": "t", "includeTurns": limit is None})
    assert len(s.calls) == (2 if limit else 1)


@pytest.mark.parametrize("op", ["read", "driver.read"])
async def test_codex_read_direct_last_and_bad_input(codex_server, op):
    s = codex_server
    target = {"thread": "t"} if op == "read" else {"harness": "codex", "sessionId": "t"}
    envelope = {"protoVersion": 1, "op": op}
    for args in ({"limit": False}, {"limit": 1.0}, {"limit": -1}, {"limit": "1"}, {"last": 1},
                 {"last": True, "limit": 2}, {"last": True, "cursor": "x"}, {"cursor": ""}):
        with pytest.raises(ConfigUsageError):
            await rpc.dispatch_rpc_request({**envelope, "args": {**target, **args}})
    s.tasks.resolve.assert_not_awaited()
    assert not s.calls
    result = await rpc.dispatch_rpc_request({**envelope, "args": {**target, "last": True}})
    assert result["thread"]["turns"] == []
    assert s.calls[-1][0] == "thread/turns/list" and s.calls[-1][1]["limit"] == 1


@pytest.mark.parametrize("limit", [None, 1])
async def test_read_ephemeral_metadata_never_makes_failed_history_look_empty(codex_server, limit):
    s = codex_server
    s.row["ephemeral"] = True
    method = "thread/read" if limit is None else "thread/turns/list"
    key = "read_with_turns" if limit is None else method
    s.replies[key] = RpcError(method, {"message": "no rollout found for thread id t"})
    with pytest.raises(RpcError):
        await s.tasks.read(s.row, limit=limit)


@pytest.mark.parametrize("overrides", [
    {"requestId": ""}, {"requestId": " "}, {"requestId": False}, {"external": 1}, {"sender": " "},
    {"args": {"thread": " "}}, {"args": {"thread": "t", "name": "n"}}, {"args": {"name": ""}},
    {"args": {"thread": "t", "provider": ""}}, {"args": {"thread": "t", "harness": "claude"}},
    {"args": {"thread": "t", "wait": False}}, {"args": {"session": "t"}}, {"op": "driver.archive"},
    {"args": {"thread": "t", "harness": " "}},
])
async def test_invalid_management_envelope_before_runtime(monkeypatch, overrides):
    monkeypatch.setattr(rpc, "Runtime", lambda *a, **kw: pytest.fail("unexpected Runtime"))
    envelope = dict(protoVersion=1, op="archive", args={"thread": "t"}, requestId="a1")
    with pytest.raises(ConfigUsageError):
        await rpc.dispatch_rpc_request({**envelope, **overrides})


@pytest.mark.parametrize("target", [
    ["--thread", " "], ["--session", "t"], ["--session", "pi:t"], ["--session", "other:t"],
    ["--session", "codex:"], ["--name", "n", "--provider", " "], ["--thread", "t", "--request-id", ""],
    ["--thread", "t", "--harness", "all"], ["--thread", "t", "--harness", " "],
])
async def test_invalid_management_target_before_ping(codex_server, target):
    with pytest.raises((ConfigUsageError, cli.UsageFailure)):
        await run(parser().parse_args(["--node", "other", "compact", *target]))
    assert not codex_server.wire


async def test_management_external_requires_explicit_sender(codex_server, monkeypatch):
    monkeypatch.setenv("HMUX_AGENT", "env-only")
    with pytest.raises(RuntimeFailure, match="attribution"):
        await run(parser().parse_args(["--external", "archive", "--session", "other:codex:t"]))
    with pytest.raises(RuntimeFailure, match="attribution"):
        await rpc.dispatch_rpc_request(dict(protoVersion=1, op="compact", args={"thread": "t"},
                                            external=True, requestId="c1"))
    assert not codex_server.wire and not codex_server.calls


@pytest.mark.parametrize("status", ["active", {"type": "active", "activeFlags": ["waitingOnUserInput"]},
                                    "systemError", None, "unknown", "idle"])
@pytest.mark.parametrize("op", ["archive", "compact"])
async def test_management_refuses_busy_or_unknown(codex_server, op, status):
    s = codex_server
    s.row.update(status=status, historyMode="paginated")
    s.tasks.list = AsyncMock(return_value=[s.row])
    s.replies["thread/turns/list"] = {"data": [{"id": "running", "status": "inProgress", "items": []}]}
    with pytest.raises(RuntimeFailure):
        await s.tasks.manage_thread(op, thread="t")
    assert not any(m in {"thread/archive", "thread/compact/start", "thread/resume"} for m, _ in s.calls)


@pytest.mark.parametrize("op,method", [("archive", "thread/archive"), ("unarchive", "thread/unarchive"),
                                       ("compact", "thread/compact/start")])
async def test_management_concurrent_replay_and_drift(codex_server, op, method):
    s = codex_server
    s.row.update(status="idle")
    s.replies[method] = {"thread": s.row} if op == "unarchive" else {}
    s.tasks.list = AsyncMock(return_value=[s.row])
    kwargs = dict(op=op, thread="last", actor="A", external=False, request_id="same")
    first, second = await asyncio.gather(*(s.tasks.manage_thread(**kwargs) for _ in range(2)))
    assert sum(bool(r.get("reusedReceipt")) for r in [first, second]) == 1
    for patch in [dict(actor="B"), dict(external=True), dict(thread="t"), dict(provider="p"),
                  dict(op="compact" if op != "compact" else "archive")]:
        with pytest.raises(RuntimeFailure, match="different operation"):
            await s.tasks.manage_thread(**{**kwargs, **patch})
    assert s.tasks.list.await_count == 1
    assert [params for name, params in s.calls if name == method] == [{"threadId": "t"}]


@pytest.mark.parametrize("response,exception,state", [
    (RpcError("thread/archive", {"code": -32601}), UnsupportedCapabilityError, "failed"),
    (RpcError("thread/archive", {"code": -32600, "message": "unknown variant `thread/archive`"}), UnsupportedCapabilityError, "failed"),
    (RpcError("thread/archive", {"code": -32600, "message": "unknown variant `foo`"}), RpcError, "failed"),
    (RpcError("thread/archive", {"code": -32602, "message": "method not found"}), RpcError, "failed"),
    (TransportError("timeout"), TransportError, "uncertain"), ({"unexpected": True}, TransportError, "uncertain"),
])
async def test_management_uncertain_and_failed_receipts(codex_server, response, exception, state, tmp_path):
    s = codex_server
    s.row.update(status="notLoaded")
    s.tasks.list = AsyncMock(return_value=[s.row])
    s.replies["thread/archive"] = response
    with pytest.raises(exception):
        await s.tasks.manage_thread("archive", thread="t", request_id="archive")
    assert read_json(tmp_path / "receipts" / (key("archive") + ".json"))["state"] == state
    with pytest.raises(RuntimeFailure, match=state):
        await s.tasks.manage_thread("archive", thread="t", request_id="archive")
    assert s.tasks.list.await_count == 1


async def test_management_restore_selection_and_conflicts(codex_server):
    s = codex_server
    rows = [dict(id=tid, name="Restored", modelProvider="p") for tid in ["t", "test", "team"]]
    s.tasks.list = AsyncMock(return_value=rows)
    for target in (dict(thread="te"), dict(name="Restored")):
        with pytest.raises(ConfigUsageError, match="team"):
            await s.tasks.manage_thread("unarchive", **target)
    for target in (dict(thread="missing"), dict(name="REST"), dict(thread="t", provider="other")):
        with pytest.raises(RuntimeFailure):
            await s.tasks.manage_thread("unarchive", **target)
    assert not s.calls
    for row, target in zip(rows, [dict(thread="t"), dict(thread="tes"), dict(thread="tea")]):
        s.replies["thread/unarchive"] = {"thread": row}
        restored = await s.tasks.manage_thread("unarchive", **target)
        assert restored["threadId"] == row["id"] and not restored["archived"]
    with pytest.raises(TransportError, match="Verify"):
        await s.tasks.manage_thread("unarchive", thread="t")
    s.replies["thread/loaded/list"] = {"data": []}
    with pytest.raises(RuntimeFailure, match="resume"):
        await s.tasks.manage_thread("compact", thread="t")
    assert all(m in {"thread/unarchive", "thread/read", "thread/loaded/list"} for m, _ in s.calls)


@pytest.mark.parametrize("harness", ["codex", "all"])
@pytest.mark.parametrize("limit", [0, 10])
async def test_multinode_catalog_pushdown_and_diagnostics(tmp_path, monkeypatch, harness, limit):
    rows = _threads()

    def reply(method, params):
        if method == "thread/loaded/list":
            return {"data": []}
        assert method == "thread/list"
        return _catalog_page(rows, params)

    endpoints = [_QueryEndpoint(reply), _QueryEndpoint(reply)]
    sources = [_query_tasks(tmp_path / node, ep) for node, ep in zip(("here", "B"), endpoints)]
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={
        name: NodeSpec(name=name, target=name, state_dir=str(tmp_path / name))
        for name in ("B", "offline")
    })
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)
    monkeypatch.setenv("HMUX_NODE", "all")
    monkeypatch.setenv("HMUX_STATE_DIR", str(tmp_path / "here"))
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(tmp_path / "config.json"))
    for module, source in zip((cli, rpc), sources):
        monkeypatch.setattr(module, "Runtime", lambda *a, rt=source.runtime, **kw: rt)
        monkeypatch.setattr(module, "Tasks", lambda runtime, t=source: t)
    monkeypatch.setenv("HMUX_NODE_ID", "remote-B")
    sources[1].runtime.node_id = "remote-B"
    monkeypatch.setattr(CodexDriver, "probe", lambda self: {"installed": True})
    monkeypatch.setattr(CodexDriver, "_ensure_tasks",
                        lambda self: sources[int(Path(self._rt_kwargs["state_dir"]).name == "B")])
    calls = []

    async def exchange(self, op, args, **kw):
        assert op == ("list" if harness == "codex" else "driver.list") and args["limit"] == limit
        calls.append(self.spec.name)
        if self.spec.name == "offline":
            raise TransportError("lost connection")
        result = await rpc.dispatch_rpc_request(self._build_envelope(op, args))
        return {**result, "harnessWarnings": {"pi": "unavailable"}}

    monkeypatch.setattr(rpc.SshTransport, "call", exchange)
    result = await run(parser().parse_args(["list", "--harness", harness, "--limit", str(limit)]))
    assert calls == ["B", "offline"]
    assert [len(ep.requests("thread/list")) for ep in endpoints] == [int(limit > 0)] * 2
    key, field = ("threads", "id") if harness == "codex" else ("sessions", "sessionId")
    assert [(r["node"], r[field]) for r in result[key]] == [
        (node, r["id"]) for r in rows[:limit // 2] for node in ["here", "remote-B"]
    ]
    rendered = cli.format_list_text(result)
    assert rendered.count("lost connection") == rendered.count("unavailable") == 1
    assert "(no sessions)" in rendered if not limit else rendered.count(rows[0]["id"]) == 2


async def test_archive_cannot_treat_unreadable_history_as_empty(codex_server):
    s = codex_server
    s.row.update(status="idle")
    s.tasks.list = AsyncMock(return_value=[s.row])
    s.replies["read_with_turns"] = RpcError("thread/read", {"message": "permission denied for list_turns"})
    with pytest.raises(RpcError):
        await s.tasks.manage_thread("archive", thread="t")
    assert not any(method == "thread/archive" for method, _ in s.calls)


def test_codex_permission_rejection_does_not_consume_stdin(codex_server, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_read_text_input", lambda *args: pytest.fail("consumed input"))
    assert cli.main(["send", "--session", "other:codex:t", "--message-file", "-",
                     "--permission-mode", "plan"]) == 2
    assert "permission_mode" in capsys.readouterr().err and not codex_server.wire


@pytest.mark.parametrize("op", ["archive", "unarchive", "compact"])
async def test_management_never_falls_back_to_substring(codex_server, op):
    s = codex_server
    s.row.update(status={"type": "idle"}, name="Alpha")
    rows = [s.row, dict(s.row, id="backup", name="Alpha Backup")]
    s.tasks.list = AsyncMock(return_value=rows)
    method = "thread/" + ("compact/start" if op == "compact" else op)
    s.replies[method] = {"thread": s.row} if op == "unarchive" else {}
    await s.tasks.manage_thread(op, name="Alpha", request_id="first")
    rows.pop(0)
    assert select_name(rows, "Alpha")["id"] == "backup"
    calls = s.calls.copy()
    for name in ("Alpha", "alpha backup"):
        with pytest.raises(RuntimeFailure, match="exact"):
            await s.tasks.manage_thread(op, name=name, request_id=name)
    assert s.calls == calls


@pytest.mark.parametrize("source", ["loaded", "endpoint", "initial"])
async def test_management_incomplete_catalog_requires_full_id(tmp_path, source):
    row = dict(id="visible", name="Alpha", modelProvider="p", status={"type": "idle"})
    if source == "initial":
        atomic_json(tmp_path / "initial" / "hidden.json", {"threadId": "hidden"})

    def reply(method, params):
        if method == "thread/list":
            return {"data": [row]}
        if method == "thread/loaded/list":
            if source == "endpoint":
                raise TransportError("disconnected")
            return {"data": ["hidden"] if source == "loaded" else []}
        if method == "thread/read":
            if params["threadId"] == "hidden":
                raise RpcError(method, {"message": "metadata unavailable"})
            return {"thread": row}
        assert method == "thread/archive"
        return {}

    ep = _QueryEndpoint(reply)
    tasks = _query_tasks(tmp_path, ep)
    assert await tasks.list() == [row]
    for target in (dict(name="Alpha"), dict(thread="vis"), dict(thread="last")):
        with pytest.raises(RuntimeFailure, match="Incomplete"):
            await tasks.manage_thread("archive", **target)
    assert not ep.requests("thread/archive")
    await tasks.manage_thread("archive", thread="visible")
    assert ep.requests("thread/archive") == [{"threadId": "visible"}]


@pytest.mark.parametrize("op", ["archive", "unarchive", "compact"])
def test_management_duplicate_exact_names_exit_two(codex_server, capsys, op):
    s = codex_server
    s.tasks.list = AsyncMock(return_value=[dict(s.row, name="Alpha", id=tid) for tid in ("one", "two")])
    assert cli.main([op, "--name", "Alpha"]) == 2
    assert "Ambiguous" in capsys.readouterr().err
    assert not s.calls
