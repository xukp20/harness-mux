"""Negotiated ACP configuration, legacy constraints and argument boundary."""
import argparse
import json

import pytest

from harness_mux.config import ConfigUsageError
from harness_mux.drivers.acp_options import OptionFailure, OptionState, parse_config_options
from harness_mux.drivers.acp_v1 import AcpTurn, add_parser, fingerprint_fields, handle_rpc, remote_op, run
from harness_mux.drivers.detached import validate_detached_effort
from harness_mux.runtime import RuntimeFailure


def select(category, current, *values, ident=None):
    return {"category": category, "type": "select", "currentValue": current, "id": ident or f"{category}-id",
            "options": [{"value": value, "name": value.upper()} for value in values]}


MODEL = select("model", "old", "old", "new")
MODE = select("mode", "ask", "ask", "edit")
EFFORT = select("thought_level", "low", "low", "turbo")
SPEED = {"category": "speed", "type": "boolean", "currentValue": True, "id": "fast"}


def test_model_changes_options_in_wire_order_and_uses_real_ids():
    turn = AcpTurn(clock=lambda: 7)
    rows = [MODEL, MODE, SPEED]
    setters = []

    def request(method, params):
        nonlocal rows
        if method == "initialize":
            return {"protocolVersion": 1}
        if method == "session/new":
            return {"sessionId": "s", "configOptions": rows}
        if method == "session/prompt":
            assert len(setters) == 4
            return {}
        assert method == "session/set_config_option"
        setters.append(params)
        if params["configId"] == MODEL["id"]:
            turn.update({"sessionId": "s", "update": {"sessionUpdate": "config_option_update", "configOptions": []}})
            rows = [*rows, EFFORT]
        rows = [{**o, "currentValue": params["value"]} if o["id"] == params["configId"] else o for o in rows]
        return {"configOptions": rows}

    turn.execute(request, cwd="/p", message="hi", args={
        "acpSpeed": "false", "effort": "turbo", "model": "new", "acpMode": "edit", "mode": "followup"})
    assert setters == [
        {"sessionId": "s", "configId": "model-id", "value": "new"},
        {"sessionId": "s", "configId": "mode-id", "value": "edit"},
        {"sessionId": "s", "configId": "thought_level-id", "value": "turbo"},
        {"sessionId": "s", "configId": "fast", "type": "boolean", "value": False},
    ]
    snap = turn.snapshot()
    assert snap["acpConfigSource"] == "session/set_config_option" and snap["acpConfigObservedAt"] == 7
    assert [o["id"] for o in snap["acpConfigOptions"]] == ["model-id", "mode-id", "fast", "thought_level-id"]
    assert next(o for o in snap["acpConfigOptions"] if o["id"] == "fast")["currentValue"] is False


def test_effort_disappears_no_prompt_no_rollback():
    turn = AcpTurn(native_id="s", consumed=True)
    calls = []

    def request(method, params):
        calls.append(method)
        if method == "initialize":
            return {"agentCapabilities": {"sessionCapabilities": {"resume": {}}}}
        if method == "session/resume":
            return {"configOptions": [MODEL, EFFORT]}
        return {"configOptions": [dict(MODEL, currentValue="new")]}

    with pytest.raises(OptionFailure) as raised:
        turn.execute(request, cwd="/p", message="hi", args={"model": "new", "effort": "turbo"})
    assert raised.value.details == {"applied": {"model": "new"}, "failedOption": "thought_level",
                                    "availableValues": {}, "promptSent": False}
    assert calls == ["initialize", "session/resume", "session/set_config_option"]
    assert turn.snapshot()["acpConfigFailure"] == raised.value.details
    assert turn.failed_phase == "configure" and turn.native_id == "s" and not turn.prompt_sent


def test_group_order_and_value_matching():
    grouped = dict(MODEL, options=[
        {"group": "g", "name": "Group", "options": [{"value": "new", "name": "Translated", "_meta": "secret"}]},
        {"group": "g2", "options": [{"value": "old"}]},
    ])
    other = select("model", "x", "x", ident="other")
    state = OptionState()
    state.observe({"configOptions": [grouped, other]}, "session/load")
    assert "secret" not in json.dumps(state.snapshot())
    assert [o["group"] for o in state.options[0]["options"]] == ["g", "g2"]
    with pytest.raises(OptionFailure) as raised:
        state.configure("s", {"model": "Translated"}, lambda *_: pytest.fail())
    assert raised.value.details["availableValues"] == {"model-id": ["new", "old"], "other": ["x"]}
    assert state.configure("s", {"model": "old"}, lambda *_: pytest.fail()) == {}
    assert state.configure("s", {"model": "new"}, lambda _, p: {
        "configOptions": [dict(grouped, currentValue=p["value"])]}) == {"model": "new"}


@pytest.mark.parametrize("rows", [
    [dict(MODEL, category=None)], [dict(MODEL, type="slider")], [],
    [MODEL, dict(MODEL, id="other")], [MODEL, dict(MODE, id=MODEL["id"])],
])
def test_no_guessing_or_downgrading(rows):
    state = OptionState(legacy_set_model=True)
    state.observe({"configOptions": rows}, "session/new")
    assert state.configure("s", {}, lambda *_: pytest.fail()) == {}
    with pytest.raises(OptionFailure):
        state.configure("s", {"model": "new"}, lambda *_: pytest.fail())


@pytest.mark.parametrize("raw", ["yes", "0", "False"])
def test_boolean_requires_literal(raw):
    state = OptionState()
    state.observe({"configOptions": [SPEED]}, "session/new")
    with pytest.raises(OptionFailure):
        state.configure("s", {"acpSpeed": raw}, lambda *_: pytest.fail())


