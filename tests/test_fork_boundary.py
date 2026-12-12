import argparse
from types import SimpleNamespace

import pytest

from harness_mux import fork_boundary as fork
from harness_mux.config import ConfigUsageError
from harness_mux.runtime import RuntimeFailure
from harness_mux.tasks import Tasks


class Native:
    def __init__(self, name, turns):
        self.name = name
        self.turns = [{"id": key, "status": "completed"} for key in turns]
        self.meta = {"id": name, "status": {"type": "idle"}, "modelProvider": name, "ephemeral": False}
        self.calls = []
        self.reply = {"thread": dict(self.meta, turns=[])}
        self.activity = False
        self.fail = None

    async def request(self, method, params):
        self.calls.append((method, params))
        if method == self.fail:
            raise OSError("lost")
        if method == "thread/fork":
            return self.reply
        assert params["threadId"] == self.name
        if method == "thread/read":
            assert params["includeTurns"] is False
            row = dict(self.meta)
            if self.activity:
                self.meta["status"] = {"type": "active"}
            return {"thread": row}
        assert method == "thread/turns/list" and params["sortDirection"] == "desc"
        i = int(params["cursor"] or 0)
        return {"data": self.turns[i:i + 1], "nextCursor": str(i + 1) if i + 1 < len(self.turns) else None}


@pytest.fixture
def pair():
    return Native("parent", ["u3", "u2", "u1"]), Native("child", ["u2", "u1"])


def execute(pair, turn="u2", **kwargs):
    return fork.fork(*pair, "parent", turn, supports=kwargs.pop("supports", lambda c, f: c is pair[1]), **kwargs)


def test_old_parser_and_replay():
    parser = argparse.ArgumentParser()
    fork.add_parser(parser)
    assert vars(parser.parse_args([])) == {}
    assert parser.parse_args(["--last-turn", "u"]).last_turn == "u"
    assert not fork.may_continue({"threadId": "child", "created": True})


async def test_cross_provider_exact_paginated_boundary(pair):
    parent, child = pair
    child.meta.update(forkedFromId="parent", parentThreadId="unrelated")
    result = await execute(pair, params={"modelProvider": "other"})
    assert fork.may_continue(result)
    assert result["lastTurnId"] == "u2"
    assert child.calls[0] == ("thread/fork", dict(threadId="parent", excludeTurns=True, lastTurnId="u2",
                                                 deferGoalContinuation=True, modelProvider="other"))
    assert [m for m, _ in child.calls] == ["thread/fork", "thread/read", "thread/turns/list"]
    assert [t["id"] for t in parent.turns] == ["u3", "u2", "u1"]
    assert all(m in ("thread/read", "thread/turns/list") for m, _ in parent.calls)


@pytest.mark.parametrize("turn", ["", " ", None, "u", "u2 ", "absent", 2])
async def test_not_exact(pair, turn):
    with pytest.raises((ConfigUsageError, RuntimeFailure)):
        await execute(pair, turn)
    assert not pair[1].calls


@pytest.mark.parametrize("options", [
    {"harness": "pi"}, {"source_node": "a", "target_node": "b"},
    {"params": {"path": None}}, {"params": {"beforeTurnId": "x"}},
    {"params": {"deferGoalContinuation": False}}, {"params": {"excludeTurns": False}},
    {"params": {"threadId": "wrong"}}, {"params": {"ephemeral": True}},
    {"supports": lambda c, field: field == "lastTurnId"}, {"supports": lambda c, field: 1},
])
async def test_static_rejections(pair, options):
    with pytest.raises(ConfigUsageError):
        await execute(pair, **options)
    assert not any(c.calls for c in pair)


@pytest.mark.parametrize("fault", ["active", "late", "inProgress", "unknown", "empty", "wrong", "ephemeral"])
async def test_source_must_be_stationary(pair, fault):
    parent, child = pair
    if fault == "active":
        parent.meta["status"]["type"] = "active"
    elif fault == "late":
        parent.activity = True
    elif fault == "wrong":
        parent.meta["id"] = "sibling"
    elif fault == "empty":
        parent.turns.clear()
    elif fault == "ephemeral":
        parent.meta["ephemeral"] = True
    else:
        parent.turns[1]["status"] = fault
    with pytest.raises((ConfigUsageError, RuntimeFailure)):
        await execute(pair)
    assert not child.calls


