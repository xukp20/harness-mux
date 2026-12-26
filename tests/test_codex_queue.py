import argparse
import asyncio
from contextlib import asynccontextmanager
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import codex_queue as queue, queue_cli, rpc
from harness_mux.config import ConfigUsageError
from harness_mux.nodes import NodeRegistry, NodeSpec
from harness_mux.runtime import RuntimeFailure
from harness_mux.tasks import Tasks, text_input
from harness_mux.transport import RpcError, TransportError


ROW = {"id": "T", "modelProvider": "p"}


def submission(qid="Q", client="R", message="hello"):
    return {"id": qid, "clientUserMessageId": client, "input": text_input(message),
            "responsesapiClientMetadata": {"private": "SECRET"}}


class Native:
    server_user_agent = "codex/0.177.3"

    def __init__(self):
        self.rows = [submission(), submission("B", "S", "second")]
        self.calls = []
        self.notifications = asyncio.Queue()

    async def request(self, method, params):
        self.calls.append((method, params))
        assert params["threadId"] == "T"
        if method == "thread/queue/list":
            offset = 1 if params.get("cursor") == "opaque#2" else 0
            return {"data": copy.deepcopy(self.rows[offset:offset+1]),
                    "nextCursor": "opaque#2" if not offset and len(self.rows) > 1 else None}
        if method == "thread/queue/update":
            assert params["queuedSubmissionId"] == "Q"
            self.rows[0]["input"] = params["input"]
            return {"queuedSubmission": self.rows[0]}
        if method == "thread/queue/delete":
            self.rows.pop(0)
            return {"deleted": True}
        if method == "thread/queue/reorder":
            assert params["queuedSubmissionIds"] == ["B", "Q"]
            self.rows.reverse()
            return {}
        pytest.fail(f"Unexpected call, including on cold threads: {method}")


def fake_tasks(tmp_path, c):
    tasks = Tasks(SimpleNamespace(state=tmp_path, node_id="actual"))
    tasks.resolve = AsyncMock(return_value=ROW)

    @asynccontextmanager
    async def connection(row, *, start):
        assert not start
        yield None, c

    tasks.connection = connection
    return tasks


