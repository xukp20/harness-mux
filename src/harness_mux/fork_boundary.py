"""Exact, inclusive Codex forks. Run fork() inside the normal mutation receipt."""
from __future__ import annotations

import argparse
import asyncio
import uuid

from . import native_features
from .config import ConfigUsageError
from .runtime import RuntimeFailure
from .tasks import TERMINAL
from .transport import RpcError

CAPABILITY = "codexForkLastTurnV1"


class BoundaryUsageError(ConfigUsageError, RuntimeFailure):
    """Preserve runtime validation errors while mapping invalid boundaries to exit 2."""


def add_parser(parser):
    parser.add_argument("--last-turn", default=argparse.SUPPRESS,
                        help="Fork through this exact completed Codex turn ID")


def _exact_id(value):
    return isinstance(value, str) and bool(value) and not any(c.isspace() or not c.isprintable() for c in value)


def check_request(last_turn_id, *, harness="codex", source_node=None, target_node=None, params=None):
    """Validate both sides of a strict fork before acquiring a receipt."""
    if harness != "codex" or source_node != target_node:
        raise ConfigUsageError("--last-turn requires Codex on the same node")
    if not _exact_id(last_turn_id):
        raise ConfigUsageError("--last-turn requires an exact turn ID")
    if {"beforeTurnId", "path", "history"} & (params or {}).keys():
        raise ConfigUsageError("Conflicting fork boundaries")
    if params and (params.get("lastTurnId", last_turn_id) != last_turn_id
                   or params.get("deferGoalContinuation", True) is not True
                   or params.get("excludeTurns", True) is not True):
        raise ConfigUsageError("Conflicting fork options")


def _idle(row, thread_id):
    status = row.get("status") or {}
    if (row.get("id") != thread_id or not isinstance(status, dict)
            or status.get("type") not in ("idle", "notLoaded")
            or any(t.get("status") not in TERMINAL for t in row.get("turns", []))):
        raise RuntimeFailure("A stationary thread with known status is required")


async def _metadata(connection, thread_id):
    result = await connection.request("thread/read", {"threadId": thread_id, "includeTurns": False})
    row = result["thread"]
    _idle(row, thread_id)
    return row


async def _page(connection, thread_id, cursor=None, limit=1):
    result = await connection.request("thread/turns/list", {
        "threadId": thread_id, "cursor": cursor, "limit": limit, "sortDirection": "desc",
    })
    turns = result.get("data")
    if (not isinstance(turns, list) or not 0 < len(turns) <= limit
            or result.get("threadId", thread_id) != thread_id):
        raise RuntimeFailure("Missing turn history")
    for turn in turns:
        if (not _exact_id(turn.get("id")) or turn.get("status") not in TERMINAL
                or turn.get("threadId", thread_id) != thread_id):
            raise RuntimeFailure("Active or invalid turn history")
    return turns, result.get("nextCursor")


async def validate(source, thread_id, last_turn_id):
    """Read the actual source connection. A cursor gap or a moving head fails closed."""
    check_request(last_turn_id)
    if not _exact_id(thread_id):
        raise ConfigUsageError("Missing source thread ID")
    if (await _metadata(source, thread_id)).get("ephemeral") is not False:
        raise ConfigUsageError("--last-turn requires a persistent source")
    seen = set()
    cursor = head = None
    while True:
        turns, cursor = await _page(source, thread_id, cursor, 100)
        head = head or turns[0]["id"]
        if any(turn["id"] == last_turn_id for turn in turns):
            break
        if not _exact_id(cursor) or cursor in seen:
            raise RuntimeFailure("Exact completed turn not found in source history")
        seen.add(cursor)
    if (await _page(source, thread_id))[0][0]["id"] != head:
        raise RuntimeFailure("Source history changed during validation")
    metadata = await _metadata(source, thread_id)
    if metadata.get("ephemeral") is not False:
        raise RuntimeFailure("Source persistence changed")
    return metadata


def _verified_child(result):
    return (result.get("created") is True
            and result.get("boundaryVerified") is True and result.get("blocked") is False
            and _exact_id(result.get("childId")) and result["childId"] == result.get("threadId")
            and result["childId"] != result.get("sourceThreadId")
            and _exact_id(result.get("sourceThreadId")) and _exact_id(result.get("lastTurnId")))


def may_continue(result):
    """Required guard on both fresh and replayed boundary results, before rename/send."""
    return result.get("status") == "completed" and _verified_child(result)


def guard(result, source_id, last_turn_id):
    """Also check the identity of a replayed result before a compound send."""
    if result.get("blocked") is True:
        return result
    if (may_continue(result) and result["sourceThreadId"] == source_id
            and result["lastTurnId"] == last_turn_id):
        return result
    return dict(result, status="incomplete", blocked=True, boundaryVerified=False,
                reason="unverifiedForkReceipt")


