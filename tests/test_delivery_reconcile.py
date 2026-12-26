import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import codex_queue, delivery, queue_cli
from harness_mux.cli import status_code
from harness_mux.runtime import RuntimeFailure
from harness_mux.state import atomic_json, key, read_json
from harness_mux.tasks import Tasks, text_input
from harness_mux.transport import TransportError


ROW = {"id": "T", "modelProvider": "p"}
META = delivery.receipt_meta(ROW, "R", "private message")
PENDING = {"requestId": "R", "deliveryMeta": META, "state": "pending", "fingerprint": "abc"}
ACK = {**PENDING, "state": "succeeded", "result": {
    "clientUserMessageId": "R", "transport": "native", "queuedSubmissionId": "Q",
    "accepted": True, "threadId": "T", "provider": "p", "acceptedAt": 10,
}}
OBS = {"threadId": "T", "provider": "p", "targetRequestId": "R", "checkedAt": 20}
ITEM = {"id": "Q", "clientUserMessageId": "R", "input": text_input("private message")}


def page(*items, cursor=None):
    return {"data": list(items), "nextCursor": cursor}


def turn(status="inProgress", client="R", turn_id="U"):
    return {"id": turn_id, "status": status, "items": [
        {"type": "userMessage", "clientId": client, "id": "not-a-turn"}]}


def test_add_at_time_vs_current_and_edit():
    assert "private message" not in str(META)
    then = delivery.reconcile(ACK, None, [], OBS)
    assert then["state"] == "queued" and then["evidence"] == "add" and then["acceptedAt"] == 10
    now = delivery.reconcile(ACK, [page()], [], OBS)
    assert now["state"] == "unknown" and now["lastConfirmed"] == "queued" and now["checkedAt"] == 20
    changed = delivery.reconcile(ACK, [page({**ITEM, "input": text_input("edited")})], [], OBS)
    assert changed["state"] == "queued" and changed["inputChanged"] and changed["evidence"] == "list"
    deleted = delivery.reconcile(ACK, [page()], [], {**OBS, "disposition": "deleted"})
    assert deleted["disposition"] == "deleted" and deleted["state"] == "unknown"


@pytest.mark.parametrize("state", ["uncertain", "pending", "succeeded"])
@pytest.mark.parametrize("outcome,code", [("inProgress", 0), ("completed", 0), ("failed", 3), ("interrupted", 4)])
def test_instant_consumption_and_distinct_outcomes(state, outcome, code):
    receipt = ACK if state == "succeeded" else {**PENDING, "state": state}
    result = delivery.reconcile(receipt, [page()], [turn(outcome)], OBS)
    assert result["turnId"] == "U" and status_code(result) == code
    if outcome == "inProgress":
        assert result["state"] == "started" and "outcome" not in result
    else:
        assert result["state"] == "completed" and result["outcome"] == outcome


def test_trusted_binding_when_history_loses_client_id():
    receipt = {**ACK, "deliveryMeta": {**META, "mode": "start"},
               "result": {**ACK["result"], "queuedSubmissionId": None, "turnId": "U"}}
    assert delivery.reconcile(receipt, [], [], OBS)["state"] == "started"
    result = delivery.reconcile(receipt, [], [turn("failed", None)], OBS)
    assert result["state"] == "completed" and result["outcome"] == "failed"
    assert delivery.reconcile(receipt, [], [turn(turn_id="V")], OBS)["state"] == "unknown"


