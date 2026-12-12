import argparse
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import codex_queue as queue
from harness_mux.config import ConfigUsageError
from harness_mux.runtime import RuntimeFailure
from harness_mux.tasks import Tasks
from harness_mux.transport import TransportError


PING = {"capabilities": {"codexServiceTierForTurnV1": True}}
ARGS = {"message": "hi", "mode": "start", "serviceTierForTurn": "fast"}


def test_argument_omitted_leaves_old_descriptions_unchanged():
    parser = argparse.ArgumentParser()
    parser.add_argument("--service-tier")
    before = vars(parser.parse_args([]))
    queue.add_turn_tier_argument(parser)
    assert vars(parser.parse_args([])) == before
    assert parser.parse_args(["--service-tier-for-turn", "default"]).service_tier_for_turn == "default"
    assert queue.protected_send_op("send", {"message": "hi", "serviceTier": "fast"}, None) == "send"
    assert queue.turn_start_fields(object(), {}, None) == {}
    assert queue.turn_result_fields({}, "U", None) == {}


@pytest.mark.parametrize("agent,expected", [
    ("harness_mux/0.177.3 (Linux; x86_64) hmux/0.9.1", "0.177.3"),
    ("codex_cli_rs/0.177.3", "0.177.3"),
    ("codex/0.165.0 (Linux; x86_64) client/0.177.3", "0.165.0"),
    ("proxy/0.177.3 codex/0.177.3", None),
    ("codex/0.177.3-patched", None), ("codex/0.177.3/0.1", None),
    ("codex/0.177.3\nclient", None), ("0.177.3", None), (None, None),
])
def test_version_evidence_uses_only_trusted_server_prefix(agent, expected):
    response = {"userAgent": agent, "codexHome": "/secret"}
    assert queue.server_build(response, trusted=True) == expected
    assert queue.server_build(response, trusted=False) is None


@pytest.mark.parametrize("field,value", [
    ("mode", "steer"), ("mode", "followup"), ("mode", "queue"),
    ("command", "resume"), ("command", "fork"), ("command", "create"),
    ("message", None), ("message", " "), ("service_tier_for_turn", " "),
    ("service_tier_for_turn", 1), ("service_tier", "default"), ("service_tier", ""),
    ("harness", "claude"), ("harness", "acp"),
])
def test_validate_before_writing(field, value):
    args = {"mode": "start", "message": "hello", "service_tier_for_turn": "fast", field: value}
    with pytest.raises(ConfigUsageError):
        queue.validate_send_options(**args)


@pytest.mark.parametrize("option", ["wait", "replyTo", "model", "effort", "serviceTier", "serviceTierForTurn"])
def test_queue_exclusions(option):
    with pytest.raises(ConfigUsageError):
        queue.protected_send_op("send", {"mode": "queue", "message": "hi", option: True},
                                {"capabilities": {"codexQueueAddV1": True}})


@pytest.mark.parametrize("op", ["send", "driver.send"])
def test_wire_requires_exact_target_capability_and_separate_ops(op):
    assert queue.protected_send_op(op, ARGS, PING) == "v1." + op
    for ping in ({}, {"capabilities": {"codexServiceTier": True}},
                 {"capabilities": {"codexServiceTierForTurnV1": 1}}):
        with pytest.raises(ConfigUsageError):
            queue.protected_send_op(op, ARGS, ping)
    with pytest.raises(ConfigUsageError):
        queue.protected_send_op(op, {**ARGS, "harness": "pi"}, PING)
    with pytest.raises(ConfigUsageError):
        queue.protected_send_op(op, {**ARGS, "serviceTier": "fast"}, PING)
    queued = {"mode": "queue", "message": "hi"}
    with pytest.raises(ConfigUsageError):
        queue.protected_send_op(op, queued, PING)
    assert queue.protected_send_op(op, queued, {"capabilities": {"codexQueueAddV1": True}}) == "v1." + op


@pytest.mark.parametrize("build", [None, "0.176.0", "0.177.4", "0.177.3-dev"])
def test_unknown_or_older_native_cannot_silently_ignore(build):
    c = SimpleNamespace(server_build=build, request=AsyncMock())
    with pytest.raises(ConfigUsageError):
        queue.turn_start_fields(c, {}, "fast")
    c.request.assert_not_awaited()


@pytest.mark.parametrize("current", [
    {"status": {"type": "active"}, "turns": []},
    {"status": {"type": "idle"}, "turns": [{"id": "U", "status": "inProgress"}]},
])
def test_busy_metadata_or_history_independently_blocks(current):
    with pytest.raises(RuntimeFailure):
        queue.turn_start_fields(SimpleNamespace(server_build="0.177.3"), current, "default")


@pytest.mark.parametrize("tier", ["fast", "default", "custom"])
async def test_single_start_inherits_next_time_and_replay_precedes_busy_check(tmp_path, tier):
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    current = {"id": "T", "serviceTier": "priority", "turns": []}
    c = SimpleNamespace(server_build="0.177.3", request=AsyncMock(return_value={"turn": {"id": "U"}}))

    async def start():
        params = {"threadId": "T", **queue.turn_start_fields(c, current, tier)}
        response = await c.request("turn/start", params)
        return queue.turn_result_fields(current, response["turn"]["id"], tier)

    description = {**ARGS, "serviceTierForTurn": tier}
    first = await tasks.mutate("R", description, start)
    assert first["requestedServiceTierForTurn"] == tier and "effectiveServiceTierForTurn" not in first
    c.request.assert_awaited_once_with("turn/start", {"threadId": "T", "serviceTierForTurn": tier})
    assert current == {"id": "T", "serviceTier": "priority", "turns": []}
    assert not (tmp_path / "initial").exists() and not (tmp_path / "contexts").exists()
    assert queue.turn_start_fields(c, current, None) == {}
    current["status"] = {"type": "active"}
    c.server_build = None
    assert (await tasks.mutate("R", description, start))["reusedReceipt"]
    with pytest.raises(RuntimeFailure, match="different"):
        await tasks.mutate("R", {**description, "serviceTierForTurn": "x"}, start)
    c.request.assert_awaited_once()


def test_merged_into_existing_turn_is_unconfirmed():
    fields = queue.turn_result_fields({"turns": [{"id": "old"}]}, "old", "fast")
    assert fields["status"] == "delivery_unknown" and not fields["retryable"]
    assert "effectiveServiceTierForTurn" not in fields
    with pytest.raises(TransportError):
        queue.turn_result_fields({}, None, "fast")
