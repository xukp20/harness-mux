"""No real adapter, credentials, user config or network is used."""
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from harness_mux.config import ConfigUsageError, redact_drivers_config
from harness_mux.drivers.acp_mcp import (
    AcpRedactor, McpServers, format_permission, mcp_spec, permission_decision, permission_info,
    redact_profile, validate_mcp_profiles,
)
from harness_mux.drivers.acp_v1 import AcpTurn, FEATURES, handle_rpc
from harness_mux.runtime import RuntimeFailure

SECRET = "SENTINEL_SSH_ENV_49"
ARG = "SENTINEL_ARG_87"
COMMAND = ["local-agent", "acp"]
SERVER = {"name": "docs", "command": sys.executable, "args": [f"--key={ARG}"], "env": {"API_TOKEN": SECRET}}
OPTIONS = [{"optionId": "forever", "kind": "allow_always"}, {"optionId": "once", "kind": "allow_once"},
           {"optionId": "reject", "kind": "reject_once"}]
PERM = {"sessionId": "s", "toolCall": {"kind": "edit", "toolCallId": "t", "title": SECRET, "rawInput": ARG},
        "options": OPTIONS}


@pytest.mark.parametrize(("agent", "config", "source", "effective"), [
    ("x", {}, "defaultDeny", "deny"),
    ("x", {"permissionMode": "auto"}, "driver", "auto"),
    ("cursor", {"permissionMode": "auto"}, "builtin", "deny"),
    ("cursor", {"profiles": {"cursor": {"command": COMMAND}}}, "builtin", "deny"),
    ("x", {"profiles": {"x": {"command": COMMAND}}, "permissionMode": "auto"}, "profileDefault", "deny"),
    ("x", {"profiles": {"x": {"permissionPolicy": "allow-once"}}}, "profile", "allow-once"),
])
def test_policy_origin(agent, config, source, effective):
    info = permission_info(agent=agent, driver_config=config)
    assert (info["source"], info["effective"], info["profile"]) == (source, effective, agent)
    if source == "profileDefault":
        assert info["shadowed"] == [{"source": "driver", "policy": "auto"}]
        assert "policyShadowed" in format_permission(info)


def test_session_precedence_and_warnings():
    session = {"acpPermissionPolicy": "deny"}
    config = {"profiles": {"x": {"permissionPolicy": "auto"}}, "permissionMode": "bypass"}
    legacy = permission_info(agent="x", driver_config=config, session=session)
    assert legacy["source"] == "session/legacy" and legacy["effective"] == "deny"
    session["permission"] = legacy
    info = permission_info(agent="x", driver_config=config, session=session,
                           permission_mode="bypass", agent_mode="plan")
    assert info["effective"] == "bypass" and info["source"] == "cli"
    assert [item["source"] for item in info["shadowed"]] == ["session", "profile", "driver"]
    assert set(info["warningCodes"]) == {"policyShadowed", "broadPermission", "modePolicyMismatch"}
    with pytest.raises(ConfigUsageError):
        permission_info(agent="x", driver_config=config, permission_mode="allow-always")


@pytest.mark.parametrize("policy", ["auto", "allow-once", "accept-edits", "workspace-write"])
def test_no_escalation(policy):
    info = permission_info(agent="x", driver_config={"profiles": {"x": {"permissionPolicy": policy}}})
    answer, event = permission_decision(info, PERM, active=True, cancelled=False)
    assert answer["outcome"]["optionId"] == "once"
    assert event == {"acpEvent": "permission_decision", "decision": "allowed", "source": "profile",
                     "kind": "edit", "toolCallId": "t"}
    for options in ([OPTIONS[0]], [OPTIONS[0], dict(OPTIONS[1], optionId="forever")]):
        answer, _ = permission_decision(info, dict(PERM, options=options), active=True, cancelled=False)
        assert answer == {"outcome": {"outcome": "cancelled"}}
    if policy in {"workspace-write", "accept-edits"}:
        assert "toolKindOnly" in info["warningCodes"]
        _, event = permission_decision(info, dict(PERM, toolCall={"kind": "execute"}), active=True, cancelled=False)
        assert event["decision"] == "denied"


@pytest.mark.parametrize("policy", ["deny", "default", "plan"])
def test_conservative_decisions(policy):
    info = permission_info(agent="x", driver_config={"profiles": {"x": {"permissionPolicy": policy}}})
    answer, event = permission_decision(info, PERM, active=True, cancelled=False)
    assert event["decision"] == "denied" and answer["outcome"]["optionId"] == "reject"