@pytest.mark.parametrize("receipt,pages,turns,extra", [
    (None, [page(ITEM)], [turn()], {}),
    ({"requestId": "R", "state": "succeeded"}, [page(ITEM)], [], {}),
    ({**ACK, "result": {"transport": "legacy-cli"}}, [], [turn()], {}),
    (ACK, [], [turn()], {"provider": "other"}),
    (ACK, [], [turn()], {"threadId": "other"}),
    (ACK, [], [turn()], {"targetRequestId": "other"}),
    (ACK, [], [turn()], {"fingerprint": "other"}),
    (ACK, [], [{**turn(), "threadId": "another"}], {}),
    (ACK, [], [turn("completed", None)], {}),
    (ACK, [], [{"id": "U", "status": "completed", "items": [
        {"type": "userMessage", "id": "R", "clientTurnId": "R", "content": ITEM["input"]},
        {"type": "agentMessage", "clientId": "R"}]}], {}),
    (PENDING, [], [turn("completed"), turn(turn_id="V")], {}),
    (PENDING, [], [{**turn(), "items": turn()["items"]*2}], {}),
    (PENDING, [page(ITEM)], [turn("completed")], {}),
    (PENDING, [page(ITEM, {**ITEM, "id": "other"})], [], {}),
    (ACK, [page({**ITEM, "clientUserMessageId": None})], [], {}),
    (ACK, [page({**ITEM, "id": "other"})], [], {}),
    (ACK, [page(ITEM, cursor="more")], [], {}),
    (ACK, [page(ITEM, cursor="more"), {**page(), "cursor": "wrong"}], [], {}),
    (ACK, None, [], {"reason": "offline"}),
    (ACK, [], [turn("completed")], {"partial": True}),
    (ACK, [], [turn("unexpected")], {}),
    (PENDING, [], [], {}),
])
def test_ambiguous_missing_expired_or_duplicate_never_resend(receipt, pages, turns, extra):
    inputs = (receipt, pages, turns, {**OBS, **extra})
    before = deepcopy(inputs)
    result = delivery.reconcile(*inputs)
    assert before == inputs
    assert result["state"] == "unknown" and status_code(result) == 7
    assert not result["retryable"] and result["reason"] and "private message" not in str(result)


@pytest.mark.parametrize("lost", ["before", "after", "ssh"])
async def test_real_mutation_lock_and_receipt_survive_disconnect(tmp_path, lost):
    tasks = Tasks(SimpleNamespace(state=tmp_path, node_id="node"))
    path = tmp_path / "receipts" / (key("R") + ".json")
    calls = []

    async def request(method, params):
        if lost == "before":
            raise TransportError("connection closed")
        calls.append((method, params))
        if lost == "after":
            raise TransportError("response dropped")
        return {"queuedSubmission": ITEM}

    c = SimpleNamespace(request=request)
    description = {"command": "send", "body": "private message", "thread": "T", "mode": "queue"}

    async def submit():
        return await codex_queue.add(c, ROW, "private message", "R")

    async def send():
        return await tasks.mutate("R", description, submit, receipt_meta=META)

    results = await asyncio.gather(send(), send(), return_exceptions=True)
    assert len(calls) == (0 if lost == "before" else 1)
    if lost == "ssh":
        # Ignore the first success as if the SSH response never arrived.
        assert sum(bool(x.get("reusedReceipt")) for x in results) == 1
    else:
        assert all(isinstance(x, TransportError) for x in results)
    with pytest.raises(RuntimeFailure, match="different"):
        await tasks.mutate("R", {**description, "body": "another"}, submit)
    assert len(calls) <= 1
    record = read_json(path)
    assert record["state"] == ("succeeded" if lost == "ssh" else "uncertain")
    assert record["deliveryMeta"] == META and "private message" not in str(record)
    result = delivery.reconcile(record, [page(ITEM) if calls else page()], [], OBS)
    assert result["state"] == ("queued" if calls else "unknown")
    if calls:
        assert result["queuedSubmissionId"] == "Q" and not result["inputChanged"]


async def test_check_scans_full_turns_and_preserves_receipt(tmp_path):
    tasks = Tasks(SimpleNamespace(state=tmp_path, node_id="node"))
    path = tmp_path / "receipts" / (key("R") + ".json")
    atomic_json(path, {**PENDING, "state": "uncertain"})
    before = path.read_bytes(), path.stat().st_mtime_ns
    tasks.resolve = AsyncMock(return_value=ROW)
    c = SimpleNamespace(request=AsyncMock(side_effect=[
        page(), page(turn(client=None, turn_id="recent"), cursor="more"), page(turn("completed"))]))

    @asynccontextmanager
    async def connection(row, *, start):
        assert not start
        yield None, c

    tasks.connection = connection
    args = {"thread": "T", "targetRequestId": "R"}
    result = await queue_cli.handle_rpc("queue.check", args, request_id="query", tasks=tasks)
    assert result["state"] == "completed" and result["turnId"] == "U"
    assert c.request.await_args.args == ("thread/turns/list", {
        "threadId": "T", "limit": 100, "itemsView": "full", "cursor": "more"})
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    assert list(path.parent.iterdir()) == [path]
    c.request.side_effect = TransportError("offline")
    offline = await queue_cli.handle_rpc("queue.check", args, tasks=tasks)
    assert offline["state"] == "unknown" and offline["reason"] == "evidenceUnavailable:TransportError:queue"
    timeout = TransportError("timed out")
    timeout.__cause__ = TimeoutError()
    c.request.side_effect = [page(), timeout]
    late = await queue_cli.handle_rpc("queue.check", args, tasks=tasks)
    assert late["state"] == "unknown" and late["reason"] == "evidenceUnavailable:timeout:history"
    path.unlink()
    assert (await queue_cli.handle_rpc("queue.check", args, tasks=tasks))["reason"] == "receiptMissing"
    assert not path.exists()


