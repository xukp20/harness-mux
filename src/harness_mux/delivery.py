"""Send receipt creation and pure, read-only reconciliation of delivery evidence."""
from __future__ import annotations

import shlex
import uuid

from .codex_queue import input_digest, nonempty, validate_send_options
from .config import ConfigUsageError
from .transport import TransportError


def receipt_meta(row, send_id, message, *, mode="queue"):
    """Pass as deliveryMeta in the first atomic pending receipt, never as fingerprint data."""
    from .tasks import text_input

    return {"v": 1, "threadId": row["id"], "provider": row["modelProvider"], "mode": mode,
            "clientUserMessageId": send_id, "inputDigest": input_digest(text_input(message))}


def unknown_delivery(request_id, thread_id, node, *, management=False):
    command = ["hmux", "--node", node, "queue", "list" if management else "check",
               "--thread", thread_id or "<full-thread-id>"]
    if not management:
        command.extend(["--request-id", request_id])
    return {"status": "delivery_unknown", "retryable": False, "requestId": request_id,
            "threadId": thread_id, "node": node, "recoveryHint": shlex.join(command)}


async def send_with_receipt(tasks, row, message, *, request_id, mode, model, effort, service_tier,
                            service_tier_for_turn=None, consumer=None, local=False):
    """Share the write boundary without changing historical local and RPC fingerprints."""
    validate_send_options(mode=mode, message=message, service_tier_for_turn=service_tier_for_turn,
                          service_tier=service_tier, model=model, effort=effort)
    protected = mode == "queue" or service_tier_for_turn is not None
    description = {"command": "send", "thread": row["id"], "body": message, "mode": mode,
                   "model": model, "effort": effort}
    if service_tier is not None:
        description["service_tier" if local else "serviceTier"] = service_tier
    kwargs = {}
    if service_tier_for_turn is not None:
        description["service_tier_for_turn" if local else "serviceTierForTurn"] = service_tier_for_turn
        kwargs["service_tier_for_turn"] = service_tier_for_turn
    if consumer is not None:
        kwargs["consumer"] = consumer

    async def deliver():
        return await tasks.send(row, message, mode=mode, model=model, effort=effort,
                                service_tier=service_tier, message_id=request_id, **kwargs)

    if not protected:
        return await tasks.mutate(request_id, description, deliver) if request_id else await deliver()
    if request_id is None:
        request_id = str(uuid.uuid4())
    elif not nonempty(request_id):
        raise ConfigUsageError("Protected sends require a nonempty request ID")
    meta = receipt_meta(row, request_id, message, mode=mode)
    try:
        result = await tasks.mutate(request_id, description, deliver, receipt_meta=meta)
    except (TransportError, OSError):
        result = {"status": "delivery_unknown"}
    if (mode == "queue" and result.get("reusedReceipt") and "queueReceipt" in result
            and "transport" not in result):
        # Pre-v0.10 receipts came from the CLI. Annotate the replay without rewriting it.
        result.update(transport="legacy-cli", correlation="unavailable")
    if result.get("status") == "delivery_unknown":
        result.update(unknown_delivery(request_id, row["id"], tasks.runtime.node_id))
    return result


