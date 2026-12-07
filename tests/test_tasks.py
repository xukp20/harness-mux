import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_mux import runtime as runtime_mod

from codex_provider_runtime.cli import parser, run, status_code
from codex_provider_runtime.runtime import RuntimeFailure, Runtime
from codex_provider_runtime.state import FileLock, atomic_json, key, read_json
from codex_provider_runtime.tasks import Tasks, select_name
from codex_provider_runtime.transport import TransportError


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
