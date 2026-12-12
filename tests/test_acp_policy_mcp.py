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
            return {"sessionId": "s", "configOptions": [{"id": ARG, "name": ARG, "description": SECRET, "_meta": SECRET}]}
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
        redactor.protect(["--key=" + token, "--secret", "shared", "--auth=shared-prefix"], {"TOKEN": token})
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
sid = "acp-session-123" if "acp" in sys.argv else "native"
def text(value):
    send(method="session/update", params={"sessionId": sid, "update": {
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
        if "--echo-id" in sys.argv:
            sid = "session-" + os.environ["AUTH"]
        result = {"sessionId": sid}
    elif method == "session/prompt":
        assert params["sessionId"] == sid
        case = params["prompt"][0]["text"]
        if case == "split":
            token = servers[0]["env"][0]["value"]
            text("before " + token[:-2])
            text(token[-2:] + " after A")
        elif case == "eof":
            text("safe " + servers[0]["env"][0]["value"][:-2])
            sys.exit(1)
        elif case == "ordinary":
            text("acp " + os.environ["NO_COLOR"] + " us max")
        elif case == "adapter":
            text(os.environ["AUTH"])
            text(sys.argv[1].split("=", 1)[1])
        else:
            text("ok")
        if case == "custom-stop":
            case = "error-" + servers[0]["env"][0]["value"]
        result = {"stopReason": "end_turn" if case in ("split", "adapter", "ordinary") else case}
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
        assert item["stopReason"] == reason
        assert bool(item.get("completionWarning")) is (truncated is not False)


async def test_ordinary_argv_and_no_color_allow_native_id_and_prompt(echo_adapter):
    driver, _ = echo_adapter
    profile = driver.driver_config["profiles"]["demo"]
    profile["env"].update(NO_COLOR="1", REGION="us", LEVEL="max")
    profile["command"].extend(["acp", "--acp", "--stdio", "exec", "--output-format", "acp"])
    result = await driver.create(agent="demo", message="ordinary", wait=True)
    assert result["status"] == "completed"
    assert result["nativeSessionId"] == "acp-session-123"
    assert result["lastAssistantPreview"] == "acp 1 us max"


def test_only_sensitive_flags_and_long_or_sensitive_env_are_protected():
    redactor = AcpRedactor()
    redactor.protect(["acp", "--stdio", "--output-format", "long-format", "--color=blue",
                      "--api-key=vk", "--password", "vp", "AUTH=va", "--secret", "vs"],
                     {"NO_COLOR": "1", "REGION": "us", "LEVEL": "max", "OTHER": "12345678",
                      "auth_cookie": "vc", "ordinary": "1234567"})
    ordinary = "acp --stdio --output-format long-format --color=blue 1 us max 1234567 --api-key --password"
    assert redactor.public(ordinary) == ordinary
    for secret in ("vk", "vp", "va", "vs", "vc", "12345678"):
        assert redactor.public(secret) == "<redacted>"


def test_protocol_identifiers_preserved_and_labels_scrubbed_before_clipping():
    token = "QUJDREVGR0hJSg=="
    label = "z" * (256 - len(token) + 2) + token
    turn = AcpTurn()
    turn.redactor.protect([], {"TOKEN": token, "REGION": "id"})
    sid = "id-session"

    def update(kind, **fields):
        return turn.update({"sessionId": sid, "update": {"sessionUpdate": kind, **fields}})

    def request(method, params):
        if method == "initialize":
            return {"agentInfo": {"title": label}}
        if method == "session/new":
            return {"sessionId": sid, "configOptions": [
                {"id": "id-config", "name": label, "category": "mode", "type": "select",
                 "options": [{"group": "id-group", "description": label,
                              "options": [{"value": "id-choice", "name": label}]}]}]}
        assert params["sessionId"] == sid
        if method == "session/set_config_option":
            assert (params["configId"], params["value"]) == ("id-config", "id-choice")
            return {"configOptions": [dict(turn.config.options[0], currentValue="id-choice")]}
        assert method == "session/prompt"
        update("available_commands_update", availableCommands=[{"name": "help", "description": label}])
        update("plan", entries=[{"content": label}])
        tool = update("tool_call", toolCallId="id-tool", title=label)
        assert tool["title"] == "<redacted>" and tool["toolCallId"] == "id-tool"
        return {"stopReason": "id-reason"}

    turn.execute(request, cwd="/", args={"acpMode": "id-choice"}, message="go")
    snap = turn.snapshot()
    assert snap["nativeSessionId"] == sid and turn.completion["stopReason"] == "id-reason"
    assert snap["acpTools"] == [{"toolCallId": "id-tool", "title": "<redacted>"}]
    option = snap["acpConfigOptions"][0]
    assert option["id"] == "id-config" and option["currentValue"] == "id-choice"
    assert option["options"] == [{"group": "id-group", "description": "<redacted>",
                                  "options": [{"value": "id-choice", "name": "<redacted>"}]}]
    assert token[:-2] not in json.dumps(snap)


def test_flush_only_hides_long_prefix_on_interruption():
    redactor = AcpRedactor()
    redactor.protect([], {"TOKEN": "123456789"})
    for interrupted in (False, True):
        assert redactor.text_chunk("message", "safe 12345678") == "safe "
        assert redactor.text_chunk("thought", "1234567") == ""
        assert redactor.flush(interrupted=interrupted) == {
            "message": "<redacted>" if interrupted else "12345678", "thought": "1234567"}
        assert redactor.flush() == {}


async def test_abnormal_eof_masks_buffered_credential_prefix(echo_adapter):
    driver, kwargs = echo_adapter
    result = await driver.create(**kwargs, message="eof", wait=True)
    record = await driver.read(result["sessionId"])
    assert result["status"] == "failed"
    assert "QUJDREVGR0hJSg" not in json.dumps([record, result])
    assert record["session"]["lastAssistantPreview"] == "safe <redacted>"


async def test_legacy_command_private_only_even_after_reconcile(tmp_path):
    from harness_mux.drivers import DriverRegistry

    driver = DriverRegistry(tmp_path / "state").get("acp")
    script = tmp_path / "legacy.py"
    script.write_text("""
import json, sys
assert sys.argv[1:] == ["--token=OLD_PRIVATE_591", "--auth", "OLD_PRIVATE_427"]
for line in sys.stdin:
    frame = json.loads(line)
    method = frame["method"]
    if method == "initialize":
        result = {"agentCapabilities": {"loadSession": True}}
    else:
        assert method in ("session/load", "session/prompt") and frame["params"]["sessionId"] == "original"
        result = {"stopReason": "end_turn"} if method == "session/prompt" else {}
    print(json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": result}), flush=True)
""", encoding="utf-8")
    command = [sys.executable, str(script), "--token=OLD_PRIVATE_591", "--auth", "OLD_PRIVATE_427"]
    driver.store.create_session("acp", session_id="old", extra={
        "acpAgent": "old-profile", "nativeSessionId": "original", "turnCount": 1, "acpCommand": command})
    outputs = [await driver.status("old"), await driver.list_sessions(), await driver.read("old"),
               await driver.read("old", read_only=True), driver.store.list_sessions()]
    assert "OLD_PRIVATE" not in json.dumps(outputs)
    assert outputs[0]["acpCommand"] == [sys.executable]
    resumed = await driver.send("old", "hello", wait=True)
    assert resumed["status"] == "completed" and resumed["nativeSessionId"] == "original"
    assert "OLD_PRIVATE" not in json.dumps([resumed, await driver.read("old")])
    assert driver.store.read_session("acp", "old")["acpCommand"] == command


@pytest.mark.parametrize("args", [
    ["--header", "Authorization: Bearer " + ARG],
    ["-H", "X-Extra: " + ARG],
    ["--header=Authorization: Bearer " + ARG],
    ["--meta=token=" + ARG],
    ["--meta=api-key:" + ARG],
    ["--meta=password=" + ARG],
    ["--meta=secret=" + ARG],
    ["prefix BeArEr " + ARG],
])
def test_adapter_header_values_protected_without_flag_names(args):
    redactor = AcpRedactor()
    redactor.protect(["acp", "--stdio", *args], {"NO_COLOR": "1"})
    assert redactor.public("acp --stdio --header -H 1") == "acp --stdio --header -H 1"
    assert redactor.public("echo " + ARG) == "<redacted>"
    assert redactor.text_chunk("message", ARG[:8]) == ""
    assert redactor.text_chunk("message", ARG[8:]) == "<redacted>"


def test_mcp_positional_and_embedded_argument_values():
    cfg, profile = trusted()
    values = ["mcp-0001", "mcp-0002", "mcp-0003", "mcp-0004"]
    args = ["--stdio", "acp", values[0], "--custom=" + values[1], "X-Field: " + values[2],
            "Authorization: Bearer " + values[3]]
    profile["mcpProfiles"]["local"] = [dict(SERVER, args=args)]
    cfg["trusted_path"].read_text.return_value = json.dumps({"drivers": {"acp": {"profiles": {"x": profile}}}})
    worker = McpServers(mcp_spec("local", **cfg), **cfg)
    assert worker.wire()[0]["args"] == args
    assert worker.public("acp --stdio 1") == "acp --stdio 1"
    for value in values:
        assert worker.public(value) == "<redacted>"


async def test_unknown_stop_reason_is_scrubbed_in_receipt_and_events(echo_adapter):
    driver, kwargs = echo_adapter
    result = await driver.create(**kwargs, message="custom-stop", wait=True, request_id="custom-stop")
    receipt = json.loads(driver.store.receipt_path("custom-stop").read_text())["result"]
    for item in (result, receipt):
        assert item["stopReason"] == "<redacted>" and item["truncated"] is None
    assert "QUJDREVGR0hJSg" not in json.dumps(await driver.read(result["sessionId"]))


async def test_reject_credential_in_native_id_before_publishing(echo_adapter):
    driver, _ = echo_adapter
    driver.driver_config["profiles"]["demo"]["command"].append("--echo-id")
    result = await driver.create(agent="demo", message="ordinary", wait=True, request_id="bad-id")
    record = await driver.read(result["sessionId"])
    assert result["status"] == "failed" and record["session"]["promptSent"] is False
    assert not record["session"].get("nativeSessionId")
    assert "ENV_PRIVATE_591" not in json.dumps([record, result])
    assert "ENV_PRIVATE_591" not in driver.store.receipt_path("bad-id").read_text()


def test_public_option_redaction_does_not_change_setter_or_failure_wire_values():
    from harness_mux.drivers.acp_options import OptionFailure

    option = {"id": ARG, "category": "mode", "type": "select",
              "options": [{"group": SECRET, "options": [{"value": "edit"}, {"value": ARG}]}]}
    for mode in ("edit", "missing"):
        turn = AcpTurn()
        turn.redactor.protect(["--header", "Authorization: Bearer " + ARG], {"TOKEN": SECRET})
        published = []

        def request(method, params):
            if method == "initialize":
                return {}
            if method == "session/new":
                return {"sessionId": "native", "configOptions": [option]}
            if method == "session/set_config_option":
                assert params["configId"] == ARG and params["value"] == "edit"
                return {"configOptions": [dict(option, currentValue="edit")]}
            assert method == "session/prompt"
            return {"stopReason": "end_turn"}

        if mode == "missing":
            with pytest.raises(OptionFailure) as error:
                turn.execute(request, cwd="/", args={"acpMode": mode}, message="hi", publish=published.append)
            published.append(error.value.details)
        else:
            turn.execute(request, cwd="/", args={"acpMode": mode}, message="hi", publish=published.append)
            assert turn.config.options[0]["currentValue"] == "edit"
        published.append(turn.snapshot())
        assert turn.config.options[0]["id"] == ARG
        assert all(secret not in json.dumps(published) for secret in (ARG, SECRET))


def test_header_padding_does_not_register_equals_sign():
    token = "QUJDREVGR0hJSg=="
    redactor = AcpRedactor()
    redactor.protect(["--header", "Authorization: Bearer " + token], {})
    assert redactor.public("1 + 1 = 2") == "1 + 1 = 2"
    assert redactor.text_chunk("message", token[:-2]) == ""
    assert redactor.text_chunk("message", "==") == "<redacted>"


@pytest.mark.parametrize("reason", ["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"])
def test_registered_value_cannot_mask_standard_stop_reason(reason):
    turn = AcpTurn()
    turn.redactor.protect([], {"AUTH": reason})

    def request(method, params):
        if method == "initialize":
            return {}
        if method == "session/new":
            return {"sessionId": "native"}
        return {"stopReason": reason}

    result = turn.execute(request, cwd="/", args={}, message="hi")
    assert result["stopReason"] == turn.stop_reason == turn.completion["stopReason"] == reason
    assert turn.completion["truncated"] is reason.startswith("max_")