def reconcile(receipt, queue_pages, turns, observations):
    """Correlate complete, thread-scoped native pages and full turns.

    None means no list observation. An empty list is an observed empty queue.
    The caller supplies checkedAt and any collection failure in observations.
    """
    from .tasks import TERMINAL

    receipt = receipt if isinstance(receipt, dict) else {}
    result = receipt.get("result") or {}
    meta = receipt.get("deliveryMeta") or {}
    send_id = observations.get("targetRequestId", receipt.get("requestId"))
    out = {"targetRequestId": send_id, "checkedAt": observations.get("checkedAt"),
           "lastConfirmed": None}
    if observations.get("disposition") == "deleted":
        out["disposition"] = "deleted"

    def unknown(reason):
        return {**out, "state": "unknown", "status": "delivery_unknown", "retryable": False, "reason": reason}

    if not receipt:
        return unknown("receiptMissing")
    if not nonempty(send_id) or receipt.get("requestId") != send_id:
        return unknown("requestMismatch")
    if not isinstance(meta, dict) or not isinstance(result, dict):
        return unknown("invalidReceipt")
    for field in ("threadId", "provider"):
        expected = observations.get(field, meta.get(field, result.get(field)))
        if any(field in source and source[field] != expected for source in (meta, result)):
            return unknown("targetMismatch")
    if "fingerprint" in observations and receipt.get("fingerprint") != observations["fingerprint"]:
        return unknown("fingerprintMismatch")
    out["receiptState"] = receipt.get("state")
    if result.get("transport") == "legacy-cli" or result.get("correlation") == "unavailable":
        return unknown("legacyUncorrelated")
    if not meta:
        return unknown("missingDeliveryMeta")
    if (type(meta.get("v")) is not int or meta["v"] != 1 or not nonempty(meta.get("provider"))
            or not nonempty(meta.get("threadId"))
            or meta.get("mode") not in ("queue", "start") or not nonempty(meta.get("inputDigest"))
            or meta.get("clientUserMessageId") != send_id or result.get("clientUserMessageId", send_id) != send_id
            or result.get("requestId", send_id) != send_id):
        return unknown("invalidDeliveryMeta")
    if receipt.get("state") == "failed":
        return unknown("submissionFailed")
    if receipt.get("state") not in ("pending", "uncertain", "succeeded"):
        return unknown("invalidReceipt")
    qid = result.get("queuedSubmissionId")
    bound = result.get("turnId")
    if (qid is not None and not nonempty(qid)) or (bound is not None and not nonempty(bound)):
        return unknown("invalidBinding")
    if result.get("status") == "delivery_unknown":
        # A start may have been merged into a pre-existing turn. Require fresh clientId evidence.
        bound = None
    accepted = (receipt["state"] == "succeeded" and result.get("accepted") is True
                and result.get("clientUserMessageId") == send_id)
    if qid and accepted:
        out.update(queuedSubmissionId=qid, lastConfirmed="queued", acceptedAt=result.get("acceptedAt"))
    if bound and accepted:
        out.update(turnId=bound, lastConfirmed="started")
    elif bound:
        return unknown("invalidBinding")
    if observations.get("reason") or observations.get("partial"):
        return unknown(observations.get("reason") or "partialEvidence")

    def same_target(item):
        return all(item.get(k, meta[k]) == meta[k] for k in ("threadId", "provider"))

    seen_ids = set()
    matched = None
    cursor = None
    cursors = set()
    for index, page in enumerate(queue_pages or ()):
        if index and cursor is None:
            return unknown("incompleteQueue")
        if (not isinstance(page, dict) or not same_target(page) or not isinstance(page.get("data"), list)
                or "nextCursor" not in page or page.get("cursor", cursor) != cursor):
            return unknown("incompleteQueue")
        for item in page["data"]:
            if not isinstance(item, dict) or not same_target(item) or not nonempty(item.get("id")):
                return unknown("invalidSubmission")
            if item["id"] in seen_ids:
                return unknown("duplicateSubmission")
            seen_ids.add(item["id"])
            if not nonempty(item.get("clientUserMessageId")):
                return unknown("missingClientId")
            if item["id"] == qid and item["clientUserMessageId"] != send_id:
                return unknown("submissionMismatch")
            if item["clientUserMessageId"] == send_id:
                if matched is not None:
                    return unknown("duplicateClientId")
                if qid and qid != item["id"]:
                    return unknown("submissionMismatch")
                matched = item
        cursor = page["nextCursor"]
        if cursor is not None:
            if not nonempty(cursor) or cursor in cursors or not page["data"]:
                return unknown("incompleteQueue")
            cursors.add(cursor)
    if cursor is not None:
        return unknown("incompleteQueue")

    found = None
    seen_turns = set()
    missing = False
    for turn in turns or ():
        if (not isinstance(turn, dict) or not same_target(turn) or not nonempty(turn.get("id"))
                or not isinstance(turn.get("items", []), list)):
            return unknown("invalidTurn")
        if turn["id"] in seen_turns:
            return unknown("duplicateTurn")
        seen_turns.add(turn["id"])
        hits = 0
        for item in turn.get("items", []):
            if not isinstance(item, dict) or not same_target(item):
                return unknown("invalidItem")
            if item.get("type") == "userMessage":
                missing |= not nonempty(item.get("clientId"))
                hits += item.get("clientId") == send_id
        if hits > 1 or (hits and (found or matched is not None)):
            return unknown("duplicateClientId")
        if hits and bound and bound != turn["id"]:
            return unknown("turnMismatch")
        if hits or turn["id"] == bound:
            found = turn
    if matched is not None:
        if bound or meta["mode"] != "queue" or out.get("disposition"):
            return unknown("conflictingEvidence")
        try:
            changed = input_digest(matched.get("input")) != meta["inputDigest"]
        except TransportError:
            return unknown("invalidSubmission")
        return {**out, "state": "queued", "lastConfirmed": "queued", "evidence": "list",
                "queuedSubmissionId": matched["id"], "inputChanged": changed}
    if found or bound:
        turn_id = found["id"] if found else bound
        out.update(turnId=turn_id, evidence="turnId" if bound else "clientId", lastConfirmed="started")
        status = found.get("status") if found else None
        if isinstance(status, str) and status in TERMINAL:
            return {**out, "state": "completed", "lastConfirmed": "completed", "status": status, "outcome": status}
        if status != "inProgress" and not bound:
            out["lastConfirmed"] = "queued" if qid and accepted else None
            return unknown("unrecognizedTurnStatus")
        return {**out, "state": "started"}
    if queue_pages is None and accepted and qid and not out.get("disposition"):
        return {**out, "state": "queued", "evidence": "add"}
    return unknown("missingClientId" if missing else "noMatchingTurn")
