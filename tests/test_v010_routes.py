"""Strict envelopes and ACP integration using a local stdio fixture, never real SSH."""
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

from harness_mux import cli, config, rpc
from harness_mux.drivers import DriverRegistry, runner
from harness_mux.drivers.acp_v1 import FEATURES
from harness_mux.nodes import NodeRegistry, NodeSpec


def strict(op, args, *keys):
    return {"protoVersion": 1, "op": "v1.strict",
            "args": {"op": op, "args": args, "requires": list(keys)}}


@pytest.mark.parametrize("patch", [
    {"op": "driver.status"}, {"op": "v1.strict"}, {"op": "mail.send"}, {"op": []}, {"args": []},
    {"requires": None}, {"requires": []}, {"requires": ""}, {"requires": [""]}, {"requires": [1]},
    {"requires": ["acpResumeV1", "missing"]}, {"requires": ["driverOps"]}, {"extra": True},
])
async def test_bad_strict_envelopes_fail_before_runtime_or_receipt(monkeypatch, patch):
    assert rpc.STRICT_LOGICAL_OPS == {"send", "fork", "driver.create", "driver.send", "driver.fork"}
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
        assert remote.await_count == 1 and remote.await_args.args[0] == "driver.send"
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


async def test_strict_and_direct_same_legacy_fingerprint(adapter):
    state, _, trace = adapter
    args = {"harness": "acp", "agent": "demo"}
    envelope = strict("driver.create", args, "acpResumeV1")
    envelope.update(requestId="same", sender="agent@other", originNode="other", external=True)
    created = await rpc.dispatch_rpc_request(envelope)
    replay = await rpc.dispatch_rpc_request({**envelope, "op": "driver.create", "args": args})
    assert created["sessionId"] == replay["sessionId"] and replay["idempotent"]
    assert len(trace.read_text().splitlines()) == 1
    receipt = json.loads(DriverRegistry(state).store.receipt_path("same").read_text())
    legacy = {"harness": "acp", "op": "create", "agent": "demo", "title": None, "cwd": None,
              "model": None, "permissionPolicy": "deny", "ephemeral": False, "message": None, "actor": "agent@other"}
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
    assert {k for k in ping["capabilities"] if k.endswith("V1")} == set(FEATURES)
    assert all(ping["capabilities"][key] is True for key in FEATURES)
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
    assert result["lastAssistantPreview"].count("agent@other") == 1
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
