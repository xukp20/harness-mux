"""ACP v1 lifecycle tests use only synchronous fake transports."""
from __future__ import annotations

import json

import pytest

from harness_mux.config import ConfigUsageError
from harness_mux.drivers.acp_v1 import AcpCancelled, AcpTurn, initialize_params, parse_initialize, preflight_send
from harness_mux.drivers.base import UnsupportedCapabilityError
from harness_mux.runtime import RuntimeFailure


def hello(resume=True, load=False):
    return {"protocolVersion": 1, "agentCapabilities": {
        "sessionCapabilities": {"resume": {} if resume else False}, "loadSession": load,
    }}


def frame(kind, sid="s", **fields):
    return {"sessionId": sid, "update": {"sessionUpdate": kind, **fields}}


@pytest.mark.parametrize(("resume", "load", "method"), [
    (True, True, "session/resume"), (True, False, "session/resume"),
    (False, True, "session/load"), (False, False, None),
])
def test_capabilities_and_native_recovery(resume, load, method):
    turn = AcpTurn(native_id="s", consumed=True, clock=lambda: 42)
    assert turn.snapshot()["acpRecovery"] is None
    calls = []

    def request(op, params):
        calls.append((op, turn.phase))
        if op == "initialize":
            assert params == initialize_params()
            assert params["clientCapabilities"] == {"session": {"configOptions": {"boolean": {}}}}
            return hello(resume, load)
        if op == method:
            assert params == {"sessionId": "s", "cwd": "/project", "mcpServers": []}
            return {}
        assert op == "session/prompt" and params["sessionId"] == "s"
        assert params["prompt"] == [{"type": "text", "text": "/plan"}]
        return {"stopReason": "max_tokens", "truncated": True, "completionWarning": "limit", "_meta": {"x": 1}}

    if method:
        assert turn.execute(request, cwd="/project", message="/plan", args={}) == {
            "stopReason": "max_tokens", "truncated": True, "completionWarning": "limit",
        }
        assert calls == [("initialize", "initialize"), (method, method.split("/")[1]), ("session/prompt", "prompt")]
    else:
        with pytest.raises(UnsupportedCapabilityError):
            turn.execute(request, cwd="/project", message="/plan", args={})
        assert calls == [("initialize", "initialize")]
    snapshot = turn.snapshot()
    assert snapshot["acpRecovery"] == {"resume": resume, "loadSession": load, "method": method, "observedAt": 42}
    assert snapshot["singleTurnOnly"] is (method is None)
    assert snapshot["nativeSessionId"] == "s" and turn.phase == "terminal"


@pytest.mark.parametrize("version", [True, False, 1.0, "1", 2, None])
def test_wrong_version(version):
    with pytest.raises(RuntimeFailure):
        parse_initialize({"protocolVersion": version})


def test_legacy_probe_and_strict_capability_types():
    parsed = parse_initialize({"agentCapabilities": {"loadSession": 1, "sessionCapabilities": {"resume": True}},
                               "agentInfo": {"name": "ok", "_meta": "private"}})
    assert parsed["singleTurnOnly"] and parsed["acpAgentInfo"] == {"name": "ok"}


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("failure", [TimeoutError, PermissionError, RuntimeFailure])
def test_recovery_failure_never_falls_back(resume, failure):
    calls = []
    turn = AcpTurn(native_id="s", consumed=True)

    def request(method, params):
        calls.append(method)
        if method == "initialize":
            return hello(resume, True)
        raise failure("adapter failed")

    with pytest.raises(failure):
        turn.execute(request, cwd="/p", message="hello", args={})
    assert calls == ["initialize", "session/resume" if resume else "session/load"]
    assert turn.native_id == "s" and turn.failed_phase == ("resume" if resume else "load")
    assert not turn.prompt_sent and turn.phase == "terminal"
    with pytest.raises(RuntimeFailure, match="already used"):
        turn.execute(request, cwd="/p", message="retry", args={})


@pytest.mark.parametrize("response", [{"sessionId": "wrong"}, {"error": {"code": 1}}, None])
def test_bad_resume_response_preserves_id(response):
    turn = AcpTurn(native_id="s")
    with pytest.raises(RuntimeFailure):
        turn.execute(lambda op, _: hello() if op == "initialize" else response, cwd="/p", message="hi", args={})
    assert turn.native_id == "s" and not turn.prompt_sent