def test_select_false_is_a_string_and_notification_can_supply_complete_list():
    state = OptionState()
    speed = select("speed", "true", "true", "false")
    state.observe({"configOptions": [speed]}, "session/new")

    def request(method, params):
        assert params == {"sessionId": "s", "configId": "speed-id", "value": "false"}
        state.observe({"configOptions": [dict(speed, currentValue="false")]}, "config_option_update")
        return {}

    state.configure("s", {"acpSpeed": "false"}, request)
    assert state.source == "config_option_update"


@pytest.mark.parametrize("reply", [{}, {"error": {"code": -32601}}, {"configOptions": []},
                                   {"configOptions": [MODEL]}, {"configOptions": "bad"}])
def test_unconfirmed_or_failed_modern_setter_never_retries(reply):
    calls = []
    state = OptionState(legacy_set_model=True)
    state.observe({"configOptions": [MODEL]}, "session/new")
    with pytest.raises(OptionFailure):
        state.configure("s", {"model": "new"}, lambda op, params: calls.append(op) or reply)
    assert calls == ["session/set_config_option"]


def test_final_revalidation_rejects_later_reset():
    state = OptionState()
    state.observe({"configOptions": [MODEL, MODE]}, "session/new")
    with pytest.raises(OptionFailure) as raised:
        state.configure("s", {"model": "old", "acpMode": "edit"}, lambda *_: {
            "configOptions": [dict(MODEL, currentValue="new"), dict(MODE, currentValue="edit")]})
    assert raised.value.details["failedOption"] == "model" and raised.value.details["applied"] == {"mode": "edit"}


def test_legacy_setters_require_evidence():
    with pytest.raises(OptionFailure):
        OptionState().configure("s", {"model": "new"}, lambda *_: pytest.fail())
    with pytest.raises(OptionFailure):
        OptionState().configure("s", {"acpMode": "ask"}, lambda *_: pytest.fail())
    state = OptionState(legacy_set_model=True)
    state.observe({"modes": {"availableModes": [{"modeId": "ask"}]}}, "session/new")
    calls = []
    state.configure("s", {"model": "new", "acpMode": "ask"}, lambda op, p: calls.append((op, p)) or {})
    assert calls == [("session/set_model", {"sessionId": "s", "modelId": "new"}),
                     ("session/set_mode", {"sessionId": "s", "modeId": "ask"})]
    with pytest.raises(RuntimeFailure):
        parse_config_options(None)


def test_cli_rpc_and_legacy_fingerprint():
    parser = argparse.ArgumentParser()
    parser.add_argument("--effort")
    parser.set_defaults(command="send")
    add_parser(parser)
    original = parser.parse_args([])
    assert vars(original) == {"command": "send", "effort": None}
    assert run(original, harness="acp", message="hi") == {}
    assert remote_op("driver.send", {"model": "old"}, {}) == "driver.send"
    assert handle_rpc("driver.send", {"model": "old"}, harness="acp") == {}
    args = parser.parse_args("--acp-mode edit --acp-speed false --effort turbo --mcp-profile docs".split())
    fields = run(args, harness="acp", message="hi")
    assert fields == {"acpMode": "edit", "acpSpeed": "false", "mcpProfile": "docs"}
    payload = {**fields, "effort": args.effort, "message": "hi"}
    caps = {"acpConfigOptionsV1": True, "acpMcpProfileV1": True}
    op = remote_op("driver.send", payload, caps)
    assert op == "v1.driver.send"
    assert handle_rpc(op, payload, harness="acp") == {"acp_mode": "edit", "acp_speed": "false", "mcp_profile": "docs"}
    for invalid in (False, None, 1, "true"):
        with pytest.raises(ConfigUsageError):
            remote_op("driver.send", payload, {**caps, "acpConfigOptionsV1": invalid})
    with pytest.raises(ConfigUsageError):
        handle_rpc("driver.send", payload, harness="acp")
    with pytest.raises(ConfigUsageError):
        handle_rpc(op, payload, harness="pi")
    with pytest.raises(ConfigUsageError):
        run(args, harness="codex", message="hi")
    with pytest.raises(ConfigUsageError):
        validate_detached_effort("pi", "turbo")
    with pytest.raises(ConfigUsageError):
        handle_rpc("v1.driver.send", {"effort": "  "}, harness="acp")


def test_fingerprint_omits_absent_fields_and_defaults():
    assert fingerprint_fields({"model": "existing", "effort": None, "acpMode": None,
                               "acpConfigOptions": [MODEL], "permissionPolicy": "deny"}) == {}
    explicit = {"acpMode": "edit", "effort": "turbo", "acpSpeed": "false", "mcpProfile": "docs"}
    assert fingerprint_fields({**explicit, "mode": "followup", "mcpServers": []}) == explicit


def test_late_mode_update_resets_target_and_blocks_prompt():
    state = OptionState()
    state.observe({"configOptions": [MODE, SPEED]}, "session/new")

    def request(method, params):
        state.observe({"configOptions": [MODE, dict(SPEED, currentValue=False)]}, "config_option_update")
        state.observe({"currentModeId": "edit"}, "current_mode_update")
        return {}

    with pytest.raises(OptionFailure) as exc:
        state.configure("s", {"acpMode": "ask", "acpSpeed": "false"}, request)
    assert exc.value.details["failedOption"] == "mode"
    assert exc.value.details["applied"] == {"speed": False}


def test_setter_transport_error_has_no_raw_details():
    def request(*_):
        raise RuntimeError("private error")

    state = OptionState()
    state.observe({"configOptions": [MODE]}, "session/new")
    with pytest.raises(OptionFailure) as exc:
        state.configure("s", {"acpMode": "edit"}, request)
    assert exc.value.details["applied"] == {} and "private" not in str(exc.value)
