"""Codex-only queue commands. Enqueue through the existing send --mode queue path."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
import time
import uuid

from . import codex_queue as native, queue_batches as batches
from .attribution import Attribution, add_parser as add_prefix_argument, fingerprint_fields, validate_override, wire_text
from .config import ConfigUsageError, normalize_harness_name, resolve_state_dir
from .delivery import reconcile, unknown_delivery
from .drivers.base import resolve_driver_route
from .nodes import NodeRegistry
from .runtime import Runtime, RuntimeFailure
from .state import key, read_json
from .tasks import Tasks
from .transport import RpcError, TransportError


WRITES = native.MANAGEMENT_OPS | batches.WRITES
OPS = batches.OPS | WRITES | {"queue.list", "queue.check"}


def add_parser(commands):
    queue = commands.add_parser("queue", help="Inspect or edit Codex submissions and publish batched events.")
    actions = queue.add_subparsers(dest="queue_command", required=True)
    for action in ("list", "check", "update", "delete", "reorder", *batches.ACTIONS):
        parser = actions.add_parser(action)
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("--thread", help="Full Codex thread ID")
        target.add_argument("--session", help="Explicit Codex session, e.g. lab:codex:ID")
        parser.add_argument("--harness")
        parser.add_argument("--provider")
        if action in batches.ACTIONS:
            batches.add_arguments(parser, action)
            continue
        if action == "list":
            parser.add_argument("--limit", type=int)
            parser.add_argument("--cursor")
        else:
            parser.add_argument("--request-id", required=True)
        if "queue." + action in WRITES:
            parser.add_argument("--if-revision", required=True)
            parser.add_argument("--id", required=True, action="append" if action == "reorder" else "store")
        if action == "update":
            add_prefix_argument(parser)
            parser.add_argument("--message")
            parser.add_argument("--message-file")
    return queue


def _validate(op, args, request_id, sender, external):
    if op not in OPS or not isinstance(args, dict):
        raise ConfigUsageError("Unknown queue operation or malformed arguments")
    fields = {"thread", "provider", "home", "binary", "appSocket", "stateDir", "busDir", "configFile"}
    if op in batches.OPS:
        return batches.validate(op, args, request_id, sender, external, fields)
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
            if "messagePrefix" in args:
                validate_override(args["messagePrefix"], external, args.get("message"))
                fields.add("messagePrefix")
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


@asynccontextmanager
async def _read_connection(tasks, args, resolved):
    if tasks is not None:
        row = await _resolve(tasks, args)
        async with tasks.connection(row, start=False) as (_, c):
            yield row["modelProvider"], c
        return

    from . import observe, snapshot

    tid = args["thread"]
    async with observe.open_existing(resolved, app_socket=args.get("appSocket")) as pairs:
        try:
            owners, ambiguous = await snapshot.loaded_owners(pairs)
        except observe.Unsupported as error:
            raise RuntimeFailure("Cannot verify queue ownership") from error
        if tid in ambiguous:
            raise RuntimeFailure("Thread loaded on multiple endpoints")
        candidates = [owners[tid]] if tid in owners else pairs
        for ep, c in candidates:
            if args.get("provider") and args["provider"] != ep.provider:
                continue
            try:
                response = await c.request("thread/read", {"threadId": tid, "includeTurns": False})
            except RpcError:
                continue
            row = response.get("thread") if isinstance(response, dict) else None
            if isinstance(row, dict) and row.get("id") == tid and row.get("modelProvider") == ep.provider:
                yield ep.provider, c
                return
        raise RuntimeFailure("No existing endpoint for the exact thread and provider")


async def _check(tasks, args, resolved, state):
    target = args["targetRequestId"]
    observations = {"threadId": args["thread"], "targetRequestId": target}
    if args.get("provider"):
        observations["provider"] = args["provider"]
    receipt = None
    snapshot = None
    turns = []
    stage = "receipt"
    try:
        receipt = read_json(state / "receipts" / (key(target) + ".json"))
        # Refuse unrelated, uncorrelated or malformed receipts before opening a connection.
        check = reconcile(receipt, None, [], observations)
        if check.get("reason") in (None, "noMatchingTurn"):
            stage = "connection"
            async with _read_connection(tasks, args, resolved) as (provider, c):
                observations["provider"] = provider
                if receipt["deliveryMeta"]["provider"] == provider:
                    stage = "queue"
                    snapshot = await native.pages(c, args["thread"])
                    stage = "history"
                    history = await native.pages(c, args["thread"], history=True)
                    turns = [turn for page in history for turn in page["data"]]
    except (RpcError, TransportError, RuntimeFailure, OSError, ValueError) as error:
        failure = "timeout" if isinstance(error.__cause__, TimeoutError) else type(error).__name__
        observations["reason"] = f"evidenceUnavailable:{failure}:{stage}"
    observations["checkedAt"] = time.time()
    result = reconcile(receipt, snapshot, turns, observations)
    if observations.get("provider"):
        result["provider"] = observations["provider"]
    return result


def _validate_reply(op, payload, request_id, result):
    if not isinstance(result, dict) or result.get("threadId") != payload["thread"]:
        raise TransportError("Invalid queue response target")
    if op in batches.OPS:
        if (op == "queue.publish" and (result.get("requestId") != request_id
                or not native.nonempty(result.get("batchId")) or not native.nonempty(result.get("wakeRequestId"))
                or type(result.get("accepted")) is not bool
                or result["accepted"] != (result.get("status") != "delivery_unknown"))
                or op == "queue.batches" and not isinstance(result.get("batches"), list)
                or op in ("queue.inbox", "queue.ack") and result.get("batchId") != payload["batch"]
                or op == "queue.inbox" and not isinstance(result.get("events"), list)
                or op == "queue.ack" and result.get("eventId") != payload["eventId"]):
            raise TransportError("Invalid batch response")
    elif op == "queue.check":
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


async def handle_rpc(op, args, *, request_id=None, sender=None, external=False, origin_node=None, tasks=None):
    """Validate again at the receiver. Reads use existing endpoints without initializing Runtime."""
    _validate(op, args, request_id, sender, external)
    options = dict(home=args.get("home"), state_dir=args.get("stateDir"),
                   bus_dir=args.get("busDir"), config_path=args.get("configFile"))
    if op in batches.OPS:
        if op == "queue.publish" and tasks is None:
            tasks = Tasks(Runtime(binary=args.get("binary"), app_socket=args.get("appSocket"), **options))
        row = await _resolve(tasks, args) if op == "queue.publish" else None
        resolved = resolve_state_dir(**options) if tasks is None else None
        state = tasks.runtime.state if tasks else resolved["effectiveStateDir"]
        node = tasks.runtime.node_id if tasks else resolved["effectiveNodeId"]
        result = await batches.run(op, args, state=state, tasks=tasks, row=row,
                                   connection=lambda: _read_connection(tasks, args, resolved),
                                   sender=sender, external=external, origin=origin_node or node,
                                   request_id=request_id)
        return {"threadId": args["thread"], "node": node, **result}
    if op not in WRITES:
        resolved = resolve_state_dir(**options) if tasks is None else None
        state = tasks.runtime.state if tasks else resolved["effectiveStateDir"]
        node = tasks.runtime.node_id if tasks else resolved["effectiveNodeId"]
        base = {"threadId": args["thread"], "node": node}
        if op == "queue.check":
            return {**base, **await _check(tasks, args, resolved, state)}
        async with _read_connection(tasks, args, resolved) as (provider, c):
            listed = await native.list_queue(c, args["thread"], limit=args.get("limit"), cursor=args.get("cursor"))
            return {**base, "provider": provider, **listed}

    if tasks is None:
        tasks = Tasks(Runtime(binary=args.get("binary"), app_socket=args.get("appSocket"), **options))
    if external:
        tasks.check_external_receipts(request_id)
    row = await _resolve(tasks, args)
    base = {"threadId": row["id"], "node": tasks.runtime.node_id, "provider": row["modelProvider"]}
    ids = args["queuedSubmissionIds"] if op == "queue.reorder" else [args["queuedSubmissionId"]]
    body = args.get("message")
    attribution = None
    if external:
        attribution = Attribution(sender, origin_node or tasks.runtime.node_id, args.get("messagePrefix"),
                                  getattr(tasks.runtime, "message_prefix", "none"))
    description = {"op": op, "thread": row["id"], "provider": row["modelProvider"], "actor": sender,
                   "ids": ids, "message": body, "ifRevision": args["ifRevision"], **fingerprint_fields(attribution)}

    async def edit():
        async with tasks.connection(row, start=False) as (_, c):
            return await native.manage(c, row["id"], op.split(".")[1], ids, args["ifRevision"],
                                       message=wire_text(body, attribution))

    try:
        return {**base, **await tasks.mutate(request_id, description, edit)}
    except (TransportError, OSError):
        return unknown_delivery(request_id, row["id"], base["node"], management=True)


async def run(args, *, registry=None, tasks=None, node_arg=None):
    from .cli import _read_text_input, _resolve_actor, _resolve_node_arg
    from .rpc import DeliveryUnknownError, RemoteRpcError, SshTransport, prefix_requirements, strict_request

    op = "queue." + args.queue_command
    actor, explicit = _resolve_actor(args)
    external = getattr(args, "external", False)
    sender = explicit if external else actor
    node = node_arg if node_arg is not None else _resolve_node_arg(args)
    harness = normalize_harness_name(args.harness)
    if args.session and not harness:
        raise ConfigUsageError("Use --session codex:ID or --harness codex --session ID")
    resolve_driver_route("queue", harness)
    if node == "all":
        raise ConfigUsageError("Queue requires a single node")
    if op in WRITES and external and not explicit:
        raise ConfigUsageError("External writes require --as or --sender attribution")
    payload = {"thread": args.thread or args.session, "provider": args.provider}
    request_id = None
    if op in batches.OPS:
        if op == "queue.publish":
            request_id = args.request_id
            payload.update(topic=args.topic, kind=args.kind, message=_read_text_input(args.message, args.message_file))
        elif op in ("queue.inbox", "queue.ack"):
            request_id = str(uuid.uuid4())
            payload["batch"] = args.batch
            if op == "queue.ack":
                payload["eventId"] = args.event_id
    elif op == "queue.list":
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
            if hasattr(args, "message_prefix"):
                payload["messagePrefix"] = args.message_prefix
    _validate(op, payload, request_id, sender, external)
    options = {key: getattr(args, name, None) for key, name in (
        ("home", "home"), ("binary", "binary"), ("appSocket", "app_socket"), ("configFile", "config_file"),
        ("stateDir", "state_dir"), ("busDir", "bus_dir"))}
    if registry is None and node and node != "local":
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
    required = prefix_requirements(ping, spec.name, external and write, payload.get("messagePrefix"))
    if required:
        required.add(native.CAPABILITIES[op])
    wire_op, wire_args = strict_request(op, payload, required)
    remote_error = None
    try:
        result = await transport.call(wire_op, wire_args, request_id=request_id, mutating=write,
                                      sender=registry.qualify_sender(sender), origin_node=registry.local_node_id,
                                      external=external)
        _validate_reply(op, payload, request_id, result)
    except (TransportError, DeliveryUnknownError, OSError, RemoteRpcError) as error:
        if not write or (isinstance(error, RemoteRpcError) and error.exit_code != 7 and (
            error.exit_code == 2 or error.error_type not in ("RemoteRpcError", "TransportError")
        )):
            raise
        if isinstance(error, RemoteRpcError):
            remote_error = error
        result = {"status": "delivery_unknown"}
    if op in batches.OPS and result.get("status") == "delivery_unknown":
        import shlex
        result.update(threadId=payload["thread"], requestId=request_id, retryable=False,
                      recoveryHint=shlex.join(["hmux", "--node", spec.name, "queue", "batches",
                                               "--thread", payload["thread"]]))
    elif write and result.get("status") == "delivery_unknown":
        result = unknown_delivery(request_id, payload["thread"], spec.name, management=True)
        if remote_error:
            result = remote_error.queue_recovery(result, management=True)
    return {**result, "routeNode": spec.name, "reportedNode": ping.get("node") or result.get("node")}