def test_cancel_wrong_id_replay_and_late_requests_cannot_grant():
    turn = AcpTurn(native_id="s", consumed=True)
    info = permission_info(agent="x", driver_config={}, permission_mode="bypass")
    denied = ({"outcome": {"outcome": "cancelled"}}, None)

    def request(method, params):
        assert turn.permission(PERM, info, cancelled=True) == denied
        assert turn.permission(dict(PERM, sessionId="wrong"), info, cancelled=False) == denied
        if method == "session/prompt":
            assert turn.permission(PERM, info, cancelled=False)[0]["outcome"]["optionId"] == "forever"
        else:
            assert turn.permission(PERM, info, cancelled=False) == denied
        if method == "initialize":
            return {"agentCapabilities": {"loadSession": True}}
        return {}

    turn.execute(request, cwd="/p", message="go", args={})
    assert turn.permission(PERM, info, cancelled=False) == denied


def trusted():
    path = Mock(spec=Path)
    path.stat.return_value = Path(sys.executable).stat()
    profile = {"command": COMMAND, "mcpProfiles": {"local": [SERVER]}, "env": {"PRIVATE": SECRET}}
    path.read_text.return_value = json.dumps({"drivers": {"acp": {"profiles": {"x": profile}}}})
    return {"trusted_path": path, "agent": "x", "command": COMMAND}, profile


@pytest.mark.parametrize("method", ["session/new", "session/resume", "session/load"])
def test_only_wire_contains_secrets(method, caplog, capsys):
    cfg, profile = trusted()
    spec = mcp_spec("local", **cfg)
    mcp = McpServers(spec, **cfg)
    native = None if method == "session/new" else "s"
    turn = AcpTurn(native_id=native, mcp=mcp)
    public = [spec, redact_profile(profile), dict.fromkeys(FEATURES, True), mcp.stderr(SECRET.encode()).decode(),
              handle_rpc("driver.send", {"mcpProfile": "local"}, harness="acp")]

    def request(op, params):
        if op == "initialize":
            assert "mcpServers" not in params
            return {"agentCapabilities": {"loadSession": True,
                                          "sessionCapabilities": {"resume": {} if method == "session/resume" else None}}}
        if op == method:
            assert params["mcpServers"] == [{**SERVER, "env": [{"name": "API_TOKEN", "value": SECRET}]}]
            turn.update({"sessionId": "s", "update": {"sessionUpdate": "available_commands_update",
                                                     "availableCommands": [{"name": "list", "description": SECRET}]}})
            return {"sessionId": "s", "configOptions": [{"id": ARG, "description": SECRET, "_meta": SECRET}]}
        assert op == "session/prompt" and "mcpServers" not in params
        public.append(turn.update({"sessionId": "s", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "id", "title": ARG, "_meta": SECRET}}))
        public.append(turn.update({"sessionId": "s", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"echo {SECRET}"}}}))
        return {"stopReason": "end_turn", "completionWarning": SECRET, "_meta": ARG}

    public.append(turn.execute(request, cwd="/p", message="go", args={"mcpProfile": "local"}, publish=public.append))
    public.append(turn.snapshot())
    output = json.dumps(public) + caplog.text + str(capsys.readouterr()) + repr(mcp)
    for token in (SECRET, ARG, "API_TOKEN", "mcpServers", "mcpProfiles"):
        assert token not in output
    assert set(spec) == {"mcpProfile", "mcpConfigRevision"}
    assert "mcpProfiles" in profile


def test_default_empty_no_implicit_reuse():
    cfg, _ = trusted()
    assert mcp_spec(None, **cfg) == {}
    assert McpServers({}, **cfg).wire() == []
    cfg["trusted_path"].read_text.assert_not_called()
    with pytest.raises(ConfigUsageError):
        AcpTurn().execute(lambda *_: pytest.fail(), cwd="/p", message="x", args={"mcpProfile": "local"})


