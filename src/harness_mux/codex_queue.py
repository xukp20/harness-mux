"""Codex native queue and per-turn options on an already selected connection."""
from __future__ import annotations

import argparse
import hashlib
import json
import time

from . import native_features
from .config import ConfigUsageError
from .runtime import RuntimeFailure
from .transport import RpcError, TransportError


QUEUE = "thread/queue/"
COMPOUND_OPS = frozenset({"create", "fork", "resume", "driver.create", "driver.fork"})
MANAGEMENT_OPS = frozenset({"queue.update", "queue.delete", "queue.reorder"})
CAPABILITIES = {
    "queue.list": "codexQueueListV1",
    "queue.publish": "codexQueueBatchesV1",
    "queue.inbox": "codexQueueBatchesV1",
    "queue.ack": "codexQueueBatchesV1",
    "queue.batches": "codexQueueBatchesV1",
    "queue.check": "codexDeliveryCheckV1",
    "queue.add": "codexQueueAddV1",
    "queue.update": "codexQueueUpdateV1",
    "queue.delete": "codexQueueDeleteV1",
    "queue.reorder": "codexQueueReorderV1",
    "serviceTierForTurn": "codexServiceTierForTurnV1",
}


def require_capability(ping, feature):
    capabilities = ping.get("capabilities") if isinstance(ping, dict) else None
    key = CAPABILITIES[feature]
    if not isinstance(capabilities, dict) or capabilities.get(key) is not True:
        raise ConfigUsageError(f"Target node does not advertise {key}")


class QueueUsageError(ConfigUsageError, RuntimeFailure):
    """Retain the historical RuntimeFailure contract while reporting CLI usage errors."""


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def add_turn_tier_argument(send_parser):
    send_parser.add_argument("--service-tier-for-turn", default=argparse.SUPPRESS,
                             help="Override tier only for Codex send --mode start (default for standard speed)")


def validate_send_options(*, mode, message, service_tier_for_turn=None, service_tier=None,
                          harness="codex", command="send", wait=False, reply_to=None,
                          model=None, effort=None):
    """Static checks shared by CLI, native and driver RPC, before receipt replay."""
    if mode == "queue":
        if harness != "codex" or not nonempty(message):
            raise ConfigUsageError("Native queue requires a Codex message")
        if wait or reply_to is not None:
            raise QueueUsageError("Native queue has no turn ID yet; wait/read the resulting turn separately")
        if any(x is not None for x in (model, effort, service_tier, service_tier_for_turn)):
            raise QueueUsageError("Native queue cannot change model, effort or service tier")
    if service_tier_for_turn is None:
        return
    if command not in ("send", "driver.send") or harness != "codex" or mode != "start":
        raise ConfigUsageError("--service-tier-for-turn requires Codex send --mode start")
    if service_tier is not None:
        raise ConfigUsageError("--service-tier-for-turn conflicts with --service-tier")
    if not nonempty(service_tier_for_turn) or not nonempty(message):
        raise ConfigUsageError("Single-turn tier and message must be non-empty strings")


def send_feature(op, args):
    """Validate the logical RPC before selecting a guarded wire operation."""
    if op not in ("send", "driver.send") and op not in COMPOUND_OPS:
        raise ConfigUsageError("Expected send or driver.send")
    tier = args.get("serviceTierForTurn")
    mode = args.get("mode", "followup")
    validate_send_options(command=op, harness=args.get("harness", "codex"), mode=mode,
                          message=args.get("message"), service_tier_for_turn=tier,
                          service_tier=args.get("serviceTier"), wait=args.get("wait"),
                          reply_to=args.get("replyTo"), model=args.get("model"), effort=args.get("effort"))
    if mode == "queue":
        return "queue.add"
    if tier is not None:
        return "serviceTierForTurn"
    return None


def require_turn_support(c):
    if not native_features.supports_turn_service_tier(getattr(c, "server_user_agent", None)):
        raise ConfigUsageError("Unverified Codex build for serviceTierForTurn")


def turn_start_fields(c, current, tier):
    """Call inside the receipt lock, after static checks and before anchoring."""
    if tier is None:
        return {}
    require_turn_support(c)
    if not nonempty(tier):
        raise ConfigUsageError("Invalid single-turn service tier")
    status = current.get("status")
    if (isinstance(status, dict) and status.get("type") == "active") or any(
        turn.get("status") == "inProgress" for turn in current.get("turns", [])
    ):
        raise RuntimeFailure("A single-turn service tier requires an idle thread")
    return {"serviceTierForTurn": tier}