def test_promptless_create_is_pending_and_first_send_can_create():
    turn = AcpTurn()
    calls = []

    def request(method, params):
        calls.append(method)
        if method == "initialize":
            return hello(False, False)
        if method == "session/new":
            assert params == {"cwd": "/p", "mcpServers": []}
            for sid in ("wrong", "s"):
                turn.update(frame("available_commands_update", sid, availableCommands=[{"name": sid}]))
            turn.update(frame("current_mode_update", currentModeId="ask"))
            turn.update(frame("config_option_update", configOptions=[]))
            return {"sessionId": "s"}
        return {}

    probe = turn.execute(request, cwd="/p", message=None, args={"model": "x", "effort": "high"})
    assert calls == ["initialize"] and probe["acpPending"] == {"model": "x", "effort": "high"}
    assert probe["singleTurnOnly"] and not probe["promptSent"]
    assert turn.snapshot()["acpConfigOptions"] is None
    turn = AcpTurn()
    turn.execute(request, cwd="/p", message="hi", args={})
    assert calls[1:] == ["initialize", "session/new", "session/prompt"]
    assert turn.commands == [{"name": "s"}] and turn.config.modes == {"currentModeId": "ask"}
    assert turn.config.options == [] and turn.ignored == 1


def test_replay_lookup_precedes_removed_binary_and_reprobe():
    session = {"nativeSessionId": "s", "singleTurnOnly": True, "turnCount": 1}
    receipt = {"replayed": True}
    assert preflight_send(session, lookup_receipt=lambda: receipt,
                          probe=lambda: pytest.fail("adapter removed")) is receipt
    assert preflight_send(session, lookup_receipt=lambda: None, probe=lambda: parse_initialize(hello())) is None
    with pytest.raises(UnsupportedCapabilityError):
        preflight_send(session, lookup_receipt=lambda: None, probe=lambda: parse_initialize(hello(False, False)))
    with pytest.raises(ConfigUsageError, match="Missing native"):
        preflight_send({"turnCount": 1}, lookup_receipt=lambda: None, probe=hello)
    with pytest.raises(ConfigUsageError, match="Missing native"):
        AcpTurn(consumed=True).execute(lambda op, _: hello(), cwd="/p", message="hi", args={})


def test_replay_never_wakes_and_metadata_is_replaced():
    turn = AcpTurn(native_id="s", consumed=True)
    events = []
    published = []
    marker = "OLD_DONE"

    def request(method, params):
        if method != "session/prompt":
            for kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call", "complete", "marker"):
                assert turn.update(frame(kind, content={"type": "text", "text": marker}, title=marker)) is None
        if method == "initialize":
            return hello(False, True)
        if method == "session/load":
            turn.update(frame("available_commands_update", availableCommands=[
                {"name": "plan", "description": "x" * 300, "_meta": marker}]))
            turn.update(frame("config_option_update", configOptions=[
                {"category": "speed", "id": "speed", "type": "boolean", "currentValue": False}]))
            turn.update(frame("current_mode_update", currentModeId="ask"))
            return {}
        if method == "session/set_config_option":
            assert turn.phase == "configure"
            turn.update(frame("available_commands_update", availableCommands=[]))
            return {"configOptions": [{"category": "speed", "id": "speed", "type": "boolean", "currentValue": True}]}
        assert method == "session/prompt"
        for sid in (None, "", "wrong", "s"):
            event = turn.update(frame("agent_message_chunk", sid, content={"type": "text", "text": "now"}))
            if event:
                events.append(event)
        turn.update(frame("tool_call", toolCallId="id", title="run", rawInput=marker))
        turn.update(frame("tool_call_update", toolCallId="id", status="completed", _meta=marker))
        turn.update(frame("plan", entries=[{"content": marker}]))
        turn.update(frame("plan", entries=[{"content": "done", "_meta": marker}]))
        turn.update(frame("config_option_update", configOptions=[]))
        assert turn.update(frame("unknown", command=marker)) is None
        return {"stopReason": "end_turn"}

    turn.execute(request, cwd="/p", message="now", args={"acpSpeed": "true"}, publish=published.append)
    assert len(published[1]["acpAvailableCommands"][0]["description"]) == 256
    assert turn.update(frame("current_mode_update", currentModeId="late")) is None
    assert turn.update(frame("agent_message_chunk", content={"type": "text", "text": marker})) is None
    assert turn.config.modes == {"currentModeId": "ask"} and turn.config.options == [] and turn.commands == []
    assert turn.plan == [{"content": "done"}]
    assert turn.tools == {"id": {"toolCallId": "id", "title": "run", "status": "completed"}}
    assert [e["content"]["text"] for e in events] == ["now"]
    assert marker not in json.dumps([published, events, turn.snapshot()])
    assert turn.ignored == 21


def test_cancel_after_setter_does_not_dispatch_prompt():
    turn = AcpTurn()
    option = {"category": "speed", "id": "fast", "type": "boolean", "currentValue": False}
    calls = []

    def request(method, params):
        calls.append(method)
        if method == "initialize":
            return {}
        if method == "session/new":
            return {"sessionId": "s", "configOptions": [option]}
        assert method == "session/set_config_option"
        return {"configOptions": [dict(option, currentValue=True)]}

    with pytest.raises(AcpCancelled):
        turn.execute(request, cwd="/p", message="hi", args={"acpSpeed": "true"},
                     cancelled=lambda: "session/set_config_option" in calls)
    assert calls == ["initialize", "session/new", "session/set_config_option"]
    assert turn.phase == "terminal" and not turn.prompt_sent and turn.native_id == "s"
