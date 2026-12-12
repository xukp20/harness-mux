"""Codex-only queue commands. Enqueue through the existing send --mode queue path."""
from __future__ import annotations

from dataclasses import replace
import time
import uuid

from . import codex_queue as native
from .compat import external_message
from .config import ConfigUsageError
from .delivery import reconcile
from .nodes import NodeRegistry
from .runtime import Runtime, RuntimeFailure
from .state import key, read_json
from .tasks import Tasks
from .transport import RpcError, TransportError


WRITES = {"queue.update", "queue.delete", "queue.reorder"}
OPS = WRITES | {"queue.list", "queue.check"}


def add_parser(commands):
    queue = commands.add_parser("queue", help="Inspect or edit Codex submissions. Add with send --mode queue.")
    actions = queue.add_subparsers(dest="queue_command", required=True)
    for action in ("list", "check", "update", "delete", "reorder"):
        parser = actions.add_parser(action)
        parser.add_argument("--thread", required=True, help="Full Codex thread ID")
        parser.add_argument("--provider")
        if action == "list":
            parser.add_argument("--limit", type=int)
            parser.add_argument("--cursor")
        else:
            parser.add_argument("--request-id", required=True)
        if "queue." + action in WRITES:
            parser.add_argument("--if-revision", required=True)
            parser.add_argument("--id", required=True, action="append" if action == "reorder" else "store")
        if action == "update":
            parser.add_argument("--message")
            parser.add_argument("--message-file")
    return queue


def _validate(op, args, request_id, sender, external):
    if op not in OPS or not isinstance(args, dict):
        raise ConfigUsageError("Unknown queue operation or malformed arguments")
    fields = {"thread", "provider", "home", "binary", "appSocket", "stateDir", "busDir", "configFile"}
    required = ["thread"]
    if args.get("provider") is not None:
        required.append("provider")
    if op == "queue.list":
        fields.update(("cursor", "limit"))
        if args.get("cursor") is not None:
            required.append("cursor")
        limit = args.get("limit")
        if limit is not None and (type(limit) is not int or not 0 < limit <= 2**32 - 1):
            raise ConfigUsageError("Expected a positive queue limit")
    elif op == "queue.check":
        required.append("targetRequestId")
    else:
        if not native.nonempty(request_id):
            raise ConfigUsageError("Queue writes require a request ID")
        if (external or sender is not None) and not native.nonempty(sender):
            raise ConfigUsageError("External writes require --as or --sender attribution")
        required.append("ifRevision")
        if op == "queue.reorder":
            fields.add("queuedSubmissionIds")
            ids = args.get("queuedSubmissionIds")
            if not isinstance(ids, list) or not ids or not all(map(native.nonempty, ids)) or len(set(ids)) != len(ids):
                raise ConfigUsageError("Expected unique submission IDs")
        else:
            required.append("queuedSubmissionId")
        if op == "queue.update":
            required.append("message")
    if set(args) - fields - set(required) or any(not native.nonempty(args.get(k)) for k in required):
        raise ConfigUsageError(f"Invalid or missing arguments for {op}")
    if args["thread"] == "last":
        raise ConfigUsageError("Queue requires an exact thread ID")


async def _resolve(tasks, args):
    row = await tasks.resolve(thread=args["thread"], provider=args.get("provider"))
    if row["id"] != args["thread"] or not row.get("modelProvider") or (
        args.get("provider") and args["provider"] != row["modelProvider"]
    ):
        raise ConfigUsageError("Queue requires an exact thread and matching provider")
    return row


async def _check(tasks, args):
    target = args["targetRequestId"]
    observations = {"threadId": args["thread"], "targetRequestId": target}
    if args.get("provider"):
        observations["provider"] = args["provider"]
    receipt = None
    snapshot = None
    turns = []
    try:
        receipt = read_json(tasks.runtime.state / "receipts" / (key(target) + ".json"))
        # Refuse unrelated, uncorrelated or malformed receipts before opening a connection.
        check = reconcile(receipt, None, [], observations)
        if check.get("reason") in (None, "noMatchingTurn"):
            row = await _resolve(tasks, args)
            observations["provider"] = row["modelProvider"]
            if receipt["deliveryMeta"]["provider"] == row["modelProvider"]:
                async with tasks.connection(row, start=False) as (_, c):
                    snapshot = await native.pages(c, row["id"])
                    history = await native.pages(c, row["id"], history=True)
                    turns = [turn for page in history for turn in page["data"]]
    except (RpcError, TransportError, RuntimeFailure, OSError, ValueError) as error:
        observations["reason"] = "evidenceUnavailable:" + type(error).__name__
    observations["checkedAt"] = time.time()
    result = reconcile(receipt, snapshot, turns, observations)
    if observations.get("provider"):
        result["provider"] = observations["provider"]
    return result


def _unknown(thread, request_id, node):
    return {"status": "delivery_unknown", "requestId": request_id, "threadId": thread,
            "node": node, "retryable": False, "warning": "Inspect queue list and the write receipt before acting."}


