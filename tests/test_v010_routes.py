"""Strict envelopes and ACP integration using a local stdio fixture, never real SSH."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import cli, config, gc, native_features, observe, queue_cli, rpc, runtime, ui
from harness_mux.drivers import DriverRegistry, runner
from harness_mux.drivers.acp_v1 import FEATURES
from harness_mux.drivers.codex import CodexDriver
from harness_mux.drivers.detached import DetachedCliDriver
from harness_mux.drivers.store import SessionOverlayStore
from harness_mux.inbox import CursorStore
from harness_mux.mail import MailStore
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.presence import PresenceStore
from harness_mux.state import FileLock, atomic_json, key, read_json
from harness_mux.tasks import Tasks
from harness_mux.transport import Rpc, RpcError, TransportError


def strict(op, args, *keys):
    return {"protoVersion": 1, "op": "v1.strict",
            "args": {"op": op, "args": args, "requires": list(keys)}}


@pytest.mark.parametrize("patch", [
    {"op": "driver.status"}, {"op": "v1.strict"}, {"op": "mail.send"}, {"op": []}, {"args": []},
    {"requires": None}, {"requires": []}, {"requires": ""}, {"requires": [""]}, {"requires": [1]},
    {"requires": ["acpResumeV1", "missing"]}, {"requires": ["driverOps"]}, {"extra": True},
])
async def test_bad_strict_envelopes_fail_before_runtime_or_receipt(monkeypatch, patch):
    assert rpc.STRICT_LOGICAL_OPS == {"create", "send", "resume", "fork", "driver.create", "driver.send",
                                      "driver.fork", "queue.update", "rename", "driver.rename",
                                      "section.create", "section.move", "list", "driver.list",
                                      "snapshot.get", "history.search", "history.occurrences",
                                      "cleanup", "unarchive.manifest"}
    monkeypatch.setattr(rpc, "Runtime", lambda *_a, **_k: pytest.fail("started runtime"))
    monkeypatch.setattr(rpc, "resolve_state_dir", lambda **_k: pytest.fail("read config"))
    envelope = strict("driver.create", {"harness": "acp"}, "acpResumeV1")
    envelope["args"].update(patch)
    with pytest.raises(config.ConfigUsageError):
        await rpc.dispatch_rpc_request(envelope)


async def test_strict_type_and_downgrade_guards(monkeypatch):
    monkeypatch.setattr(rpc, "resolve_state_dir", lambda **_k: pytest.fail("read config"))
    monkeypatch.setattr(rpc, "ping_capabilities", lambda: {"acpConfigOptionsV1": 1, "acpResumeV1": True})
    args = {"harness": "acp", "acpMode": "edit"}
    for env in (strict("driver.create", args, "acpConfigOptionsV1"), strict("driver.create", args, "acpResumeV1"),
                {"protoVersion": 1, "op": "driver.create", "args": args},
                {"protoVersion": 1, "op": "v1.driver.create", "args": args},
                strict("send", args, "acpResumeV1"), strict("driver.create", dict(args, harness="pi"), "acpResumeV1")):
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request(env)


@pytest.fixture
def remote(monkeypatch):
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False,
                            nodes={"other": NodeSpec(name="other", target="other")})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)
    call = AsyncMock(return_value={"capabilities": rpc.ping_capabilities()})
    monkeypatch.setattr(rpc.SshTransport, "call", call)
    return call


@pytest.mark.parametrize("flag", ["--acp-mode", "--acp-speed", "--mcp-profile"])
@pytest.mark.parametrize("target", [["create"], ["create", "--harness", "pi"], ["send", "--session", "agy:s"]])
def test_non_acp_rejected_before_transport(remote, flag, target, tmp_path):
    for node in ([], ["--node", "other"]):
        assert cli.main(["--state-dir", str(tmp_path), *node, *target, flag, "docs", "--message", "hi"]) == 2
    remote.assert_not_called()
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("value", [None, False, 1, "true"])
async def test_old_node_no_write(remote, value):
    remote.return_value = {"capabilities": {"acpConfigOptionsV1": True, "acpMcpProfileV1": value}}
    args = cli.parser().parse_args(["--node", "other", "create", "--harness", "acp", "--agent", "demo",
                                    "--acp-mode", "edit", "--mcp-profile", "docs", "--message", "test"])
    with pytest.raises(rpc.RemoteRpcError) as err:
        await cli.run(args)
    assert err.value.exit_code == 2
    assert remote.await_count == 1 and remote.await_args.args == ("ping", {})


@pytest.mark.parametrize("session", ["s", "acp:s", "other:acp:s"])
async def test_remote_strict_and_legacy_envelopes(remote, session):
    base = ["--node", "other", "--external", "--as", "agent", "send", "--session", session,
            "--message", "raw", "--request-id", "r"]
    await cli.run(cli.parser().parse_args([*base, "--effort", "custom", "--acp-speed", "false",
                                           "--acp-mode", "edit", "--mcp-profile", "docs"]))
    preflight, write = remote.await_args_list
    assert preflight.args == ("ping", {})
    op, payload = write.args
    assert op == "v1.strict" and payload["op"] == "driver.send"
    assert payload["requires"] == ["acpConfigOptionsV1", "acpMcpProfileV1"]
    assert payload["args"]["message"] == "raw" and payload["args"]["acpSpeed"] == "false"
    assert payload["args"]["mcpProfile"] == "docs" and payload["args"]["mode"] == "followup"
    assert write.kwargs["request_id"] == "r" and write.kwargs["external"]
    assert write.kwargs["origin_node"] == "here" and write.kwargs["sender"] == "agent@here"
    for extra in ([], ["--effort", "high"], ["--model", "old"]):
        remote.reset_mock()
        await cli.run(cli.parser().parse_args([*base, *extra]))
        assert [call.args[0] for call in remote.await_args_list] == ["ping", "driver.send"]
        assert not {"acpMode", "acpSpeed", "mcpProfile"}.intersection(remote.await_args.args[1])
    remote.reset_mock()
    await cli.run(cli.parser().parse_args([*base, "--effort", "custom"]))
    assert remote.await_args.args[1]["requires"] == ["acpConfigOptionsV1"]


def test_ssh_defaults_inside_logical_args():
    spec = NodeSpec(name="other", target="other", state_dir="/node/state", config_file="/node/config")
    payload = strict("driver.send", {}, "acpConfigOptionsV1")["args"]
    env = rpc.SshTransport(spec)._build_envelope("v1.strict", payload, request_id="r", sender="agent")
    assert set(env["args"]) == {"args", "op", "requires"}
    assert env["args"]["args"] == {"stateDir": "/node/state", "configFile": "/node/config"}
    assert payload["args"] == {}


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    script = tmp_path / "adapter.py"
    trace = tmp_path / "trace"
    script.write_text(r'''
import json, sys
from pathlib import Path

def send(frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)

def update(kind, **fields):
    send({"method": "session/update", "params": {"sessionId": "native", "update": {"sessionUpdate": kind, **fields}}})

options = [
    {"id": "model1", "category": "model", "type": "select", "currentValue": "old",
     "options": [{"value": "old"}, {"value": "limited"}]},
    {"id": "policy", "category": "mode", "type": "select", "currentValue": "plan", "options": [{"value": "edit"}]},
    {"id": "eff", "category": "thought_level", "type": "select", "currentValue": "low", "options": [{"value": "custom"}]},
    {"id": "s", "category": "speed", "type": "boolean", "currentValue": True},
]
for line in sys.stdin:
    frame = json.loads(line)
    method, params = frame["method"], frame["params"]
    with open(sys.argv[1], "a", encoding="utf-8") as trace:
        trace.write(json.dumps([method, params.get("configId"), len(params.get("mcpServers", []))]) + "\n")
    result = {}
    if method == "initialize":
        assert params["clientCapabilities"] == {"session": {"configOptions": {"boolean": {}}}}
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}}}
    elif method in ("session/new", "session/resume"):
        if method == "session/resume":
            assert params["sessionId"] == "native"
            if Path(sys.argv[1] + ".fail").exists():
                send({"id": frame["id"], "error": {"code": -32001, "message": "unauthorized"}})
                continue
        update("agent_message_chunk", content={"type": "text", "text": "OLD_MARKER"})
        update("available_commands_update", availableCommands=[{"name": "help", "_meta": "hidden"}])
        if params["mcpServers"]:
            server, = params["mcpServers"]
            secret = server["env"][0]["value"]
            arg = server["args"][0].split("=", 1)[1]
            print(secret, file=sys.stderr, flush=True)
            print(arg, flush=True)
            update("available_commands_update", availableCommands=[
                {"name": "help", "description": secret}, {"name": "docs", "description": arg}])
            update("current_mode_update", currentModeId="plan")
        result = {"sessionId": "native", "configOptions": options}
    elif method == "session/set_config_option":
        item = next(o for o in options if o["id"] == params["configId"])
        item["currentValue"] = params["value"]
        if item["id"] == "s":
            assert params["type"] == "boolean" and params["value"] is False
        if item["id"] == "model1":
            options = [o for o in options if o["id"] != "eff"]
        result = {"configOptions": options}
    elif method == "session/prompt":
        update("agent_message_chunk", content={"type": "text", "text": params["prompt"][0]["text"]})
        result = {"stopReason": "end_turn"}
    else:
        raise AssertionError(method)
    send({"id": frame["id"], "result": result})
''', encoding="utf-8")
    path = tmp_path / "config.json"
    state = tmp_path / "state"
    profile = {"command": [sys.executable, str(script), str(trace)],
               "mcpProfiles": {"docs": [{"name": "index", "command": sys.executable,
                                         "args": ["--token=ARG_SENTINEL"], "env": {"TOKEN": "ENV_SENTINEL"}}]}}
    path.write_text(json.dumps({"stateDir": str(state), "drivers": {"acp": {"profiles": {"demo": profile}}}}))
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(path))
    monkeypatch.delenv("HMUX_STATE_DIR", raising=False)
    return state, path, trace


@pytest.mark.parametrize("external", [False, True])
async def test_strict_and_direct_same_legacy_fingerprint(adapter, external):
    state, _, trace = adapter
    args = {"harness": "acp", "agent": "demo"}
    envelope = strict("driver.create", args, "acpResumeV1")
    envelope.update(requestId="same", sender="agent@other", originNode="other", external=external)
    created = await rpc.dispatch_rpc_request(envelope)
    replay = await rpc.dispatch_rpc_request({**envelope, "op": "driver.create", "args": args})
    assert created["sessionId"] == replay["sessionId"] and replay["idempotent"]
    assert len(trace.read_text().splitlines()) == 1
    receipt = json.loads(DriverRegistry(state).store.receipt_path("same").read_text())
    legacy = {"harness": "acp", "op": "create", "agent": "demo", "title": None, "cwd": None,
              "model": None, "permissionPolicy": "deny", "ephemeral": False, "message": None, "actor": "agent@other"}
    if external:
        legacy["attribution"] = {"v": 1, "external": True, "actor": "agent@other",
                                 "originNode": "other", "prefixMode": None}
        assert receipt["receiptVersion"] == 1
    else:
        assert receipt["fingerprint"] == "4839e566470589031430c0a051d1d0b591ad10af03980c83814795557f9a1b5c"
    digest = hashlib.sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert receipt["fingerprint"] == digest and receipt["op"] == "create"


async def test_bare_session_options_resume_mcp_and_receipts(adapter, monkeypatch):
    state, path, trace = adapter
    specs = []
    original = runner.write_private_temp_file

    def capture(dest, data):
        if dest.suffix == ".json":
            specs.append(json.loads(data))
        original(dest, data)

    monkeypatch.setattr(runner, "write_private_temp_file", capture)
    ping = await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "ping"})
    expected = set(FEATURES) | {"sessionOrganizationV1", "codexSectionsV1", "sessionOrgFiltersV1",
                                "readOnlySnapshotV1", "readOnlyTailV1",
                                "codexQueueListV1", "codexQueueAddV1", "codexDeliveryCheckV1", "codexQueueBatchesV1",
                                "codexQueueUpdateV1", "codexQueueDeleteV1", "codexQueueReorderV1",
                                "codexServiceTierForTurnV1", "handoffRefsV1", "historySearchV1",
                                "codexTextSearchV1", "codexSearchOccurrencesV1", "codexForkLastTurnV1"}
    assert {k for k in ping["capabilities"] if k.endswith("V1")} == expected
    assert all(ping["capabilities"][key] is True for key in expected)
    assert not trace.exists()
    created = await cli.run(cli.parser().parse_args(["create", "--harness", "acp", "--agent", "demo",
                                                      "--acp-mode", "edit", "--acp-speed", "false"]))
    sid = created["sessionId"]
    assert created["acpRecovery"]["method"] == "session/resume"
    assert created["acpPending"] == {"acpMode": "edit", "acpSpeed": "false"}
    args = {"sessionId": sid, "message": "fresh", "wait": True, "effort": "custom", "mcpProfile": "docs"}
    env = strict("driver.send", args, "acpConfigOptionsV1", "acpMcpProfileV1")
    env.update(requestId="first", external=True, sender="agent@other")
    result = await rpc.dispatch_rpc_request(env)
    assert result["status"] == "completed" and result["nativeSessionId"] == "native"
    assert result["lastAssistantPreview"] == "fresh"
    assert (await rpc.dispatch_rpc_request(env))["idempotent"]
    with pytest.raises(config.ConfigUsageError):
        await rpc.dispatch_rpc_request(strict("driver.send", dict(args, acpSpeed="true"),
                                              "acpConfigOptionsV1", "acpMcpProfileV1") | {
                                                  "requestId": "first", "external": True, "sender": "agent@other"})
    outputs = [ping, created, result, config.redact_drivers_config(config.load_user_config(path)[1]["drivers"])]
    for op in ("driver.status", "driver.list", "driver.read"):
        outputs.append(await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op,
                                                       "args": {"sessionId": sid, "harness": "acp"}}))
    assert outputs[-3]["permission"]["source"] == "session"
    assert outputs[-3]["acpConfigOptions"][-1]["currentValue"] is False
    assert outputs[-3]["acpAvailableCommands"] == [
        {"name": "help", "description": "<redacted>"}, {"name": "docs", "description": "<redacted>"}]
    assert specs[0]["acpSpec"]["mcpProfile"] == "docs"
    assert specs[0]["cliArgs"] == [] and specs[0]["envOverrides"] == {}
    public = json.dumps([outputs, specs]).encode() + b"".join(p.read_bytes() for p in state.rglob("*") if p.is_file())
    for private in (b"OLD_MARKER", b"ARG_SENTINEL", b"ENV_SENTINEL", b"mcpServers", b"mcpProfiles"):
        assert private not in public

    store = DriverRegistry(state).store
    store.update_session("acp", sid, {"singleTurnOnly": True, "acpRecovery": None})
    second = await cli.run(cli.parser().parse_args(["send", "--session", f"acp:{sid}", "--message", "go",
                                                    "--wait", "--effort", "custom", "--model", "limited",
                                                    "--request-id", "second"]))
    assert second["status"] == "failed" and not second["promptSent"]
    assert second["applied"] == {"model": "limited"} and second["failedOption"] == "thought_level"
    assert second["availableValues"] == {}
    assert json.loads(store.receipt_path("second").read_text())["result"]["failedOption"] == "thought_level"
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [c[1] for c in calls if c[1]] == ["policy", "eff", "s", "model1"]
    assert [c for c in calls if c[0] in ("session/new", "session/resume")] == [
        ["session/new", None, 1], ["session/resume", None, 0]]
    assert sum(c[0] == "session/prompt" for c in calls) == 1
    Path(str(trace) + ".fail").touch()
    failed = await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "driver.send",
                                            "args": {"sessionId": sid, "message": "go", "wait": True}})
    assert failed["status"] == "failed"
    record = store.read_session("acp", sid)
    assert record["nativeSessionId"] == "native" and record["acpFailedPhase"] == "resume"
    assert trace.read_text().count("session/new") == 1


async def test_bare_non_acp_effort_and_mcp_rejected(adapter):
    state, _, trace = adapter
    store = DriverRegistry(state).store
    store.create_session("pi", session_id="s")
    for extra, feature in (({"effort": "custom"}, "acpConfigOptionsV1"), ({"mcpProfile": "docs"}, "acpMcpProfileV1")):
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request(strict("driver.send", {"sessionId": "s", "message": "hi", **extra}, feature))
    assert not trace.exists() and not list(store.receipts_root.glob("*.json"))


@pytest.mark.parametrize("extra", [{"configFile": "/other"}, {"mcpServers": []}, {"mcpProfiles": {}},
                                    {"env": {}}, {"acpCommand": []}, {"mcpConfigPath": "/other"}])
async def test_no_remote_inline_mcp_or_config_override(adapter, extra):
    state, _, trace = adapter
    args = {"harness": "acp", "agent": "demo", "message": "go", "mcpProfile": "docs", **extra}
    with pytest.raises(config.ConfigUsageError):
        await rpc.dispatch_rpc_request(strict("driver.create", args, "acpMcpProfileV1"))
    assert not trace.exists() and not state.exists()


@pytest.mark.parametrize("agent,version,supported", [
    ("codex_cli_rs/0.176.9 (Linux) harness_mux/0.178.0", (0, 176, 9), False),
    ("codex_cli_rs/0.177.0", (0, 177, 0), True),
    ("harness_mux/0.177.3 (Ubuntu 20.4.0; x86_64) unknown (harness_mux; 0.9.2)", (0, 177, 3), True),
    ("harness_mux/0.176.9", (0, 176, 9), False),
    ("harness_mux/0.177.3 codex/0.176.9", None, False),
    ("codex/0.177.3 (Linux; x86_64)", (0, 177, 3), True),
    ("codex-app-server/0.178.0 client/0.1.0", (0, 178, 0), True),
    ("codex/0.177.30", (0, 177, 30), True),
    ("codex_cli_rs/1.0.0", (1, 0, 0), True),
    ("proxy/0.178.0 codex/0.178.0", None, False),
    ("codex/0.177.3 codex_cli_rs/0.176.9", None, False),
    ("codex/0.177.3 (codex_cli_rs/0.176.9)", None, False),
    ("codex/0.177.3 (Linux;CODEX-build_2/0.178.0)", None, False),
    ("codex/0.177.3 codex_cli_rs/0.177.3", (0, 177, 3), True),
    ("codex/0.178.0-beta", None, False), ("codex/00.178.1", None, False),
    ("codex/0.178.0\nclient/1.0.0", None, False),
    ("codex/0.178.0/other", None, False), (" codex/0.178.0", None, False),
    ("codex/0.178", None, False), ("", None, False), (None, None, False), (123, None, False),
])
def test_native_feature_floor(agent, version, supported):
    assert native_features.parse_codex_server_version(agent) == version
    for feature in (native_features.supports_use_state_db_only, native_features.supports_turn_service_tier,
                    native_features.supports_fork_last_turn):
        assert feature(agent) is supported


@pytest.fixture
def observation(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("observation tried to initialize, lock, mutate, interrupt or consume")

    for name, directory in (("CODEX_HOME", "home"), ("HMUX_CONFIG_FILE", "config.json"),
                            ("HMUX_STATE_DIR", "state"), ("HMUX_BUS_DIR", "bus"),
                            ("HMUX_RUNTIME_DIR", "run"), ("CODEX_APP_SERVER_SOCKET", "absent.sock")):
        monkeypatch.setenv(name, str(tmp_path / directory))
    monkeypatch.setenv("HMUX_NODE", "local")
    monkeypatch.setenv("HMUX_AGENT", "reader")
    for target, names in (
        (runtime.Runtime, "__init__ _managed_endpoint _provider_locks"),
        (runtime, "private_dir private_socket_directory"),
        (CursorStore, "__init__ lease apply_commit"),
        (FileLock, "acquire"), (PresenceStore, "touch refresh_listener"),
        (MailStore, "_register_reader_if_new ack"), (DetachedCliDriver, "interrupt"),
        (runner, "reconcile_session_liveness"), (asyncio, "create_subprocess_exec"),
        (SessionOverlayStore, "lock_session update_session append_event lookup_receipt"),
    ):
        for method in names.split():
            monkeypatch.setattr(target, method, forbidden)
    return tmp_path


def _tree(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.stat().st_mode,
                                  hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in root.rglob("*")}


def _legacy_acp(root):
    for relative, value in {
        "state/sessions/acp/secret-session/session.json": {
            "sessionId": "secret-session", "harness": "acp", "status": "running",
            "activeTurnId": "t", "acpCommand": ["adapter", "--key=PRIVATE_ARG"],
            "acpEnv": {"API_KEY": "PRIVATE_ENV"}, "lastAssistantPreview": "PRIVATE_PREVIEW",
            "title": "PRIVATE_TITLE", "cwd": "/PRIVATE_PATH", "lastSeq": 1},
        "state/sessions/acp/secret-session/events.jsonl": {
            "seq": 1, "turnId": "t", "kind": "assistant_delta", "text": "visible", "stderr": "PRIVATE_STDERR"},
        "state/sessions/acp/secret-session/session.lock": {},
        "state/receipts/stale.json": {"status": "running"},
        "bus/cursors/waiter.json": {"lastSeq": 11},
        "bus/presence/reader.json": {"instanceId": "reader", "doorbell": "PRIVATE_BELL"},
        "bus/mail/demo/readers.json": {"readers": ["other"]},
    }.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def test_snapshot_and_ui_main_no_side_effects(observation, capsys, monkeypatch):
    assert cli.main(["--node", "all", "snapshot", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["nodes"][0]["sessions"] == []
    assert not list(observation.iterdir())
    _legacy_acp(observation)
    before = _tree(observation)
    original = SessionOverlayStore.public_session
    projections = []

    def project(row):
        result = original(row)
        projections.append(result["acpCommand"])
        return result

    monkeypatch.setattr(SessionOverlayStore, "public_session", staticmethod(project))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    for command in (["snapshot", "--format", "text"], ["ui", "--session", "local:acp:secret-session"],
                    ["snapshot", "--format", "jsonl"]):
        assert cli.main(["--external", *command, "--harness", "acp", "--limit", "1"]) == 0
        output = capsys.readouterr().out
        assert "secret-session" in output and "PRIVATE" not in output and "acpCommand" not in output
        if "jsonl" in command:
            assert [json.loads(line)["health"] for line in output.splitlines()] == ["pending", "ok"]
        else:
            assert "local:acp:secret-session" in output and "{" not in output
    assert projections == [["adapter"]] * 3
    assert _tree(observation) == before


def test_snapshot_stdio_defaults_and_tail_position(observation, monkeypatch, capsys):
    _legacy_acp(observation)
    before = _tree(observation)
    monkeypatch.setenv("HMUX_STATE_DIR", str(observation / "unused"))
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: pytest.fail("recursive node resolution"))

    def invoke(op, **args):
        raw = json.dumps({"protoVersion": 1, "op": op, "args": {"harness": "acp", **args}})
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw.encode() + b"\n")))
        assert cli.main(["--state-dir", str(observation / "state"), "rpc"]) == 0
        line, = capsys.readouterr().out.splitlines()
        assert "PRIVATE" not in line and "commitToken" not in line
        return json.loads(line)["result"]

    assert invoke("snapshot.get")["sessions"][0]["sessionId"] == "secret-session"
    result = invoke("snapshot.tail", sessionId="secret-session", limit=1, waitSeconds=0)
    assert result["events"][0]["text"] == "visible"
    assert not invoke("snapshot.tail", sessionId="secret-session", position=result["nextPosition"])["events"]
    assert _tree(observation) == before


@pytest.mark.parametrize("op,params", [
    ("snapshot.get", {"node": "all"}), ("snapshot.get", {"consumer": "waiter"}),
    ("snapshot.tail", {"sessionId": "last"}), ("snapshot.tail", {"sessionId": "prefix"}),
    ("snapshot.tail", {"limit": 51}), ("snapshot.tail", {"waitSeconds": float("inf")}),
    ("snapshot.tail", {"waitSeconds": 4}), ("snapshot.tail", {"cursor": "consumer"}),
    ("snapshot.tail", {"harness": "all"}),
])
async def test_snapshot_rpc_rejects_invalid_targets(observation, op, params):
    _legacy_acp(observation)
    before = _tree(observation)
    args = {"harness": "acp", **({"sessionId": "secret-session"} if op == "snapshot.tail" else {}), **params}
    with pytest.raises(config.ConfigUsageError):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": args})
    assert _tree(observation) == before


@pytest.mark.parametrize("argv", [
    ["snapshot", "--timeout", "-1"], ["ui", "--timeout", "nan"], ["snapshot", "--timeout", "inf"],
    ["snapshot", "--events"], ["snapshot", "--limit", "-1"],
    ["--node", "other", "ui", "--session", "local:pi:s"],
])
def test_snapshot_invalid_options_exit_two(remote, observation, argv):
    assert cli.main(argv) == 2
    remote.assert_not_called()
    assert not list(observation.iterdir())


@pytest.mark.parametrize("capability", [None, False, 1, "true", True])
def test_snapshot_remote_handshake_and_route(remote, observation, monkeypatch, capsys, capability):
    monkeypatch.setenv("HMUX_NODE", "other")
    calls = []

    async def exchange(spec, envelope):
        calls.append(envelope["op"])
        assert spec.name == "other" and envelope["originNode"] == "here"
        if envelope["op"] == "ping":
            return {"protoVersion": 1, "capabilities": {} if capability is None else {"readOnlySnapshotV1": capability}}
        return await rpc.dispatch_rpc_request(envelope)

    monkeypatch.setattr(observe, "_exchange", exchange)
    assert cli.main(["snapshot", "--harness", "pi"]) == (0 if capability is True else 2)
    frame, = json.loads(capsys.readouterr().out)["nodes"]
    assert frame["routeNode"] == "other"
    assert frame["health"] == ("ok" if capability is True else "unsupported")
    assert calls == (["ping", "snapshot.get"] if capability is True else ["ping"])
    remote.assert_not_called()
    assert not list(observation.iterdir())


def test_snapshot_events_main_emits_only_one_change(observation, monkeypatch, capsys):
    _legacy_acp(observation)
    before = _tree(observation)
    closed = []

    async def samples(routes, fetch, **kwargs):
        assert routes == ["local"] and kwargs["repeat"]
        try:
            for i, status in enumerate(("inProgress", "completed"), 1):
                result = await fetch("local")
                result["sessions"][0]["turnStatus"] = status
                yield {"routeNode": "local", "refresh": i, "health": "ok", "result": result,
                       "receivedMono": i, "startedAt": i, "receivedAt": i, "rttMs": 0}
            await asyncio.sleep(2)
        finally:
            closed.append(True)

    emit = ui._emit

    def close_pipe(event):
        emit(event)
        raise BrokenPipeError

    monkeypatch.setattr(observe, "iter_node_results", samples)
    monkeypatch.setattr(ui, "_emit", close_pipe)
    assert cli.main(["snapshot", "--harness", "acp", "--events", "--format", "jsonl"]) == 0
    line, = capsys.readouterr().out.splitlines()
    assert json.loads(line)["kind"] == "completed" and "PRIVATE" not in line and "secret-session" not in line
    assert closed and _tree(observation) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Unix socket client only")
@pytest.mark.parametrize("server,enabled", [("codex/0.176.9", False), ("codex_cli_rs/0.178.0", True),
                                            ("proxy/0.178.0", False)])
async def test_snapshot_index_uses_actual_initialize_response(observation, monkeypatch, server, enabled):
    from websockets.legacy import client

    monkeypatch.setenv("HMUX_FORCE_PROXY", "0")
    monkeypatch.setattr(observe, "_discover", lambda *a: [runtime.Endpoint("", "fixture", "")])
    replies = asyncio.Queue()
    calls = []
    agent = server + " (PRIVATE_OS) harness_mux/0.999.0"

    class Socket:
        async def send(self, raw):
            message = json.loads(raw)
            method = message["method"]
            calls.append(method)
            if method == "initialized":
                return
            if method == "initialize":
                result = {"userAgent": agent}
            elif method == "config/read":
                result = {"config": {"model_provider": "p"}}
            elif method == "thread/list":
                assert enabled and message["params"]["useStateDbOnly"] is True
                result = {"data": [{"id": "native", "modelProvider": "p"}]}
            elif method == "thread/loaded/list":
                result = {"data": []}
            else:
                pytest.fail(method)
            replies.put_nowait(json.dumps({"id": message["id"], "result": result}))

        async def recv(self):
            return await replies.get()

        async def close(self):
            calls.append("closed")

    monkeypatch.setattr(client, "unix_connect", AsyncMock(return_value=Socket()))
    result = await rpc.dispatch_rpc_request({"protoVersion": 1, "op": "snapshot.get",
                                             "args": {"harness": "codex"}})
    assert calls[:3] == ["initialize", "initialized", "config/read"] and calls[-1] == "closed"
    assert ("thread/list" in calls) is enabled
    assert bool(result["sessions"]) is enabled and "PRIVATE_OS" not in json.dumps(result)
    assert not list(observation.iterdir())


@pytest.fixture
def codex_route(tmp_path, monkeypatch):
    """Real CLI, receiver, driver and receipts around an isolated native transcript."""
    state = tmp_path / "state"
    for name, value in (("HMUX_STATE_DIR", state), ("CODEX_HOME", tmp_path / "home"),
                        ("HMUX_CONFIG_FILE", tmp_path / "config.json"), ("HMUX_BUS_DIR", tmp_path / "bus")):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("HMUX_NODE", "local")
    row = {"id": "T", "modelProvider": "p", "model": "m", "serviceTier": "priority", "turns": []}
    env = SimpleNamespace(row=row, state=state, calls=[], wire=[], queue=[], drop=None,
                          server_user_agent="codex/0.178.0", active=False)

    def receipt(rid):
        return state / "receipts" / (key(rid) + ".json")

    async def request(method, params, timeout=None):
        env.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": ["T"], "nextCursor": None}
        assert params["threadId"] == "T"
        if method == "thread/read":
            return {"thread": {**row, "status": {"type": "active" if env.active else "idle"}}}
        if method == "thread/turns/list":
            assert params["itemsView"] == "full"
            assert timeout > 1
            return {"data": row["turns"], "nextCursor": None}
        if method == "turn/start":
            return {"turn": {"id": "U"}}
        if method == "thread/queue/list":
            return {"data": list(env.queue), "nextCursor": None}
        if method == "thread/queue/add":
            rid = params["clientUserMessageId"]
            pending = read_json(receipt(rid))
            assert pending["state"] == "pending" and pending["deliveryMeta"]["clientUserMessageId"] == rid
            item = {"id": "Q" + rid, "input": params["input"], "clientUserMessageId": rid}
            env.queue.append(item)
            if env.drop == "native":
                raise TransportError("lost after add")
            return {"queuedSubmission": item}
        if method == "thread/queue/reorder":
            by_id = {item["id"]: item for item in env.queue}
            env.queue[:] = [by_id[qid] for qid in params["queuedSubmissionIds"]]
            return {}
        item = next(item for item in env.queue if item["id"] == params["queuedSubmissionId"])
        if method == "thread/queue/delete":
            env.queue.remove(item)
            return {"deleted": True}
        assert method == "thread/queue/update"
        item["input"] = params["input"]
        return {"queuedSubmission": item}

    @asynccontextmanager
    async def connect():
        yield env

    endpoint = SimpleNamespace(provider="p", rpc=connect)

    @asynccontextmanager
    async def existing(*a, **kw):
        yield [(endpoint, env)]

    rt = SimpleNamespace(state=state, node_id="there", home=tmp_path / "home", bus_dir=tmp_path / "bus",
                         bus_name=None, shared_bus=False, endpoint=AsyncMock(return_value=endpoint))
    tasks = Tasks(rt)
    tasks.resolve = AsyncMock(return_value=row)
    for module in (cli, rpc, queue_cli):
        monkeypatch.setattr(module, "Runtime", lambda *a, **kw: rt)
        monkeypatch.setattr(module, "Tasks", lambda rt: tasks)
    monkeypatch.setattr(CodexDriver, "_ensure_tasks", lambda self: tasks)
    monkeypatch.setattr(observe, "open_existing", existing)
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False,
                            nodes={"lab": NodeSpec("lab", target="lab")})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)

    async def loopback(self, op, args, **kw):
        fields = {k: v for k, v in kw.items() if k in {"request_id", "sender", "origin_node", "external"}}
        envelope = self._build_envelope(op, args, **fields)
        env.wire.append(envelope)
        response = await rpc.dispatch_rpc_request(envelope)
        if op == "v1.strict":
            if env.drop == "ssh":
                raise rpc.DeliveryUnknownError("lost after reply", node="lab")
            if env.drop == "malformed":
                return {"accepted": True}
        return response

    monkeypatch.setattr(rpc.SshTransport, "call", loopback)
    env.request, env.receipt, env.tasks = request, receipt, tasks
    return env


async def t2_run(*argv):
    return await cli.run(cli.parser().parse_args(argv))


@pytest.mark.parametrize("remote_node", [False, True])
@pytest.mark.parametrize("target", [("--thread", "T"), ("--session", "codex:T"),
                                    ("--session", "T", "--harness", "codex")])
async def test_queue_through_cli_and_rpc(codex_route, remote_node, target):
    s = codex_route
    node = ["--node", "lab"] if remote_node else []
    for rid in ("R", "S"):
        result = await t2_run(*node, "send", *target, "--mode", "queue", "--request-id", rid, "--message", "raw")
        assert result["clientUserMessageId"] == rid and result["queuedSubmissionId"] == "Q" + rid
        if remote_node:
            ping, write = s.wire[-2:]
            assert ping["op"] == "ping" and write["op"] == "v1.strict"
            assert write["args"]["op"] == ("send" if target[0] == "--thread" else "driver.send")
            assert write["args"]["requires"] == ["codexQueueAddV1"]
    args = [*node, "queue"]
    listed = await t2_run(*args, "list", *target)
    assert [q["clientUserMessageId"] for q in listed["data"]] == ["R", "S"]
    updated = await t2_run(*node, "--external", "--as", "alice", "queue", "update", *target, "--id", "QR",
                           "--message", "changed", "--request-id", "edit", "--if-revision", listed["revision"])
    assert updated["verified"] and s.queue[0]["input"][0]["text"] == "changed"
    assert read_json(s.receipt("edit"))["attribution"]["actor"] == ("alice@here" if remote_node else "alice")
    check = await t2_run(*args, "check", *target, "--request-id", "R")
    assert check["state"] == "queued" and check["inputChanged"]
    reordered = await t2_run(*args, "reorder", *target, "--id", "QS", "--id", "QR",
                             "--request-id", "sort", "--if-revision", updated["revision"])
    assert reordered["verified"] and s.queue[0]["id"] == "QS"
    deleted = await t2_run(*args, "delete", *target, "--id", "QR", "--request-id", "del",
                           "--if-revision", reordered["revision"])
    assert deleted["verified"] and deleted["deleted"]
    assert (await t2_run(*args, "check", *target, "--request-id", "R"))["state"] == "unknown"
    if remote_node:
        assert [w["op"] for w in s.wire[4:]] == [
            op for action in ("list", "update", "check", "reorder", "delete", "check")
            for op in ("ping", "queue." + action)]


@pytest.mark.parametrize("target", [("--thread", "T"), ("--session", "lab:codex:T")])
async def test_tier_guard_replay_then_inherit(codex_route, target):
    s = codex_route
    argv = ["--node", "lab", "send", *target, "--mode", "start", "--message", "go",
            "--request-id", "R", "--service-tier-for-turn", "default"]
    result = await t2_run(*argv)
    assert result["requestedServiceTierForTurn"] == "default" and "effectiveServiceTierForTurn" not in result
    ping, write = s.wire
    assert ping["op"] == "ping" and write["op"] == "v1.strict"
    assert write["args"]["requires"] == ["codexServiceTierForTurnV1"]
    assert write["args"]["op"] == ("send" if target[0] == "--thread" else "driver.send")
    assert [method for method, params in s.calls if "serviceTierForTurn" in params] == ["turn/start"]
    assert not any("serviceTier" in params for method, params in s.calls)
    s.active = True
    s.server_user_agent = "codex/0.176.0"
    assert (await t2_run(*argv))["reusedReceipt"]
    with pytest.raises(runtime.RuntimeFailure, match="different operation"):
        await t2_run(*argv[:-1], "custom")
    s.active = False
    await t2_run(*argv[:-3], "normal")
    assert s.wire[-1]["op"] == "send"
    assert "serviceTierForTurn" not in s.calls[-1][1]
    assert s.row["serviceTier"] == "priority" and not (s.state / "initial").exists()


@pytest.mark.parametrize("loss", ["native", "ssh", "malformed"])
def test_lost_send_exit_7_check_and_gc(codex_route, loss, capsys):
    import time

    s = codex_route
    s.drop = loss
    args = ["--node", "lab", "send", "--thread", "T", "--mode", "queue", "--request-id", "R",
            "--message", "private body"]
    assert cli.main(args) == 7
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "delivery_unknown" and not error["retryable"]
    assert (error["requestId"], error["node"], error["threadId"]) == ("R", "lab", "T")
    assert error["recoveryHint"] == "hmux --node lab queue check --thread T --request-id R"
    path = s.receipt("R")
    record = read_json(path)
    assert record["state"] == ("uncertain" if loss == "native" else "succeeded")
    assert "private body" not in str(record)
    s.drop = None
    assert cli.main(args) == (7 if loss == "native" else 0)
    capsys.readouterr()
    assert sum(method == "thread/queue/add" for method, _ in s.calls) == 1
    check = ["--node", "lab", "queue", "check", "--thread", "T", "--request-id", "R"]
    assert cli.main(check) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "queued"
    s.queue.clear()
    s.row["turns"] = [{"id": "U", "status": "completed", "items": [{"type": "userMessage", "clientId": "R"}]}]
    assert cli.main(check) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "completed"
    assert read_json(path) == record
    gc.run_gc(s.state, s.state / "run", now=time.time() + 30 * 86400)
    assert path.exists() == (loss == "native")


@pytest.mark.parametrize("flags", [
    ["queue", "list", "--session", "bare"], ["queue", "list", "--session", "pi:T"],
    ["queue", "list", "--thread", "T", "--harness", "acp"],
    ["send", "--thread", "T", "--mode", "queue", "--reply-to", "other", "--message", "raw"],
    ["send", "--session", "bare", "--mode", "queue", "--message", "raw"],
    ["send", "--thread", "T", "--mode", "queue", "--model", "m", "--message", "raw"],
    ["send", "--session", "pi:T", "--mode", "start", "--service-tier-for-turn", "fast", "--message", "x"],
    ["send", "--session", "bare", "--mode", "start", "--service-tier-for-turn", "fast", "--message", "x"],
    ["send", "--thread", "T", "--mode", "start", "--service-tier-for-turn", "fast"],
    ["send", "--thread", "T", "--mode", "start", "--service-tier-for-turn", " ", "--message", "x"],
    ["send", "--thread", "T", "--service-tier-for-turn", "fast", "--message", "x"],
    ["send", "--thread", "T", "--mode", "start", "--service-tier", "fast",
     "--service-tier-for-turn", "default", "--message", "x"],
])
def test_t2_static_errors_before_ping_or_receipts(codex_route, flags):
    for node in ([], ["--node", "lab"]):
        assert cli.main([*node, *flags]) == 2
    assert not codex_route.wire and not codex_route.calls
    assert not (codex_route.state / "receipts").exists()


@pytest.mark.parametrize("args", [
    ["send", "--thread", "T", "--mode", "queue", "--message", "x"],
    ["send", "--session", "codex:T", "--mode", "start", "--service-tier-for-turn", "fast", "--message", "x"],
    ["queue", "delete", "--thread", "T", "--id", "Q", "--request-id", "R", "--if-revision", "rev"],
])
def test_t2_old_remote_only_gets_ping(remote, args):
    remote.return_value = {"capabilities": {"codexQueueAddV1": 1, "codexServiceTier": True}}
    assert cli.main(["--node", "other", *args]) == 2
    assert remote.await_count == 1 and remote.await_args.args == ("ping", {})


@pytest.mark.parametrize("op", ["send", "driver.send"])
async def test_t2_receiver_requires_matching_strict_feature_before_writes(codex_route, op):
    args = {"harness": "codex", "thread": "T", "mode": "queue", "message": "hi"}
    for env in ({"protoVersion": 1, "op": op, "args": args},
                strict(op, args, "codexQueueListV1"),
                strict(op, dict(args, serviceTierForTurn="fast"), "codexQueueAddV1"),
                strict(op, dict(args, harness="pi"), "codexQueueAddV1"),
                strict(op, dict(args, replyTo="X"), "codexQueueAddV1"),
                strict(op, dict(args, mode="start", serviceTierForTurn="fast"), "codexQueueAddV1"),
                strict(op, dict(args, mode="start", serviceTierForTurn=" "), "codexServiceTierForTurnV1")):
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request({**env, "requestId": "R"})
    assert not codex_route.calls and not (codex_route.state / "receipts").exists()


async def test_direct_driver_generates_one_id_and_rechecks_agent_and_idle(codex_route):
    s = codex_route
    driver = CodexDriver(tasks=s.tasks)
    result = await driver.send("T", "hi", mode="queue")
    rid = result["requestId"]
    assert rid == s.queue[0]["clientUserMessageId"] == read_json(s.receipt(rid))["deliveryMeta"]["clientUserMessageId"]
    s.server_user_agent = "codex/0.178.1 codex_cli_rs/0.176.9"
    with pytest.raises(config.ConfigUsageError):
        await driver.send("T", "hi", mode="start", service_tier_for_turn="fast")
    s.server_user_agent = "codex/0.177.0"
    s.active = True
    with pytest.raises(runtime.RuntimeFailure, match="idle"):
        await driver.send("T", "hi", mode="start", service_tier_for_turn="fast")
    s.active = False
    result = await driver.send("T", "hi", mode="start", service_tier_for_turn="custom")
    assert result["requestedServiceTierForTurn"] == "custom"
    assert sum(method == "turn/start" for method, _ in s.calls) == 1


@pytest.mark.parametrize("route", ["local", "remote", "driver"])
@pytest.mark.parametrize("mode,tier", [("followup", None), ("start", "priority"), ("queue", None)])
async def test_t2_replay_pre_v010_fingerprint_bytes(codex_route, route, mode, tier):
    s = codex_route
    description = {"command": "send", "thread": "T", "body": "旧消息", "mode": mode,
                   "model": None, "effort": None}
    if tier:
        description["service_tier" if route == "local" else "serviceTier"] = tier
    fingerprint = hashlib.sha256(json.dumps(description, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    old = {"threadId": "T", "provider": "p", "delivery": "start" if mode == "followup" else mode,
           "accepted": True, "turnId": None if mode == "queue" else "old"}
    if mode == "queue":
        old["queueReceipt"] = "legacy"
    atomic_json(s.receipt("R"), {"requestId": "R", "state": "succeeded",
                                 "fingerprint": fingerprint, "result": old})
    before = s.receipt("R").read_bytes()
    if route == "driver":
        result = await CodexDriver(tasks=s.tasks).send("T", "旧消息", request_id="R", mode=mode, service_tier=tier)
    else:
        node = ["--node", "lab"] if route == "remote" else []
        result = await t2_run(*node, "send", "--thread", "T", "--request-id", "R", "--mode", mode,
                              "--message", "旧消息", *(["--service-tier", tier] if tier else []))
    assert result["reusedReceipt"] and not s.calls and before == s.receipt("R").read_bytes()
    if route == "remote" and mode != "queue":
        assert s.wire[-1]["op"] == "send" and "serviceTierForTurn" not in s.wire[-1]["args"]


async def test_mutate_replays_blocked_partial_result(codex_route):
    tasks = codex_route.tasks
    result = {"blocked": True, "partial": True, "childId": "child", "boundaryVerified": False}
    action = AsyncMock(return_value=result)
    first = await tasks.mutate("fork", {"command": "fork"}, action)
    assert first == {**result, "requestId": "fork"}
    assert await tasks.mutate("fork", {"command": "fork"}, action) == {**first, "reusedReceipt": True}
    action.assert_awaited_once()


def test_t2_stdio_unknown_is_one_error_frame(codex_route, monkeypatch, capsys):
    codex_route.drop = "native"
    env = strict("send", {"thread": "T", "mode": "queue", "message": "private body"}, "codexQueueAddV1")
    raw = json.dumps({**env, "requestId": "R"}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw + b"\n")))
    assert cli.main(["rpc"]) == 7
    line, = capsys.readouterr().out.splitlines()
    frame = json.loads(line)
    assert frame["ok"] is False and frame["exitCode"] == 7 and frame["status"] == "delivery_unknown"
    assert frame["requestId"] == "R" and frame["threadId"] == "T" and frame["node"] == "there"
    assert "queue check" in frame["recoveryHint"] and "private body" not in line


@pytest.mark.parametrize("op", ["create", "driver.create"])
async def test_blocked_result_never_sends_first_message_on_replay(codex_route, op):
    s = codex_route
    s.tasks.create = AsyncMock(return_value={"blocked": True, "partial": True, "childId": "C"})
    env = {"protoVersion": 1, "op": op, "requestId": "blocked",
           "args": {"harness": "codex", "message": "do not send"}}
    assert (await rpc.dispatch_rpc_request(env))["blocked"]
    assert (await rpc.dispatch_rpc_request(env))["reusedReceipt"]
    s.tasks.create.assert_awaited_once()
    assert not s.calls and not s.receipt("blocked:send").exists()


async def test_local_turn_ack_and_malformed_response(codex_route):
    s = codex_route
    request = s.request
    replies = iter([{"turn": {"id": "U", "effectiveServiceTierForTurn": "actual"}}, {"turn": {}}])

    async def respond(method, params):
        if method == "turn/start":
            assert params["serviceTierForTurn"] == "custom" and "serviceTier" not in params
            return next(replies)
        return await request(method, params)

    s.request = respond
    args = ["send", "--thread", "T", "--message", "test", "--mode", "start",
            "--service-tier-for-turn", "custom", "--request-id"]
    result = await t2_run(*args, "first")
    assert result["requestedServiceTierForTurn"] == "custom" and result["effectiveServiceTierForTurn"] == "actual"
    unknown = await t2_run(*args, "second")
    assert cli.status_code(unknown) == 7 and read_json(s.receipt("second"))["state"] == "uncertain"
    assert (await t2_run(*args, "second"))["status"] == "delivery_unknown"
    assert not s.wire


@pytest.mark.parametrize("op", sorted(queue_cli.OPS))
async def test_queue_receiver_rechecks_boolean_capability(monkeypatch, op):
    monkeypatch.setattr(rpc, "ping_capabilities", lambda: {"codexQueueListV1": 1})
    monkeypatch.setattr(queue_cli, "handle_rpc", lambda *a, **kw: pytest.fail("dispatched unsupported op"))
    with pytest.raises(config.ConfigUsageError, match="does not advertise"):
        await rpc.dispatch_rpc_request({"protoVersion": 1, "op": op, "args": {"thread": "T"}})


@pytest.mark.parametrize("frame", [
    {"result": {"queuedSubmission": {"id": "Q", "clientUserMessageId": "R",
                                     "input": [{"type": "text", "text": "hi"}]}},
     "error": {"code": -32601, "message": "Method not found"}},
    {"error": None}, {"error": []}, {"error": {}}, {"error": {"code": True, "message": "invalid"}},
    {"error": {"code": "-32601", "message": "Method not found"}},
    {"error": {"code": -32601.0, "message": "Method not found"}},
])
async def test_malformed_native_frame_never_retries_on_legacy(codex_route, frame):
    s = codex_route
    wire = Rpc("unused", "unused")
    s.server_user_agent = "codex/0.165.0"
    s.tasks._legacy_queue = AsyncMock(return_value={"accepted": True})
    original = s.request

    async def reply(message):
        wire._waiting[message["id"]].set_result({"id": message["id"], **frame})

    async def request(method, params):
        if method == "thread/queue/add":
            return await wire.request(method, params)
        return await original(method, params)

    wire._send = AsyncMock(side_effect=reply)
    s.request = request
    for _ in range(2):
        result = await t2_run("send", "--thread", "T", "--mode", "queue", "--message", "hi", "--request-id", "R")
        assert cli.status_code(result) == 7 and result["requestId"] == "R"
        assert read_json(s.receipt("R"))["state"] == "uncertain"
    wire._send.assert_awaited_once()
    s.tasks._legacy_queue.assert_not_awaited()


@pytest.mark.parametrize("failure", ["reset", "timeout", "exception"])
async def test_legacy_exit_keeps_uncertain_receipt(codex_route, monkeypatch, failure):
    s = codex_route
    s.server_user_agent = "codex/0.165.0"
    endpoint = s.tasks.runtime.endpoint.return_value
    endpoint.binary, endpoint.socket = "fixture", "fixture.sock"
    original = s.request

    async def request(method, params):
        if method == "thread/queue/add":
            raise RpcError(method, {"code": -32601, "message": "Method not found"})
        return await original(method, params)

    s.request = request
    proc = SimpleNamespace(returncode=1 if failure == "reset" else None, kill=lambda: None, wait=AsyncMock(),
                           communicate=AsyncMock(return_value=(b"", b"connection reset")))
    proc.communicate.side_effect = {"timeout": TimeoutError(), "exception": RuntimeError("unknown")}.get(failure)
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    for _ in range(2):
        result = await t2_run("send", "--thread", "T", "--mode", "queue", "--message", "hi", "--request-id", "R")
        assert cli.status_code(result) == 7 and "queue check --thread T --request-id R" in result["recoveryHint"]
        assert read_json(s.receipt("R"))["state"] == "uncertain"
    spawn.assert_awaited_once()
    if failure != "reset":
        proc.wait.assert_awaited_once()


@pytest.mark.parametrize("op", ["driver.create", "driver.fork", "driver.send"])
@pytest.mark.parametrize("mode", ["queue", "start", "steer", "bogus"])
def test_unsupported_driver_mode_rejected_before_dispatch(monkeypatch, capsys, op, mode):
    dispatch = AsyncMock(return_value={})
    monkeypatch.setattr(rpc, "_dispatch_driver_rpc", dispatch)
    env = {"protoVersion": 1, "op": op, "requestId": "R",
           "args": {"harness": "pi", "sessionId": "s", "message": "hi", "mode": mode}}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(env).encode() + b"\n")))
    assert cli.main(["rpc"]) == 2
    assert json.loads(capsys.readouterr().out)["exitCode"] == 2
    dispatch.assert_not_awaited()


@pytest.mark.parametrize("target", [("--name", "release"), ("--thread", "last"), ("--thread", "T12")])
async def test_resolved_thread_survives_stdio_error_frame(codex_route, monkeypatch, capsys, target):
    s = codex_route
    s.row["id"] = "T1234"
    s.tasks.send = AsyncMock(side_effect=TransportError("lost acknowledgement"))

    async def call(self, op, args, **kw):
        if op == "ping":
            return {"capabilities": rpc.ping_capabilities()}
        env = self._build_envelope(op, args, request_id=kw["request_id"])
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(env).encode() + b"\n")))
        code = await rpc.run_rpc_stdio()
        frame = capsys.readouterr().out.encode()
        assert code == 7 and json.loads(frame)["threadId"] == "T1234"
        return self._parse_response(frame, b"", code, mutating=True, request_id=kw["request_id"])

    monkeypatch.setattr(rpc.SshTransport, "call", call)
    result = await t2_run("--node", "lab", "send", *target, "--mode", "queue", "--message", "hi", "--request-id", "R")
    assert cli.status_code(result) == 7 and result["threadId"] == "T1234"
    assert result["recoveryHint"] == "hmux --node lab queue check --thread T1234 --request-id R"
    assert result["remoteRecoveryHint"] == "hmux --node there queue check --thread T1234 --request-id R"
    s.tasks.send.assert_awaited_once()


@pytest.mark.parametrize("action,extra", [("update", ["--message", "new"]), ("delete", []), ("reorder", [])])
@pytest.mark.parametrize("loss", [TransportError, ConnectionResetError])
async def test_queue_edit_replay_keeps_recovery_hint(codex_route, action, extra, loss):
    s = codex_route
    s.queue.append({"id": "Q", "clientUserMessageId": "R", "input": [{"type": "text", "text": "old"}]})
    revision = (await t2_run("queue", "list", "--thread", "T"))["revision"]
    original = s.request

    async def request(method, params):
        if method == "thread/queue/" + action:
            raise loss("response lost")
        return await original(method, params)

    s.request = AsyncMock(side_effect=request)
    argv = ["queue", action, "--thread", "T", "--id", "Q", "--if-revision", revision, "--request-id", "E", *extra]
    first = await t2_run(*argv)
    before = s.receipt("E").read_bytes()
    replay = await t2_run(*argv)
    assert replay == first and cli.status_code(replay) == 7 and replay["requestId"] == "E"
    assert replay["recoveryHint"] == "hmux --node there queue list --thread T"
    assert read_json(s.receipt("E"))["state"] == "uncertain" and s.receipt("E").read_bytes() == before
    assert sum(c.args[0] == "thread/queue/" + action for c in s.request.await_args_list) == 1


@pytest.mark.parametrize("rid,reported", [("other", "T1234"), ("R", "X1234"), ("R", "T12\nother"), ("R", None)])
async def test_resolved_thread_rejects_unrelated_or_malformed_error_frame(monkeypatch, rid, reported):
    async def call(self, op, args, **kw):
        if op == "ping":
            return {"capabilities": rpc.ping_capabilities()}
        frame = {"ok": False, "status": "delivery_unknown", "errorType": "CodexDeliveryUnknown",
                 "requestId": rid, "threadId": reported, "exitCode": 7}
        return self._parse_response(json.dumps(frame).encode(), b"", 7, mutating=True, request_id=kw["request_id"])

    monkeypatch.setattr(rpc.SshTransport, "call", call)
    result = await rpc.protected_codex_send(NodeSpec("lab"), "send", {"thread": "T12", "mode": "queue", "message": "hi"},
                                            request_id="R", sender=None, origin_node="local", external=False, timeout=1)
    assert result["threadId"] == "T12" and result["requestId"] == "R" and cli.status_code(result) == 7


def test_t4_handoff_local_canonical_json(observation, capsys, monkeypatch):
    from harness_mux import handoff

    root = observation
    summary = root / "brief.json"
    summary.write_text('{"goal":"核对记录"}', encoding="utf-8")
    (root / "proof").write_bytes(b"abc")
    before = _tree(root)
    monkeypatch.setenv("HMUX_NODE", "other")
    args = ["handoff", "prepare", "--source", "codex:T", "--turn", "U", "--id", "H",
            "--summary-file", str(summary)]
    files = ["--root", str(root), "--file", "proof"] if handoff.supported() else []
    assert cli.main(args + files) == 0
    raw = capsys.readouterr().out
    doc = handoff.loads(raw)
    assert raw == handoff.dumps(doc)
    assert doc["source"]["turnId"] == "U" and doc["goal"] == "核对记录"
    assert _tree(root) == before
    path = root / "H.json"
    path.write_text(raw, encoding="utf-8")
    verify = ["handoff", "verify", "--input", str(path), "--root", str(root)]
    assert cli.main(verify) == 0
    assert json.loads(capsys.readouterr().out)["refs"] == ([{"path": "proof", "status": "verified"}] if files else [])
    if files:
        (root / "proof").write_bytes(b"xyz")
        assert cli.main(verify) == 4
        assert json.loads(capsys.readouterr().out)["refs"][0]["status"] == "mismatch"
    assert cli.main(args + ["--root", str(root), "--file", "../unsafe"]) == 2
    assert cli.main(["--node", "other", *args]) == 2
    summary.write_text(json.dumps({"goal": "汉" * 22000}, ensure_ascii=False), encoding="utf-8")
    assert cli.main(args) == 2
    assert "64 KiB" in capsys.readouterr().err


def test_t4_no_binary_rpc_or_cli(observation, capsys, monkeypatch):
    assert "handoffFetchV1" not in rpc.ping_capabilities()
    with pytest.raises(SystemExit) as exc:
        cli.parser().parse_args(["handoff", "fetch"])
    assert exc.value.code == 2
    for op, args, code in (("handoff.fetch", {"exportId": "a" * 32}, 2),
                           ("history.search", {"harness": "pi", "query": "hello"}, 0)):
        request = {"protoVersion": 1, "op": op, "args": args}
        if op == "handoff.fetch":
            request["stream"] = "bytes-v1"
        raw = (json.dumps(request) + "\n").encode()
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
        assert asyncio.run(rpc.run_rpc_stdio()) == code
        line, = capsys.readouterr().out.splitlines()
        assert json.loads(line)["ok"] is (code == 0)
    assert not list(observation.iterdir())


@pytest.fixture
def history_endpoint(observation, monkeypatch):
    calls = []
    conn = SimpleNamespace(server_user_agent="codex/0.177.0")

    async def request(method, params):
        calls.append((method, params))
        row = dict(id="T", name="Result", modelProvider="p", updatedAt=4)
        if method == "thread/list":
            return {"data": [row, dict(row, id="skip", name="unrelated")]}
        if method == "thread/loaded/list":
            return {"data": ["empty"]}
        if method == "thread/read":
            assert params == {"threadId": "empty", "includeTurns": False}
            return {"thread": dict(row, id="empty", updatedAt=5)}
        if method == "thread/search":
            return {"data": [{"thread": row, "snippet": "Result\x1b" + "x" * 400}]}
        if method == "thread/searchOccurrences":
            return {"data": [dict(turnId="U", itemId="item", turnCursor="anchor", snippet="😀Result",
                                  snippetMatchRange={"start": 2, "end": 8})]}
        pytest.fail(method)

    conn.request = request

    @asynccontextmanager
    async def existing(cfg, *, app_socket, warnings):
        assert cfg["effectiveStateDir"] == observation / "state"
        yield [(SimpleNamespace(provider="p"), conn)]

    monkeypatch.setattr(observe, "open_existing", existing)
    return conn, calls


def test_t4_search_covers_only_index_and_visible_history(history_endpoint, observation, capsys, monkeypatch):
    conn, calls = history_endpoint
    _legacy_acp(observation)
    before = _tree(observation)
    monkeypatch.setenv("HMUX_SCOPE", "text")
    assert cli.main(["search", "result", "--provider", "p"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [r["sessionId"] for r in result["items"]] == ["empty", "T"]
    assert calls[0][0] == "thread/list" and calls[0][1]["useStateDbOnly"] is True
    assert calls[0][1]["modelProviders"] == ["p"] and calls[0][1]["searchTerm"] == "result"
    calls.clear()
    assert cli.main(["search", "result", "--archived"]) == 0
    assert [r["sessionId"] for r in json.loads(capsys.readouterr().out)["items"]] == ["T"]
    assert len(calls) == 1 and calls[0][1]["archived"] is True
    assert cli.main(["search", "result", "--scope", "text", "--provider", "p"]) == 0
    hit, = json.loads(capsys.readouterr().out)["items"]
    assert hit["turnId"] is None and len(hit["snippet"]) <= 256 and "\x1b" not in hit["snippet"]
    assert calls[-1][0] == "thread/search" and "modelProviders" not in calls[-1][1]
    assert cli.main(["search", "result", "--occurrences", "T"]) == 0
    hit, = json.loads(capsys.readouterr().out)["items"]
    assert hit["turnCursor"] == "anchor" and hit["snippetMatchRange"] == {"start": 2, "end": 8}
    assert cli.main(["search", "visible", "--scope", "text", "--harness", "acp"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["items"][0]["coverage"] == "retainedEvents" and "PRIVATE_STDERR" not in str(result)
    assert _tree(observation) == before
    calls.clear()
    conn.server_user_agent = "codex/0.178.0 codex/0.176.0"
    assert cli.main(["search", "result"]) != 0
    assert "indexedTitleUnsupported" in capsys.readouterr().out and not calls


@pytest.mark.parametrize("flags,op", [([], "history.search"), (["--scope", "text"], "history.search"),
                                      (["--occurrences", "T"], "history.occurrences")])
async def test_t4_remote_search_read_only_exchange(remote, history_endpoint, monkeypatch, flags, op):
    calls = []

    async def exchange(spec, envelope):
        calls.append(envelope["op"])
        assert spec.name == "other" and envelope["originNode"] == "here"
        if envelope["op"] == "ping":
            return {"node": "there", "capabilities": rpc.ping_capabilities()}
        result = await rpc.dispatch_rpc_request(envelope)
        return dict(result, reportedNode="there", routeNode="spoof")

    monkeypatch.setattr(observe, "_exchange", exchange)
    target = "other" if op == "history.occurrences" else "all"
    result = await t2_run("--node", target, "search", "Result", *flags)
    assert calls == ["ping", op] and result["status"] == "completed"
    assert {r["routeNode"] for r in result["items"]} == ({"other"} if target == "other" else {"here", "other"})
    assert all(r["reportedNode"] == "there" for r in result["items"] if r["routeNode"] == "other")
    remote.assert_not_called()


@pytest.fixture
def fork_route(codex_route):
    env = codex_route
    env.head = "U2"
    env.parent = ["U3", "U2", "U1"]
    env.tasks.send = AsyncMock(return_value={"turnId": "start", "accepted": True})

    async def request(method, params):
        env.calls.append((method, params))
        tid = params["threadId"]
        if method == "thread/read":
            assert params["includeTurns"] is False
            if tid == "C" and env.drop == "child":
                raise TransportError("lost after fork")
            row = dict(id=tid, ephemeral=False, status={"type": "active" if env.active else "idle"},
                       modelProvider="p" if tid == "T" else "dst", model="m", reasoningEffort="high")
            if tid == "C" and env.drop != "origin":
                row.update(forkedFromId="T", parentThreadId="unrelated")
            return {"thread": row}
        if method == "thread/turns/list":
            assert params["sortDirection"] == "desc"
            ids = env.parent if tid == "T" else [env.head, "U1"]
            index = int(params["cursor"] or 0)
            return {"data": [{"id": ids[index], "status": "completed"}],
                    "nextCursor": str(index + 1) if index + 1 < len(ids) else None}
        if method == "thread/fork":
            if env.drop == "fork":
                raise TransportError("unknown fork reply")
            return {"thread": {"id": "C", "turns": []}, "model": "m", "reasoningEffort": "high"}
        if method == "thread/name/set":
            assert tid == "C"
            if env.drop == "renameLost":
                raise TransportError("unknown rename reply")
            if env.drop == "rename":
                raise RpcError(method, {"code": -32603, "message": "name unavailable"})
            return {}
        pytest.fail(method)

    @asynccontextmanager
    async def target():
        yield env

    async def endpoint(provider, *, start=True):
        assert provider == ("dst" if start else "p")
        return SimpleNamespace(provider=provider, rpc=target)

    env.tasks.runtime.endpoint = endpoint
    env.request = request
    return env


async def _t4_fork(env, route, turn="U2"):
    if route == "driver":
        return await CodexDriver(tasks=env.tasks).fork("T", last_turn_id=turn, title="child", provider="dst",
                                                      message="hello", request_id="F")
    node = [] if route == "local" else ["--node", "lab"]
    target = ["--session", "codex:T"] if route == "driver.fork" else ["--thread", "T"]
    return await t2_run(*node, "fork", *target, "--last-turn", turn, "--request-id", "F", "--provider", "dst",
                        "--message", "hello", "--title", "child")


@pytest.mark.parametrize("route", ["local", "fork", "driver.fork", "driver"])
@pytest.mark.parametrize("failure", [None, "child", "later", "fork", "origin", "rename", "renameLost"])
async def test_t4_exact_fork_and_replay(fork_route, route, failure):
    env = fork_route
    env.drop = failure
    if failure == "later":
        env.head = "U3"
    result = await _t4_fork(env, route)
    if route in ("fork", "driver.fork"):
        ping, write = env.wire
        assert ping["op"] == "ping" and write["op"] == "v1.strict"
        assert write["args"]["requires"] == ["codexForkLastTurnV1"]
        assert write["args"]["op"] == route and write["args"]["args"]["lastTurnId"] == "U2"
    record = read_json(env.receipt("F"))
    assert record["state"] == "succeeded" and record["result"]["lastTurnId"] == "U2"
    env.active = True
    replay = await _t4_fork(env, route)
    assert replay["reusedReceipt"] and env.parent == ["U3", "U2", "U1"]
    params, = [p for m, p in env.calls if m == "thread/fork"]
    assert params["threadId"] == "T" and params["lastTurnId"] == "U2"
    assert params["excludeTurns"] is True and params["deferGoalContinuation"] is True
    assert not {"path", "beforeTurnId"}.intersection(params)
    assert params["modelProvider"] == "dst" and params["config"]["model_reasoning_effort"] == "high"
    if failure:
        rename_attempted = failure in ("rename", "renameLost")
        reasons = {"rename": "renameFailed", "renameLost": "renameUnknown", "origin": "missingSource"}
        for row in (result, replay, record["result"]):
            assert row["blocked"] is True and row["boundaryVerified"] is rename_attempted
            if failure == "fork":
                assert row["retryable"] is False
            if failure in reasons:
                assert row["partial"] is True and row["created"] is True
                assert row["reason"] == reasons[failure]
            assert row["sourceThreadId"] == "T" and row["childId"] == (None if failure == "fork" else "C")
            assert row["status"] == ("delivery_unknown" if failure == "fork" else "incomplete")
        assert not env.receipt("F:send").exists()
        env.tasks.send.assert_not_called()
        assert sum(m == "thread/name/set" for m, _ in env.calls) == int(rename_attempted)
    else:
        assert result["boundaryVerified"] is True and result["childId"] == "C"
        assert env.calls[-1][0] == "thread/name/set" and env.calls[-2][0] == "thread/turns/list"
        env.tasks.send.assert_awaited_once()
        assert env.tasks.send.await_args.kwargs["message_id"] == "F:send"
        assert env.tasks.send.await_args.args[0] == {"id": "C", "modelProvider": "dst"}
        with pytest.raises(runtime.RuntimeFailure, match="different operation"):
            await _t4_fork(env, route, turn="U1")


@pytest.mark.parametrize("turn,active,agent", [
    ("U", False, "codex/0.177.0"), ("absent", False, "codex/0.179.0"), ("U2", True, "codex/0.177.0"),
    ("U2", False, None), ("U2", False, "codex/0.176.9"), ("U2", False, "codex/0.178.1 codex/0.177.0"),
])
def test_t4_reject_before_fork(fork_route, turn, active, agent):
    fork_route.active = active
    fork_route.server_user_agent = agent
    assert cli.main(["fork", "--thread", "T", "--provider", "dst", "--last-turn", turn]) == 2
    assert not any(m == "thread/fork" for m, _ in fork_route.calls)


@pytest.mark.parametrize("target", [
    ["--thread", "T", "--last-turn", " "], ["--session", "pi:s", "--last-turn", "U"],
    ["--harness", "claude", "--session", "s", "--last-turn", "U"],
    ["--session", "s", "--last-turn", "U"], ["--session", "local:codex:T", "--last-turn", "U"],
])
def test_t4_reject_static_before_ping(remote, target):
    assert cli.main(["--node", "other", "fork", *target]) == 2
    remote.assert_not_called()


@pytest.mark.parametrize("value", [None, False, 1, "true"])
def test_t4_old_node_rejected(remote, value):
    remote.return_value = {"capabilities": {"codexForkLastTurnV1": value}}
    assert cli.main(["--node", "other", "fork", "--thread", "T", "--last-turn", "U"]) == 2
    assert remote.await_count == 1 and remote.await_args.args == ("ping", {})


@pytest.mark.parametrize("op", ["fork", "driver.fork"])
async def test_t4_strict_revalidation(observation, op):
    args = {"thread": "T"} if op == "fork" else {"sessionId": "T", "harness": "codex"}
    args["lastTurnId"] = "U"
    for envelope in ({"protoVersion": 1, "op": op, "args": args},
                     strict(op, args, "historySearchV1"),
                     strict(op, dict(args, harness="pi"), "codexForkLastTurnV1"),
                     strict(op, dict(args, lastTurnId=None), "codexForkLastTurnV1"),
                     strict(op, dict(args, beforeTurnId="X"), "codexForkLastTurnV1"),
                     strict(op, dict(args, path="unknown"), "codexForkLastTurnV1"),
                     strict(op, dict(args, targetNode="another"), "codexForkLastTurnV1"),
                     strict(op, dict(args, deferGoalContinuation=False), "codexForkLastTurnV1")):
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request(dict(envelope, requestId="F"))
    assert not list(observation.iterdir())


# v0.9.0–2 local/native RPC and pre-T4 driver receipts, with and without the v0.9.1 tier.
@pytest.mark.parametrize("route,tier,digest", [
    ("local", None, "53d35ad110177677ae4e37473b7efb93333bc4ed9494e79ab6426361c6c92d92"),
    ("remote", None, "2d2245de82a21f482b337912123b04e002a1d36f08ae39e1e2f2d96e64a48bfc"),
    ("driver", None, "ac7ac436bc649d3438794a18c2739f7174796d2ca726c20172102add1f17eeb1"),
    ("local", "fast", "c9894f0093f72004f647781e8dd4a2189e86137f463f203515687d98d3dffd4c"),
    ("remote", "fast", "476ee2a1445369a0605db0dfdf4553ee9e388e8570fd20ff2a194d9f53a6e402"),
    ("driver", "fast", "97f7179959bcfa6dbee41b45f93b2da02f40e81f6436fae03736c17193ce6d8f"),
])
async def test_t4_legacy_fork_fingerprint(codex_route, monkeypatch, route, tier, digest):
    for name in ("HMUX_AGENT", "CPR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    path = codex_route.receipt("F")
    atomic_json(path, {"requestId": "F", "state": "succeeded", "fingerprint": digest,
                       "result": {"threadId": "old", "provider": "p", "created": True}})
    before = path.read_bytes()
    if route == "driver":
        result = await CodexDriver(tasks=codex_route.tasks).fork("T", request_id="F", service_tier=tier)
    else:
        node = ["--node", "lab"] if route == "remote" else []
        result = await t2_run(*node, "fork", "--thread", "T", "--request-id", "F",
                              *(["--service-tier", tier] if tier else []))
    assert result["reusedReceipt"] and not codex_route.calls and path.read_bytes() == before
    if route == "remote":
        assert [e["op"] for e in codex_route.wire] == (["ping", "fork"] if tier else ["fork"])
        assert "lastTurnId" not in codex_route.wire[-1]["args"]


@pytest.mark.parametrize("loss", ["ssh", "malformed"])
async def test_t4_ambiguous_remote_reply_never_repeats_fork(fork_route, loss):
    fork_route.drop = loss
    result = await _t4_fork(fork_route, "fork")
    assert result["status"] == "delivery_unknown" and result["retryable"] is False
    assert result["requestId"] == "F" and result["blocked"] is True
    assert [e["op"] for e in fork_route.wire] == ["ping", "v1.strict"]
    fork_route.drop = None
    replay = await _t4_fork(fork_route, "fork")
    assert replay["reusedReceipt"] and replay["childId"] == "C"
    assert sum(m == "thread/fork" for m, _ in fork_route.calls) == 1
    fork_route.tasks.send.assert_awaited_once()


def test_t4_exact_body_limit_round_trip(observation, capsysbinary):
    summary = observation / "brief.json"
    args = ["handoff", "prepare", "--source", "pi:s", "--id", "H", "--summary-file", str(summary)]
    summary.write_text('{"goal":"汉"}', encoding="utf-8")
    assert cli.main(args) == 0
    room = 65536 - len(capsysbinary.readouterr().out)
    summary.write_text(json.dumps({"goal": "汉" + "x" * room}, ensure_ascii=False), encoding="utf-8")
    assert cli.main(args) == 0
    body = capsysbinary.readouterr().out
    assert len(body) == 65536
    summary.write_bytes(body)
    assert cli.main(["handoff", "verify", "--root", str(observation), "--input", str(summary)]) == 0


@pytest.mark.parametrize("route", ["fork", "driver.fork"])
@pytest.mark.parametrize("fault", ["source", "bare", "missingAck", "missingTurn", "wrongSend", "notRequested"])
async def test_t4_remote_fork_binds_source_and_send(fork_route, monkeypatch, route, fault):
    loopback = rpc.SshTransport.call

    async def tampered(self, op, args, **kwargs):
        reply = await loopback(self, op, args, **kwargs)
        if op != "v1.strict":
            return reply
        assert reply["requestId"] == "F:send"
        if fault == "bare":
            return read_json(fork_route.receipt("F"))["result"]
        if fault == "source":
            return dict(reply, sourceThreadId="unrelated")
        if fault == "wrongSend":
            return dict(reply, clientUserMessageId="another:send")
        if fault == "notRequested":
            return dict(reply, firstTurnRequested=False)
        reply.pop("accepted" if fault == "missingAck" else "turnId")
        return reply

    monkeypatch.setattr(rpc.SshTransport, "call", tampered)
    result = await _t4_fork(fork_route, route)
    assert result["status"] == "delivery_unknown" and result["retryable"] is False
    assert result["blocked"] is True and result["boundaryVerified"] is False
    assert [e["op"] for e in fork_route.wire] == ["ping", "v1.strict"]
    fork_route.tasks.send.assert_awaited_once()


@pytest.mark.parametrize("target", [("--name", "alias"), ("--thread", "last"), ("--thread", "T")])
async def test_t4_remote_fork_without_message(fork_route, target):
    result = await t2_run("--node", "lab", "fork", *target, "--last-turn", "U2",
                          "--request-id", "F", "--provider", "dst")
    assert result["status"] == "completed" and result["requestId"] == "F"
    assert result["sourceThreadId"] == "T" and result["boundaryVerified"] is True
    fork_route.tasks.send.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"sessionId": "other"}, {"snippetMatchRange": {"start": 2, "end": 9}},
    {"snippetMatchRange": {"start": 1, "end": 8}},
])
def test_t4_remote_occurrence_rejects_unrelated_or_invalid_match(remote, history_endpoint, monkeypatch, capsys, patch):
    async def exchange(spec, envelope):
        if envelope["op"] == "ping":
            return {"node": "there", "capabilities": rpc.ping_capabilities()}
        result = await rpc.dispatch_rpc_request(envelope)
        result["items"][0].update(patch)
        return dict(result, reportedNode="there")

    monkeypatch.setattr(observe, "_exchange", exchange)
    assert cli.main(["--node", "other", "search", "Result", "--occurrences", "T"]) == 4
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete" and not result["items"]


@pytest.mark.parametrize("command", [
    ["send", "--thread", "T"], ["create", "--harness", "claude"], ["fork", "--thread", "T"],
    ["resume", "--thread", "T"], ["send", "--thread", "T", "--mode", "queue"],
    ["queue", "update", "--thread", "T", "--id", "Q", "--if-revision", "rev"],
])
async def test_remote_legacy_prefix_fence(remote, command, capsys):
    remote.return_value = {"version": "0.10.3", "capabilities": {"codexQueueUpdateV1": True,
                                                                 "codexQueueAddV1": True}}
    args = ["--node", "other", "--external", "--as", "alice", *command, "--request-id", "R", "--message", "raw"]
    with pytest.raises(config.ConfigUsageError, match="--message-prefix"):
        await t2_run(*args, "--message-prefix", "none")
    assert [c.args[0] for c in remote.await_args_list] == ["ping"]
    remote.reset_mock()
    await t2_run(*args)
    assert remote.await_count == 2
    op, payload = remote.await_args.args
    assert (payload["args"] if op == "v1.strict" else payload)["message"] == "raw"
    assert capsys.readouterr().err == ("Warning: remote node 'other' is running 0.x and will apply the legacy "
                                      "prompt prefix; upgrade the remote node to 1.0+.\n")


@pytest.mark.parametrize("op", ["create", "fork", "resume"])
@pytest.mark.parametrize("remote_node", [False, True])
async def test_compound_queue_receipt_and_replay(codex_route, op, remote_node):
    s = codex_route
    s.tasks.create = AsyncMock(return_value={"threadId": "T", "provider": "p"})
    s.tasks.resume = AsyncMock(return_value={"threadId": "T", "provider": "p"})
    node = ["--node", "lab"] if remote_node else []
    target = ["--thread", "T"] if op != "create" else []
    argv = [*node, "--external", "--as", "alice", op, *target, "--message", "raw", "--request-id", "R",
            "--mode", "queue", "--message-prefix", "minimal"]
    result = await t2_run(*argv)
    assert result["requestId"] == result["clientUserMessageId"] == "R:send"
    assert (await t2_run(*argv))["reusedReceipt"]
    assert len(s.queue) == 1
    actor = "alice@here" if remote_node else "alice"
    assert s.queue[0]["input"][0]["text"] == f"[From {actor}]\n\nraw"
    for rid in ("R", "R:send"):
        assert read_json(s.receipt(rid))["receiptVersion"] == 1
    if remote_node:
        assert s.wire[-1]["op"] == "v1.strict"
        assert s.wire[-1]["args"]["requires"] == ["codexQueueAddV1", "sessionOrganizationV1"]
        assert s.wire[-1]["args"]["args"]["message"] == "raw"
    checked = await t2_run(*node, "queue", "check", "--thread", "T", "--request-id", "R:send")
    assert checked["state"] == "queued" and not checked["inputChanged"]


@pytest.mark.parametrize("op", ["create", "fork", "resume", "driver.create", "driver.fork"])
async def test_compound_queue_rechecks_capability_before_mutation(codex_route, op, monkeypatch):
    monkeypatch.setattr(rpc, "ping_capabilities", lambda: {"codexQueueAddV1": 1})
    args = {"harness": "codex", "mode": "queue", "message": "hi", "thread": "T"}
    for env in ({"protoVersion": 1, "op": op, "args": args}, strict(op, args, "codexQueueAddV1")):
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request({**env, "requestId": "R"})
    assert not codex_route.calls and not (codex_route.state / "receipts").exists()


@pytest.mark.parametrize("default,override,header", [
    ("none", None, ""), ("minimal", None, "[From alice@here]\n\n"),
    ("<{sender}>", None, "<alice@here>\n\n"), ("minimal", "none", ""),
    ("minimal", "via {sender}", "via alice@here\n\n"),
])
async def test_remote_queue_update_prefix_and_replay(codex_route, default, override, header):
    from harness_mux.codex_queue import revision

    s = codex_route
    s.tasks.runtime.message_prefix = default
    s.queue.append({"id": "Q", "clientUserMessageId": "R", "input": [{"type": "text", "text": "old"}]})
    raw = "[From alice@here]\n\nnew"
    args = ["--node", "lab", "--external", "--as", "alice", "queue", "update", "--thread", "T", "--id", "Q",
            "--message", raw, "--if-revision", revision(s.queue), "--request-id", "edit"]
    if override is not None:
        args.extend(["--message-prefix", override])
    assert (await t2_run(*args))["verified"]
    s.tasks.runtime.message_prefix = "changed {sender}"
    assert (await t2_run(*args))["reusedReceipt"]
    assert sum(method == "thread/queue/update" for method, _ in s.calls) == 1
    assert s.queue[0]["input"][0]["text"] == header + raw
    assert read_json(s.receipt("edit"))["attribution"]["originNode"] == "here"
    if override is not None:
        assert s.wire[-1]["args"]["args"]["message"] == raw


@pytest.mark.parametrize("driver", [False, True])
async def test_remote_prefix_strict_with_legacy_features(remote, driver):
    remote.return_value = {"version": "1.0.0", "capabilities": {"acpConfigOptionsV1": True}}
    target = ["--harness", "acp", "--acp-mode", "edit"] if driver else []
    await t2_run("--node", "other", "--external", "--as", "alice", "create", *target,
                 "--message", "raw", "--message-prefix", "minimal")
    ping, write = remote.await_args_list
    assert ping.args[0] == "ping" and write.args[0] == "v1.strict"
    payload = write.args[1]
    assert payload["op"] == ("driver.create" if driver else "create")
    assert payload["requires"] == (["acpConfigOptionsV1"] if driver else []) + ["sessionOrganizationV1"]
    assert payload["args"]["message"] == "raw" and payload["args"]["messagePrefix"] == "minimal"


@pytest.fixture
def queue_ssh(monkeypatch):
    """Exercise the SSH request ID and response parser without launching SSH."""
    spec = NodeSpec("lab", target="lab", ssh_multiplex=False)
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={"lab": spec})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)

    def respond(frame, code):
        ping = {"ok": True, "result": {"capabilities": rpc.ping_capabilities(), "node": "there"}}
        processes = [SimpleNamespace(returncode=rc, communicate=AsyncMock(return_value=(data, b"")))
                     for rc, data in [(0, json.dumps(ping).encode()), (code, json.dumps(frame).encode() if frame else b"")]]
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=processes))
        return processes[-1].communicate

    return respond


@pytest.mark.parametrize("op", ["create", "fork", "resume"])
@pytest.mark.parametrize("failure", ["ssh", "transport", "malformed"])
async def test_compound_queue_unconfirmed_stage_keeps_parent_id(queue_ssh, op, failure):
    frame, code = {
        "ssh": (None, 255),
        "transport": ({"ok": False, "errorType": "TransportError", "exitCode": 1}, 1),
        "malformed": ({"ok": True, "result": {"accepted": True}}, 0),
    }[failure]
    write = queue_ssh(frame, code)
    target = [] if op == "create" else ["--thread", "T"]
    result = await t2_run("--node", "lab", op, *target, "--mode", "queue", "--message", "raw", "--request-id", "R")
    assert json.loads(write.await_args.args[0])["requestId"] == "R"
    assert cli.status_code(result) == 7 and result["requestId"] == "R" and result["retryable"] is False
    assert "R:send" not in result["recoveryHint"] and "queue check" not in result["recoveryHint"]


@pytest.mark.parametrize("command,rid", [
    (["send", "--thread", "T", "--mode", "queue"], "R"),
    (["create", "--mode", "queue"], "R"),
    (["create", "--mode", "queue"], "R:send"),
    (["queue", "update", "--thread", "T", "--id", "Q", "--if-revision", "rev"], "R"),
])
def test_queue_exit_7_retains_structured_recovery(queue_ssh, capsys, command, rid):
    recovery = {"status": "delivery_unknown", "requestId": rid, "threadId": "T", "retryable": False,
                "recoveryHint": "inspect the retained manifest", "manifest": "/state/batch.json", "batchRequestId": "B"}
    queue_ssh({"ok": False, "exitCode": 7, **recovery, "private": "secret", "node": "other"}, 7)
    assert cli.main(["--node", "lab", *command, "--message", "raw", "--request-id", "R"]) == 7
    result = json.loads(capsys.readouterr().err)
    assert recovery.items() <= result.items()
    assert result["node"] == "lab" and "private" not in result


async def test_compound_queue_ssh_loss_preserves_transport_request_id(queue_ssh):
    queue_ssh(None, 255)
    transport = rpc.SshTransport(NodeSpec("lab", target="lab", ssh_multiplex=False))
    await transport.call("ping", {})
    with pytest.raises(rpc.DeliveryUnknownError) as caught:
        await transport.call("create", {"message": "raw", "mode": "queue"}, request_id="R", mutating=True)
    assert caught.value.request_id == "R"


@pytest.mark.parametrize("command,rid,thread", [
    (["send", "--thread", "T", "--mode", "queue"], "R:send", "T"),
    (["create", "--mode", "queue"], "other:send", "T"),
    (["queue", "update", "--thread", "T", "--id", "Q", "--if-revision", "rev"], "R", "different"),
])
async def test_queue_ignores_uncorrelated_remote_recovery(queue_ssh, command, rid, thread):
    queue_ssh({"ok": False, "exitCode": 7, "status": "delivery_unknown", "requestId": rid,
               "threadId": thread, "recoveryHint": "unrelated", "manifest": "/other", "batchRequestId": "B"}, 7)
    result = await t2_run("--node", "lab", *command, "--message", "raw", "--request-id", "R")
    assert cli.status_code(result) == 7 and result["requestId"] == "R"
    assert result["recoveryHint"] != "unrelated" and "manifest" not in result and "batchRequestId" not in result


ORG_THREAD = "01984de2-8f74-7c91-a3b2-5c5e937cf311"
ORG_CHILD = "01984de2-8f74-7c91-a3b2-5c5e937cf312"
ORG_SECTION = "01984de2-8f74-7c91-a3b2-5c5e937cf313"


@pytest.fixture
def organized(codex_route, tmp_path):
    """Keep native state across CLI invocations and real RPC receipt replays."""
    env = codex_route
    rt = env.tasks.runtime
    rt.run = tmp_path / "run"
    rt.organization = {"enabled": True, "codexSection": "Auto", "nativeTitlePrefix": "[{sender}/{tag}] "}
    env.rows = {}
    env.sections = []
    env.tasks.resolve.side_effect = lambda thread=None, *a, **kw: env.rows[thread]
    env.tasks.catalogs = AsyncMock(return_value=[rt.endpoint.return_value])
    env.tasks._loaded_rows = AsyncMock(return_value=({}, set()))

    async def request(method, params):
        env.calls.append((method, params))
        if method in {"thread/start", "thread/fork"}:
            tid = ORG_CHILD if method == "thread/fork" else ORG_THREAD
            row = dict(id=tid, modelProvider="p", model="m", ephemeral=False, section=None, updatedAt=len(env.rows))
            env.rows[tid] = row
            return {"thread": row}
        if method == "threadSection/list":
            return {"data": list(env.sections)}
        if method == "threadSection/create":
            env.sections.append({"name": params["name"], "id": ORG_SECTION})
            return {"section": env.sections[-1]}
        if method == "thread/list":
            return {"data": list(reversed(env.rows.values()))}  # Older servers ignore includedThreadIds.
        row = env.rows[params["threadId"]]
        if method == "thread/read":
            return {"thread": dict(row)}
        if method == "thread/name/set":
            row["name"] = params["name"]
            return {}
        assert method == "thread/section/move"
        row["section"] = {"id": params["sectionId"]}
        return {}

    env.request = request
    return env


@pytest.mark.parametrize("node", [[], ["--node", "lab"]])
async def test_org_codex_routes(organized, node):
    s = organized
    argv = [*node, "--external", "--as", "A", "create", "--title", "task", "--request-id", "C",
            "--tag", "one", "--tag", "two", "--tag", "one"]
    await t2_run(*argv)
    assert s.rows[ORG_THREAD]["name"] == ("[A@here/one] task" if node else "[A/one] task")
    assert s.rows[ORG_THREAD]["section"]["id"] == ORG_SECTION and s.sections[0]["name"] == "Auto"
    assert (await t2_run(*argv[:-2]))["reusedReceipt"]
    with pytest.raises(runtime.RuntimeFailure, match="different operation"):
        await t2_run(*argv, "--tag", "changed")
    if node:
        payload = s.wire[1]["args"]
        assert payload["requires"] == ["sessionOrganizationV1"]
        assert payload["args"]["tags"] == ["one", "two"] and "organization" not in payload["args"]

    await t2_run(*node, "fork", "--thread", ORG_THREAD, "--tag", "child", "--section", "id:" + ORG_SECTION)
    assert s.rows[ORG_CHILD]["section"]["id"] == ORG_SECTION
    if node:
        assert s.wire[-1]["args"]["requires"] == ["codexSectionsV1", "sessionOrganizationV1"]
    result = await t2_run(*node, "list", "--tag", "two", "--tag", "one", "--origin", "external", "--limit", "1")
    assert [r["id"] for r in result["threads"]] == [ORG_THREAD]
    if node:
        assert s.wire[-1]["args"]["requires"] == ["sessionOrgFiltersV1"]
    assert not (await t2_run(*node, "list", "--tag", "one", "--origin", "hmux"))["threads"]
    renamed = [*node, "rename", "--session", "codex:" + ORG_CHILD, "--title", "Plain", "--request-id", "N"]
    await t2_run(*renamed)
    assert (await t2_run(*renamed))["reusedReceipt"]
    assert s.rows[ORG_CHILD]["name"] == "Plain"
    assert [op for op, _ in s.calls].count("thread/name/set") == 2
    if node:
        assert s.wire[-1]["args"]["op"] == "rename"


@pytest.mark.parametrize("node", [[], ["--node", "lab"]])
async def test_org_section_routes(organized, node):
    s = organized
    await t2_run(*node, "--external", "--as", "A", "create", "--section", "none")
    assert not s.sections
    create = [*node, "section", "create", "--name", "Team", "--request-id", "S"]
    assert (await t2_run(*create))["section"]["id"] == ORG_SECTION
    assert (await t2_run(*create))["reusedReceipt"]
    before = list(s.calls)
    listing = await t2_run(*node, "section", "list")
    assert listing["sections"] == [{"id": ORG_SECTION, "name": "Team", "pinned": False}]
    assert [method for method, _ in s.calls[len(before):]] == ["threadSection/list"]
    if node:
        assert s.wire[-1]["op"] == "section.list"
    move = [*node, "section", "move", "--session", "codex:" + ORG_THREAD, "--section", "Team", "--request-id", "M"]
    assert (await t2_run(*move))["sectionId"] == ORG_SECTION
    assert (await t2_run(*move))["reusedReceipt"]
    assert [op for op, _ in s.calls].count("thread/section/move") == 1
    if node:
        for frame in s.wire:
            if frame["op"] == "v1.strict" and frame["args"]["op"].startswith("section."):
                assert frame["args"]["requires"] == ["codexSectionsV1"]


@pytest.mark.parametrize("harness", ["claude", "pi", "agy", "dsh", "acp"])
@pytest.mark.parametrize("node", [[], ["--node", "lab"]])
async def test_org_overlay_routes(adapter, codex_route, node, harness, monkeypatch):
    from harness_mux.drivers import detached

    state, path, _ = adapter
    cfg = read_json(path)
    cfg["organization"] = {"enabled": True, "nativeTitlePrefix": "[{tag}] "}
    atomic_json(path, cfg)
    monkeypatch.setattr(DetachedCliDriver, "require_binary", lambda self: "fixture")
    monkeypatch.setattr(detached, "spawn_detached_turn", lambda store, **kw: {"accepted": True})
    agent = ["--agent", "demo", "--acp-mode", "edit"] if harness == "acp" else []
    created = await t2_run(*node, "--as", "A", "--external", "create", "--harness", harness, *agent,
                           "--title", "task", "--tag", "X", "--tag", "X", "--request-id", "C")
    sid = created["sessionId"]
    store = SessionOverlayStore(state)
    row = store.read_session(harness, sid)
    assert row["title"] == "[X] task" and row["organization"]["rawTitle"] == "task"
    if node and agent:
        assert codex_route.wire[-1]["args"]["requires"] == ["acpConfigOptionsV1", "sessionOrganizationV1"]
    target = ("lab:" if node else "") + harness + ":" + sid
    rename = ["rename", "--session", target, "--title", "new", "--request-id", "N"]
    with pytest.raises(config.ConfigUsageError):
        await t2_run(*[target[:-1] if a == target else a for a in rename])
    await t2_run(*rename)
    assert (await t2_run(*rename))["idempotent"]
    if node:
        assert codex_route.wire[-1]["args"]["op"] == "driver.rename"
    result = await t2_run(*node, "list", "--harness", harness, "--origin", "external", "--tag", "X")
    assert [(r["title"], r["tags"]) for r in result["sessions"]] == [("new", ["X"])]
    if node:
        assert codex_route.wire[-1]["args"]["requires"] == ["sessionOrgFiltersV1"]
    if harness in ("pi", "claude"):
        store.update_session(harness, sid, {"nativeSessionId": "native", "turnCount": 1})
        child = await t2_run("fork", "--session", target, "--tag", "Y")
        org = store.read_session(harness, child["sessionId"])["organization"]
        assert org["tags"] == ["Y"] and org["origin"] == "hmux"


@pytest.mark.parametrize("argv", [
    ["create", "--tag", "bad tag"], ["create", "--harness", "pi", "--section", "none"],
    ["fork", "--session", "claude:session", "--section", "Team"], ["create", "--section", "id:bad"],
    ["section", "move", "--thread", "last", "--section", "Team"],
    ["section", "move", "--session", "pi:session", "--section", "Team"],
    ["rename", "--thread", ORG_THREAD[:8], "--title", "new"],
    ["rename", "--session", "pi:last", "--title", "new"],
    ["rename", "--session", "pi:session", "--title", " "],
])
def test_org_invalid_before_ping(remote, argv):
    assert cli.main(["--node", "other", *argv]) == 2
    remote.assert_not_called()


@pytest.mark.parametrize("argv", [
    ["create", "--tag", "T"], ["create", "--section", "none"], ["section", "list"],
    ["section", "create", "--name", "Team"], ["section", "move", "--thread", ORG_THREAD, "--section", "Team"],
    ["rename", "--thread", ORG_THREAD, "--title", "x"], ["rename", "--session", "agy:session", "--title", "x"],
    ["list", "--origin", "unknown"], ["list", "--harness", "all", "--tag", "T"],
])
def test_org_old_remote_only_gets_ping(remote, argv):
    remote.return_value = {"version": "0.10.3", "capabilities": {rpc.ORGANIZATION: 1, rpc.FILTERS: "true"}}
    assert cli.main(["--node", "other", *argv]) == 2
    assert remote.await_count == 1 and remote.await_args.args == ("ping", {})


async def test_org_mixed_fanout(codex_route, monkeypatch, tmp_path):
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={
        "lab": NodeSpec("lab", target="lab", state_dir=str(tmp_path / "other")),
        "old": NodeSpec("old", target="old")})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)
    original = rpc.SshTransport.call

    async def call(self, op, args, **kw):
        if self.spec.name == "old":
            assert op == "ping"
            return {"version": "0.10.3", "capabilities": {}}
        return await original(self, op, args, **kw)

    monkeypatch.setattr(rpc.SshTransport, "call", call)
    for root, sid in [(codex_route.state, "local-hit"), (tmp_path / "other", "remote-hit")]:
        store = SessionOverlayStore(root)
        store.create_session("pi", session_id=sid, extra={"organization": {"origin": "hmux", "tags": ["A", "B"]}})
        store.create_session("pi", session_id="miss")
    result = await t2_run("--node", "all", "list", "--harness", "pi", "--tag", "A", "--origin", "hmux")
    assert result["partial"] is True and result["nodes"][-1]["status"] == "unsupported"
    assert {r["sessionId"] for r in result["sessions"]} == {"local-hit", "remote-hit"}


async def test_org_receiver_rejects_mismatch_before_write(codex_route):
    for env in [
        strict("create", {"section": "none"}, rpc.ORGANIZATION),
        strict("driver.create", {"harness": "pi", "section": "team"}, rpc.ORGANIZATION, rpc.SECTIONS),
        strict("list", {"origin": "hmux"}, rpc.ORGANIZATION),
        strict("rename", {"thread": ORG_THREAD, "name": "tempting", "title": "x"}, rpc.ORGANIZATION),
        {"protoVersion": 1, "op": "section.create", "args": {"name": "Team"}},
        {"protoVersion": 1, "op": "create", "args": {"tags": ["T"]}},
    ]:
        with pytest.raises(config.ConfigUsageError):
            await rpc.dispatch_rpc_request({**env, "requestId": "bad"})
    assert not codex_route.calls and not codex_route.receipt("bad").exists()


@pytest.mark.parametrize("argv", [
    ["section", "list"], ["section", "create", "--name", "Team"],
    ["section", "move", "--thread", ORG_THREAD, "--section", "Team"],
    ["rename", "--thread", ORG_THREAD, "--title", "x"],
])
def test_org_single_node_only(remote, argv):
    assert cli.main(["--node", "all", *argv]) == 2
    remote.assert_not_called()


async def test_org_queue_features_combine(codex_route):
    codex_route.tasks.create = AsyncMock(return_value={"threadId": "T", "provider": "p"})
    await t2_run("--node", "lab", "create", "--mode", "queue", "--tag", "X", "--section", "none",
                 "--message", "raw", "--request-id", "C")
    assert codex_route.wire[-1]["args"]["requires"] == [
        "codexQueueAddV1", "codexSectionsV1", "sessionOrganizationV1"]
    assert codex_route.tasks.create.await_args.kwargs["tags"] == ["X"] and len(codex_route.queue) == 1


async def test_org_all_harnesses_filter_before_limit(organized, monkeypatch):
    monkeypatch.setattr(CodexDriver, "probe", lambda self, **kw: {"installed": True})
    await t2_run("create", "--tag", "hit")
    await t2_run("fork", "--thread", ORG_THREAD, "--tag", "miss")
    store = SessionOverlayStore(organized.state)
    store.create_session("pi", session_id="target", extra={"organization": {"tags": ["hit"], "origin": "hmux"}})
    store.create_session("claude", session_id="other")
    result = await t2_run("--node", "lab", "list", "--harness", "all", "--tag", "hit", "--origin", "hmux",
                          "--limit", "2")
    assert [r["sessionId"] for r in result["sessions"]] == ["target", ORG_THREAD]
    assert (await t2_run("list", "--harness", "all", "--origin", "unknown"))["sessions"][0]["sessionId"] == "other"


async def test_org_remote_create_preserves_v010_digest(organized, monkeypatch):
    monkeypatch.delenv("HMUX_AGENT", raising=False)
    await t2_run("--node", "lab", "create", "--request-id", "plain")
    assert [frame["op"] for frame in organized.wire] == ["create"]
    assert not {"tags", "section", "origin", "organization"}.intersection(organized.wire[0]["args"])
    assert read_json(organized.receipt("plain"))["fingerprint"] == (
        "e596f0c6e3432965abac5eb5613941c24d7d52ee184862196e92abc349b335b7")


@pytest.mark.parametrize("flags", [[], ["--origin", "unknown"]])
async def test_org_external_driver_list_needs_no_write_identity(codex_route, flags):
    result = await t2_run("--external", "--node", "lab", "list", "--harness", "pi", *flags)
    assert result["sessions"] == []
    assert codex_route.wire[-1]["op"] == ("v1.strict" if flags else "driver.list")