def turn_result_fields(current, turn_id, tier):
    if tier is None:
        return {}
    fields = {"requestedServiceTierForTurn": tier}
    if not nonempty(turn_id):
        raise TransportError("Missing turn ID after turn/start")
    if any(t.get("id") == turn_id for t in current.get("turns", [])):
        fields.update(status="delivery_unknown", retryable=False,
                      warning="Existing turn returned. Single-turn tier unconfirmed. Check delivery.")
    return fields


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def input_digest(inputs):
    # Codex serializes a missing text_elements vector as [] on readback.
    if not isinstance(inputs, list) or not inputs:
        raise TransportError("Invalid native input")
    normalized = []
    for item in inputs:
        if not isinstance(item, dict) or not nonempty(item.get("type")):
            raise TransportError("Invalid native input item")
        if item["type"] == "text":
            if not isinstance(item.get("text"), str):
                raise TransportError("Invalid native text")
            item = {"text_elements": [], **item}
        normalized.append(item)
    try:
        return _digest(normalized)
    except (TypeError, ValueError) as error:
        raise TransportError("Invalid native input encoding") from error


def _identity(row):
    if not isinstance(row, dict) or not nonempty(row.get("id")) or not nonempty(row.get("clientUserMessageId")):
        raise TransportError("Malformed queued submission")
    return row["id"], row["clientUserMessageId"], input_digest(row.get("input"))


def revision(rows):
    identities = [_identity(row) for row in rows]
    if len({entry[0] for entry in identities}) != len(rows):
        raise TransportError("Duplicate queued submission ID")
    return _digest(identities)


def _change_count(c, thread_id):
    # Rpc has a shared asyncio.Queue with no public peek. Never consume other events.
    pending = getattr(getattr(c, "notifications", None), "_queue", ())
    return sum(1 for event in pending if event.get("method") == QUEUE + "changed"
               and isinstance(event.get("params"), dict) and event["params"].get("threadId") == thread_id)


def _delivery_turn(turn):
    """Keep the evidence reconcile needs, never a whole thread's tool outputs."""
    if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
        raise TransportError("Malformed delivery turn")
    if turn.get("itemsView", "full") != "full":
        raise TransportError("Incomplete delivery turn")
    evidence = {k: turn[k] for k in ("id", "status", "threadId", "provider") if k in turn}
    items = []
    for item in turn["items"]:
        if not isinstance(item, dict):
            raise TransportError("Malformed delivery item")
        if item.get("type") == "userMessage" or "threadId" in item or "provider" in item:
            items.append({k: item[k] for k in ("type", "clientId", "threadId", "provider") if k in item})
    return {**evidence, "items": items}


async def pages(c, thread_id, *, history=False, cursor=None, limit=None, max_pages=50):
    """Bounded snapshot. A partial UI page must never be used as a write revision."""
    method = "thread/turns/list" if history else QUEUE + "list"
    if limit is not None and (type(limit) is not int or not 0 < limit <= 2**32 - 1):
        raise ConfigUsageError("Expected a positive page limit")
    remaining = limit
    seen = set()
    result = []
    changes = _change_count(c, thread_id)
    for _ in range(max_pages):
        params = {"threadId": thread_id, "limit": min(remaining or 100, 100)}
        if history:
            params["itemsView"] = "full"
        if cursor is not None:
            if not nonempty(cursor) or cursor in seen:
                raise TransportError("Invalid or repeated native cursor")
            seen.add(cursor)
            params["cursor"] = cursor
        # A read-only connection may carry the 1s endpoint probe timeout.
        # Use the normal RPC budget for each full page of delivery evidence.
        page = await c.request(method, params, timeout=15) if history else await c.request(method, params)
        if not isinstance(page, dict) or "nextCursor" not in page or not isinstance(page.get("data"), list):
            raise TransportError("Incomplete native page")
        data, next_cursor = page["data"], page["nextCursor"]
        if len(data) > params["limit"] or (next_cursor is not None and (
            not data or not nonempty(next_cursor) or next_cursor in seen
        )):
            raise TransportError("Inconsistent native pagination")
        if changes != _change_count(c, thread_id):
            raise TransportError("Queue changed during pagination")
        if history:
            data = [_delivery_turn(turn) for turn in data]
            del page
        result.append({"cursor": cursor, "data": data, "nextCursor": next_cursor})
        if remaining is not None:
            remaining -= len(data)
        if next_cursor is None or remaining == 0:
            return result
        cursor = next_cursor
    raise TransportError("Native pagination budget exhausted")


def _rows(snapshot):
    return [row for page in snapshot for row in page["data"]]


async def list_queue(c, thread_id, *, cursor=None, limit=None):
    snapshot = await pages(c, thread_id, cursor=cursor, limit=limit)
    rows = _rows(snapshot)
    digest = revision(rows)
    next_cursor = snapshot[-1]["nextCursor"]
    result = {"data": [], "nextCursor": next_cursor, "partial": cursor is not None or next_cursor is not None}
    if not result["partial"]:
        result["revision"] = digest
    for i, row in enumerate(rows, 1):
        text = " ".join(item["text"] for item in row["input"] if item["type"] == "text")
        preview = "".join(ch if ch.isprintable() else " " for ch in text[:120])
        plain = {"type": "text", "text": preview}
        exact = row["input"] in ([plain], [{**plain, "text_elements": []}])
        result["data"].append({"position": i, "queuedSubmissionId": row["id"],
                               "clientUserMessageId": row["clientUserMessageId"], "preview": preview,
                               "previewIsFullInput": exact})
    return result


