"""Exercise the public arguments, actual event journal and receipt implementation."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import cli, queue_cli, rpc
from harness_mux.config import ConfigUsageError
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.tasks import Tasks
from harness_mux.transport import TransportError


class Queue:
    def __init__(self, path):
        self.tasks = Tasks(SimpleNamespace(state=path, node_id="here"))
        self.tasks.resolve = AsyncMock(side_effect=lambda thread, provider: {"id": thread, "modelProvider": "p"})
        self.tasks.connection = self.connection
        self.tasks._resume = AsyncMock()
        self.rows = []
        self.adds = 0
        self.fail = None

    @asynccontextmanager
    async def connection(self, row, *, start):
        yield None, self

    async def request(self, method, params):
        if method == "thread/queue/add":
            self.adds += 1
            row = {"id": f"q{self.adds}", "input": params["input"],
                   "clientUserMessageId": params["clientUserMessageId"]}
            self.rows.append(row)
            if self.fail == "add":
                raise TransportError("lost reply")
            return {"queuedSubmission": deepcopy(row)}
        if method == "thread/queue/list":
            if self.fail == "list":
                raise TransportError("offline")
            return {"data": deepcopy(self.rows), "nextCursor": None}
        assert method == "thread/queue/delete"
        self.rows.remove(next(r for r in self.rows if r["id"] == params["queuedSubmissionId"]))
        return {"deleted": True}

    async def run(self, action, *args, actor="jobs", thread="T"):
        parsed = cli.parser().parse_args(["--external", "--as", actor, "queue", action, "--thread", thread, *args])
        return await queue_cli.run(parsed, tasks=self.tasks, node_arg="local")

    async def publish(self, event, topic="scores", kind="result", message="private", **kw):
        return await self.run("publish", "--request-id", event, "--topic", topic, "--kind", kind,
                              "--message", message, **kw)

    async def ack(self, batch, event):
        return await self.run("ack", "--batch", batch, "--event-id", event)


@pytest.fixture
def q(tmp_path, monkeypatch):
    for k in ("HMUX_NODE", "HMUX_AGENT", "HMUX_HARNESS"):
        monkeypatch.delenv(k, raising=False)
    return Queue(tmp_path)


async def test_concurrent_events_one_wake_seal_ack_and_replay(q):
    items = await asyncio.gather(*(q.publish(str(i), kind="failure" if i == 2 else "result") for i in range(8)))
    batch = items[0]["batchId"]
    assert {r["batchId"] for r in items} == {batch}
    assert sum(r["joined"] for r in items) == 7 and q.adds == 1
    assert "private" not in str(q.rows)
    assert "queue inbox --thread T --batch " + batch in str(q.rows)
    summary, = (await q.run("batches"))["batches"]
    assert summary["pending"] == 8 and summary["failures"] == 1 and not summary["sealed"]
    assert "private" not in str(summary)
    first = await q.run("inbox", "--batch", batch)
    assert first["sealed"] and {x["eventId"] for x in first["events"]} == set(map(str, range(8)))
    next_batch = await q.publish("later")
    assert next_batch["batchId"] != batch and len(q.rows) == 2
    with pytest.raises(ConfigUsageError):
        await q.ack(batch, "later")
    for i in range(7):
        assert (await q.ack(batch, str(i)))["pending"] == 7-i
    assert len(q.rows) == 2
    assert (await q.ack(batch, "0"))["alreadyAcked"]
    assert len((await q.run("inbox", "--batch", batch))["events"]) == 1
    assert (await q.ack(batch, "7"))["wakeCleanup"] == "deleted"
    assert (await q.ack(batch, "7"))["alreadyAcked"]
    assert len(q.rows) == 1 and q.rows[0]["clientUserMessageId"] == next_batch["wakeRequestId"]
    assert (await q.publish("0"))["reusedReceipt"] and q.adds == 2
    with pytest.raises(ConfigUsageError):
        await q.publish("0", message="changed")


@pytest.mark.parametrize("case", ["edited", "metadata", "duplicate", "removed", "offline", "human"])
async def test_unverifiable_or_intervening_input_never_absorbs_events(q, case):
    first = await q.publish("a")
    if case == "edited":
        q.rows[0]["input"][0]["text"] += " changed"
    elif case == "metadata":
        q.rows[0]["responsesapiClientMetadata"] = {"x": "y"}
    elif case == "duplicate":
        q.rows.append(dict(q.rows[0], id="duplicate"))
    elif case == "removed":
        q.rows.clear()
    elif case == "offline":
        q.fail = "list"
    else:
        q.rows.append(dict(q.rows[0], id="human", clientUserMessageId="human"))
    before = deepcopy(q.rows)
    assert (await q.publish("b"))["batchId"] != first["batchId"]
    await q.ack(first["batchId"], "a")
    if case == "human":
        assert q.rows[0] == before[-1]
    else:
        assert q.rows[:-1] == before


async def test_lost_send_reply_keeps_recoverable_event_without_retry(q):
    q.fail = "add"
    result = await q.publish("a")
    assert cli.status_code(result) == 7 and result["wakeRequestId"] in result["recoveryHint"]
    assert (await q.publish("a"))["status"] == "delivery_unknown" and q.adds == 1
    q.fail = None
    assert not (await q.publish("b"))["joined"]
    assert (await q.run("inbox", "--batch", result["batchId"]))["events"][0]["eventId"] == "a"


async def test_alternating_topics_one_wake(q):
    topics = ["jobs", "lean-resources"] * 3
    rows = [await q.publish(str(i), topic=t, kind="failure" if i == 1 else "result")
            for i, t in enumerate(topics)]
    assert q.adds == 1
    batch = rows[0]["batchId"]
    inbox = await q.run("inbox", "--batch", batch)
    assert inbox["topic"] is None and inbox["topics"] == topics[:2]
    assert inbox["failures"] == 1 and [e["topic"] for e in inbox["events"]] == topics
    with pytest.raises(ConfigUsageError):
        await q.publish("0", topic="other")
    assert not (await q.publish("later", topic="jobs"))["joined"]
    for i in (1, 3, 5):
        await q.ack(batch, str(i))
    assert (await q.run("inbox", "--batch", batch))["topic"] == "jobs"


async def test_older_event_inherits_batch_topic(q, monkeypatch):
    from harness_mux import queue_batches

    save = queue_batches.atomic_json

    def old_format(path, store):
        data = deepcopy(store)
        for batch in data["batches"].values():
            for event in batch["events"]:
                event.pop("topic", None)
        save(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(queue_batches, "atomic_json", old_format)
        first = await q.publish("old", topic="jobs")
    assert (await q.publish("new", topic="resources"))["joined"]
    assert (await q.publish("old", topic="jobs"))["reusedReceipt"]
    inbox = await q.run("inbox", "--batch", first["batchId"])
    assert [e["topic"] for e in inbox["events"]] == ["jobs", "resources"]


async def test_isolation_and_ack_without_opening(q):
    first = await q.publish("a")
    assert (await q.publish("b", topic="other"))["joined"]
    assert (await q.ack(first["batchId"], "b"))["pending"] == 1
    assert not (await q.publish("c", topic="other", actor="peer"))["joined"]
    assert not (await q.publish("a", thread="T2"))["joined"]
    with pytest.raises(ConfigUsageError):
        await q.run("inbox", "--batch", first["batchId"], thread="T2")
    assert (await q.ack(first["batchId"], "a"))["wakeCleanup"] == "deleted"
    remaining, = (await q.run("batches"))["batches"]
    assert remaining["sender"] == "peer" and remaining["pending"] == 1


async def test_remote_capability_and_lost_ack(monkeypatch):
    registry = NodeRegistry(local_node_id="here", local_bus=None, shared_bus=False, nodes={"lab": NodeSpec("lab")})
    call = AsyncMock(side_effect=[{"capabilities": {}}, {"capabilities": rpc.ping_capabilities()},
                                 TransportError("ack lost")])
    monkeypatch.setattr(rpc.SshTransport, "call", call)
    args = cli.parser().parse_args(["--node", "lab", "--as", "jobs", "queue", "publish", "--thread", "T",
                                   "--topic", "jobs", "--message", "done", "--request-id", "event"])
    with pytest.raises(ConfigUsageError):
        await queue_cli.run(args, registry=registry)
    assert call.await_count == 1
    result = await queue_cli.run(args, registry=registry)
    assert cli.status_code(result) == 7 and "--node lab queue batches" in result["recoveryHint"]
    assert call.await_args.kwargs["mutating"] and call.await_args.kwargs["sender"] == "jobs@here"


@pytest.mark.parametrize("override", [{"thread": "last"}, {"kind": "urgent"}, {"topic": ""},
                                      {"message": ""}, {"message": "x"*65537}, {"extra": 1}])
async def test_invalid_publication_never_sends(q, override):
    args = {"thread": "T", "topic": "x", "kind": "result", "message": "hello", **override}
    with pytest.raises(ConfigUsageError):
        await queue_cli.handle_rpc("queue.publish", args, tasks=q.tasks, request_id="abc")
    assert q.adds == 0


async def test_gc_keeps_open_and_unconfirmed_batches(q, tmp_path):
    from harness_mux.gc import run_gc

    async def publish_and_ack(name):
        event = await q.publish(name)
        await q.ack(event["batchId"], name)
        assert not (await q.run("inbox", "--batch", event["batchId"]))["events"]

    await publish_and_ack("handled")
    q.fail = "add"
    await publish_and_ack("unknown")
    q.fail = None
    fresh = await q.publish("open")
    await q.publish("more")
    await q.ack(fresh["batchId"], "open")

    def gc(**kw):
        return run_gc(tmp_path, tmp_path / "run", max_age_days=0, **kw)["eventReceiptsRemoved"]

    assert gc(bus_only=True) == 0
    assert gc(dry_run=True) == gc() == 1
    assert gc() == 0
    assert (await q.publish("unknown"))["status"] == "delivery_unknown"
    assert (await q.publish("open"))["reusedReceipt"]
    assert (await q.run("inbox", "--batch", fresh["batchId"]))["pending"] == 1


def test_waiters_leave_executor_capacity_for_nested_receipt_lock(q, monkeypatch):
    from harness_mux import queue_batches

    original = queue_batches.locked
    monkeypatch.setattr(queue_batches, "locked", lambda path, timeout: original(path, timeout=2))

    async def publish():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        replies = await asyncio.gather(*(q.publish(str(i)) for i in range(5)))
        assert all(r["accepted"] for r in replies)
        assert len({r["batchId"] for r in replies}) == q.adds == 1

    asyncio.run(publish())
