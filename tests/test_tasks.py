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
    wire = []

    async def loopback(self, op, args, **kwargs):
        wire.append((op, args))
        return await rpc.dispatch_rpc_request(self._build_envelope(
            op, args, request_id=kwargs.get("request_id"), sender=kwargs.get("sender")))

    monkeypatch.setattr(rpc.SshTransport, "call", loopback)
    return SimpleNamespace(tasks=tasks, row=row, replies=replies, calls=calls, wire=wire)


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
async def test_remote_auto_session_rejects_effort_before_network(codex_server, op, effort):
    argv = ["--node", "other", op, "--session", "s", "--message", "hi", "--effort", effort]
    with pytest.raises(ConfigUsageError, match="--effort"):
        await run(parser().parse_args(argv))
    assert not codex_server.wire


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