async def test_delivery_pages_discard_tool_output_but_require_full_items():
    source = turn()
    source["items"].append({"type": "commandExecution", "aggregatedOutput": "large body"})
    c = SimpleNamespace(request=AsyncMock(return_value=page(source)))
    history = await codex_queue.pages(c, "T", history=True)
    assert history[0]["data"][0]["items"] == [{"type": "userMessage", "clientId": "R"}]
    source["itemsView"] = "summary"
    with pytest.raises(TransportError):
        await codex_queue.pages(c, "T", history=True)


async def test_check_long_thread_preserves_duplicate_and_late_message_detection(tmp_path):
    tasks = Tasks(SimpleNamespace(state=tmp_path, node_id="node"))
    atomic_json(tmp_path / "receipts" / (key("R") + ".json"), ACK)
    tasks.resolve = AsyncMock(return_value=ROW)
    first = turn("completed", client="other")
    first["items"] += [{"type": "commandExecution", "aggregatedOutput": "large body"},
                       {"type": "userMessage", "clientId": "R"}]
    older = turn("completed", client="unrelated", turn_id="V")

    async def request(method, params, timeout=1):
        if method == "thread/queue/list":
            return page()
        assert method == "thread/turns/list" and params["itemsView"] == "full"
        if timeout <= 1:
            raise TransportError("Native RPC thread/turns/list timed out")
        return page(older) if params.get("cursor") else page(first, cursor="older")

    @asynccontextmanager
    async def connection(row, *, start):
        yield None, SimpleNamespace(request=request)

    tasks.connection = connection
    args = {"thread": "T", "targetRequestId": "R"}
    result = await queue_cli.handle_rpc("queue.check", args, tasks=tasks)
    assert result["state"] == "completed" and result["turnId"] == "U"
    older["items"][0]["clientId"] = "R"
    result = await queue_cli.handle_rpc("queue.check", args, tasks=tasks)
    assert result["state"] == "unknown" and result["reason"] == "duplicateClientId"


def test_unconfirmed_merged_turn_cannot_complete_a_new_submission_by_id_alone():
    receipt = {**ACK, "deliveryMeta": {**META, "mode": "start"},
               "result": {**ACK["result"], "status": "delivery_unknown", "turnId": "U",
                          "queuedSubmissionId": None}}
    result = delivery.reconcile(receipt, [], [turn("completed", client="old")], OBS)
    assert result["state"] == "unknown"
    assert delivery.reconcile(receipt, [], [turn("completed")], OBS)["state"] == "completed"


async def test_external_queue_digest_uses_rendered_input_once(tmp_path, monkeypatch):
    from harness_mux.attribution import Attribution

    calls = []
    render = delivery.wire_text

    def track(message, policy):
        calls.append(message)
        return render(message, policy)

    monkeypatch.setattr(delivery, "wire_text", track)
    tasks = Tasks(SimpleNamespace(state=tmp_path, node_id="here"))
    tasks.send = AsyncMock(return_value=ACK["result"])
    for default in ("minimal", "none"):
        await delivery.send_with_receipt(tasks, ROW, "private message", request_id="R", mode="queue",
                                         model=None, effort=None, service_tier=None,
                                         attribution=Attribution("alice", "here", None, default))
    assert calls == ["private message"]
    prompt = "[From alice]\n\nprivate message"
    tasks.send.assert_awaited_once()
    assert tasks.send.await_args.args[1] == prompt
    receipt = read_json(tmp_path / "receipts" / (key("R") + ".json"))
    assert receipt["deliveryMeta"]["inputDigest"] == codex_queue.input_digest(text_input(prompt))
    assert "private message" not in str(receipt)