def _missing_legacy_add(c, error):
    agent = getattr(c, "server_user_agent", None)
    code = error.error.get("code")
    return (native_features.parse_codex_server_version(agent) is not None
            and not native_features.supports_turn_service_tier(agent)
            and error.method == QUEUE + "add" and type(code) is int and code == -32601
            and error.error.get("message") in ("Method not found", "Method not found: thread/queue/add")
            and error.error.get("data") is None)


async def add(c, row, message, send_id, *, legacy=None):
    """One native submission. Only an explicit undispatched method may use the old CLI."""
    from .tasks import text_input

    validate_send_options(mode="queue", message=message)
    if not nonempty(send_id):
        raise ConfigUsageError("Queue requires a send ID")
    params = {"threadId": row["id"], "clientUserMessageId": send_id, "input": text_input(message)}
    base = {"threadId": row["id"], "provider": row["modelProvider"], "requestId": send_id,
            "delivery": "queue", "turnId": None, "accepted": True}
    try:
        response = await c.request(QUEUE + "add", params)
    except RpcError as error:
        if legacy is None or not _missing_legacy_add(c, error):
            raise
        receipt = await legacy()
        if not isinstance(receipt, dict) or receipt.get("accepted") is not True:
            raise TransportError("Invalid legacy queue receipt")
        return {**base, "transport": "legacy-cli", "correlation": "unavailable",
                "warning": "Legacy CLI exposes text in argv and has command-line length limits."}
    submission = response.get("queuedSubmission") if isinstance(response, dict) else None
    qid, client_id, digest = _identity(submission)
    if client_id != send_id or digest != input_digest(params["input"]):
        raise TransportError("Unverified native queue acknowledgement")
    return {**base, "transport": "native", "clientUserMessageId": send_id, "queuedSubmissionId": qid,
            "acceptedAt": time.time(), "evidence": "add"}


async def manage(c, thread_id, action, ids, expected, *, message=None):
    """Check all pages, issue one write, then compare the observed and desired states."""
    from .tasks import text_input

    if action not in ("update", "delete", "reorder") or not isinstance(ids, list) or not ids:
        raise ConfigUsageError("Expected queue action and submission IDs")
    if not all(map(nonempty, ids)) or len(set(ids)) != len(ids) or (action != "reorder" and len(ids) != 1):
        raise ConfigUsageError("Invalid queued submission IDs")
    if (action == "update" and not nonempty(message)) or (action != "update" and message is not None):
        raise ConfigUsageError("Only queue update takes a required message")
    rows = _rows(await pages(c, thread_id))
    if revision(rows) != expected:
        raise RuntimeFailure("Queue revision conflict. List the queue again.")
    indexed = {item["id"]: item for item in rows}
    params = {"threadId": thread_id}
    result = {"action": action}
    if action == "reorder":
        if set(ids) != set(indexed):
            raise ConfigUsageError("Reorder requires a full permutation")
        params["queuedSubmissionIds"] = ids
        desired = [indexed[qid] for qid in ids]
    else:
        qid = ids[0]
        if qid not in indexed:
            raise RuntimeFailure("Queued submission no longer present")
        params["queuedSubmissionId"] = qid
        result.update(queuedSubmissionId=qid, clientUserMessageId=indexed[qid]["clientUserMessageId"])
        if action == "update":
            params["input"] = text_input(message)
            result["inputChanged"] = input_digest(indexed[qid]["input"]) != input_digest(params["input"])
            indexed[qid] = {**indexed[qid], "input": params["input"]}
        else:
            del indexed[qid]
        desired = list(indexed.values())
    desired_revision = revision(desired)
    response = await c.request(QUEUE + action, params)
    if not isinstance(response, dict):
        raise TransportError("Malformed queue write response")
    if action == "update" and _identity(response.get("queuedSubmission")) != _identity(indexed[qid]):
        raise TransportError("Unverified queue update")
    if action == "delete":
        if type(response.get("deleted")) is not bool:
            raise TransportError("Missing queue deletion result")
        result["deleted"] = response["deleted"]
        result["disposition"] = "deleted" if response["deleted"] else "notFoundOrChanged"
    if action == "reorder" and response:
        raise TransportError("Malformed reorder response")
    try:
        actual = _rows(await pages(c, thread_id))
    except RpcError as error:
        raise TransportError("Queue write acknowledged but readback unavailable") from error
    result["revision"] = revision(actual)
    result["verified"] = result["revision"] == desired_revision and result.get("deleted", True)
    if not result["verified"]:
        result.update(status="failed", conflict=True, queuedSubmissionIds=[item["id"] for item in actual])
    return result
