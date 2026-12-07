"""One CLI for local & multi-node agent messaging (inbox/mail) and provider-isolated Codex tasks."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import sys
import uuid

from . import __version__
from .compat import REMOTE_COMMAND_FLAGS, env_get, external_message, main_cpr_compat
from .config import (
    ConfigError,
    ConfigUsageError,
    DOORBELL_MODES,
    clear_config_fields,
    clear_state_dir,
    format_config_text,
    remove_node_config,
    resolve_state_dir,
    save_config_fields,
    save_node_config,
    save_state_dir,
)
from .gc import format_gc_text, run_gc, validate_gc_days
from .harnesses import commands as harness_commands
from .inbox import ConsumerBusyError, InboxUsageError, format_inbox_list_text
from .mail import (
    DEFAULT_SCOPE,
    MailUsageError,
    format_mail_check_text,
    format_mail_list_text,
    format_mail_read_md,
)
from .nodes import NodeRegistry, format_inventory_text, format_node_list_text
from .rpc import (
    DeliveryUnknownError,
    RemoteRpcError,
    SshTransport,
    build_local_inventory,
    probe_node,
    run_rpc_stdio,
    wait_across_nodes,
)
from .runtime import Runtime, RuntimeFailure
from .state import detect_network_fs, private_dir
from .tasks import Tasks, TERMINAL, run_watcher, select_name
from .transport import RpcError, TransportError


class UsageFailure(RuntimeFailure):
    """Invalid semantic CLI argument combination (maps to exit code 2)."""


def parser():
    p = argparse.ArgumentParser(
        description="Local & multi-node agent collaboration bus (inbox/mail) and provider-isolated Codex tasks"
    )
    p.add_argument("--home")
    p.add_argument("--config-file", help="Override user config file (or set HMUX_CONFIG_FILE)")
    p.add_argument("--state-dir", help="Override persistent node-local state directory (or set HMUX_STATE_DIR)")
    p.add_argument("--bus-dir", help="Override Layer 2 bus directory (or set HMUX_BUS_DIR)")
    p.add_argument("--node", help="Target node name (default: local; use 'all' for read-only discovery)")
    p.add_argument("--binary")
    p.add_argument("--app-socket")
    p.add_argument("--external", action="store_true")
    p.add_argument("--as", dest="as_agent", help="Symmetric agent identity (or set HMUX_AGENT)")
    p.add_argument("--sender", help="Backward-compatible alias for --as")
    commands = p.add_subparsers(dest="command", required=True)

    def target(q):
        group = q.add_mutually_exclusive_group(required=True)
        group.add_argument("--thread")
        group.add_argument("--name")
        q.add_argument("--provider")

    def mutation(q):
        q.add_argument("--request-id")

    def config(q, context=True):
        q.add_argument("--model")
        q.add_argument("--effort", choices=["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"])
        if context:
            q.add_argument("--context-window", type=int)
            q.add_argument("--auto-compact-token-limit", type=int)

    def message(q, required=False):
        group = q.add_mutually_exclusive_group(required=required)
        group.add_argument("--message")
        group.add_argument("--message-file")
        q.add_argument("--wait", action="store_true")
        q.add_argument("--reply-to", help="Authorized destination thread ID")
        q.add_argument("--timeout", type=float, default=3600)
        q.add_argument("--consumer", help="Anchor consumer cursor to this send before delivery")

    commands.add_parser("doctor")
    server = commands.add_parser("server").add_subparsers(dest="server_command", required=True)
    for name in ["status", "ensure", "stop"]:
        q = server.add_parser(name)
        q.add_argument("--provider", required=name != "status")
        if name != "status":
            mutation(q)
    for name in ["list", "find"]:
        q = commands.add_parser(name)
        q.add_argument("--name", required=name == "find")
        q.add_argument("--provider")
        q.add_argument("--archived", action="store_true")
    for name in ["create", "fork"]:
        q = commands.add_parser(name)
        if name == "fork":
            target(q)
        else:
            q.add_argument("--provider")
        q.add_argument("--title")
        q.add_argument("--cwd")
        config(q)
        message(q)
        mutation(q)
    q = commands.add_parser("resume")
    target(q)
    config(q)
    message(q)
    mutation(q)
    q = commands.add_parser("send")
    target(q)
    config(q, context=False)
    message(q, required=True)
    q.add_argument("--mode", choices=["followup", "start", "steer", "queue"], default="followup")
    mutation(q)
    for name in ["read", "interrupt"]:
        q = commands.add_parser(name)
        target(q)
        if name == "interrupt":
            q.add_argument("--turn")
            mutation(q)
    q = commands.add_parser("wait")
    q.add_argument("--as", dest="sub_as", help="Agent identity for presence/attribution (or global --as / HMUX_AGENT)")
    q.add_argument("--thread", action="append", default=[])
    q.add_argument("--name", action="append", default=[])
    q.add_argument("--provider")
    q.add_argument("--turn")
    q.add_argument("--inbox", action="append", default=[])
    q.add_argument("--doorbell", choices=DOORBELL_MODES, help="Inbox wake mode (default: auto or configured doorbellMode)")
    q.add_argument("--inbox-kind", action="append", default=[])
    q.add_argument("--wake-on-marker", action="append", default=[])
    q.add_argument("--marker-match", choices=["line", "substring"], default="line")
    q.add_argument("--consumer")
    q.add_argument("--no-advance", action="store_true")
    q.add_argument("--peek", action="store_true", help="Return commitToken instead of advancing consumer cursor immediately")
    q.add_argument("--timeout", type=float, default=3600)
    q.add_argument("--idle-timeout", type=float, default=0)

    commit_p = commands.add_parser("commit", help="Commit a staged two-phase wait cursor token")
    commit_p.add_argument("--token", required=True)

    inbox = commands.add_parser("inbox").add_subparsers(dest="inbox_command", required=True)
    ipush = inbox.add_parser("push")
    ipush.add_argument("--as", dest="sub_as", help="Agent identity (or global --as / HMUX_AGENT)")
    ipush.add_argument("--channel", required=True)
    ipush.add_argument("--kind", required=True)
    ipush.add_argument("--summary", required=True)
    ipush.add_argument("--thread")
    ipush.add_argument("--phase")
    ipush.add_argument("--details-path")
    payload_group = ipush.add_mutually_exclusive_group()
    payload_group.add_argument("--payload-json")
    payload_group.add_argument("--payload-file")
    mutation(ipush)
    ilist = inbox.add_parser("list")
    ilist.add_argument("--channel", required=True)
    ilist.add_argument("--consumer")
    ilist.add_argument("--unread-only", action="store_true")
    ilist.add_argument("--kind", action="append", default=[])
    ilist.add_argument("--limit", type=int)
    ilist.add_argument("--format", choices=["json", "text"], default="json")
    iack = inbox.add_parser("ack")
    iack.add_argument("--channel", required=True)
    iack.add_argument("--consumer", required=True)
    ack_group = iack.add_mutually_exclusive_group(required=True)
    ack_group.add_argument("--seq", type=int)
    ack_group.add_argument("--latest", action="store_true")

    mail = commands.add_parser("mail").add_subparsers(dest="mail_command", required=True)
    msend = mail.add_parser("send")
    msend.add_argument("--as", dest="sub_as", help="Sender identity (or global --as / HMUX_AGENT)")
    msend.add_argument("--scope", help="Logical project scope (or HMUX_SCOPE, default: default)")
    msend.add_argument("--to", action="append", default=[])
    msend.add_argument("--broadcast", action="store_true")
    msend.add_argument("--new", dest="allow_new", action="store_true", help="Register unseen recipient(s) in this scope")
    msend.add_argument("--priority", choices=["normal", "blocking"], default="normal")
    msend.add_argument("--subject")
    mbody = msend.add_mutually_exclusive_group()
    mbody.add_argument("--body")
    mbody.add_argument("--body-file")
    msend.add_argument("--ref", dest="refs", action="append", default=[])
    msend.add_argument("--in-reply-to")
    msend.add_argument("--reply-all", action="store_true")
    msend.add_argument("--notify-inbox", help="Optional online inbox channel to poke after fsyncing mail")
    mutation(msend)

    mcheck = mail.add_parser("check")
    mcheck.add_argument("--as", dest="sub_as", help="Reader identity (or global --as / HMUX_AGENT)")
    mcheck.add_argument("--scope", help="Logical project scope (or HMUX_SCOPE, default: default)")
    mcheck.add_argument("--limit", type=int, default=20)
    mcheck.add_argument("--format", choices=["json", "text"], default="json")

    mlist = mail.add_parser("list")
    mlist.add_argument("--as", dest="sub_as", help="Reader identity (or global --as / HMUX_AGENT)")
    mlist.add_argument("--scope", help="Logical project scope (or HMUX_SCOPE, default: default)")
    mstate = mlist.add_mutually_exclusive_group()
    mstate.add_argument("--unread", action="store_const", const="unread", dest="mail_state")
    mstate.add_argument("--archived", action="store_const", const="archived", dest="mail_state")
    mstate.add_argument("--all", action="store_const", const="all", dest="mail_state")
    mlist.set_defaults(mail_state="unread")
    mlist.add_argument("--priority", choices=["normal", "blocking"])
    mlist.add_argument("--broadcast-only", action="store_true")
    mlist.add_argument("--limit", type=int, default=20)
    mlist.add_argument("--format", choices=["json", "text"], default="json")

    mread = mail.add_parser("read")
    mread.add_argument("--id", dest="mail_id", required=True)
    mread.add_argument("--scope", help="Logical project scope (or HMUX_SCOPE, default: default)")
    mread.add_argument("--format", choices=["json", "md"], default="json")

    mack = mail.add_parser("ack")
    mack.add_argument("--as", dest="sub_as", help="Reader identity (or global --as / HMUX_AGENT)")
    mack.add_argument("--scope", help="Logical project scope (or HMUX_SCOPE, default: default)")
    mack_target = mack.add_mutually_exclusive_group(required=True)
    mack_target.add_argument("--id", dest="mail_id")
    mack_target.add_argument("--through", dest="through_seq", type=int)
    mack.add_argument("--broadcast-only", action="store_true")
    mack.add_argument("--note")

    node_p = commands.add_parser("node").add_subparsers(dest="node_command", required=True)
    nadd = node_p.add_parser("add")
    nadd.add_argument("name", help="Logical node name (e.g. cpu05, win-pc)")
    nadd.add_argument("--ssh", required=True, help="SSH host alias or user@host from ~/.ssh/config")
    nadd.add_argument(*REMOTE_COMMAND_FLAGS, help="Command to invoke Harness Mux on remote host (e.g. 'python3 /abs/run.py')")
    nadd.add_argument("--remote-os", choices=["auto", "posix", "windows"], default="auto")
    nadd.add_argument("--bus", help="Shared Layer 2 bus name (only when sharing CephFS/NFSv4 busDir)")
    nadd.add_argument("--codex-home", help="Optional remote CODEX_HOME override (must be node-local)")
    nadd.add_argument("--state-dir", dest="remote_state_dir", help="Optional remote Layer 1 stateDir override")
    nadd.add_argument("--bus-dir", dest="remote_bus_dir", help="Optional remote Layer 2 busDir override")
    nadd.add_argument("--ssh-option", dest="ssh_options", action="append", default=[], help="Safe OpenSSH -o Key=Value option")
    nadd.add_argument("--no-multiplex", action="store_true", help="Disable OpenSSH ControlMaster multiplexing for this node")

    nlist = node_p.add_parser("list")
    nlist.add_argument("--format", choices=["json", "text"], default="json")

    nrm = node_p.add_parser("remove")
    nrm.add_argument("name")

    ndoc = node_p.add_parser("doctor")
    ndoc.add_argument("name", nargs="?", help="Optional specific node name (omit to check all configured nodes)")
    ndoc.add_argument("--bus", action="store_true", help="Also run a two-node shared busDir lock/visibility probe")

    ninv = node_p.add_parser("inventory")
    ninv.add_argument("--node", dest="inv_node", help="Specific node name or 'all' (default: all if nodes exist, else local)")
    ninv.add_argument("--format", choices=["json", "text"], default="json")

    gc_p = commands.add_parser("gc")
    gc_p.add_argument("--bus-only", action="store_true")
    gc_p.add_argument("--max-age-days", type=float, default=14.0)
    gc_p.add_argument("--trim-inbox-days", type=float, default=None)
    gc_p.add_argument("--dry-run", action="store_true")
    gc_p.add_argument("--format", choices=["json", "text"], default="json")

    cfg = commands.add_parser("config").add_subparsers(dest="config_command", required=True)
    cfg_show = cfg.add_parser("show")
    cfg_show.add_argument("--format", choices=["json", "text"], default="json")
    cfg_set = cfg.add_parser("set")
    cfg_set.add_argument("--state-dir", dest="config_state_dir", help="Persistent custom state directory")
    cfg_set.add_argument("--bus-dir", dest="config_bus_dir", help="Persistent Layer 2 bus directory (shareable on CephFS/NFSv4)")
    cfg_set.add_argument("--bus", dest="config_bus", help="Logical shared bus name")
    cfg_set.add_argument("--node-id", dest="config_node_id", help="Explicit logical node ID for this host")
    cfg_set.add_argument("--socket-dir")
    cfg_set.add_argument("--doorbell-mode", choices=DOORBELL_MODES)
    cfg_unset = cfg.add_parser("unset")
    cfg_unset.add_argument("--state-dir", dest="unset_state_dir", action="store_true", help="Remove configured stateDir")
    cfg_unset.add_argument("--bus-dir", dest="unset_bus_dir", action="store_true", help="Remove configured busDir")
    cfg_unset.add_argument("--bus", dest="unset_bus", action="store_true", help="Remove configured bus name")
    cfg_unset.add_argument("--node-id", dest="unset_node_id", action="store_true", help="Remove configured nodeId")
    cfg_unset.add_argument("--socket-dir", action="store_true")
    cfg_unset.add_argument("--doorbell-mode", action="store_true")
    harness_commands.add_parsers(commands)

    q = commands.add_parser("reply")
    target(q)
    q.add_argument("--source", required=True)
    q.add_argument("--turn", required=True)
    q.add_argument("--wait", action="store_true")
    q.add_argument("--timeout", type=float, default=3600)
    mutation(q)
    commands.add_parser("rpc", help=argparse.SUPPRESS)
    commands.add_parser("_watch", help=argparse.SUPPRESS).add_argument("path", type=Path)
    return p


def status_code(result):
    if not isinstance(result, dict):
        return 0
    return {
        "failed": 3,
        "interrupted": 4,
        "timeout": 5,
        "waitingForInput": 6,
        "delivery_unknown": 7,
    }.get(result.get("status"), 0)


def _install_meta():
    meta_path = Path(__file__).resolve().parents[2] / "BUILD_META.json"
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _resolve_actor(args) -> tuple[str | None, str | None]:
    """Return (resolved_actor, explicit_actor) with precedence: --as > --sender > HMUX_AGENT."""
    explicit_values: list[str] = []
    for flag, raw in (
        ("--as", getattr(args, "as_agent", None)),
        ("--sender", getattr(args, "sender", None)),
        ("--as", getattr(args, "sub_as", None)),
    ):
        if raw is None:
            continue
        cleaned = raw.strip()
        if not cleaned:
            raise UsageFailure(f"{flag} must not be empty or whitespace")
        explicit_values.append(cleaned)
    unique = list(dict.fromkeys(explicit_values))
    if len(unique) > 1:
        raise UsageFailure(f"Conflicting agent identity flags: {', '.join(unique)}")
    explicit = unique[0] if unique else None
    env_agent = (env_get("HMUX_AGENT") or "").strip() or None
    return (explicit or env_agent), explicit


def _resolve_scope(args) -> str:
    raw = getattr(args, "scope", None)
    if raw is not None:
        if not raw.strip():
            raise UsageFailure("--scope must not be empty or whitespace")
        return raw
    env_scope = env_get("HMUX_SCOPE")
    if env_scope is not None:
        if not env_scope.strip():
            raise UsageFailure("HMUX_SCOPE must not be empty or whitespace")
        return env_scope
    return DEFAULT_SCOPE


def _render_output(args, result) -> str:
    fmt = getattr(args, "format", "json")
    if fmt == "json":
        return json.dumps(result, ensure_ascii=True, indent=2)
    if args.command == "mail":
        if args.mail_command == "check":
            return format_mail_check_text(result)
        if args.mail_command == "list":
            return format_mail_list_text(result)
        if args.mail_command == "read":
            return format_mail_read_md(result)
    if args.command == "inbox" and args.inbox_command == "list":
        return format_inbox_list_text(result)
    if args.command == "gc":
        return format_gc_text(result)
    if args.command == "harness":
        return harness_commands.format_text(result)
    if args.command == "config" and args.config_command == "show":
        return format_config_text(result)
    if args.command == "node" and args.node_command == "list":
        return format_node_list_text(result)
    if args.command == "node" and args.node_command == "inventory":
        return format_inventory_text(result)
    return json.dumps(result, ensure_ascii=True, indent=2)


async def _run_node_command(args) -> dict:
    if args.node_command == "add":
        spec: dict = {
            "transport": "ssh",
            "target": args.ssh,
            "remoteOs": args.remote_os,
        }
        if args.remote_command:
            spec["remoteCommand"] = args.remote_command
        if args.bus:
            spec["bus"] = args.bus
        if args.codex_home:
            spec["codexHome"] = args.codex_home
        if args.remote_state_dir:
            spec["stateDir"] = args.remote_state_dir
        if args.remote_bus_dir:
            spec["busDir"] = args.remote_bus_dir
        if args.ssh_options:
            spec["sshOptions"] = args.ssh_options
        if args.no_multiplex:
            spec["sshMultiplex"] = False
        return save_node_config(args.name, spec, config_path=args.config_file)

    if args.node_command == "remove":
        return remove_node_config(args.name, config_path=args.config_file)

    registry = NodeRegistry.load(
        home=args.home,
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
    )

    if args.node_command == "list":
        rows = []
        for spec in registry.list_nodes():
            rows.append({**spec.to_public_dict(), "sameBusAsLocal": registry.is_same_bus(spec)})
        return {
            "localNodeId": registry.local_node_id,
            "localBus": registry.local_bus,
            "sharedBus": registry.shared_bus,
            "nodes": rows,
        }

    if args.node_command == "doctor":
        targets = [registry.get(args.name)] if args.name else registry.list_nodes()
        if not targets:
            return {"localNodeId": registry.local_node_id, "nodes": [], "message": "No remote nodes configured"}
        local_options = {"home": args.home, "state_dir": args.state_dir, "bus_dir": args.bus_dir,
                         "config_path": args.config_file}
        results = await asyncio.gather(*(
            probe_node(registry, spec, probe_bus=args.bus, local_options=local_options) for spec in targets
        ))
        return {
            "localNodeId": registry.local_node_id,
            "localBus": registry.local_bus,
            "sharedBus": registry.shared_bus,
            "allOk": all(r.get("ok") for r in results),
            "nodes": list(results),
        }

    # node inventory
    target_arg = args.inv_node or getattr(args, "node", None)
    if target_arg is None:
        target_arg = "all" if registry.list_nodes() else "local"

    async def _local_inv() -> dict:
        rt = Runtime(
            args.home,
            args.binary,
            args.app_socket,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            require_binary=False,
        )
        return await build_local_inventory(rt, Tasks(rt))

    async def _remote_inv(spec) -> dict:
        try:
            res = await SshTransport(spec).call("inventory", {}, origin_node=registry.local_node_id, timeout=30.0)
            res["node"] = spec.name
            return res
        except Exception as error:
            return {"node": spec.name, "ok": False, "error": str(error)}

    if target_arg == "all":
        coros = [_local_inv(), *(_remote_inv(spec) for spec in registry.list_nodes())]
        return {"nodes": list(await asyncio.gather(*coros))}
    if registry.is_local_name(target_arg):
        return {"nodes": [await _local_inv()]}
    spec = registry.get(target_arg)
    return {"nodes": [await _remote_inv(spec)]}


def _inbox_payload(args):
    if args.payload_json is not None:
        raw, source = args.payload_json, "--payload-json"
    elif args.payload_file is not None:
        raw, source = Path(args.payload_file).read_text(encoding="utf-8"), "--payload-file JSON"
    else:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise UsageFailure(f"Invalid {source}: {error}") from error


def _wait_targets(args, registry: NodeRegistry, default_node: str | None):
    local = {"threads": [], "names": [], "inboxes": []}
    remote = {}
    for bucket, targets in (("threads", args.thread), ("names", args.name), ("inboxes", args.inbox)):
        for raw in targets:
            node, bare = registry.parse_qualified_ref(raw, default_node=default_node)
            if node is None or (bucket == "inboxes" and registry.is_same_bus(registry.get(node))):
                local[bucket].append(bare)
            else:
                remote.setdefault(node, {"threads": [], "names": [], "inboxes": []})[bucket].append(bare)
    return local["threads"], local["names"], local["inboxes"], remote


async def _dispatch_remote_command(args, registry: NodeRegistry, spec, *, actor: str | None, explicit_actor: str | None, body: str | None, request_id: str) -> dict:
    command = args.command
    transport = SshTransport(spec)
    qualified_sender = registry.qualify_sender(explicit_actor if args.external else actor)
    mutating = (
        command in {"create", "fork", "resume", "send", "interrupt"}
        or (command == "server" and args.server_command != "status")
        or (command == "inbox" and args.inbox_command == "push")
        or (command == "mail" and args.mail_command in {"send", "ack"})
    )

    if command == "doctor":
        return await transport.call("doctor", {}, origin_node=registry.local_node_id, timeout=30.0)

    if command == "server":
        op = f"server.{args.server_command}"
        rpc_args = {"provider": getattr(args, "provider", None)}
        return await transport.call(
            op, rpc_args, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, external=args.external, mutating=mutating, timeout=60.0,
        )

    if command in {"list", "find"}:
        rpc_args = {"provider": args.provider, "archived": args.archived, "name": getattr(args, "name", None)}
        return await transport.call(command, rpc_args, origin_node=registry.local_node_id, timeout=45.0)

    if command == "read":
        rpc_args = {"thread": args.thread, "name": args.name, "provider": args.provider}
        return await transport.call("read", rpc_args, origin_node=registry.local_node_id, timeout=45.0)

    if command == "interrupt":
        rpc_args = {"thread": args.thread, "name": args.name, "provider": args.provider, "turn": args.turn}
        return await transport.call(
            "interrupt", rpc_args, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=45.0,
        )

    if command in {"create", "fork", "resume", "send"}:
        if getattr(args, "reply_to", None):
            raise UsageFailure(
                "Cross-node --reply-to is disabled by asymmetric safety rules; "
                "use cross-node `wait` or have the remote task write to its own/shared bus"
            )
        rpc_args: dict = {
            "provider": getattr(args, "provider", None),
            "thread": getattr(args, "thread", None),
            "name": getattr(args, "name", None),
            "title": getattr(args, "title", None),
            "cwd": getattr(args, "cwd", None),
            "model": getattr(args, "model", None),
            "effort": getattr(args, "effort", None),
            "contextWindow": getattr(args, "context_window", None),
            "autoCompactTokenLimit": getattr(args, "auto_compact_token_limit", None),
            "mode": getattr(args, "mode", "followup"),
            "message": body,
            "wait": bool(getattr(args, "wait", False)),
            "timeout": float(getattr(args, "timeout", 3600)),
            "consumer": registry.qualify_sender(getattr(args, "consumer", None)) if getattr(args, "consumer", None) else None,
        }
        call_timeout = 60.0
        if rpc_args["wait"]:
            call_timeout = rpc_args["timeout"] + 30.0 if rpc_args["timeout"] else None
        return await transport.call(
            command, rpc_args, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=call_timeout,
        )

    if command == "commit":
        return await transport.call("commit", {"token": args.token}, origin_node=registry.local_node_id, timeout=30.0)

    if command == "inbox":
        if args.inbox_command == "push":
            payload = _inbox_payload(args)
            rpc_args = {
                "channel": args.channel,
                "kind": args.kind,
                "summary": args.summary,
                "thread": args.thread,
                "phase": args.phase,
                "detailsPath": args.details_path,
                "payload": payload,
            }
            return await transport.call(
                "inbox.push", rpc_args, request_id=request_id, sender=qualified_sender,
                origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=30.0,
            )
        if args.inbox_command == "list":
            rpc_args = {
                "channel": args.channel,
                "consumer": registry.qualify_sender(args.consumer) if args.consumer else None,
                "unreadOnly": args.unread_only,
                "kind": args.kind or [],
                "limit": args.limit,
            }
            return await transport.call("inbox.list", rpc_args, origin_node=registry.local_node_id, timeout=30.0)
        rpc_args = {
            "channel": args.channel,
            "consumer": registry.qualify_sender(args.consumer),
            "seq": args.seq,
            "latest": args.latest,
        }
        return await transport.call(
            "inbox.ack", rpc_args, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, mutating=True, timeout=30.0,
        )

    if command == "mail":
        scope = _resolve_scope(args)
        if args.mail_command == "send":
            if not actor:
                raise UsageFailure("mail send requires an identity via --as, --sender, or HMUX_AGENT")
            mail_body = args.body
            if args.body_file:
                mail_body = Path(args.body_file).read_text(encoding="utf-8")
            rpc_args = {
                "scope": scope,
                "to": args.to or [],
                "broadcast": args.broadcast,
                "allowNew": args.allow_new,
                "priority": args.priority,
                "subject": args.subject,
                "body": mail_body,
                "refs": args.refs,
                "inReplyTo": args.in_reply_to,
                "replyAll": args.reply_all,
                "notifyInbox": args.notify_inbox,
            }
            return await transport.call(
                "mail.send", rpc_args, request_id=request_id, sender=qualified_sender,
                origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=30.0,
            )
        if args.mail_command == "check":
            if not actor:
                raise UsageFailure("mail check requires a reader identity via --as, --sender, or HMUX_AGENT")
            return await transport.call(
                "mail.check", {"scope": scope, "limit": args.limit},
                sender=actor, origin_node=registry.local_node_id, timeout=30.0,
            )
        if args.mail_command == "list":
            if not actor:
                raise UsageFailure("mail list requires a reader identity via --as, --sender, or HMUX_AGENT")
            return await transport.call(
                "mail.list",
                {
                    "scope": scope,
                    "state": args.mail_state,
                    "priority": args.priority,
                    "broadcastOnly": args.broadcast_only,
                    "limit": args.limit,
                },
                sender=actor, origin_node=registry.local_node_id, timeout=30.0,
            )
        if args.mail_command == "read":
            return await transport.call(
                "mail.read", {"scope": scope, "mailId": args.mail_id},
                origin_node=registry.local_node_id, timeout=30.0,
            )
        if not actor:
            raise UsageFailure("mail ack requires a reader identity via --as, --sender, or HMUX_AGENT")
        return await transport.call(
            "mail.ack",
            {
                "scope": scope,
                "mailId": args.mail_id,
                "throughSeq": args.through_seq,
                "broadcastOnly": args.broadcast_only,
                "note": args.note,
            },
            request_id=request_id, sender=actor,
            origin_node=registry.local_node_id, mutating=True, timeout=30.0,
        )

    raise UsageFailure(f"Command '{command}' is not supported with remote --node '{spec.name}'")


async def run(args, *, commit_callbacks=None, delivery_checks=None):
    command = args.command
    if command == "_watch":
        return await run_watcher(args.path)
    if command == "rpc":
        raise SystemExit(await run_rpc_stdio())

    if command == "config":
        if args.config_command == "set":
            if (
                args.config_state_dir is not None
                and args.config_bus_dir is None
                and args.config_bus is None
                and args.config_node_id is None
                and args.socket_dir is None
                and args.doorbell_mode is None
            ):
                return save_state_dir(args.config_state_dir, config_path=args.config_file)
            return save_config_fields(
                state_dir=args.config_state_dir,
                bus_dir=args.config_bus_dir,
                bus=args.config_bus,
                node_id=args.config_node_id,
                socket_dir=args.socket_dir,
                doorbell_mode=args.doorbell_mode,
                config_path=args.config_file,
            )
        if args.config_command == "unset":
            if (
                args.unset_state_dir
                and not args.unset_bus_dir
                and not args.unset_bus
                and not args.unset_node_id
                and not args.socket_dir
                and not args.doorbell_mode
            ):
                return clear_state_dir(config_path=args.config_file)
            return clear_config_fields(
                state_dir=args.unset_state_dir,
                bus_dir=args.unset_bus_dir,
                bus=args.unset_bus,
                node_id=args.unset_node_id,
                socket_dir=args.socket_dir,
                doorbell_mode=args.doorbell_mode,
                config_path=args.config_file,
            )
        resolved = resolve_state_dir(
            home=args.home,
            state_dir=args.state_dir,
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            inspect_config=True,
            bus_only=True,
        )
        out = {
            "configFile": str(resolved["configFile"]),
            "configExists": resolved["configExists"],
            "configSource": str(resolved["configSource"]) if resolved["configSource"] is not None else None,
            "legacyFallback": resolved["legacyFallback"],
            "configuredStateDir": resolved["configuredStateDir"],
            "effectiveStateDir": str(resolved["effectiveStateDir"]),
            "stateSource": resolved["stateSource"],
            "configuredBusDir": resolved["configuredBusDir"],
            "effectiveBusDir": str(resolved["effectiveBusDir"]),
            "busSource": resolved["busSource"],
            "configuredBus": resolved["configuredBus"],
            "effectiveBus": resolved["effectiveBus"],
            "sharedBus": resolved["sharedBus"],
            "configuredNodeId": resolved["configuredNodeId"],
            "effectiveNodeId": resolved["effectiveNodeId"],
            "nodeCount": len(resolved["nodes"]),
            "configuredSocketDir": str(resolved["configuredSocketDir"]) if resolved["configuredSocketDir"] else None,
            "effectiveSocketDir": str(resolved["effectiveSocketDir"]) if resolved["effectiveSocketDir"] else None,
            "doorbellMode": resolved["doorbellMode"],
        }
        return out

    if command == "node":
        return await _run_node_command(args)
    if command == "harness":
        return harness_commands.run(args)

    actor, explicit_actor = _resolve_actor(args)
    mutating = (
        command in {"create", "fork", "resume", "send", "reply", "interrupt"}
        or (command == "server" and args.server_command != "status")
        or (command == "inbox" and args.inbox_command == "push")
        or (command == "mail" and args.mail_command in {"send", "ack"})
    )
    if args.external and mutating and not explicit_actor:
        raise RuntimeFailure("External writes require --as or --sender attribution")
    if getattr(args, "timeout", 0) < 0:
        raise RuntimeFailure("Timeout must be nonnegative")
    if getattr(args, "idle_timeout", 0) < 0:
        raise UsageFailure("Idle timeout must be nonnegative")
    for field in ["context_window", "auto_compact_token_limit"]:
        value = getattr(args, field, None)
        if value is not None and value <= 0:
            raise RuntimeFailure("Context limits must be positive")
    body = getattr(args, "message", None)
    if getattr(args, "message_file", None):
        body = Path(args.message_file).read_text(encoding="utf-8")
    raw_body = body
    if args.external and body is not None:
        body = external_message(explicit_actor, body)
    if command in {"create", "fork", "resume"} and body is None and (args.wait or args.reply_to or args.consumer):
        raise RuntimeFailure("--wait/--reply-to/--consumer require a message")
    if command == "send" and args.mode == "queue" and (args.wait or args.reply_to):
        raise RuntimeFailure("Native queue has no turn ID yet; wait/read the resulting turn separately")

    node_arg = getattr(args, "node", None)
    if node_arg == "all" and command not in {"list", "find", "doctor"}:
        raise UsageFailure("--node all is only supported for read-only discovery commands: list, find, doctor, node inventory")

    # Fast check whether multi-node resolution is needed at all (preserves zero-overhead single-machine path).
    registry: NodeRegistry | None = None
    if node_arg is not None or (
        command == "wait"
        and any(":" in item for item in (*args.thread, *args.name, *args.inbox))
    ):
        registry = NodeRegistry.load(
            home=args.home,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            bus_only=command in {"inbox", "mail", "commit"} or (command == "gc" and args.bus_only)
            or (command == "wait" and not args.thread and not args.name),
        )

    request_id = getattr(args, "request_id", None) or str(uuid.uuid4())

    # Multi-node read-only fan-out (`--node all`)
    if node_arg == "all" and registry is not None:
        async def _local_fanout():
            local_args = argparse.Namespace(**{**vars(args), "node": None})
            try:
                res = await run(local_args, commit_callbacks=commit_callbacks)
                return {"node": registry.local_node_id, "ok": True, **res}
            except Exception as error:
                return {"node": registry.local_node_id, "ok": False, "error": str(error)}

        async def _remote_fanout(spec):
            try:
                res = await _dispatch_remote_command(
                    args, registry, spec, actor=actor, explicit_actor=explicit_actor, body=raw_body, request_id=request_id
                )
                return {"node": spec.name, "ok": True, **res}
            except Exception as error:
                return {"node": spec.name, "ok": False, "error": str(error)}

        per_node = list(await asyncio.gather(_local_fanout(), *(_remote_fanout(s) for s in registry.list_nodes())))
        if command == "list":
            merged_threads = []
            for entry in per_node:
                if entry.get("ok"):
                    for row in entry.get("threads") or []:
                        merged_threads.append({**row, "node": entry["node"]})
            return {"nodes": per_node, "threads": merged_threads}
        return {"nodes": per_node}

    # Single remote node routing (non-wait commands)
    if node_arg is not None and command != "wait" and registry is not None:
        is_layer2 = command in {"mail", "inbox"}
        remote_spec = registry.resolve_layer2(node_arg) if is_layer2 else registry.resolve_layer1(node_arg)
        if remote_spec is not None:
            return await _dispatch_remote_command(
                args, registry, remote_spec, actor=actor, explicit_actor=explicit_actor, body=raw_body, request_id=request_id
            )

    is_multi_wait = False
    if command == "wait":
        if not args.thread and not args.name and not args.inbox:
            raise UsageFailure("Specify at least one --thread, --name, or --inbox")
        if args.inbox_kind and not args.inbox:
            raise UsageFailure("--inbox-kind requires --inbox")
        if args.doorbell and not args.inbox:
            raise UsageFailure("--doorbell requires --inbox")
        if args.no_advance and not args.consumer:
            raise UsageFailure("--no-advance requires --consumer")
        if args.peek and not args.consumer:
            raise UsageFailure("--peek requires --consumer")

        local_threads, local_names, local_inboxes, remote_targets = args.thread, args.name, args.inbox, {}
        if registry is not None:
            local_threads, local_names, local_inboxes, remote_targets = _wait_targets(args, registry, node_arg)

        if remote_targets:
            if args.turn:
                raise UsageFailure("--turn is only supported for single-thread local wait")
            local_tasks_obj = None
            local_rows: list[dict] = []
            if local_threads or local_names or local_inboxes:
                rt_local = Runtime(
                    args.home,
                    args.binary,
                    args.app_socket,
                    state_dir=getattr(args, "state_dir", None),
                    bus_dir=getattr(args, "bus_dir", None),
                    config_path=args.config_file,
                    bus_only=not (local_threads or local_names),
                )
                local_tasks_obj = Tasks(rt_local)
                for tid in local_threads:
                    local_rows.append(await local_tasks_obj.resolve(thread=tid, provider=args.provider))
                for title in local_names:
                    local_rows.append(await local_tasks_obj.resolve(name=title, provider=args.provider))
            return await wait_across_nodes(
                registry=registry,
                local_tasks=local_tasks_obj,
                local_rows=local_rows,
                local_inboxes=local_inboxes,
                remote_targets=remote_targets,
                inbox_kinds=args.inbox_kind,
                markers=args.wake_on_marker,
                marker_mode=args.marker_match,
                consumer=args.consumer,
                no_advance=args.no_advance,
                timeout=args.timeout,
                idle_timeout=args.idle_timeout,
                sender=explicit_actor if args.external else actor,
                external=args.external,
                commit_callbacks=commit_callbacks,
                delivery_checks=delivery_checks,
                peek=args.peek,
                provider=args.provider,
                doorbell_mode=args.doorbell,
            )

        is_multi_wait = (
            (len(args.thread) + len(args.name) != 1)
            or bool(args.inbox or args.wake_on_marker or args.consumer or args.idle_timeout or args.no_advance or args.peek)
        )
        if args.turn and is_multi_wait:
            raise UsageFailure(
                "--turn is only supported for single-thread wait without multi-target, inbox, marker, consumer, or idle-timeout options"
            )

    if command == "inbox":
        if args.inbox_command == "list":
            if args.unread_only and not args.consumer:
                raise UsageFailure("--unread-only requires --consumer")
            if args.limit is not None and args.limit < 0:
                raise UsageFailure("--limit must be nonnegative")
        elif args.inbox_command == "ack" and args.seq is not None and args.seq < 0:
            raise UsageFailure("--seq must be nonnegative")

    if command == "gc":
        validate_gc_days(args.max_age_days, args.trim_inbox_days)

    needs_binary = not (
        command in {"inbox", "mail", "gc", "commit"}
        or (command == "wait" and not args.thread and not args.name)
    )
    runtime = Runtime(
        args.home,
        args.binary,
        args.app_socket,
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
        bus_only=not needs_binary,
        resolve_legacy_state=(command == "gc" and not args.bus_only)
        or (command == "commit" and not args.token.strip().startswith("cmt-bus-")),
    )
    tasks = Tasks(runtime)
    description = {
        k: v
        for k, v in vars(args).items()
        if k not in {"request_id", "wait", "reply_to", "timeout", "consumer", "format", "config_file"}
    }
    if actor is not None:
        description["actor"] = actor
    if body is not None:
        description["message"] = body

    if command == "commit":
        return await tasks.commit_wait(args.token)

    if command == "gc":
        if not args.bus_only:
            private_dir(runtime.state)
            private_dir(runtime.bus_dir)
        return run_gc(
            runtime.state,
            runtime.doorbell_dir,
            bus_dir=runtime.bus_dir,
            bus_only=args.bus_only,
            shared_fs=runtime.shared_bus,
            node_id=runtime.node_id,
            max_age_days=args.max_age_days,
            trim_inbox_days=args.trim_inbox_days,
            dry_run=args.dry_run,
        )

    if command == "mail":
        scope = _resolve_scope(args)
        if args.mail_command == "send":
            if not actor:
                raise UsageFailure("mail send requires an identity via --as, --sender, or HMUX_AGENT")
            tasks.presence.touch(actor, armed=False)
            mail_body = args.body
            if args.body_file:
                mail_body = Path(args.body_file).read_text(encoding="utf-8")
            return await tasks.mail.send(
                scope=scope,
                sender=actor,
                to=args.to or None,
                broadcast=args.broadcast,
                allow_new=args.allow_new,
                priority=args.priority,
                subject=args.subject,
                body=mail_body,
                refs=args.refs,
                in_reply_to=args.in_reply_to,
                reply_all=args.reply_all,
                request_id=args.request_id,
                notify_inbox=args.notify_inbox,
                inbox_store=tasks.inboxes if args.notify_inbox else None,
            )
        if args.mail_command == "check":
            if not actor:
                raise UsageFailure("mail check requires a reader identity via --as, --sender, or HMUX_AGENT")
            if args.limit < 0:
                raise UsageFailure("--limit must be nonnegative")
            tasks.presence.touch(actor, armed=False)
            return await tasks.mail.check(scope=scope, reader=actor, limit=args.limit)
        if args.mail_command == "list":
            if not actor:
                raise UsageFailure("mail list requires a reader identity via --as, --sender, or HMUX_AGENT")
            tasks.presence.touch(actor, armed=False)
            return await tasks.mail.list_mail(
                scope=scope,
                reader=actor,
                state=args.mail_state,
                priority=args.priority,
                broadcast_only=args.broadcast_only,
                limit=args.limit,
            )
        if args.mail_command == "read":
            return tasks.mail.read_mail(scope=scope, mail_id=args.mail_id)
        if not actor:
            raise UsageFailure("mail ack requires a reader identity via --as, --sender, or HMUX_AGENT")
        tasks.presence.touch(actor, armed=False)
        return await tasks.mail.ack(
            scope=scope,
            reader=actor,
            mail_id=args.mail_id,
            through_seq=args.through_seq,
            broadcast_only=args.broadcast_only,
            note=args.note,
        )

    if command == "inbox":
        if args.inbox_command == "push":
            payload = _inbox_payload(args)
            if actor:
                tasks.presence.touch(actor, channels=[args.channel], armed=False)
            push_desc = {
                "command": "inbox.push",
                "channel": args.channel,
                "kind": args.kind,
                "summary": args.summary,
                "sender": actor,
                "thread": args.thread,
                "phase": args.phase,
                "detailsPath": args.details_path,
                "payload": payload,
            }
            return await tasks.mutate(
                request_id,
                push_desc,
                lambda: tasks.inboxes.push(
                    args.channel,
                    kind=args.kind,
                    summary=args.summary,
                    sender=actor,
                    thread_id=args.thread,
                    phase=args.phase,
                    details_path=args.details_path,
                    payload=payload,
                    request_id=request_id,
                    recover_legacy_request=bool(args.request_id) and runtime.bus_dir != runtime.state,
                ),
                bus_only=True,
            )
        if args.inbox_command == "list":
            cursor_seq = None
            after_seq = 0
            if args.consumer:
                cursor_data = tasks.cursors.load(args.consumer)
                cursor_seq = int((cursor_data["inboxes"].get(args.channel) or {}).get("lastSeq") or 0)
                if args.unread_only:
                    after_seq = cursor_seq
            messages, high_seq = tasks.inboxes.read(
                args.channel, after_seq=after_seq, kinds=args.kind or None, limit=args.limit,
            )
            return {
                "channel": args.channel,
                "lastSeq": high_seq,
                "cursorSeq": cursor_seq,
                "messages": messages,
            }
        seq = tasks.inboxes.latest_seq(args.channel) if args.latest else args.seq
        return await tasks.cursors.ack_inbox(args.consumer, args.channel, seq)

    if command in {"doctor", "server"}:
        if command == "doctor" or args.server_command == "status":
            rows = await runtime.status()
            if getattr(args, "provider", None):
                rows = [r for r in rows if r["provider"] == args.provider]
            out = {
                "version": __version__,
                "node": runtime.node_id,
                "bus": runtime.bus_name,
                "sharedBus": runtime.shared_bus,
                "home": str(runtime.home),
                "stateDirectory": str(runtime.state),
                "busDirectory": str(runtime.bus_dir),
                "stateSource": runtime.state_source,
                "configFile": str(runtime.config_file),
                "binary": runtime.binary,
                "runtimeDirectory": str(runtime.run),
                "inboxChannelCount": len(tasks.inboxes.known_channels()),
                "mailScopes": tasks.mail.list_scopes(),
                "presenceCount": len([p for p in tasks.presence.list_instances() if p["status"] != "stale"]),
                "servers": rows,
            }
            warnings: list[str] = []
            codex_net_fs = detect_network_fs(runtime.home)
            if codex_net_fs:
                warnings.append(
                    f"CODEX_HOME ({runtime.home}) resides on network filesystem '{codex_net_fs}'; "
                    f"never share CODEX_HOME across concurrent hosts"
                )
            state_net_fs = detect_network_fs(runtime.state)
            if state_net_fs and runtime.bus_dir == runtime.state and runtime.shared_bus:
                warnings.append(
                    f"stateDir ({runtime.state}) is on network filesystem '{state_net_fs}' and shared with busDir; "
                    f"set a node-local stateDir separate from shared busDir"
                )
            if warnings:
                out["warnings"] = warnings
            meta = _install_meta()
            if meta is not None:
                out["installMeta"] = meta
            return out

        async def server_operation():
            if args.server_command == "ensure":
                return asdict(await runtime.endpoint(args.provider))
            return await runtime.stop(args.provider)

        return await tasks.mutate(request_id, description, server_operation)
    if command in {"list", "find"}:
        rows = await tasks.list(args.provider, args.archived)
        if command == "find":
            return {"thread": select_name(rows, args.name)}
        if args.name:
            rows = [r for r in rows if args.name.casefold() in (r.get("name") or "").casefold()]
        return {"threads": rows}
    if command == "wait":
        if not is_multi_wait:
            row = await tasks.resolve(local_threads[0] if local_threads else None, local_names[0] if local_names else None, args.provider)
            return await tasks.wait(row, args.turn, args.timeout)
        rows = []
        for tid in local_threads:
            rows.append(await tasks.resolve(thread=tid, provider=args.provider))
        for title in local_names:
            rows.append(await tasks.resolve(name=title, provider=args.provider))
        return await tasks.wait_multi(
            rows,
            inboxes=local_inboxes,
            inbox_kinds=args.inbox_kind,
            markers=args.wake_on_marker,
            marker_mode=args.marker_match,
            consumer=args.consumer,
            no_advance=args.no_advance,
            peek_only=args.peek,
            actor=actor,
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            commit_callbacks=commit_callbacks,
            delivery_checks=delivery_checks,
            doorbell_mode=args.doorbell,
        )
    source = None
    if command == "fork":
        source = await tasks.resolve(args.thread, args.name)
    elif command != "create":
        row = await tasks.resolve(args.thread, args.name, args.provider)
    destination = await tasks.resolve(thread=args.reply_to) if getattr(args, "reply_to", None) else None
    context = {}
    for attr, field in [("context_window", "model_context_window"), ("auto_compact_token_limit", "model_auto_compact_token_limit")]:
        if getattr(args, attr, None) is not None:
            context[field] = getattr(args, attr)
    if command in {"create", "fork"}:
        result = await tasks.mutate(
            request_id,
            description,
            lambda: tasks.create(
                provider=args.provider,
                source=source,
                title=args.title,
                cwd=args.cwd,
                model=args.model,
                effort=args.effort,
                context=context,
            ),
        )
        row = {"id": result["threadId"], "modelProvider": result["provider"]}
    elif command == "resume":
        result = await tasks.mutate(
            request_id,
            description,
            lambda: tasks.resume(row, model=args.model, effort=args.effort, context=context),
        )
    elif command == "read":
        return {"thread": await tasks.read(row)}
    elif command == "interrupt":
        return await tasks.mutate(request_id, description, lambda: tasks.interrupt(row, args.turn))
    elif command == "reply":
        source = await tasks.resolve(thread=args.source)
        if args.wait:
            state = await tasks.wait(source, args.turn, args.timeout)
            if state["status"] not in TERMINAL:
                return state
        return await tasks.reply(row, source, args.turn, request_id=request_id)
    else:
        result = {}
    if body is not None:
        send_id = request_id if command == "send" else request_id + ":send"
        consumer = getattr(args, "consumer", None)
        receipt = await tasks.mutate(
            send_id,
            {
                "command": "send",
                "thread": row["id"],
                "body": body,
                "mode": getattr(args, "mode", "followup"),
                "model": args.model,
                "effort": args.effort,
            },
            lambda: tasks.send(
                row,
                body,
                mode=getattr(args, "mode", "followup"),
                model=args.model,
                effort=args.effort,
                message_id=send_id,
                consumer=consumer,
            ),
        )
        result = {**result, **receipt}
        if destination:
            result.update(tasks.launch_watcher(row, receipt["turnId"], destination, send_id, timeout=0))
        if args.wait:
            result.update(await tasks.wait(row, receipt["turnId"], args.timeout))
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    commit_callbacks = []
    delivery_checks = []
    try:
        result = asyncio.run(run(args, commit_callbacks=commit_callbacks, delivery_checks=delivery_checks))
        output = _render_output(args, result)
        for check in delivery_checks:
            check()
        # ASCII JSON survives Windows legacy console encodings; JSON decoders
        # recover the original Unicode titles, messages and paths exactly.
        print(output, flush=True)
        for callback in commit_callbacks:
            callback()
        return status_code(result)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except DeliveryUnknownError as error:
        print(json.dumps(error.to_dict(), ensure_ascii=True), file=sys.stderr)
        return 7
    except RemoteRpcError as error:
        print(json.dumps({"error": str(error), "errorType": error.error_type, "node": error.node}, ensure_ascii=True), file=sys.stderr)
        return error.exit_code
    except (UsageFailure, ConsumerBusyError, MailUsageError, InboxUsageError, ConfigUsageError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 2
    except (RuntimeFailure, ConfigError, RpcError, TransportError, OSError, ValueError, TimeoutError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"error": "Client interrupted; native task may still be running. Read before resending."}), file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