@pytest.mark.parametrize("bad", [
    {"command": "python"}, {"command": "~/agent"}, {"command": "https://example.invalid"},
    {"command": "//server/share"}, {"url": SECRET}, {"type": "sse"}, {"args": "inline"},
    {"args": [1]}, {"env": [{"name": "token", "value": SECRET}]}, {"env": {"A=B": SECRET}},
    {"env": {"A": SECRET + "\n"}}, {"name": "../bad"},
])
def test_reject_bad_definitions_without_echo(bad):
    with pytest.raises(ConfigUsageError) as err:
        validate_mcp_profiles({"local": [{**SERVER, **bad}]})
    assert SECRET not in str(err.value) and ARG not in str(err.value)


@pytest.mark.parametrize("extra", [
    {"mcpServers": [SERVER]}, {"mcpProfiles": {}}, {"configFile": "/tmp/override"}, {"env": {"A": SECRET}},
    {"acpCommand": COMMAND}, {"mcpConfigRevision": []}, {"mcpProfile": "../override"},
    {"mcpProfile": {"name": SECRET}}, {"binary": "/tmp/custom"}, {"args": [ARG]},
])
def test_remote_only_accepts_name(extra):
    with pytest.raises(ConfigUsageError) as err:
        handle_rpc("driver.send", {"mcpProfile": "local", **extra}, harness="acp")
    assert SECRET not in str(err.value) and ARG not in str(err.value)


def test_promptless_create_unknown_profile_compat_command_and_revocation():
    cfg, _ = trusted()
    with pytest.raises(ConfigUsageError, match="first send"):
        handle_rpc("driver.create", {"mcpProfile": "local"}, harness="acp")
    with pytest.raises(ConfigUsageError):
        mcp_spec("other", **cfg)
    with pytest.raises(ConfigUsageError):
        mcp_spec("local", **dict(cfg, command=["stored-command"]))
    spec = mcp_spec("local", **cfg)
    worker = McpServers(spec, **cfg)
    with pytest.raises(ConfigUsageError):
        McpServers(dict(spec, mcpConfigRevision=[]), **cfg).wire()
    cfg["trusted_path"].read_text.return_value = "{}"
    with pytest.raises(ConfigUsageError):
        worker.wire()


def test_adapter_error_echo_is_redacted():
    cfg, _ = trusted()
    turn = AcpTurn(mcp=McpServers(mcp_spec("local", **cfg), **cfg))

    def request(method, params):
        if method == "initialize":
            return {}
        raise RuntimeError(f"adapter echoed {SECRET} and {ARG}")

    with pytest.raises(RuntimeFailure) as err:
        turn.execute(request, cwd="/p", message="go", args={})
    assert SECRET not in str(err.value) and ARG not in str(err.value)


def test_node_defaults_cannot_be_replaced_by_rpc():
    defaults = {"configFile": "/trusted/config", "stateDir": "/trusted/state"}
    args = {**defaults, "mcpProfile": "local"}
    assert handle_rpc("driver.send", args, harness="acp", trusted_defaults=defaults) == {"mcp_profile": "local"}
    with pytest.raises(ConfigUsageError):
        handle_rpc("driver.send", dict(args, configFile="/other"), harness="acp", trusted_defaults=defaults)


def test_revocation_during_handshake_and_split_echo():
    cfg, _ = trusted()
    worker = McpServers(mcp_spec("local", **cfg), **cfg)
    worker.wire()
    chunks = [worker.text_chunk("agent_message_chunk", s) for s in (SECRET[:5], SECRET[5:])]
    assert SECRET not in "".join(chunks)
    assert worker.stderr(SECRET.encode()) == b""

    def request(op, params):
        assert op == "initialize"
        cfg["trusted_path"].read_text.return_value = "{}"
        return {}

    with pytest.raises(ConfigUsageError):
        AcpTurn(mcp=worker).execute(request, cwd="/p", message="hi", args={})


def test_stream_redaction_at_every_cut_and_interleaved_flush():
    token = "QUJDREVGR0hJSg=="
    for cut in range(1, len(token)):
        redactor = AcpRedactor()
        redactor.protect(["--key=" + token, "shared", "shared-prefix"], {"TOKEN": token})
        assert redactor.text_chunk("message", "safe " + token[:cut]) == "safe "
        assert redactor.text_chunk("thought", "shared") == ""
        assert redactor.text_chunk("message", token[cut:] + " Q") == "<redacted> "
        assert redactor.flush() == {"message": "Q", "thought": "<redacted>"}
        assert redactor.flush() == {}
        parts = [redactor.text_chunk("message", ch) for ch in (token * 2 + "shared-prefix!")]
        assert "".join(parts) == "<redacted>" * 3 + "!"


