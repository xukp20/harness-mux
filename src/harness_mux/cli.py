"""One CLI for local & multi-node agent messaging (inbox/mail) and provider-isolated Codex tasks."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import os
import shlex
import subprocess
from pathlib import Path
import sys
import uuid

from . import __version__, agy_app, cleanup, codex_queue, delivery, digest, fork_boundary, handoff, history_search, organization, queue_cli, sections, ui
from .attribution import Attribution, add_parser as add_prefix_argument, fingerprint_fields, validate_override
from .config import (
    ConfigError,
    ConfigUsageError,
    DEFAULT_PROVIDER_MODES,
    DOORBELL_MODES,
    VALID_DRIVER_PERMISSION_MODES,
    clear_config_fields,
    clear_state_dir,
    edit_setting,
    format_config_text,
    normalize_harness_name,
    redact_drivers_config,
    remove_node_config,
    resolve_state_dir,
    save_config_fields,
    save_node_config,
    save_state_dir,
)
from .drivers import (
    DriverDeliveryUnknownError,
    DriverRegistry,
    HarnessNotInstalledError,
    SessionOverlayStore,
    UnsupportedCapabilityError,
    resolve_driver_route,
    run_driver_worker,
    wait_driver_sessions,
)
from .drivers.base import decorate_fork_result
from .drivers import acp_v1
from .drivers.codex import validate_permission_mode, validate_service_tier
from .drivers.detached import select_last_turn, select_turn, validate_detached_effort
from .drivers.runner import wait_for_turn_completion
from .drivers.wait import session_cursor_key
from .drivers.watch import (
    extract_quiet_text,
    format_doctor_text,
    format_list_text,
    format_models_text,
    quiet_warnings,
    format_read_text,
    format_status_text,
    format_turn_result_text,
    watch_codex_thread,
    watch_local_driver_session,
    watch_remote_driver_session,
)
from .gc import format_gc_text, run_gc, validate_gc_days
from .harnesses import commands as harness_commands
from .inbox import ConsumerBusyError, CursorStore, InboxUsageError, format_inbox_list_text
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
    SECTIONS,
    SshTransport,
    build_local_inventory,
    organization_requirements,
    probe_node,
    prefix_requirements,
    protected_codex_send,
    require_remote_features,
    strict_request,
    run_rpc_stdio,
    wait_across_nodes,
)
from .runtime import Runtime, RuntimeFailure, build_doctor_report, doorbell_base
from .state import env_get, private_dir, read_json
from .tasks import Tasks, TERMINAL, THREAD_OPERATIONS, run_watcher, select_name, validate_native_command
from .transport import RpcError, TransportError
from .tunnel import (
    TunnelUsageError,
    format_tunnel_down_text,
    format_tunnel_list_text,
    format_tunnel_setup_text,
    format_tunnel_status_text,
    format_tunnel_up_text,
    run_tunnel_setup,
    run_tunnel_watcher,
    tunnel_down,
    tunnel_list,
    tunnel_status,
    tunnel_up,
)
from .tunnel_autostart import (
    autostart_status,
    format_autostart_text,
    install_tunnel_autostart,
    run_tunnel_service_foreground,
    uninstall_tunnel_autostart,
)
from .upgrade import (
    UpgradeError,
    UpgradeUsageError,
    add_upgrade_arguments,
    format_upgrade_text,
    run_local_upgrade,
    run_remote_push_upgrade,
)


class UsageFailure(RuntimeFailure):
    """Invalid semantic CLI argument combination (maps to exit code 2)."""


def parser():
    p = argparse.ArgumentParser(
        description="Local & multi-node agent collaboration bus (inbox/mail) and provider-isolated Codex tasks"
    )
    p.add_argument("-V", "--version", action="version", version=f"harness-mux {__version__}")
    p.add_argument("--home")
    p.add_argument("--config-file", help="Override user config file (or set HMUX_CONFIG_FILE)")
    p.add_argument("--state-dir", help="Override persistent node-local state directory (or set HMUX_STATE_DIR)")
    p.add_argument("--bus-dir", help="Override Layer 2 bus directory (or set HMUX_BUS_DIR)")
    p.add_argument("--node", help="Target node name (default: HMUX_NODE or local; use 'local' to force local, 'all' for read-only discovery)")
    p.add_argument("--binary")
    p.add_argument("--app-socket")
    p.add_argument("--external", action="store_true")
    p.add_argument("--as", dest="as_agent", help="Symmetric agent identity (or set HMUX_AGENT)")
    p.add_argument("--sender", help="Backward-compatible alias for --as")
    commands = p.add_subparsers(dest="command", required=True)
    agy_app.add_parser(commands)
    digest.add_parser(commands)
    ui.add_parser(commands)
    queue_cli.add_parser(commands)
    handoff.add_parser(commands)
    history_search.add_parser(commands)

    def target(q, *, manifest=False, required=True):
        group = q.add_mutually_exclusive_group(required=required)
        group.add_argument("--thread")
        group.add_argument("--session")
        group.add_argument("--name")
        if manifest:
            group.add_argument("--manifest", metavar="PATH", help="Restore a cleanup manifest on the target node")
        q.add_argument("--provider")
        q.add_argument("--harness", help="Target Layer 1 harness (codex [default], claude, pi, agy, dsh, opencode, acp)")

    def exact_target(q):
        group = q.add_mutually_exclusive_group(required=True)
        group.add_argument("--thread")
        group.add_argument("--session", help="[NODE:]HARNESS:ID")
        q.set_defaults(harness=None)

    def tags(q):
        q.add_argument("--tag", dest="tags", action="append", default=argparse.SUPPRESS,
                       help="Case-sensitive tag (repeatable)")

    def mutation(q):
        q.add_argument("--request-id")

    def config(q, context=True):
        q.add_argument("--model")
        q.add_argument("--effort", help="none | minimal | low | medium | high | xhigh | max | ultra | persistent or a custom Codex effort")
        q.add_argument("--service-tier", help="Codex service tier (e.g. fast, priority, ultrafast, flex, default)")
        if context:
            q.add_argument("--context-window", type=int)
            q.add_argument("--auto-compact-token-limit", type=int)

    def message(q, required=False, *, detached=True):
        # Allow combining `--message-file <path|->` with `--message "<extra instruction>"` (concatenated cleanly).
        add_prefix_argument(q)
        if not required:
            q.add_argument("--mode", choices=["queue"], default=argparse.SUPPRESS)
        q.add_argument("--message")
        q.add_argument("--message-file", help="Read prompt from file path, or '-' for stdin")
        q.add_argument("--wait", action="store_true")
        q.add_argument("--reply-to", help="Authorized destination thread ID")
        if detached:
            q.add_argument("--notify-failure", metavar="THREAD", default=argparse.SUPPRESS,
                           help="Notify a local Codex thread if this non-Codex turn fails")
        q.add_argument("--timeout", type=float, default=3600)
        q.add_argument("--consumer", help="Anchor consumer cursor to this send before delivery")

    doc_p = commands.add_parser("doctor")
    doc_p.add_argument("--format", choices=["json", "text"], default="json")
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
        q.add_argument("--harness", help="Filter by harness (codex [default], claude, pi, agy, dsh, opencode, acp, or 'all' for list)")
        q.add_argument("--archived", action="store_true")
        if name == "list":
            tags(q)
            q.add_argument("--origin", choices=organization.VALID_ORIGINS, default=argparse.SUPPRESS)
            q.add_argument("--limit", type=int, help="Limit returned rows (newest first)")
            q.add_argument("--format", choices=["json", "text"], default="json")
    q = commands.add_parser("rename", help="Rename a session by exact ID")
    exact_target(q)
    q.add_argument("--title", required=True)
    mutation(q)
    section = commands.add_parser("section", help="Manage Codex sections").add_subparsers(
        dest="section_command", required=True)
    section.add_parser("list")
    q = section.add_parser("create")
    q.add_argument("--name", required=True)
    mutation(q)
    q = section.add_parser("move")
    exact_target(q)
    q.add_argument("--section", required=True, metavar="NAME|id:UUID")
    mutation(q)
    q = commands.add_parser("models", help="List models from the reachable Codex catalog")
    q.add_argument("--provider")
    q.add_argument("--node", dest="models_node")
    q.add_argument("--format", choices=["json", "text"], default="json")
    q = commands.add_parser("cleanup", help="Preview eligible Codex threads or archive them with --apply")
    tags(q)
    q.add_argument("--apply", action="store_true")
    mutation(q)
    q.add_argument("--format", choices=["json", "text"], default="json")
    for name in THREAD_OPERATIONS:
        description = ("Request compaction of one idle, loaded Codex thread. May incur model charges. "
                       "Success confirms acceptance only, completion is unknown." if name == "compact"
                       else f"{name.capitalize()} one Codex thread.")
        q = commands.add_parser(name, help=description, description=description)
        target(q, manifest=name == "unarchive")
        mutation(q)
    for name in ["create", "fork"]:
        guidance = ("Without a message, Codex only creates a branch. Claude and Pi automatically send "
                    "'Continue from forked context.' as the first turn, which may incur charges."
                    if name == "fork" else None)
        q = commands.add_parser(name, description=guidance, help=guidance)
        if name == "fork":
            target(q)
            fork_boundary.add_parser(q)
        else:
            q.add_argument("--backend", choices=("cli", "app"), help="Antigravity backend for a new agy session")
            q.add_argument("--app-project", help="Antigravity App project name or UUID (requires --harness agy --backend app)")
            q.add_argument("--provider")
            q.add_argument("--harness", help="Target Layer 1 harness (codex [default], claude, pi, agy, dsh, opencode, acp)")
            acp_v1.add_parser(q)
            q.add_argument("--agent", help="ACP agent profile name (used with --harness acp, e.g. cursor, opencode, copilot, gemini-cli, qwen, droid)")
            q.add_argument("--ephemeral", action="store_true", help="Purge overlay state automatically once turn finishes")
            q.add_argument("--format", choices=["json", "text", "quiet"], default="json")
        q.add_argument("--permission-mode", choices=VALID_DRIVER_PERMISSION_MODES)
        q.add_argument("--title")
        tags(q)
        q.add_argument("--section", default=argparse.SUPPRESS, metavar="NAME|id:UUID|none", help="Codex only")
        q.add_argument("--cwd")
        config(q)
        message(q)
        mutation(q)
    q = commands.add_parser("resume")
    target(q)
    config(q)
    message(q, detached=False)
    mutation(q)
    q = commands.add_parser("send")
    codex_queue.add_turn_tier_argument(q)
    acp_v1.add_parser(q)
    target(q)
    config(q, context=False)
    q.add_argument("--permission-mode", choices=VALID_DRIVER_PERMISSION_MODES)
    message(q, required=True)
    q.add_argument("--mode", choices=["followup", "start", "steer", "queue"], default="followup")
    q.add_argument("--format", choices=["json", "text", "quiet"], default="json")
    mutation(q)
    for name in ["read", "interrupt", "status"]:
        q = commands.add_parser(name)
        target(q, required=(name != "read"))
        if name == "read":
            q.add_argument("--limit", type=int, help="Recent Codex turns (0: metadata only) or driver events (0: unlimited)")
            q.add_argument("--last", action="store_true", help="Only the latest turn, including all available driver events")
            q.add_argument("--turn", help="Filter non-Codex driver events to a specific turn ID")
            q.add_argument("--request-id", help="Read a specific non-Codex turn resolved by request ID receipt")
            q.add_argument("--cursor", help="Read events incrementally after an opaque cursor")
            q.add_argument("--format", choices=["json", "text", "quiet"], default="json")
        if name == "status":
            q.add_argument("--format", choices=["json", "text"], default="json")
        if name == "interrupt":
            q.add_argument("--turn")
            mutation(q)
    wq = commands.add_parser(
        "watch",
        help="Read-only live event stream for a session or thread (zero lease, never mutates cursors)",
    )
    target(wq)
    wq.add_argument("--cursor", help="Resume streaming from an opaque cursor returned by `read` or `watch`")
    wq.add_argument("--format", choices=["text", "json", "quiet"], default="text")
    wq.add_argument("--timeout", type=float, default=0.0, help="Optional timeout in seconds (0 = until terminal state)")
    wq.add_argument("--follow", action="store_true", help="Keep watching across future turns until Ctrl+C or timeout")
    q = commands.add_parser("wait")
    q.add_argument("--as", dest="sub_as", help="Agent identity for presence/attribution (or global --as / HMUX_AGENT)")
    q.add_argument("--thread", action="append", default=[])
    q.add_argument("--session", action="append", default=[])
    q.add_argument("--name", action="append", default=[])
    q.add_argument("--harness", help="Default harness for --session targets")
    q.add_argument("--provider")
    q.add_argument("--turn")
    q.add_argument("--request-id", help="Wait for one specific non-Codex turn resolved by request ID receipt")
    q.add_argument("--from-now", action="store_true", help="Start an ephemeral session wait from current lastSeq instead of replaying older turns")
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
    msend.add_argument("--body")
    msend.add_argument("--body-file", help="Read mail body from file path, or '-' for stdin")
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
    nadd.add_argument("--remote-command", help="Command to invoke Harness Mux on remote host (e.g. 'python3 /abs/run.py')")
    nadd.add_argument("--remote-os", choices=["auto", "posix", "windows"], default="auto")
    nadd.add_argument("--bus", help="Shared Layer 2 bus name (only when sharing CephFS/NFSv4 busDir)")
    nadd.add_argument("--codex-home", help="Optional remote CODEX_HOME override (must be node-local)")
    nadd.add_argument("--state-dir", dest="remote_state_dir", help="Optional remote Layer 1 stateDir override")
    nadd.add_argument("--bus-dir", dest="remote_bus_dir", help="Optional remote Layer 2 busDir override")
    nadd.add_argument("--remote-config-file", dest="remote_config_file", help="Optional remote config.json override")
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
    cfg_set.add_argument("setting", nargs="?")
    cfg_set.add_argument("value", nargs="?")
    cfg_set.add_argument("--state-dir", dest="config_state_dir", help="Persistent custom state directory")
    cfg_set.add_argument("--bus-dir", dest="config_bus_dir", help="Persistent Layer 2 bus directory (shareable on CephFS/NFSv4)")
    cfg_set.add_argument("--bus", dest="config_bus", help="Logical shared bus name")
    cfg_set.add_argument("--node-id", dest="config_node_id", help="Explicit logical node ID for this host")
    cfg_set.add_argument("--socket-dir")
    cfg_set.add_argument("--doorbell-mode", choices=DOORBELL_MODES)
    cfg_set.add_argument(
        "--default-provider-mode",
        choices=("managed", "app-only", "auto"),
        metavar="{managed,app-only}",
        help="Default Codex provider routing when App control socket is unavailable (managed [default], app-only)",
    )
    cfg_set.add_argument(
        "--allow-tunnel-registration",
        choices=("true", "false"),
        help="Allow ephemeral reverse tunnels to register in registered-nodes.json on this bridge host",
    )
    cfg_set.add_argument("--agy-backend", choices=("cli", "app"), help="Default for new agy sessions")
    cfg_set.add_argument("--agy-app-project", help="Default Antigravity App project name or UUID for new agy App sessions")
    cfg_set.add_argument(
        "--driver-binary",
        action="append",
        default=[],
        metavar="HARNESS=PATH",
        help="Override binary path for a Layer 1 harness driver (e.g. claude=/path/to/claude)",
    )
    cfg_set.add_argument(
        "--driver-permission-mode",
        action="append",
        default=[],
        metavar="HARNESS=MODE",
        help="Default --permission-mode for a Layer 1 harness driver",
    )
    cfg_set.add_argument(
        "--driver-log-retention-days",
        action="append",
        default=[],
        metavar="HARNESS=DAYS",
        help="Log retention days for a Layer 1 harness driver",
    )
    cfg_unset = cfg.add_parser("unset")
    cfg_unset.add_argument("setting", nargs="?")
    cfg_unset.add_argument("--state-dir", dest="unset_state_dir", action="store_true", help="Remove configured stateDir")
    cfg_unset.add_argument("--bus-dir", dest="unset_bus_dir", action="store_true", help="Remove configured busDir")
    cfg_unset.add_argument("--bus", dest="unset_bus", action="store_true", help="Remove configured bus name")
    cfg_unset.add_argument("--node-id", dest="unset_node_id", action="store_true", help="Remove configured nodeId")
    cfg_unset.add_argument("--socket-dir", action="store_true")
    cfg_unset.add_argument("--doorbell-mode", action="store_true")
    cfg_unset.add_argument("--default-provider-mode", action="store_true", help="Reset defaultProviderMode to managed")
    cfg_unset.add_argument("--allow-tunnel-registration", action="store_true", help="Reset allowTunnelRegistration to false")
    cfg_unset.add_argument("--driver", dest="clear_driver", help="Clear configured overrides for a Layer 1 harness driver")
    harness_commands.add_parsers(commands)

    tun = commands.add_parser("tunnel", help="On-demand OpenSSH loopback-only reverse tunnel manager").add_subparsers(
        dest="tunnel_command", required=True
    )
    tsetup = tun.add_parser("setup", help="Inspect prerequisites and prepare a reverse SSH tunnel profile")
    tsetup.add_argument("bridge", help="Bridge SSH host alias or user@host")
    tsetup.add_argument("--name", help="Tunnel profile / logical node name")
    tsetup.add_argument("--remote-port", type=int, help="Loopback port on bridge (1024-65535)")
    tsetup.add_argument("--local-port", type=int, default=22, help="Local sshd port (default: 22)")
    tsetup.add_argument("--peer", dest="peers", action="append", default=[], help="Peer SSH alias (or alias:port) that will jump through bridge")
    tsetup.add_argument("--bridge-pubkey", help="Bridge SSH public key line to authorize for Direction 2 inbound access")
    tsetup.add_argument("--bridge-pubkey-file", help="Path to file containing bridge SSH public key line")
    tsetup.add_argument("--local-host-key", dest="local_host_keys", action="append", default=[], help="Local sshd host public key line to pin on bridge")
    tsetup.add_argument("--local-host-key-file", dest="local_host_key_files", action="append", default=[], help="Path to local sshd host .pub file to pin on bridge")
    tsetup.add_argument("--dry-run", action="store_true", help="Compute setup plan and planHash without mutating files")
    tsetup.add_argument("--yes", action="store_true", help="Confirm non-interactive execution (requires --accept-plan-hash)")
    tsetup.add_argument("--accept-plan-hash", help="Exact planHash reviewed in --dry-run output")
    tsetup.add_argument("--allow-remote-mutations", action="store_true", help="Allow managed bridge ~/.ssh/hmux-tunnels.conf and hmux_known_hosts updates")
    tsetup.add_argument("--print-ssh-config", action="store_true", help="Print copyable SSH config block instead of mutating ~/.ssh/config")
    tsetup.add_argument("--no-probe-bridge", action="store_true", help="Skip live SSH probe of bridge during planning")
    tsetup.add_argument("--format", choices=["json", "text"], default="json")

    tup = tun.add_parser("up", help="Start an on-demand loopback-only reverse SSH tunnel")
    tup.add_argument("target", nargs="?", help="Saved profile name or bridge SSH host")
    tup.add_argument("--bridge", help="Explicit bridge SSH host")
    tup.add_argument("--name", help="Tunnel profile / state name")
    tup.add_argument("--remote-port", type=int, help="Loopback port on bridge (1024-65535)")
    tup.add_argument("--local-port", type=int, help="Local sshd port (default: 22)")
    tup.add_argument("--ssh-option", dest="ssh_options", action="append", default=[], help="OpenSSH -o Key=Value option")
    tup.add_argument("--unsafe-ssh-options", action="store_true", help="Allow SSH options outside the default safe allowlist")
    tup.add_argument("--isolated-ssh-config", action="store_true", help="Launch ssh with minimal isolated -F config instead of ~/.ssh/config")
    tup.add_argument("--allow-non-loopback", action="store_true", help="Allow tunnel startup even if bridge sshd permits non-loopback bind")
    tup.add_argument("--skip-bridge-checks", action="store_true", help="Skip pre-flight and post-bind bridge listener verification")
    tup.add_argument("--reconnect", action="store_true", help="Attach a lightweight detached watcher with exponential backoff")
    tup.add_argument("--register-as", help="Register ephemeral node on bridge via tunnel.register RPC")
    tup.add_argument("--bridge-ssh-alias", help="Bridge-side ~/.ssh/config Host alias to register as target")
    tup.add_argument("--require-register", action="store_true", help="Fail and tear down tunnel if bridge registration fails")
    tup.add_argument("--remote-user", help="Local OS username peers should SSH in as")
    tup.add_argument("--remote-os", choices=["auto", "posix", "windows"], default="auto")
    tup.add_argument("--connect-timeout", type=float, default=8.0)
    tup.add_argument("--format", choices=["json", "text"], default="json")

    tdown = tun.add_parser("down", help="Stop one or all active reverse tunnels")
    tdown.add_argument("name", nargs="?", help="Tunnel name to stop")
    tdown.add_argument("--all", dest="all_tunnels", action="store_true", help="Stop all tracked tunnels")
    tdown.add_argument("--keep-registered", action="store_true", help="Skip tunnel.deregister RPC on bridge")
    tdown.add_argument("--format", choices=["json", "text"], default="json")

    tstatus = tun.add_parser("status", help="Inspect status of one or all reverse tunnels")
    tstatus.add_argument("name", nargs="?", help="Optional tunnel name")
    tstatus.add_argument("--format", choices=["json", "text"], default="json")

    tlist = tun.add_parser("list", help="List tracked reverse tunnels and saved profiles")
    tlist.add_argument("--format", choices=["json", "text"], default="json")

    tauto = tun.add_parser("autostart", help="Opt-in user-level OS autostart for persistent reverse tunnels").add_subparsers(
        dest="autostart_command", required=True
    )
    tainst = tauto.add_parser("install", help="Preview or install user-level OS autostart (launchd / Windows HKCU Run / systemd --user)")
    tainst.add_argument("target", nargs="?", help="Saved profile name or bridge SSH host")
    tainst.add_argument("--bridge", help="Explicit bridge SSH host")
    tainst.add_argument("--name", help="Service & tunnel name")
    tainst.add_argument("--remote-port", type=int, help="Loopback port on bridge (1024-65535)")
    tainst.add_argument("--local-port", type=int, help="Local sshd port (default: 22)")
    tainst.add_argument("--ssh-option", dest="ssh_options", action="append", default=[], help="OpenSSH -o Key=Value option")
    tainst.add_argument("--unsafe-ssh-options", action="store_true", help="Allow SSH options outside default safe allowlist")
    tainst.add_argument("--isolated-ssh-config", action="store_true", help="Use minimal isolated -F SSH config")
    tainst.add_argument("--allow-non-loopback", action="store_true", help="Allow startup even if bridge permits non-loopback GatewayPorts")
    tainst.add_argument("--skip-bridge-checks", action="store_true", help="Skip bridge sshd/listener verification")
    tainst.add_argument("--register-as", help="Auto-register ephemeral node on bridge on connect/reconnect")
    tainst.add_argument("--bridge-ssh-alias", help="Bridge-side ~/.ssh/config alias to register as target")
    tainst.add_argument("--remote-user", help="Local OS username peers SSH in as")
    tainst.add_argument("--remote-os", choices=["auto", "posix", "windows"], default="auto")
    tainst.add_argument("--dry-run", action="store_true", help="Preview generated plist/.reg/systemd unit and planHash without installing")
    tainst.add_argument("--yes", action="store_true", help="Confirm installation non-interactively")
    tainst.add_argument("--accept-plan-hash", help="Optional exact planHash verified against --dry-run")
    tainst.add_argument("--no-start", action="store_true", help="Install autostart without starting immediately")
    tainst.add_argument("--format", choices=["json", "text"], default="json")

    tauninst = tauto.add_parser("uninstall", help="Stop and completely remove a user-level tunnel autostart service")
    tauninst.add_argument("name", help="Tunnel autostart name to remove")
    tauninst.add_argument("--keep-registered", action="store_true", help="Skip bridge tunnel.deregister RPC")
    tauninst.add_argument("--format", choices=["json", "text"], default="json")

    tastatus = tauto.add_parser("status", help="Inspect status of one or all tunnel autostart services")
    tastatus.add_argument("name", nargs="?", help="Optional tunnel autostart name")
    tastatus.add_argument("--format", choices=["json", "text"], default="json")

    talist = tauto.add_parser("list", help="List configured tunnel autostart services")
    talist.add_argument("--format", choices=["json", "text"], default="json")

    q = commands.add_parser("reply")
    target(q)
    q.add_argument("--source", required=True)
    q.add_argument("--turn", required=True)
    q.add_argument("--wait", action="store_true")
    q.add_argument("--timeout", type=float, default=3600)
    mutation(q)
    commands.add_parser("rpc", help=argparse.SUPPRESS)
    commands.add_parser("_watch", help=argparse.SUPPRESS).add_argument("path", type=Path)
    upg = commands.add_parser(
        "upgrade",
        help="Explicitly check or upgrade harness-mux (SHA-256 verified; supports --from-file and --node push)",
    )
    add_upgrade_arguments(upg)
    twatch = commands.add_parser("_tunnel-watch", help=argparse.SUPPRESS)
    twatch.add_argument("--name", required=True)
    tsvc = commands.add_parser("_tunnel-service", help=argparse.SUPPRESS)
    tsvc.add_argument("--name", required=True)
    commands.add_parser("_driver-run", help=argparse.SUPPRESS).add_argument("path", type=Path)
    return p


def status_code(result):
    if not isinstance(result, dict):
        return 0
    status = result.get("status")
    if "batchRequestId" in result or ("dryRun" in result and "candidates" in result):
        status = cleanup.batch_status(result)
    return {
        "deregister_pending": 1,
        "cleanup_pending": 1,
        "failed": 3,
        "permission_denied": 3,
        "interrupted": 4,
        "incomplete": 4,
        "timeout": 5,
        "waitingForInput": 6,
        "delivery_unknown": 7,
    }.get(status, 0)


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


def _resolve_node_arg(args) -> str | None:
    """Resolve target node with precedence: explicit `--node` > `HMUX_NODE` env var > None (local).

    Local-only commands like `gc` ignore the `HMUX_NODE` environment default unless `--node` is explicitly passed.
    """
    raw = getattr(args, "node", None)
    if raw is not None:
        cleaned = str(raw).strip()
        if not cleaned:
            raise UsageFailure("--node must not be empty or whitespace")
        return cleaned
    if getattr(args, "command", None) in {"gc", "handoff"}:
        return None
    env_node = env_get("HMUX_NODE")
    if env_node is not None and env_node.strip():
        return env_node.strip()
    return None


def _read_text_input(inline_text: str | None, file_path: str | None) -> str | None:
    """Read optional `--message-file`/`--body-file` (supporting `-` for stdin) and join with inline text."""
    if file_path is None:
        return inline_text
    if file_path == "-":
        file_text = sys.stdin.read()
    else:
        file_text = Path(file_path).read_text(encoding="utf-8")
    if inline_text is not None:
        if file_text and inline_text:
            return f"{file_text.rstrip()}\n\n{inline_text}"
        return file_text or inline_text
    return file_text


def _mail_result(args, result, node="local"):
    if args.mail_command in {"check", "list", "ack"}:
        return {**result, "effectiveReader": result.get("reader") or "unknown", "mailNode": node}
    if args.mail_command != "send":
        return result
    address = (result.get("message") or {}).get("from")
    scope = result.get("scope")
    command = None
    if address and scope:
        argv = ["hmux", "--node", node, "mail", "check", "--scope", scope, "--as", address]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    out = {**result, "replyAddress": address or "unknown", "replyNode": node, "checkCommand": command}
    if (args.home or args.config_file or args.bus_dir or args.state_dir
            or any(env_get(k) for k in ("HMUX_CONFIG_FILE", "HMUX_BUS_DIR", "HMUX_STATE_DIR"))):
        out["checkHint"] = "Reuse the same environment and global home, config, state and bus path options."
    return out


def _render_output(args, result) -> str:
    fmt = getattr(args, "format", "json")
    if fmt == "json":
        return json.dumps(result, ensure_ascii=True, indent=2)
    if fmt == "quiet":
        return extract_quiet_text(result, last=getattr(args, "last", False))
    if args.command == "cleanup":
        return cleanup.format_text(result)
    if args.command == "recover":
        return digest.format_recover_text(result)
    if args.command == "digest":
        return digest.format_digest_text(result)
    if args.command == "models":
        return format_models_text(result, endpoint_default=args.provider is None)
    if args.command == "list":
        return format_list_text(result)
    if args.command == "read":
        return format_read_text(result)
    if args.command == "status":
        return format_status_text(result)
    if args.command == "doctor":
        return format_doctor_text(result)
    if args.command in {"create", "send"}:
        return format_turn_result_text(result)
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
    if args.command == "tunnel":
        if args.tunnel_command == "setup":
            return format_tunnel_setup_text(result)
        if args.tunnel_command == "up":
            return format_tunnel_up_text(result)
        if args.tunnel_command == "down":
            return format_tunnel_down_text(result)
        if args.tunnel_command == "autostart":
            return format_autostart_text(result)
        if args.tunnel_command == "status":
            return format_tunnel_status_text(result)
        if args.tunnel_command == "list":
            return format_tunnel_list_text(result)
    if args.command == "upgrade":
        return format_upgrade_text(result)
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
        if getattr(args, "remote_config_file", None):
            spec["configFile"] = args.remote_config_file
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
    local: dict[str, list] = {"threads": [], "names": [], "inboxes": [], "sessions": []}
    remote: dict[str, dict[str, list]] = {}
    for bucket, targets in (("threads", args.thread), ("names", args.name), ("inboxes", args.inbox)):
        for raw in targets:
            node, bare = registry.parse_qualified_ref(raw, default_node=default_node)
            if node is None or (bucket == "inboxes" and registry.is_same_bus(registry.get(node))):
                local[bucket].append(bare)
            else:
                remote.setdefault(node, {"threads": [], "names": [], "inboxes": [], "sessions": []})[bucket].append(bare)
    default_harness = getattr(args, "harness", None)
    for raw in getattr(args, "session", []) or []:
        node, harness, bare = registry.parse_qualified_target(
            raw, default_node=default_node, default_harness=default_harness
        )
        canonical_h = normalize_harness_name(harness) if harness and harness != "all" else None
        if canonical_h == "codex":
            if node is None:
                local["threads"].append(bare)
            else:
                remote.setdefault(node, {"threads": [], "names": [], "inboxes": [], "sessions": []})["threads"].append(bare)
            continue
        entry = {"sessionId": bare, **({"harness": canonical_h} if canonical_h else {})}
        if node is None:
            local["sessions"].append(entry)
        else:
            remote.setdefault(node, {"threads": [], "names": [], "inboxes": [], "sessions": []})["sessions"].append(entry)
    return local["threads"], local["names"], local["inboxes"], local["sessions"], remote


def _parse_driver_config_updates(args) -> dict[str, dict] | None:
    updates: dict[str, dict] = {}

    def _split_kv(raw: str, flag: str) -> tuple[str, str]:
        if "=" not in raw:
            raise UsageFailure(f"{flag} expects HARNESS=VALUE, got {raw!r}")
        h_raw, val = raw.split("=", 1)
        h = normalize_harness_name(h_raw)
        return h, val.strip()

    if getattr(args, "agy_backend", None):
        updates.setdefault("agy", {})["backend"] = args.agy_backend
    if getattr(args, "agy_app_project", None) is not None:
        val = str(args.agy_app_project).strip()
        updates.setdefault("agy", {})["appProject"] = None if val in ("", "default") else val
    for raw in getattr(args, "driver_binary", []) or []:
        h, val = _split_kv(raw, "--driver-binary")
        updates.setdefault(h, {})["binary"] = val
    for raw in getattr(args, "driver_permission_mode", []) or []:
        h, val = _split_kv(raw, "--driver-permission-mode")
        updates.setdefault(h, {})["permissionMode"] = val
    for raw in getattr(args, "driver_log_retention_days", []) or []:
        h, val = _split_kv(raw, "--driver-log-retention-days")
        try:
            days = float(val)
        except ValueError as err:
            raise UsageFailure(f"--driver-log-retention-days expects a number: {raw!r}") from err
        updates.setdefault(h, {})["logRetentionDays"] = days
    return updates or None


async def _run_tunnel_command(args) -> dict:
    resolved = resolve_state_dir(
        home=args.home,
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
        bus_only=False,
    )
    state_dir = resolved["effectiveStateDir"]
    local_node_id = resolved["effectiveNodeId"]
    node_arg = getattr(args, "node", None)
    if node_arg not in (None, "", "local", local_node_id):
        raise UsageFailure(
            f"`hmux tunnel` manages reverse tunnels on the local host only; --node '{node_arg}' is not supported"
        )
    cfg_path = Path(args.config_file).expanduser().resolve() if args.config_file else None
    tcmd = args.tunnel_command

    if tcmd == "setup":
        bridge_pubkey = getattr(args, "bridge_pubkey", None)
        if not bridge_pubkey and getattr(args, "bridge_pubkey_file", None):
            bridge_pubkey = Path(args.bridge_pubkey_file).expanduser().read_text(encoding="utf-8").strip()
        host_keys = [k.strip() for k in (getattr(args, "local_host_keys", None) or []) if str(k).strip()]
        for hk_file in getattr(args, "local_host_key_files", None) or []:
            text = Path(hk_file).expanduser().read_text(encoding="utf-8")
            for ln in text.splitlines():
                if ln.strip() and not ln.strip().startswith("#"):
                    host_keys.append(ln.strip())
        return run_tunnel_setup(
            state_dir=state_dir,
            bridge=args.bridge,
            name=args.name,
            remote_port=args.remote_port,
            local_port=args.local_port,
            peers=args.peers or None,
            dry_run=args.dry_run,
            yes=args.yes,
            accept_plan_hash=args.accept_plan_hash,
            allow_remote_mutations=args.allow_remote_mutations,
            print_ssh_config=args.print_ssh_config,
            bridge_pubkey=bridge_pubkey,
            local_host_keys=host_keys or None,
            probe_bridge=not args.no_probe_bridge,
        )
    if tcmd == "up":
        return await tunnel_up(
            state_dir=state_dir,
            target=args.target,
            bridge=args.bridge,
            name=args.name,
            remote_port=args.remote_port,
            local_port=args.local_port,
            ssh_options=args.ssh_options or None,
            unsafe_ssh_options=args.unsafe_ssh_options,
            isolated_ssh_config=args.isolated_ssh_config,
            allow_non_loopback=args.allow_non_loopback,
            skip_bridge_checks=args.skip_bridge_checks,
            reconnect=args.reconnect,
            register_as=args.register_as,
            bridge_ssh_alias=args.bridge_ssh_alias,
            require_register=args.require_register,
            remote_user=args.remote_user,
            remote_os=args.remote_os,
            connect_timeout=args.connect_timeout,
            config_path=cfg_path,
            local_node_id=local_node_id,
        )
    if tcmd == "down":
        return await tunnel_down(
            state_dir=state_dir,
            name=args.name,
            all_tunnels=args.all_tunnels,
            unregister=not args.keep_registered,
            local_node_id=local_node_id,
        )
    if tcmd == "status":
        return tunnel_status(state_dir, name=args.name)
    if tcmd == "autostart":
        acmd = args.autostart_command
        if acmd == "install":
            return install_tunnel_autostart(
                state_dir=state_dir,
                target=args.target,
                bridge=args.bridge,
                name=args.name,
                remote_port=args.remote_port,
                local_port=args.local_port,
                ssh_options=args.ssh_options or None,
                unsafe_ssh_options=args.unsafe_ssh_options,
                isolated_ssh_config=args.isolated_ssh_config,
                allow_non_loopback=args.allow_non_loopback,
                skip_bridge_checks=args.skip_bridge_checks,
                register_as=args.register_as,
                bridge_ssh_alias=args.bridge_ssh_alias,
                remote_user=args.remote_user,
                remote_os=args.remote_os,
                config_path=cfg_path,
                dry_run=args.dry_run,
                yes=args.yes,
                accept_plan_hash=args.accept_plan_hash,
                start_now=not args.no_start,
            )
        if acmd == "uninstall":
            return await uninstall_tunnel_autostart(
                state_dir=state_dir,
                name=args.name,
                unregister=not args.keep_registered,
                local_node_id=local_node_id,
            )
        if acmd == "status":
            return autostart_status(state_dir, name=args.name)
        return autostart_status(state_dir)
    return tunnel_list(state_dir)


def _infer_effective_harness(args) -> str | None:
    """Return explicit harness, or infer non-Codex driver mode when `--session` is used."""
    raw = getattr(args, "harness", None)
    if raw is not None and str(raw).strip():
        cleaned = str(raw).strip()
        if cleaned.lower() == "all":
            return "all"
        return normalize_harness_name(cleaned)
    if getattr(args, "session", None):
        return "__session_auto__"
    return None


async def _run_local_driver_command(
    args,
    *,
    effective_harness: str,
    actor: str | None,
    body: str | None,
    request_id: str,
) -> dict:
    """Execute a Layer 1 driver command locally without requiring Codex Runtime/binary unless harness == 'codex'."""
    command = args.command
    resolved = resolve_state_dir(
        home=args.home,
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
        bus_only=False,
    )
    state_dir = resolved["effectiveStateDir"]
    drv_registry = DriverRegistry(
        state_dir,
        drivers_config=resolved.get("drivers"),
        home=args.home,
        binary=args.binary,
        app_socket=args.app_socket,
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
    )

    if effective_harness == "__session_auto__":
        rec = drv_registry.store.find_session(
            session_id=getattr(args, "session", None),
            name=getattr(args, "name", None),
        )
        effective_harness = rec["harness"]
        resolved_sid = rec["sessionId"]
    elif command == "read" and getattr(args, "request_id", None) and not getattr(args, "session", None) and not getattr(args, "thread", None):
        receipt = drv_registry.store.read_receipt(args.request_id)
        if not isinstance(receipt, dict) or not receipt.get("harness") or not receipt.get("sessionId"):
            raise UsageFailure(f"No driver receipt found for --request-id '{args.request_id}'")
        effective_harness = str(receipt["harness"])
        resolved_sid = str(receipt["sessionId"])
    else:
        resolved_sid = getattr(args, "session", None) or getattr(args, "thread", None)

    # Validate route through single source of truth
    rpc_op, _, canonical = resolve_driver_route(command, effective_harness)
    service_tier = getattr(args, "service_tier", None)
    validate_permission_mode(canonical, getattr(args, "permission_mode", None))
    validate_service_tier(canonical, service_tier)
    validate_detached_effort(canonical, getattr(args, "effort", None))
    acp_kwargs = acp_v1.driver_kwargs(acp_v1.run(args, harness=canonical, message=body))
    if "mcp_profile" in acp_kwargs:
        acp_kwargs["mcp_config_path"] = resolved["configSource"]
    write_kwargs = {"service_tier": service_tier} if service_tier is not None else {}
    if args.external and command in {"create", "fork", "send"}:
        write_kwargs["attribution"] = Attribution(
            actor, resolved["effectiveNodeId"], getattr(args, "message_prefix", None),
            resolved["attribution"]["messagePrefix"],
        )
    if getattr(args, "service_tier_for_turn", None) is not None:
        codex_queue.validate_send_options(mode=args.mode, message=body, harness=canonical,
                                          service_tier_for_turn=args.service_tier_for_turn, service_tier=service_tier)
        write_kwargs["service_tier_for_turn"] = args.service_tier_for_turn

    if command == "rename":
        return await drv_registry.rename(canonical, resolved_sid, args.title, request_id=request_id, actor=actor)
    if command in {"create", "fork"}:
        write_kwargs.update(organization.driver_creation_options(
            canonical, external=args.external, sender=actor, title=args.title, tags=getattr(args, "tags", None),
            section=getattr(args, "section", None), settings=resolved["organization"], fork=command == "fork"))

    if command == "list":
        return await drv_registry.list_all_sessions(
            harness=canonical,
            name=getattr(args, "name", None),
            provider=getattr(args, "provider", None),
            archived=bool(getattr(args, "archived", False)),
            limit=getattr(args, "limit", None),
            tags=getattr(args, "tags", None), origin=getattr(args, "origin", None),
        )

    driver = drv_registry.get(canonical)
    if getattr(args, "notify_failure", None):
        if canonical == "codex":
            raise UsageFailure("--notify-failure requires a non-Codex turn")
        # This registry belongs to one CLI invocation. Never persist a subscription on the session.
        drv_registry.store.failure_target = {
            "thread": args.notify_failure, "home": args.home, "config": args.config_file,
            "socket": args.app_socket, "bus": args.bus_dir,
        }
    consumer_anchor = getattr(args, "consumer", None)
    if command in {"create", "send", "fork"} and canonical != "codex" and getattr(args, "reply_to", None):
        raise UsageFailure(
            "--reply-to is currently supported only for Codex threads; "
            "use `hmux wait --session <id>` or Layer 2 inbox/mail for non-Codex harnesses"
        )

    async def _maybe_anchor_driver_consumer(
        sid: str,
        *,
        last_seq: int,
        log_gen: int = 1,
        only_if_missing: bool = False,
    ) -> None:
        if not consumer_anchor or canonical == "codex":
            return
        cursors = CursorStore(
            resolved["effectiveBusDir"],
            doorbell_base(),
            shared_fs=bool(resolved["sharedBus"]),
            node_id=resolved["effectiveNodeId"],
        )
        skey = session_cursor_key(resolved["effectiveNodeId"], canonical, sid)
        await cursors.anchor_session(
            consumer_anchor,
            skey,
            node=resolved["effectiveNodeId"],
            harness=canonical,
            session_id=sid,
            last_seq=last_seq,
            log_generation=log_gen,
            only_if_missing=only_if_missing,
        )

    if command == "create":
        create_kwargs: dict = {
            "cwd": getattr(args, "cwd", None),
            "provider": getattr(args, "provider", None),
            "model": getattr(args, "model", None),
            "effort": getattr(args, "effort", None),
            "permission_mode": getattr(args, "permission_mode", None),
            "ephemeral": bool(getattr(args, "ephemeral", False)),
            "message": body,
            "wait": bool(getattr(args, "wait", False)),
            "timeout": float(getattr(args, "timeout", 3600)),
            "request_id": request_id,
            "actor": actor,
        }
        if canonical == "agy" and args.backend:
            create_kwargs["backend"] = args.backend
        if canonical == "agy" and getattr(args, "app_project", None):
            create_kwargs["app_project"] = args.app_project
        if canonical == "acp":
            create_kwargs["agent"] = getattr(args, "agent", None)
        res = await driver.create(**create_kwargs, **write_kwargs, **acp_kwargs)
        if res.get("sessionId") and not res.get("purged"):
            # Initialize missing anchor at 0 so consumer sees turn 1 events even with --wait,
            # while idempotent request-id replays never reset already-consumed progress.
            await _maybe_anchor_driver_consumer(str(res["sessionId"]), last_seq=0, log_gen=1, only_if_missing=True)
        return res

    if canonical != "codex":
        rec = drv_registry.store.find_session(
            harness=canonical,
            session_id=resolved_sid,
            name=getattr(args, "name", None),
        )
        resolved_sid = rec["sessionId"]
    elif not resolved_sid and getattr(args, "name", None):
        tasks_obj = driver._ensure_tasks()
        row = await tasks_obj.resolve(name=args.name, provider=getattr(args, "provider", None))
        resolved_sid = row["id"]
    if not resolved_sid:
        raise UsageFailure(f"'{command}' requires --session, --thread, or --name")

    if command == "send":
        assert body is not None
        send_mode = getattr(args, "mode", "followup")
        if canonical != "codex" and send_mode not in (None, "", "followup"):
            raise UnsupportedCapabilityError(
                canonical,
                f"send_mode:{send_mode}",
                f"Harness '{canonical}' does not support --mode {send_mode}; use default followup delivery",
            )
        pre_rec = drv_registry.store.read_session(canonical, str(resolved_sid)) if canonical != "codex" else None
        pre_seq = int((pre_rec or {}).get("lastSeq") or 0)
        pre_gen = int((pre_rec or {}).get("logGeneration") or 1)
        was_replay = bool(
            canonical != "codex" and request_id and drv_registry.store.receipt_path(request_id).exists()
        )
        res = await driver.send(
            str(resolved_sid),
            body,
            **({"mode": send_mode} if canonical == "codex" else {}),
            **acp_kwargs,
            **write_kwargs,
            provider=getattr(args, "provider", None),
            model=getattr(args, "model", None),
            effort=getattr(args, "effort", None),
            permission_mode=getattr(args, "permission_mode", None),
            wait=bool(getattr(args, "wait", False)),
            timeout=float(getattr(args, "timeout", 3600)),
            request_id=request_id,
            actor=actor,
        )
        # Preserve existing anchor on idempotent replay; if anchor was missing because the first send
        # crashed before anchoring, backfill using the original pre-send watermark persisted in the receipt.
        anchor_seq = pre_seq
        anchor_gen = pre_gen
        if (was_replay or res.get("idempotent")) and canonical != "codex" and request_id:
            rec_meta = read_json(drv_registry.store.receipt_path(request_id))
            if isinstance(rec_meta, dict) and rec_meta.get("preSeq") is not None:
                anchor_seq = int(rec_meta["preSeq"])
                anchor_gen = int(rec_meta.get("preLogGeneration") or pre_gen)
        await _maybe_anchor_driver_consumer(
            str(resolved_sid),
            last_seq=anchor_seq,
            log_gen=anchor_gen,
            only_if_missing=bool(was_replay or res.get("idempotent")),
        )
        return res
    if command == "fork":
        res = await driver.fork(
            str(resolved_sid),
            **write_kwargs,
            cwd=getattr(args, "cwd", None),
            provider=getattr(args, "provider", None),
            model=getattr(args, "model", None),
            effort=getattr(args, "effort", None),
            permission_mode=getattr(args, "permission_mode", None),
            message=body,
            wait=bool(getattr(args, "wait", False)),
            timeout=float(getattr(args, "timeout", 3600)),
            request_id=request_id,
            actor=actor,
        )
        if res.get("sessionId"):
            await _maybe_anchor_driver_consumer(str(res["sessionId"]), last_seq=0, log_gen=1, only_if_missing=True)
        return decorate_fork_result(res, canonical, body)
    if command == "read":
        target_turn = getattr(args, "turn", None)
        read_req_id = getattr(args, "request_id", None)
        if read_req_id:
            if canonical == "codex":
                raise UnsupportedCapabilityError("codex", "read_request_id", "read --request-id is currently supported for non-Codex drivers")
            receipt = drv_registry.store.read_receipt(read_req_id)
            if not isinstance(receipt, dict):
                raise UsageFailure(f"No driver receipt found for --request-id '{read_req_id}'")
            rec_harness = receipt.get("harness")
            rec_sid = receipt.get("sessionId")
            rec_turn = (receipt.get("result") or {}).get("turnId") if isinstance(receipt.get("result"), dict) else None
            if rec_harness and rec_harness != canonical:
                raise UsageFailure(f"--request-id '{read_req_id}' belongs to harness '{rec_harness}', not '{canonical}'")
            if rec_sid and rec_sid != resolved_sid:
                raise UsageFailure(f"--request-id '{read_req_id}' belongs to session '{rec_sid}', not '{resolved_sid}'")
            if not rec_turn:
                raise UsageFailure(f"Receipt '{read_req_id}' has no turnId recorded yet")
            if target_turn and target_turn != rec_turn:
                raise UsageFailure(f"--turn '{target_turn}' does not match receipt turn '{rec_turn}'")
            target_turn = str(rec_turn)
        if target_turn and canonical == "codex":
            raise UnsupportedCapabilityError("codex", "read_turn", "read --turn is currently supported for non-Codex drivers")
        res = await driver.read(
            str(resolved_sid),
            limit=1 if canonical == "codex" and args.last else (None if target_turn else args.limit),
            cursor=args.cursor,
        )
        if target_turn and canonical != "codex":
            out = select_turn(res, target_turn)
            if read_req_id:
                out["requestId"] = read_req_id
            return out
        return select_last_turn(res) if args.last and canonical != "codex" else res
    if command == "status":
        return await driver.status(str(resolved_sid))
    if command == "interrupt":
        return await driver.interrupt(str(resolved_sid), turn_id=getattr(args, "turn", None))
    raise UsageFailure(f"Unsupported driver command: {command}")


def _organization_route(args, harness):
    if args.command == "section":
        op = f"section.{args.section_command}"
        if op == "section.list":
            return op, {}
        if op == "section.create":
            return op, {"name": args.name}
        if harness not in (None, "codex"):
            raise UsageFailure("section move requires --thread ID or --session codex:ID")
        return op, {"thread": args.thread or args.session, "section": args.section}
    if args.command == "rename":
        if harness == "__session_auto__":
            raise UsageFailure("rename requires --thread ID or --session [NODE:]HARNESS:ID")
        op, _, canonical = resolve_driver_route("rename", harness)
        if op == "driver.rename":
            return op, {"harness": canonical, "sessionId": args.session, "title": args.title}
        return op, {"thread": args.thread or args.session, "title": args.title}
    fields = {k: vars(args)[k] for k in ("tags", "section", "origin") if k in vars(args)}
    if "section" in fields and harness not in (None, "codex"):
        raise UsageFailure("--section requires Codex")
    return args.command, fields


def _validate_target_options(args, harness, actor):
    command = args.command
    if command == "fork" and hasattr(args, "last_turn"):
        fork_boundary.check_request(args.last_turn, harness=harness or "codex")
        if not codex_queue.nonempty(args.thread or args.session or args.name):
            raise UsageFailure("Expected a Codex fork source")
        if args.request_id is not None and not codex_queue.nonempty(args.request_id):
            raise UsageFailure("--request-id must not be empty")
    if command in {"create", "fork", "send"}:
        validate_permission_mode(harness or "codex", args.permission_mode)
    if command == "read":
        if not any(getattr(args, f, None) for f in ("thread", "session", "name", "request_id")):
            raise UsageFailure("read requires --thread, --session, --name, or --request-id")
        if args.last and (args.limit is not None or args.cursor is not None or getattr(args, "turn", None) or getattr(args, "request_id", None)):
            raise UsageFailure("--last cannot be combined with --limit, --cursor, --turn, or --request-id")
        if (getattr(args, "turn", None) or getattr(args, "request_id", None)) and (args.limit is not None or args.cursor is not None):
            raise UsageFailure("--turn/--request-id cannot be combined with --limit or --cursor")
        if harness in (None, "codex"):
            if getattr(args, "turn", None) and (harness == "codex" or not getattr(args, "request_id", None)):
                raise UnsupportedCapabilityError("codex", "read_turn", "read --turn is currently supported for non-Codex drivers")
            if getattr(args, "request_id", None) and (harness == "codex" or getattr(args, "thread", None)):
                raise UnsupportedCapabilityError("codex", "read_request_id", "read --request-id is currently supported for non-Codex drivers")
        if harness in (None, "codex") and args.cursor is not None:
            raise UnsupportedCapabilityError("codex", "cursor", "Codex threads do not support --cursor incremental reads")
    if command == "models":
        validate_native_command(command, provider=args.provider)
    if command in THREAD_OPERATIONS:
        if args.session is not None and harness in (None, "__session_auto__"):
            raise UsageFailure("Use --session codex:ID or --harness codex --session ID")
        resolve_driver_route(command, normalize_harness_name(args.harness))
        validate_native_command(command, thread=args.thread if args.thread is not None else args.session,
                                name=args.name, provider=args.provider, request_id=args.request_id,
                                actor=actor, external=args.external)


async def _run_batch(args, registry, node_arg, sender):
    if args.command == "cleanup":
        op, params = "cleanup", {"apply": args.apply}
        if hasattr(args, "tags"):
            params["tags"] = args.tags
    else:
        if args.provider is not None or normalize_harness_name(args.harness) not in (None, "codex"):
            raise UsageFailure("--manifest requires Codex and cannot be combined with --provider")
        op, params = "unarchive.manifest", {"manifest": args.manifest}
    required = organization_requirements(op, params)
    if args.request_id is not None and not codex_queue.nonempty(args.request_id):
        raise UsageFailure("--request-id must not be empty")
    write = op == "unarchive.manifest" or args.apply
    request_id = args.request_id or (str(uuid.uuid4()) if write else None)
    spec = registry.resolve_layer1(node_arg) if registry else None
    if spec is None:
        params.update(home=args.home, stateDir=args.state_dir, busDir=args.bus_dir,
                      configFile=args.config_file, appSocket=args.app_socket)
        return await cleanup.handle_rpc(op, params, request_id=request_id)

    transport = SshTransport(spec)
    if required:
        ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
        require_remote_features(ping, spec.name, required)
    wire_op, payload = strict_request(op, params, required)
    try:
        return await transport.call(wire_op, payload, request_id=request_id, mutating=write,
                                    sender=registry.qualify_sender(sender), origin_node=registry.local_node_id,
                                    external=args.external)
    except DeliveryUnknownError:
        # No reply arrived. Only the execution node knows the other half of the batch identity.
        known = {"batchRequestId": request_id} if op == "cleanup" else {"manifest": args.manifest}
        return dict(status="delivery_unknown", requestId=request_id, node=spec.name, retryable=False,
                    recoveryHint="Check the cleanup manifest on the target node before retrying.", **known)


async def _dispatch_remote_command(args, registry: NodeRegistry, spec, *, actor: str | None, explicit_actor: str | None, body: str | None, request_id: str) -> dict:
    command = args.command
    eff_harness = _infer_effective_harness(args)
    _validate_target_options(args, eff_harness, explicit_actor if args.external else actor)
    acp_fields = acp_v1.run(args, harness=eff_harness, message=body)
    exact_fork = command == "fork" and hasattr(args, "last_turn")
    prefix = getattr(args, "message_prefix", None)
    protected = getattr(args, "mode", None) == "queue" or hasattr(args, "service_tier_for_turn")
    transport = SshTransport(spec)
    qualified_sender = registry.qualify_sender(explicit_actor if args.external else actor)
    mutating = (
        command in {"create", "fork", "resume", "send", "interrupt"} or command in THREAD_OPERATIONS
        or (command == "server" and args.server_command != "status")
        or (command == "inbox" and args.inbox_command == "push")
        or (command == "mail" and args.mail_command in {"send", "ack"})
    )

    if command == "resume" and eff_harness == "__session_auto__":
        raise UsageFailure(
            "Remote resume requires an explicit Codex target. Use --thread, --name, "
            "--session codex:<id> or --harness codex with --session."
        )
    service_tier = getattr(args, "service_tier", None)
    if eff_harness not in (None, "__session_auto__"):
        validate_service_tier(eff_harness, service_tier)
    if eff_harness is not None and not (eff_harness == "__session_auto__" and command == "send"):
        validate_detached_effort(eff_harness, getattr(args, "effort", None))
    capability = {"models": "codexModels", "archive": "codexArchive",
                  "unarchive": "codexUnarchive", "compact": "codexCompact"}.get(command)
    if command == "read":
        if getattr(args, "turn", None) or getattr(args, "request_id", None):
            capability = "driverReadTurn"
        elif eff_harness in (None, "codex"):
            if args.last or args.limit is not None:
                capability = "codexReadLimit"
        elif args.last:
            capability = "driverReadLast"
    ping = None
    if capability:
        ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
        caps = ping.get("capabilities")
        if not isinstance(caps, dict) or caps.get(capability) is not True:
            hint = " Omit --last/--limit only to explicitly read all history." if command == "read" and capability != "driverReadTurn" else ""
            ver_msg = "Upgrade the remote harness-mux node to v1.2.0+." if capability == "driverReadTurn" else "Upgrade both harness-mux clients to v0.9.2+."
            raise RemoteRpcError(
                f"Remote node '{spec.name}' lacks {capability} for {command}. "
                f"{ver_msg}{hint}",
                exit_code=2, error_type="UnsupportedRemoteCapability", node=spec.name,
            )
    if command == "models" or command in THREAD_OPERATIONS:
        params = {"provider": args.provider} if args.provider is not None else {}
        if command == "models":
            return await transport.call(command, params, origin_node=registry.local_node_id, mutating=False, timeout=45.0)
        if args.name is not None:
            params["name"] = args.name
        else:
            params["thread"] = args.thread or args.session
        return await transport.call(
            command, params, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=60.0,
        )
    org_op, org_args = _organization_route(args, eff_harness)
    required = organization_requirements(org_op, org_args)
    check_prefix = args.external and command in {"create", "fork", "resume", "send"} and not protected
    if command in {"section", "rename"}:
        if ping is None:
            ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
        require_remote_features(ping, spec.name, required or {SECTIONS})
        if org_op == "section.list":
            return await transport.call(org_op, org_args, origin_node=registry.local_node_id, timeout=45.0)
        op, params = strict_request(org_op, org_args, required)
        return await transport.call(op, params, request_id=request_id, sender=qualified_sender,
                                    origin_node=registry.local_node_id, external=args.external, mutating=True)
    if service_tier is not None or exact_fork or check_prefix or (required and not protected):
        if ping is None:
            ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
        caps = ping.get("capabilities")
        require_remote_features(ping, spec.name, required)
        if check_prefix:
            required.update(prefix_requirements(ping, spec.name, True, prefix))
        if exact_fork and (not isinstance(caps, dict) or caps.get(fork_boundary.CAPABILITY) is not True):
            raise RemoteRpcError(f"Remote node '{spec.name}' lacks {fork_boundary.CAPABILITY}",
                                 exit_code=2, error_type="UnsupportedRemoteCapability", node=spec.name)
        if service_tier is not None and not (caps or {}).get("codexServiceTier"):
            raise RemoteRpcError(
                f"Remote node '{spec.name}' does not support --service-tier. Upgrade remote harness-mux to v0.9.1+.",
                exit_code=2, error_type="UnsupportedRemoteCapability", node=spec.name,
            )
    if command in {"create", "fork", "send", "read", "status", "interrupt", "list"} and (
        command == "status"
        or (command == "read" and getattr(args, "request_id", None) and eff_harness in (None, "__session_auto__"))
        or eff_harness == "__session_auto__"
        or eff_harness == "all"
        or (eff_harness is not None and eff_harness != "codex")
    ):
        route_harness = None if eff_harness in (None, "__session_auto__") else eff_harness
        if eff_harness in (None, "__session_auto__"):
            rpc_op = f"driver.{command}"
            canonical_harness = None
        else:
            rpc_op, _, canonical_harness = resolve_driver_route(command, route_harness)
        if command in {"create", "fork", "send"} and getattr(args, "reply_to", None):
            raise UsageFailure(
                "Cross-node --reply-to is disabled by asymmetric safety rules; "
                "use cross-node `wait` or have the remote task write to its own/shared bus"
            )
        send_mode = getattr(args, "mode", None)
        if command == "send" and canonical_harness != "codex" and send_mode not in (None, "", "followup"):
            raise UnsupportedCapabilityError(
                canonical_harness or "driver",
                f"send_mode:{send_mode}",
                f"Non-Codex driver does not support --mode {send_mode}; use default followup delivery",
            )
        remote_drv_consumer = getattr(args, "consumer", None)
        if remote_drv_consumer and not registry.is_same_bus(spec):
            remote_drv_consumer = registry.qualify_sender(remote_drv_consumer)
        drv_args: dict = {
            **org_args,
            **acp_fields,
            **({"messagePrefix": prefix} if prefix is not None else {}),
            **({"serviceTier": service_tier} if service_tier is not None else {}),
            "harness": canonical_harness,
            "agent": getattr(args, "agent", None),
            "ephemeral": bool(getattr(args, "ephemeral", False)),
            "sessionId": getattr(args, "session", None) or getattr(args, "thread", None),
            "name": getattr(args, "name", None),
            "provider": getattr(args, "provider", None),
            "archived": bool(getattr(args, "archived", False)),
            "title": getattr(args, "title", None),
            "cwd": getattr(args, "cwd", None),
            "model": getattr(args, "model", None),
            "effort": getattr(args, "effort", None),
            "permissionMode": getattr(args, "permission_mode", None),
            "mode": send_mode,
            "consumer": remote_drv_consumer,
            "message": body,
            "wait": bool(getattr(args, "wait", False)),
            "timeout": float(getattr(args, "timeout", 3600)),
            "limit": getattr(args, "limit", None),
            "cursor": getattr(args, "cursor", None),
            "turn": getattr(args, "turn", None),
        }
        if command == "create" and args.backend:
            drv_args["backend"] = args.backend
            required.add("agyBackend")
        if command == "create" and getattr(args, "app_project", None):
            drv_args["appProject"] = args.app_project
            required.add("agyAppProject")
        call_timeout = 60.0
        if command == "read" and args.last:
            drv_args["last"] = True
        if command == "read" and getattr(args, "request_id", None):
            drv_args["readRequestId"] = args.request_id
        if drv_args.get("wait"):
            call_timeout = drv_args["timeout"] + 30.0 if drv_args["timeout"] else None
        agy_req = required & {"agyBackend", "agyAppProject"}
        if agy_req:
            if ping is None:
                ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
            require_remote_features(ping, spec.name, agy_req)
        if eff_harness in ("acp", "__session_auto__") and command in ("create", "send"):
            features = acp_v1.required_features(drv_args)
            if features:
                required.update(features)
                if ping is None:
                    ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
                caps = ping.get("capabilities")
                for key in sorted(features):
                    if not isinstance(caps, dict) or caps.get(key) is not True:
                        raise RemoteRpcError(
                            f"Remote node '{spec.name}' lacks {key}. Upgrade harness-mux to v0.10.0+.",
                            exit_code=2, error_type="UnsupportedRemoteCapability", node=spec.name,
                        )
        rpc_op, drv_args = strict_request(rpc_op, drv_args, required)
        try:
            result = await transport.call(
                rpc_op,
                drv_args,
                request_id=request_id,
                sender=qualified_sender,
                origin_node=registry.local_node_id,
                external=args.external,
                mutating=mutating,
                timeout=call_timeout,
            )
            if command == "fork":
                return decorate_fork_result(result, canonical_harness or result.get("harness"), body)
            return result
        except RemoteRpcError as err:
            if "Unsupported RPC op: driver." in str(err):
                raise RemoteRpcError(
                    f"Remote node '{spec.name}' does not support '{rpc_op}' (upgrade remote harness-mux to v0.8.0+)",
                    exit_code=2,
                    error_type="UnsupportedRemoteCapability",
                    node=spec.name,
                ) from err
            raise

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
        rpc_args = {
            **org_args,
            "provider": args.provider,
            "archived": args.archived,
            "name": getattr(args, "name", None),
            "limit": getattr(args, "limit", None),
        }
        op, rpc_args = strict_request(command, rpc_args, required)
        return await transport.call(op, rpc_args, origin_node=registry.local_node_id, timeout=45.0)

    if command == "read":
        rpc_args = {"thread": args.thread or getattr(args, "session", None), "name": args.name, "provider": args.provider}
        if args.last or args.limit is not None:
            rpc_args["limit"] = 1 if args.last else args.limit
        return await transport.call("read", rpc_args, origin_node=registry.local_node_id, timeout=45.0)

    if command == "interrupt":
        rpc_args = {"thread": args.thread or getattr(args, "session", None), "name": args.name, "provider": args.provider, "turn": args.turn}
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
            **org_args,
            **({"serviceTier": service_tier} if service_tier is not None else {}),
            "provider": getattr(args, "provider", None),
            "thread": getattr(args, "thread", None) or getattr(args, "session", None),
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
        if prefix is not None:
            rpc_args["messagePrefix"] = prefix
        if protected:
            if hasattr(args, "service_tier_for_turn"):
                rpc_args["serviceTierForTurn"] = args.service_tier_for_turn
            op = command
            if getattr(args, "session", None) and command == "send":
                op = "driver.send"
                rpc_args.update(harness="codex", sessionId=rpc_args.pop("thread"))
            return await protected_codex_send(
                spec, op, rpc_args, request_id=request_id, sender=qualified_sender,
                origin_node=registry.local_node_id, external=args.external, timeout=call_timeout)
        if exact_fork:
            op = "fork"
            source_id = rpc_args["thread"]
            rpc_args["lastTurnId"] = args.last_turn
            if args.session:
                op = "driver.fork"
                rpc_args.update(harness="codex", sessionId=rpc_args.pop("thread"))
            _, rpc_args = strict_request(op, rpc_args, required | {fork_boundary.CAPABILITY})
            try:
                result = await transport.call(
                    "v1.strict", rpc_args, request_id=request_id, sender=qualified_sender,
                    origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=call_timeout,
                )
            except (DeliveryUnknownError, TransportError, OSError):
                result = None
            except RemoteRpcError as error:
                if error.exit_code == 2 or (error.exit_code != 7 and error.error_type != "RemoteRpcError"):
                    raise
                result = None
            return fork_boundary.remote_result(
                result, request_id, args.last_turn, expected_source_id=None if source_id == "last" else source_id,
                first_turn_requested=body is not None,
            )
        rpc_op, rpc_args = strict_request(command, rpc_args, required)
        result = await transport.call(
            rpc_op, rpc_args, request_id=request_id, sender=qualified_sender,
            origin_node=registry.local_node_id, external=args.external, mutating=True, timeout=call_timeout,
        )
        return decorate_fork_result(result, "codex", body) if command == "fork" else result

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
            mail_body = _read_text_input(args.body, args.body_file)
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


async def _run_watch_command(args, *, registry: NodeRegistry | None, node_arg: str | None) -> dict:
    """Execute strictly read-only `hmux watch` (zero lease, never mutates cursors, never touches mail/inbox)."""
    fmt = getattr(args, "format", "text")
    timeout = float(getattr(args, "timeout", 0.0) or 0.0)
    follow = bool(getattr(args, "follow", False))
    cursor = getattr(args, "cursor", None)
    default_harness = getattr(args, "harness", None)

    raw_session = getattr(args, "session", None)
    raw_thread = getattr(args, "thread", None)
    raw_name = getattr(args, "name", None)

    target_node: str | None = node_arg
    target_harness: str | None = normalize_harness_name(default_harness) if default_harness and default_harness != "all" else None
    target_id: str | None = raw_thread or raw_session
    target_name: str | None = raw_name

    # Parse qualified `<node>:<harness>:<id>` or `<harness>:<id>` when `--session` is given.
    if raw_session:
        if registry is None and ":" in raw_session:
            registry = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
        if registry is not None:
            q_node, q_harness, q_bare = registry.parse_qualified_target(
                raw_session, default_node=node_arg, default_harness=target_harness
            )
            target_node = q_node
            if q_harness and q_harness != "all":
                target_harness = normalize_harness_name(q_harness)
            target_id = q_bare
        elif ":" in raw_session:
            prefix, bare = raw_session.split(":", 1)
            try:
                target_harness = normalize_harness_name(prefix)
                target_id = bare
            except ConfigUsageError:
                pass

    remote_spec = None
    if target_node is not None:
        if registry is None:
            registry = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
        remote_spec = registry.resolve_layer1(target_node)

    is_codex = bool(raw_thread) or target_harness == "codex"
    if is_codex and cursor is not None:
        raise UnsupportedCapabilityError(
            "codex",
            "cursor",
            "Codex threads do not support --cursor in `watch`; omit --cursor",
        )
    if remote_spec is not None:
        assert registry is not None
        transport = SshTransport(remote_spec)
        if is_codex:
            async def _read_remote_thread():
                res = await transport.call(
                    "read",
                    {"thread": target_id, "name": target_name, "provider": getattr(args, "provider", None)},
                    origin_node=registry.local_node_id,
                    timeout=45.0,
                )
                return res.get("thread") or {}

            return await watch_codex_thread(
                _read_remote_thread,
                thread_id=str(target_id or target_name or ""),
                fmt=fmt,
                timeout=timeout,
                follow=follow,
            )
        return await watch_remote_driver_session(
            transport,
            harness=target_harness,
            session_id=target_id,
            name=target_name,
            origin_node=registry.local_node_id,
            cursor=cursor,
            fmt=fmt,
            timeout=timeout,
            follow=follow,
        )

    # Local watch
    if is_codex:
        rt = Runtime(
            args.home,
            args.binary,
            args.app_socket,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            require_binary=True,
        )
        tasks_obj = Tasks(rt)
        row = await tasks_obj.resolve(thread=target_id, name=target_name, provider=getattr(args, "provider", None))
        return await watch_codex_thread(
            lambda: tasks_obj.read(row),
            thread_id=row["id"],
            fmt=fmt,
            timeout=timeout,
            follow=follow,
        )

    resolved = resolve_state_dir(
        home=args.home,
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=args.config_file,
        bus_only=False,
    )
    store = SessionOverlayStore(resolved["effectiveStateDir"])
    rec = store.find_session(harness=target_harness, session_id=target_id, name=target_name)
    return await watch_local_driver_session(
        store,
        rec["harness"],
        rec["sessionId"],
        cursor=cursor,
        fmt=fmt,
        timeout=timeout,
        follow=follow,
    )


async def run(args, *, commit_callbacks=None, delivery_checks=None):
    command = args.command
    if command == "_watch":
        return await run_watcher(args.path)
    if command == "_tunnel-watch":
        resolved = resolve_state_dir(
            home=args.home,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            bus_only=False,
        )
        return await run_tunnel_watcher(resolved["effectiveStateDir"], args.name)
    if command == "_tunnel-service":
        resolved = resolve_state_dir(
            home=args.home,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            bus_only=False,
        )
        cfg_path = Path(args.config_file).expanduser().resolve() if args.config_file else None
        return await run_tunnel_service_foreground(
            resolved["effectiveStateDir"],
            args.name,
            config_path=cfg_path,
            local_node_id=resolved["effectiveNodeId"],
        )
    if command == "_driver-run":
        return run_driver_worker(args.path)
    if command == "rpc":
        if getattr(args, "node", None) not in (None, "", "local"):
            raise UsageFailure("--node is not valid on the receiving `hmux rpc` server command")
        rpc_defaults = {
            "home": args.home,
            "binary": args.binary,
            "appSocket": args.app_socket,
            "configFile": args.config_file,
            "stateDir": getattr(args, "state_dir", None),
            "busDir": getattr(args, "bus_dir", None),
        }
        raise SystemExit(await run_rpc_stdio(defaults=rpc_defaults))
    if command == "tunnel":
        return await _run_tunnel_command(args)

    if command == "config":
        if getattr(args, "setting", None) is not None:
            unset = args.config_command == "unset"
            named = (args.unset_state_dir or args.unset_bus_dir or args.unset_bus or args.unset_node_id
                     or args.clear_driver is not None) if unset else (
                any(x is not None for x in (args.config_state_dir, args.config_bus_dir, args.config_bus,
                                            args.config_node_id)) or args.driver_binary or args.agy_backend
                or getattr(args, "agy_app_project", None) is not None
                or args.driver_permission_mode or args.driver_log_retention_days)
            if named or any(x is not None and x is not False for x in (
                args.socket_dir, args.doorbell_mode, args.default_provider_mode, args.allow_tunnel_registration
            )):
                raise ConfigUsageError("Dotted config keys cannot be combined with named options")
            return edit_setting(args.setting, getattr(args, "value", None), unset=unset, config_path=args.config_file)
        if args.config_command == "set":
            driver_updates = _parse_driver_config_updates(args)
            allow_tun = (
                None
                if getattr(args, "allow_tunnel_registration", None) is None
                else (args.allow_tunnel_registration == "true")
            )
            if (
                args.config_state_dir is not None
                and args.config_bus_dir is None
                and args.config_bus is None
                and args.config_node_id is None
                and args.socket_dir is None
                and args.doorbell_mode is None
                and args.default_provider_mode is None
                and allow_tun is None
                and driver_updates is None
            ):
                return save_state_dir(args.config_state_dir, config_path=args.config_file)
            saved = save_config_fields(
                state_dir=args.config_state_dir,
                bus_dir=args.config_bus_dir,
                bus=args.config_bus,
                node_id=args.config_node_id,
                socket_dir=args.socket_dir,
                doorbell_mode=args.doorbell_mode,
                default_provider_mode=args.default_provider_mode,
                allow_tunnel_registration=allow_tun,
                driver_updates=driver_updates,
                config_path=args.config_file,
            )
            if "drivers" in saved:
                saved["drivers"] = redact_drivers_config(saved["drivers"])
            return saved
        if args.config_command == "unset":
            if (
                args.unset_state_dir
                and not args.unset_bus_dir
                and not args.unset_bus
                and not args.unset_node_id
                and not args.socket_dir
                and not args.doorbell_mode
                and not args.default_provider_mode
                and not getattr(args, "allow_tunnel_registration", False)
                and not getattr(args, "clear_driver", None)
            ):
                return clear_state_dir(config_path=args.config_file)
            return clear_config_fields(
                state_dir=args.unset_state_dir,
                bus_dir=args.unset_bus_dir,
                bus=args.unset_bus,
                node_id=args.unset_node_id,
                socket_dir=args.socket_dir,
                doorbell_mode=args.doorbell_mode,
                default_provider_mode=args.default_provider_mode,
                allow_tunnel_registration=bool(getattr(args, "allow_tunnel_registration", False)),
                clear_driver=getattr(args, "clear_driver", None),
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
            "configuredDefaultProviderMode": resolved["configuredDefaultProviderMode"],
            "defaultProviderMode": resolved["defaultProviderMode"],
            "allowTunnelRegistration": bool(resolved.get("allowTunnelRegistration", False)),
            "drivers": redact_drivers_config(resolved.get("drivers")),
            "organization": resolved["organization"],
            "attribution": resolved["attribution"],
        }
        return out

    if command == "node":
        return await _run_node_command(args)
    if command == "harness":
        return harness_commands.run(args)
    if command == "upgrade":
        node_arg = _resolve_node_arg(args)
        if node_arg == "all":
            raise UsageFailure("--node all is not supported for upgrade; upgrade one node at a time")
        if node_arg is not None:
            reg = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=True,
            )
            remote_spec = reg.resolve_layer1(node_arg)
            if remote_spec is not None:
                return await run_remote_push_upgrade(
                    remote_spec,
                    config_file=args.config_file,
                    state_dir=args.state_dir,
                    check_only=args.check,
                    version=args.version,
                    from_file=args.from_file,
                    expected_sha256=args.sha256,
                    repo=args.repo,
                    mode=args.mode,
                    target=args.target,
                    python_exe=args.python,
                    skip_deps=args.skip_deps,
                    force=args.force,
                    accept_breaking=args.accept_breaking,
                    dry_run=args.dry_run,
                    timeout=args.timeout,
                )
        return run_local_upgrade(
            config_file=args.config_file,
            state_dir=args.state_dir,
            explicit_local_node=args.node is not None,
            check_only=args.check,
            version=args.version,
            from_file=args.from_file,
            expected_sha256=args.sha256,
            repo=args.repo,
            mode=args.mode,
            target=args.target,
            python_exe=args.python,
            skip_deps=args.skip_deps,
            force=args.force,
            accept_breaking=args.accept_breaking,
            dry_run=args.dry_run,
            timeout=args.timeout,
            home_overrides={"codex": Path(args.home)} if args.home else None,
        )

    if command == "models" and args.models_node is not None:
        if args.node is not None and args.node.strip() != args.models_node.strip():
            raise UsageFailure("Conflicting --node values for models")
        args.node = args.models_node
    actor, explicit_actor = _resolve_actor(args)
    if command == "agy-app":
        app_node = _resolve_node_arg(args)
        if args.external and args.app_action in ("create", "send", "notify", "adopt") and not explicit_actor:
            raise UsageFailure("External writes require --as or --sender attribution")
        if app_node not in (None, "local"):
            if app_node == "all" or args.app_action != "notify":
                raise UsageFailure("Run agy-app on the Antigravity App host (only 'agy-app notify' supports remote --node)")
            app_registry = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
            spec = app_registry.resolve_layer1(app_node)
            if spec is not None:
                notify_msg = _read_text_input(getattr(args, "message", None), getattr(args, "message_file", None))
                if not notify_msg or not notify_msg.strip() or not getattr(args, "request_id", "").strip():
                    raise UsageFailure("A nonblank message and request ID are required")
                transport = SshTransport(spec)
                ping = await transport.call("ping", {}, origin_node=app_registry.local_node_id, timeout=30.0)
                require_remote_features(ping, spec.name, {"agyAppNotify"})
                qualified_sender = app_registry.qualify_sender(explicit_actor if args.external else actor)
                return await transport.call(
                    "agy_app.notify",
                    {
                        "conversation": str(args.conversation),
                        "project": getattr(args, "project", None),
                        "message": notify_msg,
                        "title": getattr(args, "title", None),
                    },
                    request_id=args.request_id.strip(),
                    sender=qualified_sender,
                    origin_node=app_registry.local_node_id,
                    external=args.external,
                    mutating=True,
                    timeout=60.0,
                )
        return agy_app.run(args, _read_text_input(getattr(args, "message", None), getattr(args, "message_file", None)))
    if command == "recover":
        rec_node = _resolve_node_arg(args)
        if rec_node == "all":
            raise UsageFailure("--node all is not supported for recover")
        if rec_node not in (None, "local"):
            rec_registry = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
            spec = rec_registry.resolve_layer1(rec_node)
            if spec is not None:
                transport = SshTransport(spec)
                ping = await transport.call("ping", {}, origin_node=rec_registry.local_node_id, timeout=30.0)
                require_remote_features(ping, spec.name, {"requestRecover"})
                params = {"requestId": args.request_id}
                if getattr(args, "project", None):
                    params["project"] = args.project
                return await transport.call("recover", params, origin_node=rec_registry.local_node_id, timeout=30.0)
        return digest.recover_local(args)
    if command == "digest":
        dig_node = _resolve_node_arg(args)
        if dig_node == "all":
            raise UsageFailure("--node all is not supported for digest")
        if dig_node not in (None, "local"):
            dig_registry = NodeRegistry.load(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
            spec = dig_registry.resolve_layer1(dig_node)
            if spec is not None:
                transport = SshTransport(spec)
                ping = await transport.call("ping", {}, origin_node=dig_registry.local_node_id, timeout=30.0)
                require_remote_features(ping, spec.name, {"sessionDigest"})
                remote_consumer = args.consumer if dig_registry.is_same_bus(spec) else dig_registry.qualify_sender(args.consumer)
                mail_actor = getattr(args, "sub_as", None) or (explicit_actor if args.external else actor)
                qualified_sender = dig_registry.qualify_sender(explicit_actor if args.external else actor)
                return await transport.call(
                    "digest",
                    {
                        "consumer": remote_consumer,
                        "harness": args.harness,
                        "scope": getattr(args, "scope", None),
                        "allMail": bool(getattr(args, "all_mail", False)),
                        "noAdvance": bool(getattr(args, "no_advance", False)),
                        "mailActor": mail_actor,
                    },
                    sender=qualified_sender,
                    origin_node=dig_registry.local_node_id,
                    external=args.external,
                    timeout=45.0,
                )
        return await digest.run_digest(args, actor=explicit_actor if args.external else actor)
    if command == "handoff":
        return await handoff.run(args, node_arg=_resolve_node_arg(args))
    if command == "search":
        return await history_search.run(args, node_arg=_resolve_node_arg(args))
    if command in {"snapshot", "ui"}:
        return await ui.run(args, node_arg=_resolve_node_arg(args))
    batch = command == "cleanup" or (command == "unarchive" and args.manifest is not None)
    mutating = (
        command in {"create", "fork", "resume", "send", "reply", "interrupt", "rename"} or command in THREAD_OPERATIONS
        or (command == "cleanup" and args.apply)
        or (command == "section" and args.section_command != "list")
        or (command == "server" and args.server_command != "status")
        or (command == "inbox" and args.inbox_command == "push")
        or (command == "mail" and args.mail_command in {"send", "ack"})
    )
    if args.external and mutating and not explicit_actor:
        if batch:
            raise UsageFailure("External writes require --as or --sender attribution")
        if hasattr(args, "message_prefix"):
            raise UsageFailure("--message-prefix requires --external with --as or --sender")
        raise RuntimeFailure("External writes require --as or --sender attribution")
    if getattr(args, "timeout", 0) < 0:
        raise RuntimeFailure("Timeout must be nonnegative")
    if getattr(args, "idle_timeout", 0) < 0:
        raise UsageFailure("Idle timeout must be nonnegative")
    if command in {"list", "read"} and getattr(args, "limit", None) is not None and args.limit < 0:
        raise UsageFailure("--limit must be nonnegative")
    for field in ("effort", "service_tier"):
        value = getattr(args, field, None)
        if value is not None and not value.strip():
            raise UsageFailure(f"--{field.replace('_', '-')} must not be empty or whitespace")
    for field in ["context_window", "auto_compact_token_limit"]:
        value = getattr(args, field, None)
        if value is not None and value <= 0:
            raise RuntimeFailure("Context limits must be positive")
    node_arg = _resolve_node_arg(args)
    if node_arg == "all" and command not in {"list", "find", "doctor"}:
        raise UsageFailure("--node all is only supported for read-only discovery commands: list, find, doctor, node inventory")

    # Fast check whether multi-node or qualified-target resolution is needed at all.
    single_session_has_colon = (
        (command in {"status", "send", "read", "interrupt", "fork", "resume", "queue", "rename", "section"} or command in THREAD_OPERATIONS)
        and isinstance(getattr(args, "session", None), str)
        and ":" in str(args.session)
    )
    registry: NodeRegistry | None = None
    if (
        node_arg is not None
        or single_session_has_colon
        or (
            command == "wait"
            and any(":" in item for item in (*args.thread, *args.name, *args.inbox, *(getattr(args, "session", []) or [])))
        )
    ):
        registry = NodeRegistry.load(
            home=args.home,
            state_dir=getattr(args, "state_dir", None),
            bus_dir=getattr(args, "bus_dir", None),
            config_path=args.config_file,
            bus_only=command in {"inbox", "mail", "commit"} or (command == "gc" and args.bus_only)
            or (command == "wait" and not args.thread and not args.name and not (getattr(args, "session", []) or [])),
        )

    if batch:
        return await _run_batch(args, registry, node_arg, explicit_actor if args.external else actor)

    # Parse `<node>:<harness>:<id>` / `<harness>:<id>` / `<node>:<id>` on ordinary single-session commands too.
    if single_session_has_colon and registry is not None:
        raw_sess = str(args.session)
        explicit_node = getattr(args, "node", None)
        first_seg = raw_sess.split(":", 1)[0]
        has_node_prefix = first_seg in ({"local", registry.local_node_id} | set(registry.nodes))
        q_node, q_harness, q_bare = registry.parse_qualified_target(
            raw_sess,
            default_node=node_arg,
            default_harness=getattr(args, "harness", None),
        )
        if explicit_node is not None and has_node_prefix:
            exp_remote = None if registry.is_local_name(explicit_node) else explicit_node.strip()
            if q_node != exp_remote:
                raise UsageFailure(
                    f"Conflicting node targets: --node '{explicit_node}' vs --session '{raw_sess}'"
                )
        node_arg = q_node
        patched_vars = {**vars(args), "session": q_bare}
        if q_harness:
            if args.harness is not None and normalize_harness_name(args.harness) != normalize_harness_name(q_harness):
                raise UsageFailure(f"Conflicting harness targets: --harness '{args.harness}' vs --session '{raw_sess}'")
            patched_vars["harness"] = q_harness
        args = argparse.Namespace(**patched_vars)

    if command in {"section", "rename", "create", "fork", "list"}:
        org_op, org_args = _organization_route(args, _infer_effective_harness(args))
        organization_requirements(org_op, org_args)
        if org_args and getattr(args, "request_id", None) is not None and not codex_queue.nonempty(args.request_id):
            raise UsageFailure("--request-id must not be empty")

    if command == "queue":
        return await queue_cli.run(args, registry=registry, node_arg=node_arg or "local")
    if command in THREAD_OPERATIONS or command in {"create", "fork", "send", "read", "models"}:
        _validate_target_options(args, _infer_effective_harness(args), explicit_actor if args.external else actor)

    body = _read_text_input(getattr(args, "message", None), getattr(args, "message_file", None))
    if hasattr(args, "message_prefix"):
        validate_override(args.message_prefix, args.external, body)
    notify = getattr(args, "notify_failure", None)
    if notify is not None:
        if not body or _infer_effective_harness(args) in (None, "codex") or args.external:
            raise UsageFailure("--notify-failure requires a local non-Codex turn with a message")
        try:
            args.notify_failure = str(uuid.UUID(notify))
        except ValueError:
            raise UsageFailure("--notify-failure requires a Codex thread UUID") from None
    if command == "send" and body is None:
        raise UsageFailure("send requires --message or --message-file")
    if command == "send" or getattr(args, "mode", None) == "queue":
        if hasattr(args, "last_turn") and args.mode == "queue":
            raise UsageFailure("--last-turn requires followup delivery")
        if ((args.mode == "queue" or hasattr(args, "service_tier_for_turn"))
                and args.request_id is not None and not codex_queue.nonempty(args.request_id)):
            raise UsageFailure("--request-id must not be empty")
        codex_queue.validate_send_options(
            mode=args.mode, message=body, harness=_infer_effective_harness(args) or "codex",
            service_tier_for_turn=getattr(args, "service_tier_for_turn", None), service_tier=args.service_tier,
            model=args.model, effort=args.effort, wait=args.wait, reply_to=args.reply_to)
    if command in {"create", "send"}:
        acp_v1.run(args, harness=_infer_effective_harness(args), message=body)
    if command == "create":
        eff_h_check = _infer_effective_harness(args)
        if args.backend and eff_h_check != "agy":
            raise UsageFailure("--backend requires --harness agy")
        if getattr(args, "app_project", None) and eff_h_check != "agy":
            raise UsageFailure("--app-project requires --harness agy")
        if getattr(args, "agent", None) is not None and eff_h_check != "acp":
            raise UsageFailure("--agent is only supported with --harness acp")
        if getattr(args, "ephemeral", False):
            if body is None:
                raise UsageFailure("--ephemeral requires --message or --message-file")
            if eff_h_check in (None, "codex"):
                raise UnsupportedCapabilityError(
                    "codex",
                    "ephemeral",
                    "Codex threads are persisted by app-server and do not support --ephemeral",
                )
    if command in {"create", "send"} and getattr(args, "format", "json") == "quiet" and not getattr(args, "wait", False):
        raise UsageFailure("--format quiet requires --wait on create/send")
    if command in {"create", "fork", "resume"} and body is None and (args.wait or args.reply_to or args.consumer):
        raise RuntimeFailure("--wait/--reply-to/--consumer require a message")

    if command == "resume" and args.harness:
        resolve_driver_route(command, args.harness)

    if command == "watch":
        return await _run_watch_command(args, registry=registry, node_arg=node_arg)

    request_id = getattr(args, "request_id", None) or str(uuid.uuid4())

    # Multi-node read-only fan-out (`--node all`)
    if node_arg == "all" and registry is not None:
        async def _local_fanout():
            # Force explicit "local" so HMUX_NODE=all never triggers infinite recursive fan-out.
            local_args = argparse.Namespace(**{**vars(args), "node": "local"})
            try:
                res = await run(local_args, commit_callbacks=commit_callbacks)
                return {"node": registry.local_node_id, "ok": True, **res}
            except Exception as error:
                return {"node": registry.local_node_id, "ok": False, "error": str(error)}

        async def _remote_fanout(spec):
            try:
                res = await _dispatch_remote_command(
                    args, registry, spec, actor=actor, explicit_actor=explicit_actor, body=body, request_id=request_id
                )
                return {"node": spec.name, "ok": True, **res, "requestedNode": spec.name}
            except Exception as error:
                failure = {"node": spec.name, "ok": False, "error": str(error)}
                if isinstance(error, RemoteRpcError) and error.error_type == "UnsupportedRemoteCapability":
                    failure.update(status="unsupported", errorType=error.error_type)
                return failure

        per_node = list(await asyncio.gather(_local_fanout(), *(_remote_fanout(s) for s in registry.list_nodes())))
        if command == "list":
            merged_threads = []
            merged_sessions = []
            for entry in per_node:
                if entry.get("ok"):
                    for row in entry.get("threads") or []:
                        merged_threads.append({**row, "node": entry["node"]})
                    for row in entry.get("sessions") or []:
                        merged_sessions.append({**row, "node": entry["node"]})
            merged_threads.sort(key=lambda r: float(r.get("updatedAt") or 0.0), reverse=True)
            merged_sessions.sort(key=lambda r: float(r.get("updatedAt") or 0.0), reverse=True)
            lim = getattr(args, "limit", None)
            if lim is not None:
                merged_threads = merged_threads[:lim]
                merged_sessions = merged_sessions[:lim]
            out_fanout: dict = {"nodes": per_node, "threads": merged_threads}
            if any(not entry.get("ok") for entry in per_node):
                out_fanout["partial"] = True
            if merged_sessions or getattr(args, "harness", None):
                out_fanout["sessions"] = merged_sessions
            return out_fanout
        return {"nodes": per_node}

    # Single remote node routing (non-wait commands)
    if node_arg is not None and command != "wait" and registry is not None:
        is_layer2 = command in {"mail", "inbox"}
        remote_spec = registry.resolve_layer2(node_arg) if is_layer2 else registry.resolve_layer1(node_arg)
        if remote_spec is not None:
            if notify is not None:
                raise UsageFailure("Cross-node --notify-failure is disabled")
            result = await _dispatch_remote_command(
                args, registry, remote_spec, actor=actor, explicit_actor=explicit_actor, body=body, request_id=request_id
            )
            return _mail_result(args, result, remote_spec.name) if command == "mail" else result

    if command == "section" and org_op == "section.list":
        resolved = resolve_state_dir(home=args.home, state_dir=args.state_dir, bus_dir=args.bus_dir,
                                     config_path=args.config_file)
        return await sections.list_existing(resolved, args.app_socket)

    # Local Layer 1 SessionDriver dispatch (zero Codex dependency for claude/pi/agy/dsh and `list --harness all`)
    eff_harness = _infer_effective_harness(args)
    if command != "wait" and (
        command == "status"
        or (command == "read" and getattr(args, "request_id", None) and eff_harness in (None, "__session_auto__"))
        or eff_harness == "__session_auto__"
        or eff_harness == "all"
        or (eff_harness is not None and eff_harness != "codex")
    ):
        return await _run_local_driver_command(
            args,
            effective_harness=eff_harness or ("agy" if command == "read" and getattr(args, "request_id", None) else "codex"),
            actor=explicit_actor if args.external else actor,
            body=body,
            request_id=request_id,
        )

    is_multi_wait = False
    local_sessions: list[dict[str, str]] = []
    if command == "wait":
        raw_sessions = list(getattr(args, "session", []) or [])
        wait_req_id = getattr(args, "request_id", None)
        if not args.thread and not args.name and not args.inbox and not raw_sessions and not wait_req_id:
            raise UsageFailure("Specify at least one --thread, --session, --name, --inbox, or --request-id")
        if args.inbox_kind and not args.inbox:
            raise UsageFailure("--inbox-kind requires --inbox")
        if args.doorbell and not args.inbox:
            raise UsageFailure("--doorbell requires --inbox")
        if args.no_advance and not args.consumer:
            raise UsageFailure("--no-advance requires --consumer")
        if args.peek and not args.consumer:
            raise UsageFailure("--peek requires --consumer")
        if wait_req_id and not raw_sessions and not args.thread and not args.name and not args.inbox:
            if args.consumer or args.wake_on_marker or args.idle_timeout or args.no_advance or args.peek or getattr(args, "from_now", False):
                raise UsageFailure("--request-id wait cannot be combined with --consumer, --wake-on-marker, --idle-timeout, --no-advance, --peek, or --from-now")
            if node_arg not in (None, "local") and registry is not None:
                spec = registry.resolve_layer1(node_arg)
                if spec is not None:
                    transport = SshTransport(spec)
                    ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
                    require_remote_features(ping, spec.name, {"driverWaitTurn"})
                    wait_args = {"readRequestId": wait_req_id, "timeout": args.timeout}
                    if args.turn:
                        wait_args["turn"] = args.turn
                    return await transport.call_wait(
                        wait_args,
                        op="driver.wait_turn",
                        sender=registry.qualify_sender(explicit_actor if args.external else actor),
                        origin_node=registry.local_node_id,
                        external=args.external,
                        timeout=args.timeout,
                    )
            resolved_req_cfg = resolve_state_dir(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
            drv_store = SessionOverlayStore(resolved_req_cfg["effectiveStateDir"])
            receipt = drv_store.read_receipt(wait_req_id)
            if not isinstance(receipt, dict) or not receipt.get("harness") or not receipt.get("sessionId"):
                raise UsageFailure(f"No driver receipt found for --request-id '{wait_req_id}'")
            rec_turn = (receipt.get("result") or {}).get("turnId") if isinstance(receipt.get("result"), dict) else None
            if not rec_turn:
                raise UsageFailure(f"Receipt '{wait_req_id}' has no turnId recorded yet")
            if args.turn and args.turn != rec_turn:
                raise UsageFailure(f"--turn '{args.turn}' does not match receipt turn '{rec_turn}'")
            waited = await wait_for_turn_completion(
                drv_store, str(receipt["harness"]), str(receipt["sessionId"]), str(rec_turn), timeout=args.timeout
            )
            return {**waited, "requestId": wait_req_id}

        local_threads, local_names, local_inboxes, remote_targets = list(args.thread), list(args.name), list(args.inbox), {}
        if registry is not None:
            local_threads, local_names, local_inboxes, local_sessions, remote_targets = _wait_targets(args, registry, node_arg)
        else:
            default_h = getattr(args, "harness", None)
            default_h_canon = normalize_harness_name(default_h) if default_h and default_h != "all" else None
            for raw in raw_sessions:
                if ":" in raw:
                    prefix, bare = raw.split(":", 1)
                    try:
                        h = normalize_harness_name(prefix)
                        if h == "codex":
                            local_threads.append(bare)
                        else:
                            local_sessions.append({"harness": h, "sessionId": bare})
                        continue
                    except ConfigUsageError:
                        pass
                if default_h_canon == "codex":
                    local_threads.append(raw)
                else:
                    local_sessions.append(
                        {"sessionId": raw, **({"harness": default_h_canon} if default_h_canon else {})}
                    )

        # Resolve any unspecified local session harnesses from SessionOverlayStore
        resolved_local_sessions: list[dict[str, str]] = []
        resolved_wait_cfg: dict | None = None
        if local_sessions:
            resolved_wait_cfg = resolve_state_dir(
                home=args.home,
                state_dir=getattr(args, "state_dir", None),
                bus_dir=getattr(args, "bus_dir", None),
                config_path=args.config_file,
                bus_only=False,
            )
            local_state_root = resolved_wait_cfg["effectiveStateDir"]
            drv_store = SessionOverlayStore(local_state_root)
            for item in local_sessions:
                if item.get("harness"):
                    if item["harness"] == "codex":
                        local_threads.append(item["sessionId"])
                    else:
                        found = drv_store.find_session(harness=item["harness"], session_id=item["sessionId"])
                        resolved_local_sessions.append({"harness": found["harness"], "sessionId": found["sessionId"]})
                else:
                    found = drv_store.find_session(session_id=item["sessionId"])
                    resolved_local_sessions.append({"harness": found["harness"], "sessionId": found["sessionId"]})
        else:
            local_state_root = None

        if remote_targets:
            wait_req_id = getattr(args, "request_id", None)
            if args.turn or wait_req_id:
                if (local_threads or local_names or local_inboxes or resolved_local_sessions
                        or len(remote_targets) != 1
                        or args.consumer or args.wake_on_marker or args.idle_timeout or args.no_advance or args.peek or getattr(args, "from_now", False)):
                    raise UsageFailure(
                        "--turn/--request-id remote wait requires a single non-Codex --session without --consumer, --wake-on-marker, --idle-timeout, --no-advance, --peek, or --from-now"
                    )
                remote_node_name, bucket = next(iter(remote_targets.items()))
                if bucket.get("threads") or bucket.get("names") or bucket.get("inboxes") or len(bucket.get("sessions") or []) != 1:
                    raise UsageFailure("--turn/--request-id remote wait requires a single non-Codex --session")
                spec = registry.resolve_layer1(remote_node_name)
                assert spec is not None
                target_sess = bucket["sessions"][0]
                transport = SshTransport(spec)
                ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
                require_remote_features(ping, spec.name, {"driverWaitTurn"})
                wait_args = {
                    "harness": target_sess.get("harness"),
                    "sessionId": target_sess["sessionId"],
                    "timeout": args.timeout,
                }
                if args.turn:
                    wait_args["turn"] = args.turn
                if wait_req_id:
                    wait_args["readRequestId"] = wait_req_id
                return await transport.call_wait(
                    wait_args,
                    op="driver.wait_turn",
                    sender=registry.qualify_sender(explicit_actor if args.external else actor),
                    origin_node=registry.local_node_id,
                    external=args.external,
                    timeout=args.timeout,
                )
            from_now_flag = bool(getattr(args, "from_now", False))
            if from_now_flag:
                if args.consumer:
                    raise UsageFailure("--from-now cannot be combined with --consumer")
                if local_threads or local_names or local_inboxes or any(
                    b.get("threads") or b.get("names") or b.get("inboxes") for b in remote_targets.values()
                ):
                    raise UsageFailure("--from-now is only supported for non-Codex driver sessions")
                for remote_node_name in remote_targets:
                    spec = registry.resolve_layer1(remote_node_name)
                    assert spec is not None
                    ping = await SshTransport(spec).call("ping", {}, origin_node=registry.local_node_id, timeout=30.0)
                    require_remote_features(ping, spec.name, {"driverWaitTurn"})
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
                    require_binary=bool(local_threads or local_names),
                    bus_only=not (local_threads or local_names or resolved_local_sessions),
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
                local_driver_sessions=resolved_local_sessions,
                local_state_dir=local_state_root,
                local_bus_dir=resolved_wait_cfg["effectiveBusDir"] if resolved_wait_cfg else None,
                local_shared_bus=bool(resolved_wait_cfg["sharedBus"]) if resolved_wait_cfg else False,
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
                from_now=from_now_flag,
            )

        # Pure local driver-session wait (zero Codex binary dependency, unified CursorStore on busDir!)
        if resolved_local_sessions and not local_threads and not local_names and not local_inboxes:
            assert local_state_root is not None and resolved_wait_cfg is not None
            drv_store = SessionOverlayStore(local_state_root)
            wait_req_id = getattr(args, "request_id", None)
            if args.turn or wait_req_id:
                if (len(resolved_local_sessions) != 1
                        or args.consumer or args.wake_on_marker or args.idle_timeout or args.no_advance or args.peek or getattr(args, "from_now", False)):
                    raise UsageFailure(
                        "--turn/--request-id wait requires a single --session without --consumer, --wake-on-marker, --idle-timeout, --no-advance, --peek, or --from-now"
                    )
                target_item = resolved_local_sessions[0]
                target_turn = args.turn
                if wait_req_id:
                    receipt = drv_store.read_receipt(wait_req_id)
                    if not isinstance(receipt, dict):
                        raise UsageFailure(f"No driver receipt found for --request-id '{wait_req_id}'")
                    if receipt.get("sessionId") and receipt["sessionId"] != target_item["sessionId"]:
                        raise UsageFailure(
                            f"--request-id '{wait_req_id}' belongs to session '{receipt['sessionId']}', not '{target_item['sessionId']}'"
                        )
                    rec_turn = (receipt.get("result") or {}).get("turnId") if isinstance(receipt.get("result"), dict) else None
                    if not rec_turn:
                        raise UsageFailure(f"Receipt '{wait_req_id}' has no turnId recorded yet")
                    if target_turn and target_turn != rec_turn:
                        raise UsageFailure(f"--turn '{target_turn}' does not match receipt turn '{rec_turn}'")
                    target_turn = str(rec_turn)
                waited = await wait_for_turn_completion(
                    drv_store, target_item["harness"], target_item["sessionId"], str(target_turn), timeout=args.timeout
                )
                return {**waited, **({"requestId": wait_req_id} if wait_req_id else {})}
            cursors = CursorStore(
                resolved_wait_cfg["effectiveBusDir"],
                doorbell_base(),
                shared_fs=bool(resolved_wait_cfg["sharedBus"]),
                node_id=resolved_wait_cfg["effectiveNodeId"],
            )
            return await wait_driver_sessions(
                drv_store,
                cursors,
                resolved_local_sessions,
                node_id=resolved_wait_cfg["effectiveNodeId"],
                markers=args.wake_on_marker,
                marker_mode=args.marker_match,
                consumer=args.consumer,
                no_advance=args.no_advance,
                peek_only=args.peek,
                from_now=getattr(args, "from_now", False),
                timeout=args.timeout,
                idle_timeout=args.idle_timeout,
                commit_callbacks=commit_callbacks,
                delivery_checks=delivery_checks,
                local_state_dir=local_state_root,
            )

        # Propagate any codex `--session` items folded into `local_threads`.
        args.thread = local_threads
        args.name = local_names
        args.inbox = local_inboxes
        local_sessions = resolved_local_sessions
        is_multi_wait = (
            (len(args.thread) + len(args.name) != 1)
            or bool(local_sessions or args.inbox or args.wake_on_marker or args.consumer or args.idle_timeout or args.no_advance or args.peek)
        )
        if args.turn and is_multi_wait:
            raise UsageFailure(
                "--turn is only supported for single-thread wait without multi-target, session, inbox, marker, consumer, or idle-timeout options"
            )
        if getattr(args, "request_id", None):
            raise UsageFailure("--request-id wait is only supported for single local non-Codex driver sessions")
        if getattr(args, "from_now", False):
            raise UsageFailure("--from-now is only supported for local non-Codex driver sessions")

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
        require_binary=needs_binary and command != "doctor",
        bus_only=(not needs_binary) and not bool(local_sessions),
        resolve_legacy_state=(command == "gc" and not args.bus_only)
        or (command == "commit" and not args.token.strip().startswith("cmt-bus-")),
        strict_socket_dir=(command != "doctor"),
    )
    tasks = Tasks(runtime)
    if command == "section":
        return await sections.mutate_section(tasks, org_op, org_args, request_id)
    if command == "rename":
        return await tasks.rename(org_args["thread"], args.title, request_id=request_id)
    description = {
        k: v
        for k, v in vars(args).items()
        if k not in {"request_id", "wait", "reply_to", "timeout", "consumer", "format", "config_file", "tags", "section"}
    }
    # Preserve v0.7.1 Codex request receipt fingerprint compatibility:
    # fold `--session` into `thread` and omit new v0.8.0 default-only fields (`harness`, `session`, `permission_mode`).
    if description.get("session") and not description.get("thread"):
        description["thread"] = description["session"]
    description.pop("session", None)
    if description.get("harness") in (None, "codex"):
        description.pop("harness", None)
    if description.get("backend") is None:
        description.pop("backend", None)
    if description.get("app_project") is None:
        description.pop("app_project", None)
    if description.get("permission_mode") is None:
        description.pop("permission_mode", None)
    if description.get("service_tier") is None:
        description.pop("service_tier", None)
    if description.get("agent") is None:
        description.pop("agent", None)
    if not description.get("ephemeral"):
        description.pop("ephemeral", None)
    if description.get("cursor") is None:
        description.pop("cursor", None)
    if not description.get("follow"):
        description.pop("follow", None)
    if description.get("limit") is None:
        description.pop("limit", None)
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
        retention_map = {
            h: cfg["logRetentionDays"]
            for h, cfg in (getattr(runtime, "drivers_config", None) or {}).items()
            if isinstance(cfg, dict) and cfg.get("logRetentionDays") is not None
        }
        return run_gc(
            runtime.state,
            runtime.doorbell_dir,
            bus_dir=runtime.bus_dir,
            bus_only=args.bus_only,
            shared_fs=runtime.shared_bus,
            node_id=runtime.node_id,
            max_age_days=args.max_age_days,
            trim_inbox_days=args.trim_inbox_days,
            driver_log_retention_days=retention_map or None,
            dry_run=args.dry_run,
        )

    if command == "mail":
        scope = _resolve_scope(args)
        if args.mail_command == "send":
            if not actor:
                raise UsageFailure("mail send requires an identity via --as, --sender, or HMUX_AGENT")
            tasks.presence.touch(actor, armed=False)
            mail_body = _read_text_input(args.body, args.body_file)
            result = await tasks.mail.send(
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
            return _mail_result(args, result)
        if args.mail_command == "check":
            if not actor:
                raise UsageFailure("mail check requires a reader identity via --as, --sender, or HMUX_AGENT")
            if args.limit < 0:
                raise UsageFailure("--limit must be nonnegative")
            tasks.presence.touch(actor, armed=False)
            return _mail_result(args, await tasks.mail.check(scope=scope, reader=actor, limit=args.limit))
        if args.mail_command == "list":
            if not actor:
                raise UsageFailure("mail list requires a reader identity via --as, --sender, or HMUX_AGENT")
            tasks.presence.touch(actor, armed=False)
            result = await tasks.mail.list_mail(
                scope=scope,
                reader=actor,
                state=args.mail_state,
                priority=args.priority,
                broadcast_only=args.broadcast_only,
                limit=args.limit,
            )
            return _mail_result(args, result)
        if args.mail_command == "read":
            return tasks.mail.read_mail(scope=scope, mail_id=args.mail_id)
        if not actor:
            raise UsageFailure("mail ack requires a reader identity via --as, --sender, or HMUX_AGENT")
        tasks.presence.touch(actor, armed=False)
        result = await tasks.mail.ack(
            scope=scope,
            reader=actor,
            mail_id=args.mail_id,
            through_seq=args.through_seq,
            broadcast_only=args.broadcast_only,
            note=args.note,
        )
        return _mail_result(args, result)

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
                    recover_legacy_request=bool(args.request_id),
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
            return await build_doctor_report(
                runtime,
                tasks,
                version=__version__,
                provider=getattr(args, "provider", None),
                include_app_checks=(command == "doctor"),
                install_meta=_install_meta(),
            )

        async def server_operation():
            if args.server_command == "ensure":
                return asdict(await runtime.endpoint(args.provider))
            return await runtime.stop(args.provider)

        return await tasks.mutate(request_id, description, server_operation)
    if command in {"list", "find"}:
        if command == "find":
            return {"thread": select_name(await tasks.list(args.provider, args.archived), args.name)}
        filters = {k: v for k, v in (("name", args.name), ("limit", args.limit)) if v is not None}
        return {"threads": await tasks.list(args.provider, args.archived, **filters, **org_args)}
    if command == "models":
        return await tasks.models(args.provider)
    if command in THREAD_OPERATIONS:
        return await tasks.manage_thread(command, thread=args.thread or args.session, name=args.name,
                                         provider=args.provider, request_id=request_id,
                                         actor=explicit_actor if args.external else actor, external=args.external)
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
            driver_sessions=local_sessions,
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
    external_task = args.external and command in {"create", "fork", "resume", "send"}
    if external_task:
        tasks.check_external_receipts(request_id, first_turn=command != "send" and body is not None)
    source = None
    codex_thread = getattr(args, "thread", None) or getattr(args, "session", None)
    if command == "fork":
        source = await tasks.resolve(codex_thread, args.name, ensure_catalog=True)
    elif command != "create":
        row = await tasks.resolve(
            codex_thread,
            args.name,
            args.provider,
            ensure_catalog=(command in {"resume", "send"}),
        )
    destination = await tasks.resolve(thread=args.reply_to) if getattr(args, "reply_to", None) else None
    attribution = None
    if external_task:
        attribution = Attribution(explicit_actor, runtime.node_id, getattr(args, "message_prefix", None),
                                  getattr(runtime, "message_prefix", "none"), args.reply_to,
                                  destination["id"] if destination else None)
        description.update(fingerprint_fields(attribution))
        for field in ("message_prefix", "message_file", "sender", "as_agent"):
            description.pop(field, None)
        if command in {"fork", "resume"}:
            description["thread"] = source["id"] if command == "fork" else row["id"]
    context = {}
    for attr, field in [("context_window", "model_context_window"), ("auto_compact_token_limit", "model_auto_compact_token_limit")]:
        if getattr(args, attr, None) is not None:
            context[field] = getattr(args, attr)
    if command in {"create", "fork"}:
        if org_args:
            description["organization"] = org_args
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
                service_tier=args.service_tier,
                context=context,
                origin="external" if args.external else "hmux", sender=actor,
                organization_config=getattr(runtime, "organization", None), **org_args,
                **({"last_turn_id": args.last_turn} if hasattr(args, "last_turn") else {}),
            ),
            first_turn=body is not None,
        )
        if hasattr(args, "last_turn"):
            result = fork_boundary.guard(result, source["id"], args.last_turn)
        if result.get("blocked") is True:
            return result
        row = {"id": result["threadId"], "modelProvider": result["provider"]}
    elif command == "resume":
        result = await tasks.mutate(
            request_id,
            description,
            lambda: tasks.resume(row, model=args.model, effort=args.effort, service_tier=args.service_tier,
                                 context=context, with_message=body is not None),
            first_turn=body is not None,
        )
    elif command == "read":
        limit = 1 if args.last else args.limit
        return {"thread": await tasks.read(row, limit=limit) if limit is not None else await tasks.read(row)}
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
        receipt = await delivery.send_with_receipt(
            tasks, row, body, request_id=send_id, mode=getattr(args, "mode", "followup"),
            model=args.model, effort=args.effort, service_tier=args.service_tier,
            service_tier_for_turn=getattr(args, "service_tier_for_turn", None), consumer=consumer, local=True,
            attribution=attribution)
        result = {**result, **receipt}
        if receipt.get("status") == "delivery_unknown":
            return result
        if destination:
            result.update(tasks.launch_watcher(row, receipt["turnId"], destination, send_id, timeout=0))
        if args.wait:
            result.update(await tasks.wait(row, receipt["turnId"], args.timeout))
    return decorate_fork_result(result, "codex", body) if command == "fork" else result


def main(argv=None):
    args = parser().parse_args(argv)
    commit_callbacks = []
    delivery_checks = []
    try:
        result = asyncio.run(run(args, commit_callbacks=commit_callbacks, delivery_checks=delivery_checks))
        if args.command in {"snapshot", "ui"}:
            return result
        if args.command == "watch":
            return status_code(result)
        if args.command == "handoff" and args.handoff_command == "prepare":
            # Redirected output is the exact UTF-8 mail body, including at 64 KiB.
            body = handoff.dumps(result)
            if hasattr(sys.stdout, "buffer"):
                sys.stdout.buffer.write(body.encode("utf-8"))
            else:
                sys.stdout.write(body)
            sys.stdout.flush()
            return 0
        if status_code(result) == 7 and result.get("recoveryHint"):
            print(json.dumps(result, ensure_ascii=True), file=sys.stderr)
            return 7
        output = _render_output(args, result)
        for check in delivery_checks:
            check()
        # ASCII JSON survives Windows legacy console encodings; JSON decoders
        # recover the original Unicode titles, messages and paths exactly.
        if getattr(args, "format", None) == "quiet":
            if output:
                print(output, end="" if output.endswith("\n") else "\n", flush=True)
            for warning in quiet_warnings(result, last=getattr(args, "last", False)):
                print(warning, file=sys.stderr)
        else:
            print(output, flush=True)
        for callback in commit_callbacks:
            callback()
        return status_code(result)
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return int(exc.code)
        print(str(exc.code), file=sys.stderr)
        return 1
    except (DeliveryUnknownError, DriverDeliveryUnknownError) as error:
        print(json.dumps(error.to_dict(), ensure_ascii=True), file=sys.stderr)
        return 7
    except RemoteRpcError as error:
        print(json.dumps({"error": str(error), "errorType": error.error_type, "node": error.node,
                          **error.recovery}, ensure_ascii=True), file=sys.stderr)
        return error.exit_code
    except TunnelUsageError as error:
        payload = {"error": str(error), "errorType": type(error).__name__}
        if error.error_code:
            payload["errorCode"] = error.error_code
        if error.remediation:
            payload["remediation"] = error.remediation
        print(json.dumps(payload, ensure_ascii=True), file=sys.stderr)
        return 2
    except (
        UsageFailure,
        ConsumerBusyError,
        MailUsageError,
        InboxUsageError,
        ConfigUsageError,
        HarnessNotInstalledError,
        UnsupportedCapabilityError,
        UpgradeUsageError,
    ) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 2
    except (RuntimeFailure, ConfigError, RpcError, TransportError, UpgradeError, OSError, ValueError, TimeoutError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.command in {"watch", "snapshot", "ui"}:
            return 130
        print(json.dumps({"error": "Client interrupted; native task may still be running. Read before resending."}), file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