def _matches_source(actual, expected):
    if not _exact_id(actual):
        return False
    if expected is None or actual == expected:
        return True
    # Tasks.resolve also accepts a unique prefix of a native thread UUID.
    try:
        return actual.startswith(expected) and str(uuid.UUID(actual)) == actual
    except ValueError:
        return False


def remote_result(result, request_id, last_turn_id, *, expected_source_id, first_turn_requested):
    """A missing or unrelated strict reply cannot confirm a fork or authorize a retry."""
    if (isinstance(result, dict) and result.get("lastTurnId") == last_turn_id
            and _matches_source(result.get("sourceThreadId"), expected_source_id)):
        if (result.get("requestId") == request_id and result.get("blocked") is True
                and result.get("status") in ("incomplete", "delivery_unknown")):
            return dict(result, retryable=False)
        if not first_turn_requested and result.get("requestId") == request_id and may_continue(result):
            return result
        # A compound command may carry the turn's status after --wait.
        send_id = request_id + ":send"
        if (first_turn_requested and result.get("requestId") == send_id
                and result.get("clientUserMessageId", send_id) == send_id
                and result.get("firstTurnRequested", True) is True
                and result.get("accepted") is True and _exact_id(result.get("turnId"))
                and _verified_child(result)):
            return result
    return dict(status="delivery_unknown", reason="forkReplyUnconfirmed", retryable=False,
                requestId=request_id, lastTurnId=last_turn_id, blocked=True, boundaryVerified=False)


async def fork(source, target, thread_id, last_turn_id, *, supports=None, params=None, **route):
    """supports(connection, field) must use evidence from this exact target connection.

    Return a serializable receipt even on lost replies. Only a verified receipt may
    enter the existing settings/name/first-message path. Never retry thread/fork.
    """
    params = dict(params or {})
    check_request(last_turn_id, params=params, **route)
    if params.get("threadId", thread_id) != thread_id or params.get("ephemeral", False) is not False:
        raise ConfigUsageError("Conflicting source or ephemeral fork")
    if supports is None:
        supported = native_features.supports_fork_last_turn(getattr(target, "server_user_agent", None))
    else:
        supported = all(supports(target, field) is True for field in ("lastTurnId", "deferGoalContinuation"))
    if supported is not True:
        raise ConfigUsageError("Target cannot confirm lastTurnId and deferGoalContinuation")
    try:
        metadata = await validate(source, thread_id, last_turn_id)
    except (RuntimeFailure, RpcError, AttributeError, KeyError, TypeError) as error:
        raise BoundaryUsageError(f"Cannot confirm --last-turn on the source: {error}") from error
    if metadata.get("model"):
        params.setdefault("model", metadata["model"])
    if metadata.get("reasoningEffort"):
        params.setdefault("config", {}).setdefault("model_reasoning_effort", metadata["reasoningEffort"])
    params.update(threadId=thread_id, lastTurnId=last_turn_id, excludeTurns=True, deferGoalContinuation=True)
    receipt = dict(sourceThreadId=thread_id, lastTurnId=last_turn_id, childId=None,
                   boundaryVerified=False, blocked=True)
    try:
        result = await target.request("thread/fork", params)
        child = result["thread"]
        child_id = child["id"]
        if not _exact_id(child_id):
            raise ValueError
    except (Exception, asyncio.CancelledError):
        return dict(receipt, status="delivery_unknown", reason="forkReplyUnconfirmed", retryable=False)
    receipt.update(childId=child_id, threadId=child_id, status="incomplete", partial=True)
    if child_id == thread_id:
        return dict(receipt, reason="sourceReturned")
    receipt["created"] = True
    try:
        metadata = await _metadata(target, child_id)
        for row in (child, metadata):
            if row.get("ephemeral", False) is not False:
                return dict(receipt, reason="ephemeralChild")
            if row.get("forkedFromId") not in (None, thread_id):
                return dict(receipt, reason="wrongSource")
            if row.get("status") is not None:
                _idle(row, child_id)
        if child.get("forkedFromId") is None and metadata.get("forkedFromId") is None:
            return dict(receipt, reason="missingSource")
        turns, _ = await _page(target, child_id)
        if turns[0]["id"] != last_turn_id:
            return dict(receipt, reason="wrongLastTurn")
    except (Exception, asyncio.CancelledError):
        return dict(receipt, reason="childHistoryUnconfirmed")
    return dict(receipt, status="completed", blocked=False, partial=False, boundaryVerified=True,
                provider=metadata.get("modelProvider"), model=result.get("model"),
                effort=result.get("reasoningEffort"), serviceTier=result.get("serviceTier"),
                warning="A later explicit turn may resume an inherited goal. Files and settings were not rewound.")