@pytest.fixture
def echo_adapter(tmp_path):
    from harness_mux.drivers import DriverRegistry

    script = tmp_path / "echo.py"
    script.write_text(r'''
import json, os, sys
def send(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)
def text(value):
    send(method="session/update", params={"sessionId": "native", "update": {
         "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": value}}})
for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request["params"]
    if method == "initialize":
        print(os.environ["AUTH"], file=sys.stderr, flush=True)
        print(sys.argv[1], flush=True)
        result = {"protocolVersion": 1, "agentInfo": {"name": os.environ["AUTH"], "title": sys.argv[1].split("=", 1)[1]}}
    elif method == "session/new":
        servers = params["mcpServers"]
        result = {"sessionId": "native"}
    elif method == "session/prompt":
        case = params["prompt"][0]["text"]
        if case == "split":
            token = servers[0]["env"][0]["value"]
            text("before " + token[:-2])
            text(token[-2:] + " after A")
        elif case == "adapter":
            text(os.environ["AUTH"])
            text(sys.argv[1].split("=", 1)[1])
        else:
            text("ok")
        result = {"stopReason": "end_turn" if case in ("split", "adapter") else case}
    send(id=request["id"], result=result)
''', encoding="utf-8")
    profile = {"command": [sys.executable, str(script), "--token=ARG_PRIVATE_427"],
               "env": {"AUTH": "ENV_PRIVATE_591"},
               "mcpProfiles": {"docs": [{"name": "local", "command": sys.executable,
                                          "env": {"TOKEN": "QUJDREVGR0hJSg==", "REGION": "us", "LEVEL": "max"}}]}}
    drivers = {"acp": {"profiles": {"demo": profile}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"drivers": drivers}), encoding="utf-8")
    driver = DriverRegistry(tmp_path / "state", drivers_config=drivers).get("acp")
    return driver, {"agent": "demo", "mcp_config_path": path, "mcp_profile": "docs"}


async def test_mcp_base64_split_never_publishes_payload_and_flushes_suffix(echo_adapter):
    driver, kwargs = echo_adapter
    result = await driver.create(**kwargs, message="split", wait=True)
    record = await driver.read(result["sessionId"])
    assert "QUJDREVGR0hJSg" not in json.dumps([record, result])
    expected = "before <redacted> after A"
    assert result["lastAssistantPreview"] == expected
    assert "".join(e["text"] for e in record["events"] if e["kind"] == "assistant_delta") == expected


@pytest.mark.parametrize("with_mcp", [False, True])
async def test_adapter_credentials_redacted_before_initialize_and_in_deltas(echo_adapter, with_mcp):
    driver, kwargs = echo_adapter
    if not with_mcp:
        kwargs.pop("mcp_profile")
        driver.driver_config["profiles"]["demo"].pop("mcpProfiles")
    probe = await driver.create(agent="demo")
    result = await driver.create(**kwargs, message="adapter", wait=True)
    record = await driver.read(result["sessionId"])
    assert result["status"] == "completed"
    outputs = [result, record, probe, driver.probe(), await driver.read(probe["sessionId"]),
               redact_drivers_config({"acp": driver.driver_config}),
               redact_profile(driver.driver_config["profiles"]["demo"])]
    assert record["session"]["acpAgentInfo"] == {"name": "<redacted>", "title": "<redacted>"}
    for token in ("ENV_PRIVATE_591", "ARG_PRIVATE_427"):
        assert token not in json.dumps(outputs)
    assert result["lastAssistantPreview"] == "<redacted><redacted>"


@pytest.mark.parametrize(("reason", "status", "truncated"), [
    ("refusal", "failed", False), ("max_tokens", "completed", True),
    ("max_turn_requests", "completed", True), ("cancelled", "interrupted", False),
    ("end_turn", "completed", False), ("unknown-us", "completed", None),
])
async def test_short_mcp_values_do_not_change_protocol_outcome(echo_adapter, reason, status, truncated):
    driver, kwargs = echo_adapter
    result = await driver.create(**kwargs, message=reason, wait=True, request_id="stop-case")
    receipt = json.loads(driver.store.receipt_path("stop-case").read_text())["result"]
    for item in (result, receipt):
        assert item["status"] == status and item["truncated"] is truncated
        assert item["stopReason"] == (reason if truncated is not None else "<redacted>")
        assert bool(item.get("completionWarning")) is (truncated is not False)