@pytest.mark.parametrize("fault", ["later", "active", "empty", "source", "origin", "read", "lost", "noId"])
async def test_uncertain_receipt_survives_replay(pair, fault, tmp_path):
    _, child = pair
    child.reply["thread"]["forkedFromId"] = "parent"
    if fault == "later":
        child.turns.insert(0, {"id": "u3", "status": "completed"})
    elif fault == "active":
        child.meta["status"]["type"] = "active"
    elif fault == "empty":
        child.turns.clear()
    elif fault == "source":
        child.reply["thread"]["id"] = "parent"
    elif fault == "origin":
        child.meta["forkedFromId"] = "sibling"
    elif fault == "noId":
        child.reply = {}
    else:
        child.fail = "thread/read" if fault == "read" else "thread/fork"
    tasks = Tasks(SimpleNamespace(state=tmp_path))
    for index in range(2):
        result = await tasks.mutate("F", {"lastTurnId": "u2"}, lambda: execute(pair))
        assert not fork.may_continue(result) and result["blocked"]
        assert result["boundaryVerified"] is False and result["sourceThreadId"] == "parent"
        assert bool(result.get("reusedReceipt")) == bool(index)
        if fault in ("lost", "noId"):
            assert result["status"] == "delivery_unknown" and result["retryable"] is False
        else:
            assert result["childId"] == child.reply["thread"]["id"]
    assert [m for m, _ in child.calls].count("thread/fork") == 1


async def test_detect_changed_head(pair):
    parent, _ = pair
    request = parent.request

    async def moving(method, params):
        if params.get("limit") == 1:
            parent.turns[0]["id"] = "new"
        return await request(method, params)

    parent.request = moving
    with pytest.raises(RuntimeFailure, match="changed"):
        await execute(pair)
    assert not pair[1].calls


@pytest.mark.parametrize("created,read,valid", [
    ("parent", None, True), (None, "parent", True), ("parent", "parent", True),
    (None, None, False), ("parent", "sibling", False), ("sibling", "parent", False),
])
async def test_child_requires_unambiguous_source(pair, created, read, valid):
    child = pair[1]
    child.reply["thread"]["forkedFromId"] = created
    child.meta["forkedFromId"] = read
    result = await execute(pair)
    assert fork.may_continue(result) is valid
    if not valid:
        assert result["blocked"] and result["childId"] == "child"
        assert result["reason"] == ("missingSource" if created is read is None else "wrongSource")


@pytest.mark.parametrize("target,confirmed", [
    ("01a268cb", True), ("01a268cc", False),
    ("01a268cb-be0b-7ba0-b9bf-e89e66a36dec", True),
    ("01a268cb-be0b-7ba0-b9bf-e89e66a36ded", False),
])
def test_remote_result_binds_resolved_source(target, confirmed):
    reply = dict(requestId="F", sourceThreadId="01a268cb-be0b-7ba0-b9bf-e89e66a36dec",
                 lastTurnId="U", childId="C", threadId="C", created=True,
                 status="completed", boundaryVerified=True, blocked=False)
    result = fork.remote_result(reply, "F", "U", expected_source_id=target, first_turn_requested=False)
    assert result["boundaryVerified"] is confirmed
    if not confirmed:
        assert result["status"] == "delivery_unknown" and result["retryable"] is False


@pytest.mark.parametrize("status", ["incomplete", "delivery_unknown"])
def test_remote_blocked_fork_never_authorizes_retry(status):
    reply = dict(requestId="F", sourceThreadId="T", lastTurnId="U", status=status,
                 blocked=True, retryable=True, reason="lost")
    result = fork.remote_result(reply, "F", "U", expected_source_id="T", first_turn_requested=True)
    assert result == dict(reply, retryable=False)