def _validate_reply(op, payload, request_id, result):
    if not isinstance(result, dict) or result.get("threadId") != payload["thread"]:
        raise TransportError("Invalid queue response target")
    if op == "queue.check":
        if result.get("targetRequestId") != payload["targetRequestId"] or result.get("state") not in (
            "queued", "started", "completed", "unknown"
        ):
            raise TransportError("Invalid delivery evidence")
    elif op == "queue.list":
        if not isinstance(result.get("data"), list):
            raise TransportError("Invalid queue list")
    elif result.get("requestId") != request_id or (result.get("status") != "delivery_unknown" and (
        result.get("action") != op.split(".")[1] or type(result.get("verified")) is not bool
        or not native.nonempty(result.get("revision"))
    )):
        raise TransportError("Invalid queue write acknowledgement")


async def handle_rpc(op, args, *, request_id=None, sender=None, external=False, tasks=None):
    """Validate again at the receiver. Inject Tasks with an existing endpoint for reads."""
    _validate(op, args, request_id, sender, external)
    if tasks is None:
        tasks = Tasks(Runtime(args.get("home"), args.get("binary"), args.get("appSocket"),
                              state_dir=args.get("stateDir"), bus_dir=args.get("busDir"),
                              config_path=args.get("configFile")))
    base = {"threadId": args["thread"], "node": tasks.runtime.node_id}
    if op == "queue.check":
        return {**base, **await _check(tasks, args)}
    row = await _resolve(tasks, args)
    base["provider"] = row["modelProvider"]
    if op == "queue.list":
        async with tasks.connection(row, start=False) as (_, c):
            return {**base, **await native.list_queue(c, row["id"], limit=args.get("limit"), cursor=args.get("cursor"))}

    ids = args["queuedSubmissionIds"] if op == "queue.reorder" else [args["queuedSubmissionId"]]
    body = args.get("message")
    if body is not None and external:
        body = external_message(sender, body)
    description = {"op": op, "thread": row["id"], "provider": row["modelProvider"], "actor": sender,
                   "ids": ids, "message": body, "ifRevision": args["ifRevision"]}

    async def edit():
        async with tasks.connection(row, start=False) as (_, c):
            return await native.manage(c, row["id"], op.split(".")[1], ids, args["ifRevision"], message=body)

    try:
        return {**base, **await tasks.mutate(request_id, description, edit)}
    except TransportError:
        return _unknown(row["id"], request_id, base["node"])


async def run(args, *, registry=None, tasks=None):
    from .cli import _read_text_input, _resolve_actor, _resolve_node_arg
    from .rpc import DeliveryUnknownError, RemoteRpcError, SshTransport

    op = "queue." + args.queue_command
    actor, explicit = _resolve_actor(args)
    external = getattr(args, "external", False)
    sender = explicit if external else actor
    node = _resolve_node_arg(args)
    if node == "all":
        raise ConfigUsageError("Queue requires a single node")
    if op in WRITES and external and not explicit:
        raise ConfigUsageError("External writes require --as or --sender attribution")
    payload = {"thread": args.thread, "provider": args.provider}
    request_id = None
    if op == "queue.list":
        payload.update(limit=args.limit, cursor=args.cursor)
    elif op == "queue.check":
        payload["targetRequestId"] = args.request_id
        request_id = str(uuid.uuid4())
    else:
        request_id = args.request_id
        payload["ifRevision"] = args.if_revision
        payload["queuedSubmissionIds" if op == "queue.reorder" else "queuedSubmissionId"] = args.id
        if op == "queue.update":
            payload["message"] = _read_text_input(args.message, args.message_file)
    _validate(op, payload, request_id, sender, external)
    options = {key: getattr(args, name, None) for key, name in (
        ("home", "home"), ("binary", "binary"), ("appSocket", "app_socket"), ("configFile", "config_file"),
        ("stateDir", "state_dir"), ("busDir", "bus_dir"))}
    if registry is None and node:
        registry = NodeRegistry.load(home=options["home"], state_dir=options["stateDir"],
                                     bus_dir=options["busDir"], config_path=options["configFile"])
    spec = registry.resolve_layer1(node) if registry else None
    if spec is None:
        result = await handle_rpc(op, {**options, **payload}, request_id=request_id,
                                  sender=sender, external=external, tasks=tasks)
        return {**result, "routeNode": "local", "reportedNode": result["node"]}

    # Pin the bootstrap across ping and mutation. Never retry through the cpr alias.
    transport = SshTransport(spec if spec.remote_command else replace(spec, remote_command="hmux"))
    ping = await transport.call("ping", {}, timeout=10)
    native.require_capability(ping, op)
    write = op in WRITES
    try:
        result = await transport.call(op, payload, request_id=request_id, mutating=write,
                                      sender=registry.qualify_sender(sender), origin_node=registry.local_node_id,
                                      external=external)
        _validate_reply(op, payload, request_id, result)
    except (TransportError, DeliveryUnknownError, OSError, RemoteRpcError) as error:
        if not write or (isinstance(error, RemoteRpcError) and error.error_type != "RemoteRpcError"):
            raise
        result = _unknown(args.thread, request_id, ping.get("node"))
    return {**result, "routeNode": spec.name, "reportedNode": result.get("node", ping.get("node"))}