def parse(*argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--node")
    parser.add_argument("--external", action="store_true")
    parser.add_argument("--as", dest="as_agent")
    queue_cli.add_parser(parser.add_subparsers(dest="command"))
    return parser.parse_args(argv)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in ("HMUX_NODE", "HMUX_AGENT", "CPR_NODE", "CPR_AGENT"):
        monkeypatch.delenv(name, raising=False)


async def test_all_pages_and_partial_previews():
    c = Native()
    c.rows[0]["input"] = text_input("a\x1b" + "中"*150)
    first = await queue.list_queue(c, "T", limit=1)
    assert first["nextCursor"] == "opaque#2" and "revision" not in first
    assert first["data"][0]["preview"] == "a " + "中"*118
    last = await queue.list_queue(c, "T", cursor=first["nextCursor"])
    assert "revision" not in last and last["data"][0]["position"] == 1
    all_rows = await queue.list_queue(c, "T")
    assert [row["queuedSubmissionId"] for row in all_rows["data"]] == ["Q", "B"]
    assert "SECRET" not in str(all_rows)
    assert all_rows["revision"] == queue.revision(c.rows)
    assert c.calls[-1][1]["cursor"] == "opaque#2"


@pytest.mark.parametrize(("inputs", "exact"), [
    (text_input("hello"), True),
    ([{"type": "text", "text": "hello", "text_elements": []}], True),
    (text_input("hello\nworld"), False),
    (text_input("x" * 121), False),
    (text_input("hello") + text_input("world"), False),
    (text_input("hello") + [{"type": "image", "url": "private"}], False),
    ([{"type": "text", "text": "hello", "text_elements": [{"token": 1}]}], False),
])
async def test_preview_can_only_certify_complete_plain_text(inputs, exact):
    c = Native()
    c.rows = [{**submission(), "input": inputs}]
    row, = (await queue.list_queue(c, "T"))["data"]
    assert row["previewIsFullInput"] is exact
    assert "private" not in str(row)
    assert len(c.calls) == 1


@pytest.mark.parametrize("change", ["order", "client", "text", "delete"])
async def test_revision_conflict_never_writes(change):
    c = Native()
    before = queue.revision(c.rows)
    c.rows[0]["responsesapiClientMetadata"].clear()
    assert before == queue.revision(c.rows)
    if change == "order":
        c.rows.reverse()
    elif change == "delete":
        c.rows.pop()
    elif change == "client":
        c.rows[0]["clientUserMessageId"] = "other"
    else:
        c.rows[0]["input"] = text_input("edited")
    with pytest.raises(RuntimeFailure, match="revision conflict"):
        await queue.manage(c, "T", "delete", ["Q"], before)
    assert all(method.endswith("/list") for method, _ in c.calls)


@pytest.mark.parametrize("pages", [
    [{}], [{"data": []}], [{"data": [], "nextCursor": "more"}],
    [{"data": [submission()], "nextCursor": "A"}]*2,
    [{"data": [submission(), submission()], "nextCursor": None}],
    [{"data": [{"id": "Q"}], "nextCursor": None}],
])
async def test_bad_pages_block_writes(pages):
    c = SimpleNamespace(request=AsyncMock(side_effect=pages))
    with pytest.raises(TransportError):
        await queue.manage(c, "T", "delete", ["Q"], "revision")
    assert all(call.args[0].endswith("/list") for call in c.request.await_args_list)


async def test_changed_invalidates_scan_without_consuming_events():
    c = Native()
    original = c.request

    async def request(method, params):
        c.notifications.put_nowait({"method": "thread/queue/changed", "params": {"threadId": "T"}})
        return await original(method, params)

    c.request = request
    with pytest.raises(TransportError, match="changed"):
        await queue.manage(c, "T", "delete", ["Q"], queue.revision(c.rows))
    assert c.notifications.qsize() == 1 and len(c.calls) == 1


@pytest.mark.parametrize("ids", [["Q"], ["Q", "Q"], ["B", "C"], []])
async def test_only_full_permutation(ids):
    c = Native()
    with pytest.raises(ConfigUsageError):
        await queue.manage(c, "T", "reorder", ids, queue.revision(c.rows))
    assert all(method.endswith("/list") for method, _ in c.calls)


@pytest.mark.parametrize("action", ["update", "reorder", "delete"])
async def test_local_parser_manage_readback_and_replay(tmp_path, action, monkeypatch):
    c = Native()
    tasks = fake_tasks(tmp_path, c)
    listed = await queue_cli.run(parse("queue", "list", "--thread", "T"), tasks=tasks)
    args = ["--external", "--as", "alice", "queue", action, "--thread", "T", "--request-id", "edit",
            "--if-revision", listed["revision"]]
    if action == "reorder":
        args += ["--id", "B"]
    args += ["--id", "Q"]
    if action == "update":
        args += ["--message-file", "-"]
        monkeypatch.setattr("sys.stdin.read", lambda: "new")
    first = await queue_cli.run(parse(*args), tasks=tasks)
    assert first["verified"] and first["revision"] == queue.revision(c.rows)
    if action == "update":
        text = c.rows[0]["input"][0]["text"]
        assert text == "new"
        assert first["inputChanged"] and first["clientUserMessageId"] == "R"
    if action == "delete":
        assert first["disposition"] == "deleted"
    size = len(c.calls)
    assert (await queue_cli.run(parse(*args), tasks=tasks))["reusedReceipt"]
    assert len(c.calls) == size
    args[2] = "bob"
    with pytest.raises(RuntimeFailure, match="different"):
        await queue_cli.run(parse(*args), tasks=tasks)


@pytest.mark.parametrize("action,response", [("delete", {"deleted": False}), ("reorder", {})])
async def test_concurrent_edit_post_write_conflict(action, response):
    c = Native()
    original = c.request

    async def request(method, params):
        if method.endswith(action):
            return response
        return await original(method, params)

    c.request = request
    result = await queue.manage(c, "T", action, ["Q"] if action == "delete" else ["B", "Q"], queue.revision(c.rows))
    assert result["conflict"] and not result["verified"] and result["queuedSubmissionIds"] == ["Q", "B"]
    if action == "delete":
        assert result["disposition"] == "notFoundOrChanged"


async def test_native_add_echo_and_legacy_fallback():
    legacy = AsyncMock(return_value={"accepted": True, "queuedSubmissionId": "invented"})
    item = submission()
    item["input"][0]["text_elements"] = []
    c = SimpleNamespace(request=AsyncMock(return_value={"queuedSubmission": item}))
    result = await queue.add(c, ROW, "hello", "R", legacy=legacy)
    assert result["turnId"] is None and result["queuedSubmissionId"] == "Q"
    assert result["clientUserMessageId"] == "R" and result["transport"] == "native"
    legacy.assert_not_awaited()
    c.request.assert_awaited_once_with("thread/queue/add", {
        "threadId": "T", "clientUserMessageId": "R", "input": text_input("hello")})
    c.server_user_agent = "codex/0.165.0"
    c.request.side_effect = RpcError("thread/queue/add", {"code": -32601, "message": "Method not found"})
    result = await queue.add(c, ROW, "hello", "R", legacy=legacy)
    assert result["transport"] == "legacy-cli" and result["correlation"] == "unavailable"
    assert "queuedSubmissionId" not in result and "clientUserMessageId" not in result
    legacy.assert_awaited_once()


@pytest.mark.parametrize("error", [
    RpcError("thread/queue/list", {"code": -32601, "message": "Method not found"}),
    RpcError("thread/queue/add", {"code": -32601, "message": "Experimental API disabled"}),
    RpcError("thread/queue/add", {"code": -32602, "message": "Method not found"}),
    RpcError("thread/queue/add", {"code": -32000, "message": "Queue closed"}),
    RpcError("thread/queue/add", {"code": 403, "message": "Permission denied"}),
    TransportError("lost"), TimeoutError(), asyncio.CancelledError(),
])
async def test_no_fallback_for_ambiguous_or_rejected_add(error):
    c = SimpleNamespace(server_user_agent="codex/0.165.0", request=AsyncMock(side_effect=error))
    legacy = AsyncMock()
    with pytest.raises(type(error)):
        await queue.add(c, ROW, "hello", "R", legacy=legacy)
    legacy.assert_not_awaited()
    c.request.assert_awaited_once()


@pytest.mark.parametrize("response", [None, {}, {"queuedSubmission": submission(client="other")},
                                      {"queuedSubmission": submission(message="other")}])
async def test_no_fallback_for_bad_ack(response):
    c = SimpleNamespace(server_user_agent="codex/0.165.0", request=AsyncMock(return_value=response))
    legacy = AsyncMock()
    with pytest.raises(TransportError):
        await queue.add(c, ROW, "hello", "R", legacy=legacy)
    legacy.assert_not_awaited()


@pytest.mark.parametrize("op,fields", [
    ("queue.add", {}), ("queue.start", {}), ("queue.list", {"limit": -1}),
    ("queue.list", {"limit": True}), ("queue.list", {"harness": "pi"}),
    ("queue.check", {}), ("queue.check", {"targetRequestId": " "}),
    ("queue.update", {"message": "m", "queuedSubmissionId": "Q", "ifRevision": "rev"}),
    ("queue.delete", {"queuedSubmissionId": "Q", "ifRevision": "rev"}),
    ("queue.reorder", {"queuedSubmissionIds": ["Q"], "ifRevision": "rev"}),
])
async def test_direct_rpc_validation_before_runtime(op, fields):
    with pytest.raises(ConfigUsageError):
        await queue_cli.handle_rpc(op, {"thread": "T", **fields}, external=True, request_id="R", tasks=object())


def remote(monkeypatch, capability, reply):
    registry = NodeRegistry(local_node_id="here", local_bus="same", shared_bus=True,
                            nodes={"lab": NodeSpec("lab", bus="same")})
    call = AsyncMock(side_effect=[{"capabilities": capability, "node": "there"}, reply])
    monkeypatch.setattr(rpc.SshTransport, "call", call)
    return registry, call


@pytest.mark.parametrize("value", [1, "true", None, False])
async def test_old_remote_only_ping(monkeypatch, value):
    registry, call = remote(monkeypatch, {"codexQueueListV1": value}, {})
    with pytest.raises(ConfigUsageError):
        await queue_cli.run(parse("--node", "lab", "queue", "list", "--thread", "T"), registry=registry)
    call.assert_awaited_once_with("ping", {}, timeout=10)


async def test_check_rpc_separates_request_and_preserves_route(monkeypatch):
    registry, call = remote(monkeypatch, {"codexDeliveryCheckV1": True},
                            {"threadId": "T", "routeNode": "wrong", "node": "there", "state": "queued",
                             "targetRequestId": "R"})
    args = parse("--node", "lab", "queue", "check", "--thread", "T", "--request-id", "R")
    result = await queue_cli.run(args, registry=registry)
    assert result["routeNode"] == "lab" and result["reportedNode"] == "there"
    assert call.await_args.args[1]["targetRequestId"] == "R" != call.await_args.kwargs["request_id"]
    assert call.await_args.kwargs["mutating"] is False


@pytest.mark.parametrize("reply", [{}, rpc.DeliveryUnknownError("lost", node="lab"), TransportError("broken")])
async def test_remote_write_lost_or_invalid_reply(monkeypatch, reply):
    registry, call = remote(monkeypatch, {"codexQueueUpdateV1": True}, reply)
    args = parse("--node", "lab", "--external", "--as", "alice", "queue", "update", "--thread", "T",
                 "--request-id", "E", "--id", "Q", "--if-revision", "rev", "--message", "new")
    result = await queue_cli.run(args, registry=registry)
    assert result["status"] == "delivery_unknown" and result["requestId"] == "E" and not result["retryable"]
    assert call.await_count == 2 and call.await_args.kwargs["sender"] == "alice@here"
    assert call.await_args.args[1]["message"] == "new"


@pytest.mark.parametrize("build", [None, "unknown", "codex/0.177.3", "codex/0.180.0"])
async def test_method_missing_without_older_native_build_does_not_fall_back(build):
    error = RpcError("thread/queue/add", {"code": -32601, "message": "Method not found"})
    c = SimpleNamespace(server_user_agent=build, request=AsyncMock(side_effect=error))
    legacy = AsyncMock()
    with pytest.raises(RpcError):
        await queue.add(c, ROW, "hello", "R", legacy=legacy)
    legacy.assert_not_awaited()


async def test_budget_and_readback_loss(tmp_path):
    c = Native()
    with pytest.raises(TransportError, match="budget"):
        await queue.pages(c, "T", max_pages=1)
    tasks = fake_tasks(tmp_path, c)
    original = c.request

    async def request(method, params):
        if len(c.rows) == 1:
            raise RpcError("thread/queue/list", {"message": "readback unavailable"})
        return await original(method, params)

    c.request = request
    args = {"thread": "T", "ifRevision": queue.revision(c.rows), "queuedSubmissionId": "Q"}
    result = await queue_cli.handle_rpc("queue.delete", args, tasks=tasks, request_id="D")
    assert result["status"] == "delivery_unknown" and result["requestId"] == "D"
    assert await queue_cli.handle_rpc("queue.delete", args, tasks=tasks, request_id="D") == result
    assert sum(method.endswith("/delete") for method, _ in c.calls) == 1


async def test_wrong_client_in_update_ack_stops_without_repeating():
    c = Native()
    c.request = AsyncMock(side_effect=[{"data": c.rows, "nextCursor": None},
                                       {"queuedSubmission": submission("Q", "X", "new")}])
    with pytest.raises(TransportError):
        await queue.manage(c, "T", "update", ["Q"], queue.revision(c.rows), message="new")
    assert c.request.await_count == 2


async def test_reject_all_and_external_write_without_explicit_sender(monkeypatch):
    monkeypatch.setenv("HMUX_AGENT", "implicit")
    with pytest.raises(ConfigUsageError):
        await queue_cli.run(parse("--node", "all", "queue", "list", "--thread", "T"))
    with pytest.raises(ConfigUsageError):
        await queue_cli.run(parse("--external", "queue", "delete", "--thread", "T",
                                  "--request-id", "D", "--id", "Q", "--if-revision", "rev"))


async def test_no_prefix_or_provider_substitution(tmp_path):
    tasks = fake_tasks(tmp_path, Native())
    for args in ({"thread": "other"}, {"thread": "T", "provider": "another"}):
        with pytest.raises(ConfigUsageError):
            await queue_cli.handle_rpc("queue.list", args, tasks=tasks)
