"""Transport-agnostic JSON-RPC envelope (stdin/stdout) and zero-daemon SSH transport."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from . import __version__, codex_queue, delivery, fork_boundary, queue_cli
from .compat import LEGACY_REMOTE_COMMAND, RUNTIME_PREFIX, env_get, external_message, hmux_command_missing
from .config import ConfigUsageError, normalize_harness_name, resolve_state_dir
from .drivers import (
    DriverDeliveryUnknownError,
    DriverRegistry,
    HarnessNotInstalledError,
    SessionOverlayStore,
    UnsupportedCapabilityError,
    resolve_driver_route,
    wait_driver_sessions,
)
from .drivers import acp_v1
from .drivers.base import decorate_fork_result
from .drivers.codex import validate_permission_mode, validate_service_tier
from .drivers.detached import select_last_turn, validate_detached_effort
from .drivers.wait import session_cursor_key
from .inbox import ConsumerBusyError, CursorStore, InboxUsageError
from .mail import MailUsageError
from .nodes import NodeRegistry, NodeSpec
from .runtime import Runtime, RuntimeFailure, build_doctor_report, doorbell_base
from .state import FileLock, atomic_json, detect_network_fs, key, locked, private_dir, read_json
from .tasks import Tasks, TERMINAL, THREAD_OPERATIONS, select_name, validate_native_command, validate_send_mode
from .transport import RpcError, TransportError
from .tunnel import TunnelUsageError, deregister_ephemeral_tunnel, register_ephemeral_tunnel


PROTO_VERSION = 1
DRIVER_RPC_OPS = (
    "driver.create",
    "driver.send",
    "driver.list",
    "driver.read",
    "driver.status",
    "driver.interrupt",
    "driver.fork",
    "driver.wait_peek",
    "driver.wait_commit",
)
TUNNEL_RPC_OPS = (
    "tunnel.register",
    "tunnel.deregister",
)
STRICT_LOGICAL_OPS = frozenset({"send", "fork", "driver.create", "driver.send", "driver.fork"})


def ping_capabilities() -> dict[str, Any]:
    """Static protocol support, independent of installed adapters or running services."""
    from .snapshot import CAPABILITIES

    return {
        "driverOps": list(DRIVER_RPC_OPS),
        "tunnelOps": list(TUNNEL_RPC_OPS),
        "readOnlyWatch": True,
        "driverReadCursor": True,
        "codexServiceTier": True,
        "codexReadLimit": True,
        "driverReadLast": True,
        "codexModels": True,
        "codexArchive": True,
        "codexUnarchive": True,
        "codexCompact": True,
        "handoffRefsV1": True,
        "historySearchV1": True,
        "codexTextSearchV1": True,
        "codexSearchOccurrencesV1": True,
        fork_boundary.CAPABILITY: True,
        **dict.fromkeys(acp_v1.FEATURES, True),
        **dict.fromkeys(codex_queue.CAPABILITIES.values(), True),
        **CAPABILITIES,
    }


def _unwrap_strict(payload: dict) -> tuple[str, dict, set[str]]:
    op = payload.get("op")
    required = payload.get("requires")
    if (payload.keys() != {"op", "args", "requires"} or not isinstance(op, str)
            or op not in STRICT_LOGICAL_OPS or not isinstance(payload.get("args"), dict)
            or not isinstance(required, list) or not required
            or not all(isinstance(key, str) and key.strip() for key in required)):
        raise ConfigUsageError("Invalid v1.strict logical op, args or requires")
    capabilities = ping_capabilities()
    for key in required:
        if capabilities.get(key) is not True:
            raise UnsupportedCapabilityError("rpc", key)
    return op, payload["args"], set(required)


_lease_epoch_lock = threading.Lock()
_last_lease_epoch = 0


def _next_lease_epoch() -> int:
    global _last_lease_epoch
    # Keep the v0.4.x wire unit and fence clock ties within this process.
    with _lease_epoch_lock:
        _last_lease_epoch = max(int(time.time() * 1_000), _last_lease_epoch + 1)
        return _last_lease_epoch


class DeliveryUnknownError(RuntimeError):
    """Mutating remote RPC lost transport mid-flight; caller may safely retry with the same requestId."""

    def __init__(self, message: str, *, node: str, request_id: str | None = None, detail: str | None = None):
        super().__init__(message)
        self.node = node
        self.request_id = request_id
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": "delivery_unknown",
            "error": str(self),
            "errorType": "DeliveryUnknownError",
            "node": self.node,
            "retryable": True,
        }
        if self.request_id:
            out["requestId"] = self.request_id
        if self.detail:
            out["detail"] = self.detail
        return out


class RemoteRpcError(RuntimeFailure):
    """Structured error returned from a remote CPR node."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        error_type: str = "RemoteRpcError",
        error_code: str | None = None,
        node: str | None = None,
        thread_id: str | None = None,
    ):
        super().__init__(message)
        self.exit_code = exit_code
        self.error_type = error_type
        self.error_code = error_code
        self.node = node
        self.thread_id = thread_id


def _format_remote_command(spec: NodeSpec) -> str:
    """Format the fixed bootstrap command `<remote_command> rpc` safely for POSIX or Windows remote shells.

    No user payloads or untrusted arguments ever appear on this command line; all
    parameters travel inside the UTF-8 JSON envelope on stdin.
    """
    is_win = spec.remote_os == "windows"
    if isinstance(spec.remote_command, list):
        tokens = [*spec.remote_command, "rpc"]
    elif isinstance(spec.remote_command, str) and spec.remote_command.strip():
        raw = spec.remote_command.strip()
        if raw.endswith(" rpc") or raw == "rpc":
            return raw
        if is_win:
            return f"{raw} rpc"
        tokens = [*shlex.split(raw), "rpc"]
    else:
        tokens = ["hmux", "rpc"]

    if is_win:
        return subprocess.list2cmdline(tokens)
    return " ".join(shlex.quote(tok) for tok in tokens)


def _control_path_for(spec: NodeSpec) -> str:
    base = Path(env_get("HMUX_RUNTIME_DIR") or tempfile.gettempdir())
    ctrl_dir = private_dir(base / f"{RUNTIME_PREFIX}ssh-{os.getuid() if hasattr(os, 'getuid') else 'u'}")
    options = []
    for option in spec.ssh_options:
        name, value = option.split("=", 1) if "=" in option else option.split(None, 1)
        options.append((name.strip().casefold(), value.strip()))
    # Preserve relative order for repeated keys, including IdentityFile and first-value-wins options.
    options.sort(key=lambda pair: pair[0])
    identity = json.dumps([spec.target, options], separators=(",", ":"))
    # Keep Unix ControlPath short (<104 bytes on macOS).
    directory = str(ctrl_dir).replace("%", "%%")
    return str(Path(directory) / f"cm-{key(identity)[:12]}.sock")


def build_ssh_argv(spec: NodeSpec, *, connect_timeout: int = 15, multiplex: bool | None = None,
                   read_only: bool = False) -> list[str]:
    """Build a safe OpenSSH argv list (no shell=True, no insecure host-key bypass)."""
    argv = ["ssh"]
    if spec.ssh_config_file:
        argv.extend(["-F", spec.ssh_config_file])
    argv.extend([
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={int(connect_timeout)}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
    ])
    use_mux = (sys.platform != "win32") if multiplex is None else (multiplex and sys.platform != "win32")
    if spec.ssh_multiplex is not None:
        use_mux = bool(spec.ssh_multiplex) and sys.platform != "win32"
    if read_only:
        # OpenSSH takes the first value. Never compute a ControlPath in this mode.
        for option in ("ControlMaster=no", "ControlPath=none", "ControlPersist=no",
                       "StrictHostKeyChecking=yes", "CheckHostIP=no", "UpdateHostKeys=no",
                       "ClearAllForwardings=yes", "ProxyJump=none",
                       "ForwardAgent=no", "ForwardX11=no", "PermitLocalCommand=no", "RequestTTY=no"):
            argv.extend(["-o", option])
    elif use_mux:
        argv.extend([
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=60s",
            "-o", f"ControlPath={_control_path_for(spec)}",
        ])
    if not spec.ssh_config_file:
        for opt in spec.ssh_options:
            argv.extend(["-o", opt])
    argv.extend(["--", spec.target, _format_remote_command(spec)])
    return argv


class SshTransport:
    """Zero-daemon OpenSSH transport carrying JSON-RPC envelopes over stdin/stdout."""

    def __init__(self, spec: NodeSpec):
        self.spec = spec

    def _build_envelope(
        self,
        op: str,
        args: dict[str, Any],
        *,
        request_id: str | None = None,
        sender: str | None = None,
        origin_node: str | None = None,
        external: bool = False,
        exit_on_stdin_eof: bool = False,
    ) -> dict[str, Any]:
        # Node routing defaults belong to the logical operation, never the strict wrapper.
        env_args = dict(args["args"] if op == "v1.strict" else args)
        if self.spec.codex_home and "home" not in env_args:
            env_args["home"] = self.spec.codex_home
        if self.spec.state_dir and "stateDir" not in env_args:
            env_args["stateDir"] = self.spec.state_dir
        if self.spec.bus_dir and "busDir" not in env_args:
            env_args["busDir"] = self.spec.bus_dir
        if self.spec.config_file and "configFile" not in env_args:
            env_args["configFile"] = self.spec.config_file
        return {
            "protoVersion": PROTO_VERSION,
            "op": op,
            "args": {**args, "args": env_args} if op == "v1.strict" else env_args,
            "requestId": request_id,
            "sender": sender,
            "originNode": origin_node,
            "external": bool(external),
            "exitOnStdinEof": bool(exit_on_stdin_eof),
        }

    def _parse_response(self, stdout_bytes: bytes, stderr_bytes: bytes, returncode: int, *, mutating: bool, request_id: str | None) -> dict[str, Any]:
        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        if stdout_text:
            # Take the last non-empty JSON line in case login banners leaked noise.
            for line in reversed(stdout_text.splitlines()):
                candidate = line.strip()
                if not candidate.startswith("{"):
                    continue
                try:
                    payload = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict) and "ok" in payload:
                    if payload.get("ok"):
                        return payload.get("result") or {}
                    err_msg = payload.get("error") or f"Remote error on node '{self.spec.name}'"
                    thread_id = None
                    if (mutating and payload.get("ok") is False and request_id == payload.get("requestId")
                            and request_id and payload.get("status") == "delivery_unknown" and payload.get("exitCode") == 7
                            and codex_queue.nonempty(payload.get("threadId"))):
                        thread_id = payload["threadId"]
                    raise RemoteRpcError(
                        err_msg,
                        exit_code=int(payload.get("exitCode") or 1),
                        error_type=str(payload.get("errorType") or "RemoteRpcError"),
                        error_code=payload.get("errorCode"),
                        node=self.spec.name,
                        thread_id=thread_id,
                    )
        if returncode == 255:
            detail = stderr_text[-500:] if stderr_text else "SSH transport disconnected (exit 255)"
            if mutating:
                raise DeliveryUnknownError(
                    f"SSH transport lost during mutating call on node '{self.spec.name}'; "
                    f"inspect remote state or retry with the same requestId",
                    node=self.spec.name,
                    request_id=request_id,
                    detail=detail,
                )
            raise TransportError(f"SSH connection to node '{self.spec.name}' ({self.spec.target}) failed: {detail}")
        detail = stderr_text[-500:] or stdout_text[-500:] or f"exit code {returncode}"
        raise RemoteRpcError(
            f"Remote node '{self.spec.name}' returned invalid RPC response: {detail}",
            exit_code=1,
            node=self.spec.name,
        )

    async def _invoke(self, exchange, *, mutating: bool = False, request_id: str | None = None):
        spec = self.spec
        popen_extra: dict[str, Any] = {}
        if os.name == "nt":
            popen_extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while True:
            proc = await asyncio.create_subprocess_exec(
                *build_ssh_argv(spec),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **popen_extra,
            )
            result = await exchange(proc)
            if isinstance(result, dict):
                return result  # Wait cancelled or timed out locally.
            stdout, stderr = result
            returncode = int(proc.returncode or 0)
            if spec.remote_command is None and hmux_command_missing(stdout, stderr, returncode):
                spec = replace(spec, remote_command=LEGACY_REMOTE_COMMAND)
                continue
            return self._parse_response(stdout, stderr, returncode, mutating=mutating, request_id=request_id)

    async def call(
        self,
        op: str,
        args: dict[str, Any],
        *,
        request_id: str | None = None,
        sender: str | None = None,
        origin_node: str | None = None,
        external: bool = False,
        mutating: bool = False,
        timeout: float | None = 60.0,
    ) -> dict[str, Any]:
        envelope = self._build_envelope(
            op,
            args,
            request_id=request_id,
            sender=sender,
            origin_node=origin_node,
            external=external,
            exit_on_stdin_eof=False,
        )
        wire = (json.dumps(envelope, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")

        async def exchange(proc):
            try:
                return await asyncio.wait_for(proc.communicate(wire), timeout=timeout)
            except asyncio.CancelledError:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except Exception:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    with suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                raise
            except asyncio.TimeoutError as error:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    with suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                if mutating:
                    raise DeliveryUnknownError(
                        f"Timed out waiting for mutating call '{op}' on node '{self.spec.name}'",
                        node=self.spec.name,
                        request_id=request_id,
                    ) from error
                raise TransportError(f"RPC '{op}' timed out on node '{self.spec.name}'") from error

        return await self._invoke(exchange, mutating=mutating, request_id=request_id)

    async def call_wait(
        self,
        args: dict[str, Any],
        *,
        op: str = "wait",
        sender: str | None = None,
        origin_node: str | None = None,
        external: bool = False,
        cancel_event: asyncio.Event | None = None,
        timeout: float = 3600.0,
    ) -> dict[str, Any]:
        """Run a remote peek-only wait keeping stdin open until result or cancellation."""
        envelope = self._build_envelope(
            op,
            args,
            sender=sender,
            origin_node=origin_node,
            external=external,
            exit_on_stdin_eof=True,
        )
        wire = (json.dumps(envelope, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")

        async def exchange(proc):
            return await self._wait_exchange(proc, wire, cancel_event, timeout)

        return await self._invoke(exchange)

    async def _wait_exchange(self, proc, wire, cancel_event, timeout):
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        with suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(wire)
            await proc.stdin.drain()

        async def _close_remote():
            with suppress(Exception):
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    proc.terminate()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.5)

        async def _read_streams() -> tuple[bytes, bytes]:
            out_b, err_b = await asyncio.gather(proc.stdout.read(), proc.stderr.read())
            await proc.wait()
            return out_b, err_b

        read_task = asyncio.create_task(_read_streams())
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        try:
            wait_set = {read_task} | ({cancel_task} if cancel_task is not None else set())
            done, pending = await asyncio.wait(
                wait_set,
                timeout=max(timeout + 15.0, 30.0) if timeout else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task is not None and cancel_task in done and read_task not in done:
                await _close_remote()
                read_task.cancel()
                with suppress(asyncio.CancelledError):
                    await read_task
                return {"status": "cancelled", "events": []}
            if read_task not in done:
                await _close_remote()
                read_task.cancel()
                with suppress(asyncio.CancelledError):
                    await read_task
                return {"status": "timeout", "events": []}
            return read_task.result()
        except asyncio.CancelledError:
            await _close_remote()
            read_task.cancel()
            with suppress(asyncio.CancelledError):
                await read_task
            raise
        finally:
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cancel_task


def _start_stdin_eof_watcher(loop: asyncio.AbstractEventLoop, cancel_event: asyncio.Event) -> None:
    """Cross-platform (Linux/macOS/Windows) stdin EOF monitor using one tiny daemon thread."""
    def _watch():
        try:
            while True:
                chunk = sys.stdin.buffer.read(1)
                if not chunk:
                    break
        except Exception:
            pass
        loop.call_soon_threadsafe(cancel_event.set)

    thread = threading.Thread(target=_watch, name="hmux-stdin-eof", daemon=True)
    thread.start()


async def build_local_inventory(runtime: Runtime, tasks: Tasks) -> dict[str, Any]:
    """Assemble a unified 4-layer inventory for the local node without a registry daemon."""
    servers: list[dict[str, Any]] = []
    threads: list[dict[str, Any]] = []
    codex_error: str | None = None
    try:
        servers = await runtime.status()
    except Exception as error:
        codex_error = str(error)
    try:
        threads = await tasks.list()
    except Exception as error:
        if codex_error is None:
            codex_error = str(error)
    drv_registry = DriverRegistry(
        runtime.state,
        drivers_config=getattr(runtime, "drivers_config", None),
        codex_runtime=runtime,
        codex_tasks=tasks,
    )
    harnesses = drv_registry.probe_all(include_version=False)
    driver_sessions = drv_registry.store.list_sessions()
    out: dict[str, Any] = {
        "ok": True,
        "node": runtime.node_id,
        "bus": runtime.bus_name,
        "sharedBus": runtime.shared_bus,
        "os": "windows" if os.name == "nt" else sys.platform,
        "version": __version__,
        "harnesses": harnesses,
        "servers": servers,
        "threads": threads,
        "driverSessions": driver_sessions,
        "presence": tasks.presence.list_instances(),
        "inboxChannels": tasks.inboxes.known_channels(),
        "mailScopes": tasks.mail.list_scopes(),
    }
    if codex_error:
        out["codexWarning"] = codex_error
    return out


async def protected_codex_send(spec, op, args, *, request_id, sender, origin_node, external, timeout):
    """Pin the bootstrap so a failed write cannot be repeated through a compatibility alias."""
    feature = codex_queue.send_feature(op, args)
    if not feature or not codex_queue.nonempty(request_id):
        raise ConfigUsageError("Expected a protected Codex send and request ID")
    transport = SshTransport(spec if spec.remote_command else replace(spec, remote_command="hmux"))
    ping = await transport.call("ping", {}, origin_node=origin_node, timeout=30.0)
    codex_queue.require_capability(ping, feature)
    payload = {"op": op, "args": args, "requires": [codex_queue.CAPABILITIES[feature]]}
    thread = args.get("thread") or args.get("sessionId")

    def matches_target(reported):
        return (codex_queue.nonempty(reported) and reported != "last" and not reported.startswith("-")
                and reported.isprintable() and not any(ch.isspace() for ch in reported)
                and (not thread or thread == "last" or reported.startswith(thread)))

    try:
        result = await transport.call("v1.strict", payload, request_id=request_id, sender=sender,
                                      origin_node=origin_node, external=external, mutating=True, timeout=timeout)
        if not isinstance(result, dict) or result.get("requestId") != request_id:
            raise TransportError("Unverified send response")
        if result.get("status") == "delivery_unknown":
            reported = result.get("threadId")
            return delivery.unknown_delivery(request_id, reported if matches_target(reported) else thread, spec.name)
        if (result.get("accepted") is not True or not matches_target(result.get("threadId"))
                or result.get("delivery") != args["mode"]
                or (args.get("provider") and args["provider"] != result.get("provider"))):
            raise TransportError("Unverified delivery")
        if feature == "queue.add":
            if result.get("transport") == "legacy-cli" and result.get("correlation") == "unavailable":
                return result
            if result.get("transport") != "native" or not codex_queue.nonempty(result.get("queuedSubmissionId")):
                raise TransportError("Invalid queue acknowledgement")
        elif (not codex_queue.nonempty(result.get("turnId"))
              or result.get("requestedServiceTierForTurn") != args["serviceTierForTurn"]):
            raise TransportError("Invalid single-turn acknowledgement")
        if result.get("clientUserMessageId") != request_id:
            raise TransportError("Mismatched client ID")
        return result
    except (TransportError, DeliveryUnknownError, RemoteRpcError, OSError) as error:
        if isinstance(error, RemoteRpcError) and error.exit_code != 7 and (
            error.exit_code == 2 or error.error_type not in ("RemoteRpcError", "TransportError")
        ):
            raise
        reported = error.thread_id if isinstance(error, RemoteRpcError) else None
        return delivery.unknown_delivery(request_id, reported if matches_target(reported) else thread, spec.name)


async def _dispatch_driver_rpc(
    op: str,
    args: dict[str, Any],
    *,
    request_id: str,
    sender: str | None,
    external: bool,
    cancel_event: asyncio.Event | None,
    commit_callbacks: list | None,
    delivery_checks: list | None,
) -> dict[str, Any]:
    """Execute `driver.*` RPC operations without requiring Codex Runtime/binary."""
    resolved = resolve_state_dir(
        home=args.get("home"),
        state_dir=args.get("stateDir"),
        bus_dir=args.get("busDir"),
        config_path=args.get("configFile"),
        bus_only=False,
    )
    state_dir = resolved["effectiveStateDir"]
    bus_dir = resolved["effectiveBusDir"]
    shared_bus = bool(resolved["sharedBus"])
    node_id = resolved["effectiveNodeId"]
    registry = DriverRegistry(
        state_dir,
        drivers_config=resolved.get("drivers"),
        home=args.get("home"),
        binary=args.get("binary"),
        app_socket=args.get("appSocket"),
        bus_dir=args.get("busDir"),
        config_path=args.get("configFile"),
    )

    if op == "driver.wait_commit":
        token = str(args.get("token") or "")
        commit_root = bus_dir if token.strip().startswith("cmt-bus-") else state_dir
        cursors = CursorStore(bus_dir, doorbell_base(), shared_fs=shared_bus, node_id=node_id)
        res = await cursors.apply_commit(commit_root, token)
        res["node"] = node_id
        return res

    if op == "driver.wait_peek":
        raw_targets = list(args.get("sessions") or args.get("session") or [])
        targets: list[dict[str, str]] = []
        default_harness = args.get("harness")
        for item in raw_targets:
            if isinstance(item, dict) and item.get("sessionId"):
                h = item.get("harness") or default_harness
                raw_sid = str(item["sessionId"])
                if not h or h == "all":
                    rec = registry.store.find_session(session_id=raw_sid)
                    targets.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
                else:
                    rec = registry.store.find_session(harness=str(h), session_id=raw_sid)
                    targets.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
            elif isinstance(item, str) and item.strip():
                if default_harness and default_harness != "all":
                    rec = registry.store.find_session(harness=str(default_harness), session_id=item.strip())
                    targets.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
                else:
                    rec = registry.store.find_session(session_id=item.strip())
                    targets.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
        if not targets:
            raise ConfigUsageError("driver.wait_peek requires at least one session target")
        cursors = CursorStore(bus_dir, doorbell_base(), shared_fs=shared_bus, node_id=node_id)
        return await wait_driver_sessions(
            registry.store,
            cursors,
            targets,
            node_id=node_id,
            markers=list(args.get("wakeOnMarker") or []),
            marker_mode=str(args.get("markerMatch") or "line"),
            consumer=args.get("consumer"),
            no_advance=bool(args.get("noAdvance")),
            peek_only=bool(args.get("peek", True)),
            lease_epoch=args.get("leaseEpoch"),
            fanout_group=args.get("fanoutGroup"),
            cancel_event=cancel_event,
            timeout=float(args.get("timeout", 3600)),
            idle_timeout=float(args.get("idleTimeout", 0)),
            commit_callbacks=commit_callbacks,
            delivery_checks=delivery_checks,
            local_state_dir=state_dir,
        )

    harness = str(args.get("harness") or "").strip() or None
    if op == "driver.list":
        res = await registry.list_all_sessions(
            harness=harness or "all",
            name=args.get("name"),
            provider=args.get("provider"),
            archived=bool(args.get("archived")),
            limit=args.get("limit"),
        )
        res["node"] = node_id
        return res

    body = args.get("message")
    service_tier = args.get("serviceTier")
    codex_kwargs = {"service_tier": service_tier} if service_tier is not None else {}
    if args.get("serviceTierForTurn") is not None:
        codex_kwargs["service_tier_for_turn"] = args["serviceTierForTurn"]
    if op == "driver.send" and harness == "codex" and args.get("consumer"):
        codex_kwargs["consumer"] = args["consumer"]
    if op == "driver.fork" and "lastTurnId" in args:
        codex_kwargs["last_turn_id"] = args["lastTurnId"]
        codex_kwargs["consumer"] = args.get("consumer")
        codex_kwargs["context"] = {
            key: int(args[field]) for field, key in (("contextWindow", "model_context_window"),
                ("autoCompactTokenLimit", "model_auto_compact_token_limit")) if args.get(field) is not None
        }
    if op in {"driver.create", "driver.send", "driver.fork"}:
        if harness:
            harness = normalize_harness_name(harness)
            validate_service_tier(harness, service_tier)
            validate_detached_effort(harness, args.get("effort"))
            if harness == "codex" and body is not None:
                mode = args.get("mode", "followup")
                validate_send_mode(mode, wait=args.get("wait"), model=args.get("model"),
                                   effort=args.get("effort"), service_tier=service_tier,
                                   allow_steer=op == "driver.send")
                codex_kwargs["mode"] = mode
        if external and not sender:
            raise RuntimeFailure("External writes require --as or --sender attribution")
        if external and body is not None:
            body = external_message(sender, body)

    consumer_anchor = args.get("consumer")

    async def _anchor_remote_consumer(
        hname: str,
        session_id: str,
        *,
        last_seq: int,
        log_gen: int = 1,
        only_if_missing: bool = False,
    ) -> None:
        if not consumer_anchor or hname == "codex":
            return
        cursors = CursorStore(bus_dir, doorbell_base(), shared_fs=shared_bus, node_id=node_id)
        skey = session_cursor_key(node_id, hname, session_id)
        await cursors.anchor_session(
            str(consumer_anchor),
            skey,
            node=node_id,
            harness=hname,
            session_id=session_id,
            last_seq=last_seq,
            log_generation=log_gen,
            only_if_missing=only_if_missing,
        )

    if op == "driver.create":
        if not harness:
            raise ConfigUsageError("driver.create requires 'harness'")
        drv = registry.get(harness)
        create_kwargs: dict[str, Any] = {
            "title": args.get("title"),
            "cwd": args.get("cwd"),
            "provider": args.get("provider"),
            "model": args.get("model"),
            "effort": args.get("effort"),
            "permission_mode": args.get("permissionMode"),
            "ephemeral": bool(args.get("ephemeral", False)),
            "message": body,
            "wait": bool(args.get("wait")),
            "timeout": float(args.get("timeout", 3600)),
            "request_id": request_id,
            "actor": sender,
        }
        if harness == "acp":
            create_kwargs["agent"] = args.get("agent")
            create_kwargs.update(acp_v1.driver_kwargs(args))
            if args.get("mcpProfile") is not None:
                create_kwargs["mcp_config_path"] = resolved["configSource"]
        elif args.get("agent") is not None:
            raise ConfigUsageError("--agent is only supported with --harness acp")
        res = await drv.create(**create_kwargs, **codex_kwargs)
        if res.get("sessionId") and not res.get("purged"):
            await _anchor_remote_consumer(harness, str(res["sessionId"]), last_seq=0, log_gen=1, only_if_missing=True)
        res["node"] = node_id
        return res

    # Session-targeted ops: resolve harness, `last`, and unique short prefixes automatically
    sid = args.get("sessionId") or args.get("session") or args.get("thread")
    sname = args.get("name")
    if harness is None or harness == "all":
        rec = registry.store.find_session(session_id=sid, name=sname)
        harness = rec["harness"]
        validate_service_tier(harness, service_tier)
        validate_detached_effort(harness, args.get("effort"))
        sid = rec["sessionId"]
    elif harness != "codex":
        rec = registry.store.find_session(harness=harness, session_id=sid, name=sname)
        sid = rec["sessionId"]
    elif not sid and sname and harness == "codex":
        codex_drv = registry.get("codex")
        tasks_obj = codex_drv._ensure_tasks()
        row = await tasks_obj.resolve(name=str(sname), provider=None if "lastTurnId" in args else args.get("provider"))
        sid = row["id"]
    if not sid:
        raise ConfigUsageError(f"{op} requires 'sessionId' (or 'name')")

    drv = registry.get(harness)
    if op == "driver.send":
        if harness != "acp" and acp_v1.ACP_FIELDS.intersection(args):
            raise ConfigUsageError("ACP options cannot target another driver")
        acp_kwargs = acp_v1.driver_kwargs(args)
        if args.get("mcpProfile") is not None:
            acp_kwargs["mcp_config_path"] = resolved["configSource"]
        if body is None:
            raise ConfigUsageError("driver.send requires 'message'")
        pre_rec = registry.store.read_session(harness, str(sid)) if harness != "codex" else None
        pre_seq = int((pre_rec or {}).get("lastSeq") or 0)
        pre_gen = int((pre_rec or {}).get("logGeneration") or 1)
        was_replay = bool(
            harness != "codex" and request_id and registry.store.receipt_path(request_id).exists()
        )
        res = await drv.send(
            str(sid),
            str(body),
            **codex_kwargs,
            **acp_kwargs,
            provider=args.get("provider"),
            model=args.get("model"),
            effort=args.get("effort"),
            permission_mode=args.get("permissionMode"),
            wait=bool(args.get("wait")),
            timeout=float(args.get("timeout", 3600)),
            request_id=request_id,
            actor=sender,
        )
        anchor_seq = pre_seq
        anchor_gen = pre_gen
        if (was_replay or res.get("idempotent")) and harness != "codex" and request_id:
            rec_meta = read_json(registry.store.receipt_path(request_id))
            if isinstance(rec_meta, dict) and rec_meta.get("preSeq") is not None:
                anchor_seq = int(rec_meta["preSeq"])
                anchor_gen = int(rec_meta.get("preLogGeneration") or pre_gen)
        await _anchor_remote_consumer(
            harness,
            str(sid),
            last_seq=anchor_seq,
            log_gen=anchor_gen,
            only_if_missing=bool(was_replay or res.get("idempotent")),
        )
    elif op == "driver.fork":
        res = await drv.fork(
            str(sid),
            **codex_kwargs,
            title=args.get("title"),
            cwd=args.get("cwd"),
            provider=args.get("provider"),
            model=args.get("model"),
            effort=args.get("effort"),
            permission_mode=args.get("permissionMode"),
            message=body,
            wait=bool(args.get("wait")),
            timeout=float(args.get("timeout", 3600)),
            request_id=request_id,
            actor=sender,
        )
        if res.get("blocked") is True:
            return {**res, "node": node_id}
        if res.get("sessionId"):
            await _anchor_remote_consumer(harness, str(res["sessionId"]), last_seq=0, log_gen=1, only_if_missing=True)
        res = decorate_fork_result(res, harness, body)
    elif op == "driver.read":
        wait_secs = float(args.get("waitSeconds") or 0.0)
        if wait_secs < 0 or wait_secs > 30.0:
            wait_secs = min(30.0, max(0.0, wait_secs))
        res = await drv.read(
            str(sid),
            limit=args.get("limit"),
            cursor=args.get("cursor"),
            wait_seconds=wait_secs,
            read_only=bool(args.get("readOnly", False)),
        )
        if args.get("last") and harness != "codex":
            res = select_last_turn(res)
    elif op == "driver.status":
        res = await drv.status(str(sid))
    elif op == "driver.interrupt":
        res = await drv.interrupt(str(sid), turn_id=args.get("turn"))
    else:
        raise ConfigUsageError(f"Unsupported driver RPC op: {op}")
    res["node"] = node_id
    return res


async def dispatch_rpc_request(
    envelope: dict[str, Any],
    *,
    cancel_event: asyncio.Event | None = None,
    commit_callbacks: list | None = None,
    delivery_checks: list | None = None,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a single validated RPC envelope locally on the receiving node."""
    proto = envelope.get("protoVersion")
    if proto != PROTO_VERSION:
        raise RuntimeFailure(
            f"Unsupported RPC protoVersion {proto}; this node supports version {PROTO_VERSION}"
        )
    op = str(envelope.get("op") or "").strip()
    raw_args = envelope.get("args", {})
    if not isinstance(raw_args, dict):
        raise ConfigUsageError("RPC args must be a JSON object")
    required = set()
    if op == "v1.strict":
        op, raw_args, required = _unwrap_strict(raw_args)
    if op.startswith("v1."):
        raise ConfigUsageError(f"Unsupported RPC op: {op}")
    args = dict(raw_args)
    if defaults:
        for k, v in defaults.items():
            if v is not None and args.get(k) is None:
                args[k] = v
    if op.startswith("handoff."):
        raise ConfigUsageError(f"Unsupported RPC op: {op}")
    if ({"last_turn_id", "last_turn", "lastTurnId"} & args.keys() or fork_boundary.CAPABILITY in required
            or (required and op in ("fork", "driver.fork"))):
        if (op not in ("fork", "driver.fork") or required != {fork_boundary.CAPABILITY}
                or {"last_turn_id", "last_turn"} & args.keys() or not codex_queue.nonempty(envelope.get("requestId"))):
            raise ConfigUsageError("A lastTurnId fork requires matching v1.strict requirements and requestId")
        if envelope.get("external") and not codex_queue.nonempty(envelope.get("sender")):
            raise ConfigUsageError("External writes require --as or --sender attribution")
        fork_boundary.check_request(args.get("lastTurnId"), params=args,
                                    harness=args.get("harness", "codex" if op == "fork" else None))
        target_key = "thread" if op == "fork" else "sessionId"
        sources = [args[k] for k in (target_key, "name") if args.get(k) is not None]
        conflicts = {"thread", "sessionId", "session", "sourceNode", "targetNode", "replyTo", "reply_to", "node"}
        if (len(sources) != 1 or not codex_queue.nonempty(sources[0])
                or (conflicts - {target_key}).intersection(args)
                or args.get("mode", "followup") != "followup" or args.get("ephemeral")):
            raise ConfigUsageError("Expected one local persistent Codex fork source")
    if op in {"history.search", "history.occurrences"}:
        from . import history_search
        return await history_search.handle_rpc(op, args, cancel_event=cancel_event)
    # Reject injected config locations before reading them. For a bare session
    # the actual harness is checked again after the target overlay lookup.
    acp_fields = acp_v1.ACP_FIELDS.intersection(args)
    if acp_fields and op not in {"driver.create", "driver.send"}:
        raise ConfigUsageError("ACP options require driver.create or driver.send")
    if op in {"driver.create", "driver.fork", "driver.send"} and args.get("mode") not in (None, "", "followup"):
        if not isinstance(args.get("harness"), str):
            raise ConfigUsageError("Explicit Codex harness required for this delivery mode")
        harness = normalize_harness_name(args["harness"])
        if harness != "codex":
            raise UnsupportedCapabilityError(
                harness, f"send_mode:{args['mode']}",
                f"Only an explicit Codex target supports --mode {args['mode']}",
            )
    if op.startswith("queue."):
        if op not in queue_cli.OPS:
            raise ConfigUsageError(f"Unsupported RPC op: {op}")
        codex_queue.require_capability({"capabilities": ping_capabilities()}, op)
        return await queue_cli.handle_rpc(op, args, request_id=envelope.get("requestId"),
                                          sender=envelope.get("sender"), external=bool(envelope.get("external")))
    if "service_tier_for_turn" in args or ("serviceTierForTurn" in args and op not in {"send", "driver.send"}):
        raise ConfigUsageError("serviceTierForTurn requires Codex send")
    protected = required.intersection(codex_queue.CAPABILITIES.values())
    if protected or "serviceTierForTurn" in args or (op in ("send", "driver.send") and args.get("mode") == "queue"):
        if "serviceTierForTurn" in args and not codex_queue.nonempty(args["serviceTierForTurn"]):
            raise ConfigUsageError("serviceTierForTurn must be a non-empty string")
        if {"reply_to", "service_tier"}.intersection(args):
            raise ConfigUsageError("Expected camelCase Codex send fields")
        if op == "driver.send" and args.get("harness") != "codex":
            raise ConfigUsageError("Protected driver.send requires an explicit Codex target")
        feature = codex_queue.send_feature(op, args)
        if not feature or required != {codex_queue.CAPABILITIES[feature]}:
            raise ConfigUsageError("Missing or mismatched v1.strict requirements for Codex send")
        if not codex_queue.nonempty(envelope.get("requestId")):
            raise ConfigUsageError("Protected Codex send requires requestId")
        if envelope.get("external") and not codex_queue.nonempty(envelope.get("sender")):
            raise ConfigUsageError("External writes require --as or --sender attribution")
    if op in {"snapshot.get", "snapshot.tail"}:
        from . import snapshot
        return await snapshot.handle_rpc(op, args, cancel_event=cancel_event)
    if op in {"driver.create", "driver.send"}:
        target = normalize_harness_name(args["harness"]) if args.get("harness") else None
        if target == "acp" or acp_fields or (target is None and acp_v1.required_features(args)):
            acp_v1.handle_rpc(op, args, harness=target or "acp", trusted_defaults=defaults)
            if not acp_v1.required_features(args).issubset(required):
                raise ConfigUsageError("Missing v1.strict requirements for ACP options")
    if op.startswith("driver.") and op not in DRIVER_RPC_OPS:
        raise ConfigUsageError(f"Unsupported RPC op: {op}")
    if op == "models" or op in THREAD_OPERATIONS:
        allowed = {"home", "binary", "appSocket", "stateDir", "busDir", "configFile", "provider", "harness"}
        if op in THREAD_OPERATIONS:
            allowed.update(("thread", "name"))
            if envelope.get("requestId") is None:
                raise ConfigUsageError(f"{op} requires requestId")
        if extra := args.keys() - allowed:
            raise ConfigUsageError(f"Unsupported {op} arguments: {', '.join(sorted(extra))}")
        if "harness" in args and not isinstance(args["harness"], str):
            raise ConfigUsageError("harness must be codex")
        resolve_driver_route(op, normalize_harness_name(args.get("harness")))
        validate_native_command(op, thread=args.get("thread"), name=args.get("name"),
                                provider=args.get("provider"), request_id=envelope.get("requestId"),
                                actor=envelope.get("sender"), external=envelope.get("external", False))
    if op in {"list", "driver.list", "read", "driver.read"}:
        limit = args.get("limit")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ConfigUsageError("--limit must be a nonnegative integer")
    if op in {"read", "driver.read"}:
        last = args.get("last", False)
        if not isinstance(last, bool) or (last and (limit is not None or args.get("cursor") is not None)):
            raise ConfigUsageError("last must be boolean and cannot be combined with limit or cursor")
        if op == "driver.read" and args.get("harness") is not None:
            args["harness"] = normalize_harness_name(args["harness"])
        if op == "read" or args.get("harness") == "codex":
            if args.get("cursor") is not None:
                raise UnsupportedCapabilityError("codex", "cursor", "Codex threads do not support --cursor incremental reads")
            if last:
                args["limit"] = 1
    request_id = envelope.get("requestId") or str(uuid.uuid4())
    sender = envelope.get("sender")
    external = bool(envelope.get("external"))

    if op in {"create", "fork", "resume", "send", "driver.create", "driver.send", "driver.fork"}:
        harness = normalize_harness_name(args.get("harness")) if op.startswith("driver.") else "codex"
        for field in ("permissionMode", "permission_mode"):
            validate_permission_mode(harness, args.get(field))
        for field in ("effort", "serviceTier"):
            value = args.get(field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ConfigUsageError(f"{field} must be a non-empty string")
        if args.get("serviceTier") is None:
            args.pop("serviceTier", None)
        if not op.startswith("driver."):
            if args.get("harness") is not None:
                harness = normalize_harness_name(args["harness"])
                validate_service_tier(harness, args.get("serviceTier"))
                route, _, _ = resolve_driver_route(op, harness)
                if route != op:
                    raise ConfigUsageError(f"Native RPC '{op}' is Codex-only. Use '{route}' for harness '{harness}'.")
            if args.get("mode") == "queue" and op != "send":
                codex_queue.validate_send_options(mode="queue", message=args.get("message"), wait=args.get("wait"),
                                                  reply_to=args.get("replyTo"), model=args.get("model"),
                                                  effort=args.get("effort"), service_tier=args.get("serviceTier"))
            if args.get("message") is not None:
                validate_send_mode(args.get("mode", "followup"), wait=args.get("wait"), model=args.get("model"),
                                   effort=args.get("effort"), service_tier=args.get("serviceTier"),
                                   allow_steer=op not in {"create", "fork"})

    # Dispatch zero-Codex ops (`tunnel.*` and `driver.*`) BEFORE touching Codex Runtime.
    if op == "tunnel.register":
        resolved = resolve_state_dir(
            home=args.get("home"),
            state_dir=args.get("stateDir"),
            bus_dir=args.get("busDir"),
            config_path=args.get("configFile"),
            bus_only=False,
        )
        return register_ephemeral_tunnel(
            state_dir=resolved["effectiveStateDir"],
            configured_nodes=resolved.get("nodes") or {},
            allow_tunnel_registration=bool(resolved.get("allowTunnelRegistration", False)),
            authorized_slots=resolved.get("tunnelAuthorizedSlots") or {},
            name=str(args.get("name") or ""),
            remote_port=int(args.get("remotePort") or args.get("port") or 0),
            remote_user=str(args.get("remoteUser") or args.get("user") or ""),
            remote_os=str(args.get("remoteOs") or "auto"),
            bridge_ssh_alias=args.get("bridgeSshAlias"),
            request_id=request_id,
            epoch=int(args.get("epoch") or 1),
            origin_node=envelope.get("originNode"),
            registration_token=args.get("registrationToken"),
            recovery_secret=args.get("recoverySecret"),
        )
    if op == "tunnel.deregister":
        resolved = resolve_state_dir(
            home=args.get("home"),
            state_dir=args.get("stateDir"),
            bus_dir=args.get("busDir"),
            config_path=args.get("configFile"),
            bus_only=False,
        )
        return deregister_ephemeral_tunnel(
            state_dir=resolved["effectiveStateDir"],
            name=str(args.get("name") or ""),
            registration_token=str(args.get("registrationToken") or args.get("token") or ""),
            fingerprint=args.get("fingerprint"),
            request_id=args.get("recoveryRequestId"),
            epoch=int(args["epoch"]) if args.get("epoch") is not None else None,
            recovery_secret=args.get("recoverySecret"),
            origin_node=envelope.get("originNode"),
        )
    if op.startswith("driver."):
        return await _dispatch_driver_rpc(
            op,
            args,
            request_id=request_id,
            sender=sender,
            external=external,
            cancel_event=cancel_event,
            commit_callbacks=commit_callbacks,
            delivery_checks=delivery_checks,
        )

    needs_binary = op in THREAD_OPERATIONS or op in {
        "models",
        "list", "find", "create", "fork", "resume", "send", "read", "interrupt",
        "server.status", "server.ensure", "server.stop",
    } or (op == "wait" and bool(args.get("thread") or args.get("name")))

    runtime = Runtime(
        args.get("home"),
        args.get("binary"),
        args.get("appSocket"),
        state_dir=args.get("stateDir"),
        bus_dir=args.get("busDir"),
        config_path=args.get("configFile"),
        require_binary=needs_binary,
        bus_only=not needs_binary and (op.startswith(("inbox.", "mail.")) or op in {"wait", "commit", "bus.probe", "ping"}),
        resolve_legacy_state=op == "commit" and not str(args.get("token") or "").strip().startswith("cmt-bus-"),
        strict_socket_dir=(op != "doctor"),
    )
    tasks = Tasks(runtime)

    if op == "ping":
        resolved_cfg = resolve_state_dir(
            home=args.get("home"),
            state_dir=args.get("stateDir"),
            bus_dir=args.get("busDir"),
            config_path=args.get("configFile"),
            bus_only=True,
        )
        drv_probes = DriverRegistry(
            runtime.state,
            drivers_config=resolved_cfg.get("drivers"),
            codex_runtime=runtime,
            codex_tasks=tasks,
        ).probe_all(include_version=False)
        return {
            "protoVersion": PROTO_VERSION,
            "version": __version__,
            "node": runtime.node_id,
            "bus": runtime.bus_name,
            "sharedBus": runtime.shared_bus,
            "os": "windows" if os.name == "nt" else sys.platform,
            "serverTime": time.time(),
            "codexHome": str(runtime.home),
            "codexHomeNetworkFs": detect_network_fs(runtime.home),
            "stateDir": str(runtime.state),
            "stateDirNetworkFs": detect_network_fs(runtime.state),
            "busDir": str(runtime.bus_dir),
            "busDirNetworkFs": detect_network_fs(runtime.bus_dir),
            "capabilities": {"harnesses": drv_probes, **ping_capabilities()},
        }

    if op == "bus.probe":
        probe_token = str(args.get("token") or uuid.uuid4().hex[:12])
        probe_dir = private_dir(runtime.bus_dir / ".bus-probe")
        lock_file = probe_dir / "probe.lock"
        probe_file = probe_dir / f"{probe_token}.json"
        if args.get("mode") == "write":
            with FileLock(lock_file, timeout=10, shared_fs=runtime.shared_bus):
                atomic_json(probe_file, {
                    "token": probe_token,
                    "node": runtime.node_id,
                    "ts": time.time(),
                })
            return {"written": True, "token": probe_token, "busDir": str(runtime.bus_dir)}
        if args.get("mode") == "read":
            with FileLock(lock_file, timeout=10, shared_fs=runtime.shared_bus):
                found = read_json(probe_file)
            if args.get("cleanup") and probe_file.exists():
                with suppress(OSError):
                    probe_file.unlink()
            return {"found": isinstance(found, dict), "record": found, "busDir": str(runtime.bus_dir)}
        if args.get("mode") == "try_lock":
            try:
                with FileLock(lock_file, timeout=0, shared_fs=runtime.shared_bus):
                    return {"acquired": True, "busDir": str(runtime.bus_dir)}
            except TimeoutError:
                return {"acquired": False, "busDir": str(runtime.bus_dir)}
        raise ConfigUsageError("bus.probe requires mode 'write', 'read', or 'try_lock'")

    if op == "inventory":
        return await build_local_inventory(runtime, tasks)

    if op == "doctor":
        return await build_doctor_report(
            runtime,
            tasks,
            version=__version__,
            include_app_checks=True,
        )

    if op == "server.status":
        rows = await runtime.status()
        if args.get("provider"):
            rows = [r for r in rows if r["provider"] == args["provider"]]
        return {"node": runtime.node_id, "servers": rows}

    if op == "server.ensure":
        provider = args["provider"]
        return await tasks.mutate(request_id, {"op": op, "provider": provider}, lambda: _ensure_server(runtime, provider))

    if op == "server.stop":
        provider = args["provider"]
        return await tasks.mutate(request_id, {"op": op, "provider": provider}, lambda: runtime.stop(provider))

    if op == "models":
        return {"node": runtime.node_id, **await tasks.models(args.get("provider"))}

    if op in THREAD_OPERATIONS:
        result = await tasks.manage_thread(op, thread=args.get("thread"), name=args.get("name"),
                                           provider=args.get("provider"), request_id=request_id,
                                           actor=sender, external=external)
        return {"node": runtime.node_id, **result}

    if op == "list":
        filters = {k: args[k] for k in ("name", "limit") if args.get(k) is not None}
        rows = await tasks.list(args.get("provider"), bool(args.get("archived")), **filters)
        return {"node": runtime.node_id, "threads": rows}

    if op == "find":
        rows = await tasks.list(args.get("provider"), bool(args.get("archived")))
        return {"node": runtime.node_id, "thread": select_name(rows, str(args["name"]))}

    if op == "read":
        row = await tasks.resolve(args.get("thread"), args.get("name"), args.get("provider"))
        limit = args.get("limit")
        thread = await tasks.read(row, limit=limit) if limit is not None else await tasks.read(row)
        return {"node": runtime.node_id, "thread": thread}

    if op == "interrupt":
        row = await tasks.resolve(args.get("thread"), args.get("name"), args.get("provider"))
        return await tasks.mutate(
            request_id,
            {"op": op, "thread": row["id"], "turn": args.get("turn")},
            lambda: tasks.interrupt(row, args.get("turn")),
        )

    if op in {"create", "fork", "resume", "send"}:
        service_tier = args.get("serviceTier")
        if external and not sender:
            raise RuntimeFailure("External writes require --as or --sender attribution")
        body = args.get("message")
        if external and body is not None:
            body = external_message(sender, body)
        context = {}
        if args.get("contextWindow") is not None:
            context["model_context_window"] = int(args["contextWindow"])
        if args.get("autoCompactTokenLimit") is not None:
            context["model_auto_compact_token_limit"] = int(args["autoCompactTokenLimit"])

        result: dict[str, Any] = {}
        if op in {"create", "fork"}:
            source = (
                await tasks.resolve(args.get("thread"), args.get("name"), ensure_catalog=True)
                if op == "fork"
                else None
            )
            result = await tasks.mutate(
                request_id,
                {"op": op, "args": args, "actor": sender},
                lambda: tasks.create(
                    provider=args.get("provider"),
                    source=source,
                    title=args.get("title"),
                    cwd=args.get("cwd"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                    service_tier=service_tier,
                    context=context,
                    **({"last_turn_id": args["lastTurnId"]} if "lastTurnId" in args else {}),
                ),
            )
            if "lastTurnId" in args:
                result = fork_boundary.guard(result, source["id"], args["lastTurnId"])
            if result.get("blocked") is True:
                return {**result, "node": runtime.node_id}
            row = {"id": result["threadId"], "modelProvider": result["provider"]}
        else:
            row = await tasks.resolve(
                args.get("thread"), args.get("name"), args.get("provider"), ensure_catalog=True
            )
            if op == "resume":
                result = await tasks.mutate(
                    request_id,
                    {"op": op, "thread": row["id"], "args": args, "actor": sender},
                    lambda: tasks.resume(row, model=args.get("model"), effort=args.get("effort"),
                                         service_tier=service_tier, context=context, with_message=body is not None),
                )

        if body is not None:
            send_id = request_id if op == "send" else request_id + ":send"
            receipt = await delivery.send_with_receipt(
                tasks, row, body, request_id=send_id, mode=args.get("mode", "followup"),
                model=args.get("model"), effort=args.get("effort"), service_tier=service_tier,
                service_tier_for_turn=args.get("serviceTierForTurn"), consumer=args.get("consumer"))
            result = {**result, **receipt}
            if args.get("wait") and receipt.get("status") != "delivery_unknown":
                result.update(await tasks.wait(row, receipt["turnId"], float(args.get("timeout", 3600))))
        result["node"] = runtime.node_id
        return decorate_fork_result(result, "codex", body) if op == "fork" else result

    if op == "commit":
        token = str(args.get("token") or "")
        return await tasks.commit_wait(token)

    if op == "wait":
        thread_ids = list(args.get("thread") or [])
        names = list(args.get("name") or [])
        inboxes = list(args.get("inbox") or [])
        raw_sessions = list(args.get("session") or args.get("sessions") or [])
        driver_sessions: list[dict[str, str]] = []
        if raw_sessions:
            drv_store = SessionOverlayStore(runtime.state)
            for item in raw_sessions:
                if isinstance(item, dict) and item.get("sessionId"):
                    h = item.get("harness")
                    rec = drv_store.find_session(harness=h if h and h != "all" else None, session_id=str(item["sessionId"]))
                    driver_sessions.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
                elif isinstance(item, str) and item.strip():
                    rec = drv_store.find_session(session_id=item.strip())
                    driver_sessions.append({"harness": rec["harness"], "sessionId": rec["sessionId"]})
        rows = []
        for tid in thread_ids:
            rows.append(await tasks.resolve(thread=tid, provider=args.get("provider")))
        for title in names:
            rows.append(await tasks.resolve(name=title, provider=args.get("provider")))
        res = await tasks.wait_multi(
            rows,
            driver_sessions=driver_sessions,
            inboxes=inboxes,
            inbox_kinds=list(args.get("inboxKind") or []),
            markers=list(args.get("wakeOnMarker") or []),
            marker_mode=str(args.get("markerMatch") or "line"),
            consumer=args.get("consumer"),
            no_advance=bool(args.get("noAdvance")),
            peek_only=bool(args.get("peek", True)),
            lease_epoch=args.get("leaseEpoch"),
            fanout_group=args.get("fanoutGroup"),
            cancel_event=cancel_event,
            actor=sender,
            timeout=float(args.get("timeout", 3600)),
            idle_timeout=float(args.get("idleTimeout", 0)),
            commit_callbacks=commit_callbacks,
            delivery_checks=delivery_checks,
            doorbell_mode=args.get("doorbell"),
        )
        res["node"] = runtime.node_id
        return res

    if op == "inbox.push":
        if external and not sender:
            raise RuntimeFailure("External writes require --as or --sender attribution")
        tasks.presence.touch(sender, channels=[args["channel"]], armed=False)
        push_desc = {
            "command": "inbox.push",
            "channel": args["channel"],
            "kind": args["kind"],
            "summary": args["summary"],
            "sender": sender,
            "thread": args.get("thread"),
            "phase": args.get("phase"),
            "detailsPath": args.get("detailsPath"),
            "payload": args.get("payload"),
        }
        res = await tasks.mutate(
            request_id,
            push_desc,
            lambda: tasks.inboxes.push(
                args["channel"],
                kind=args["kind"],
                summary=args["summary"],
                sender=sender,
                thread_id=args.get("thread"),
                phase=args.get("phase"),
                details_path=args.get("detailsPath"),
                payload=args.get("payload"),
                request_id=request_id,
                recover_legacy_request=bool(envelope.get("requestId")),
            ),
            bus_only=True,
        )
        res["node"] = runtime.node_id
        return res

    if op == "inbox.list":
        cursor_seq = None
        after_seq = 0
        consumer = args.get("consumer")
        if consumer:
            cursor_data = tasks.cursors.load(consumer)
            cursor_seq = int((cursor_data["inboxes"].get(args["channel"]) or {}).get("lastSeq") or 0)
            if args.get("unreadOnly"):
                after_seq = cursor_seq
        messages, high_seq = tasks.inboxes.read(
            args["channel"],
            after_seq=after_seq,
            kinds=args.get("kind") or None,
            limit=args.get("limit"),
        )
        return {
            "node": runtime.node_id,
            "channel": args["channel"],
            "lastSeq": high_seq,
            "cursorSeq": cursor_seq,
            "messages": messages,
        }

    if op == "inbox.ack":
        seq = tasks.inboxes.latest_seq(args["channel"]) if args.get("latest") else int(args["seq"])
        res = await tasks.cursors.ack_inbox(args["consumer"], args["channel"], seq)
        res["node"] = runtime.node_id
        return res

    if op == "mail.send":
        if not sender:
            raise ConfigUsageError("mail.send requires sender identity")
        tasks.presence.touch(sender, armed=False)
        res = await tasks.mail.send(
            scope=args.get("scope"),
            sender=sender,
            to=args.get("to") or None,
            broadcast=bool(args.get("broadcast")),
            allow_new=bool(args.get("allowNew")),
            priority=str(args.get("priority") or "normal"),
            subject=args.get("subject"),
            body=args.get("body"),
            refs=args.get("refs") or None,
            in_reply_to=args.get("inReplyTo"),
            reply_all=bool(args.get("replyAll")),
            request_id=request_id,
            notify_inbox=args.get("notifyInbox"),
            inbox_store=tasks.inboxes if args.get("notifyInbox") else None,
        )
        res["node"] = runtime.node_id
        return res

    if op == "mail.check":
        if not sender:
            raise ConfigUsageError("mail.check requires reader identity")
        tasks.presence.touch(sender, armed=False)
        res = await tasks.mail.check(scope=args.get("scope"), reader=sender, limit=int(args.get("limit", 20)))
        res.update(node=runtime.node_id, effectiveReader=res["reader"], mailNode=runtime.node_id)
        return res

    if op == "mail.list":
        if not sender:
            raise ConfigUsageError("mail.list requires reader identity")
        tasks.presence.touch(sender, armed=False)
        res = await tasks.mail.list_mail(
            scope=args.get("scope"),
            reader=sender,
            state=str(args.get("state") or "unread"),
            priority=args.get("priority"),
            broadcast_only=bool(args.get("broadcastOnly")),
            limit=int(args.get("limit", 20)),
        )
        res.update(node=runtime.node_id, effectiveReader=res["reader"], mailNode=runtime.node_id)
        return res

    if op == "mail.read":
        res = tasks.mail.read_mail(scope=args.get("scope"), mail_id=args["mailId"])
        res["node"] = runtime.node_id
        return res

    if op == "mail.ack":
        if not sender:
            raise ConfigUsageError("mail.ack requires reader identity")
        tasks.presence.touch(sender, armed=False)
        res = await tasks.mail.ack(
            scope=args.get("scope"),
            reader=sender,
            mail_id=args.get("mailId"),
            through_seq=args.get("throughSeq"),
            broadcast_only=bool(args.get("broadcastOnly")),
            note=args.get("note"),
        )
        res.update(node=runtime.node_id, effectiveReader=res["reader"], mailNode=runtime.node_id)
        return res

    raise ConfigUsageError(f"Unsupported RPC op: {op}")


async def _ensure_server(runtime: Runtime, provider: str) -> dict[str, Any]:
    return asdict(await runtime.endpoint(provider))


async def run_rpc_stdio(*, defaults: dict[str, Any] | None = None) -> int:
    """Entrypoint for `hmux rpc`: read one UTF-8 JSON line from stdin, write one JSON response to stdout."""
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            with suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")

    raw_line = sys.stdin.buffer.readline()
    if not raw_line:
        print(json.dumps({"ok": False, "error": "Empty RPC request on stdin", "errorType": "ConfigUsageError", "exitCode": 2}), flush=True)
        return 2
    try:
        envelope = json.loads(raw_line.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ConfigUsageError("RPC request must be a JSON object")
    except Exception as error:
        print(json.dumps({"ok": False, "error": f"Invalid RPC JSON: {error}", "errorType": "ConfigUsageError", "exitCode": 2}), flush=True)
        return 2

    cancel_event: asyncio.Event | None = None
    if envelope.get("exitOnStdinEof"):
        cancel_event = asyncio.Event()
        _start_stdin_eof_watcher(asyncio.get_running_loop(), cancel_event)

    error_stream = sys.stdout
    try:
        commit_callbacks: list = []
        delivery_checks: list = []
        result = await dispatch_rpc_request(
            envelope,
            cancel_event=cancel_event,
            commit_callbacks=commit_callbacks,
            delivery_checks=delivery_checks,
            defaults=defaults,
        )
        if (isinstance(result, dict) and result.get("status") == "delivery_unknown"
                and result.get("recoveryHint") and result.get("retryable") is False):
            print(json.dumps({**result, "ok": False, "errorType": "CodexDeliveryUnknown",
                              "error": "Check delivery before acting", "exitCode": 7}, ensure_ascii=True), flush=True)
            return 7
        output = json.dumps({"ok": True, "protoVersion": PROTO_VERSION, "result": result}, ensure_ascii=True)
        for check in delivery_checks:
            check()
        # Post-delivery errors belong on stderr so the RPC still has one response.
        error_stream = sys.stderr
        print(output, flush=True)
        for commit in commit_callbacks:
            commit()
        return 0
    except DriverDeliveryUnknownError as error:
        print(json.dumps({"ok": False, **error.to_dict(), "exitCode": 7}, ensure_ascii=True),
              file=error_stream, flush=True)
        return 7
    except (
        ConfigUsageError,
        ConsumerBusyError,
        MailUsageError,
        InboxUsageError,
        TunnelUsageError,
        HarnessNotInstalledError,
        UnsupportedCapabilityError,
    ) as error:
        err_payload = {
            "ok": False,
            "error": str(error),
            "errorType": type(error).__name__,
            "exitCode": 2,
        }
        if getattr(error, "error_code", None):
            err_payload["errorCode"] = error.error_code
        print(json.dumps(err_payload, ensure_ascii=True), file=error_stream, flush=True)
        return 2
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error), "errorType": type(error).__name__, "exitCode": 1}, ensure_ascii=True),
              file=error_stream, flush=True)
        return 1


async def wait_across_nodes(
    *,
    registry: NodeRegistry,
    local_tasks: Tasks | None,
    local_rows: list[dict],
    local_inboxes: list[str],
    remote_targets: dict[str, dict[str, list[Any]]],
    inbox_kinds: list[str],
    markers: list[str],
    marker_mode: str,
    consumer: str | None,
    no_advance: bool,
    timeout: float,
    idle_timeout: float,
    sender: str | None,
    external: bool,
    commit_callbacks: list | None,
    peek: bool = False,
    provider: str | None = None,
    delivery_checks: list | None = None,
    doorbell_mode: str | None = None,
    local_driver_sessions: list[dict[str, str]] | None = None,
    local_state_dir: Path | None = None,
    local_bus_dir: Path | None = None,
    local_shared_bus: bool = False,
) -> dict[str, Any]:
    """Multiplex local + N remote peek-only waits; flush stdout before committing the winning cursor."""
    cancel_event = asyncio.Event()
    lease_epoch = _next_lease_epoch() if consumer else None
    fanout_group = f"fan-{uuid.uuid4().hex[:12]}" if consumer else None
    remote_consumer = registry.qualify_sender(consumer) if consumer else None
    qualified_sender = registry.qualify_sender(sender) if sender else None
    drv_local = list(local_driver_sessions or [])

    async def _run_local() -> tuple[str, dict[str, Any], list, list]:
        local_commits: list = []
        local_checks: list = []
        if local_tasks is None and drv_local:
            assert local_state_dir is not None
            drv_store = SessionOverlayStore(local_state_dir)
            cursor_root = local_bus_dir or local_state_dir
            cursors = CursorStore(cursor_root, doorbell_base(), shared_fs=local_shared_bus, node_id=registry.local_node_id)
            res = await wait_driver_sessions(
                drv_store,
                cursors,
                drv_local,
                node_id=registry.local_node_id,
                markers=markers,
                marker_mode=marker_mode,
                consumer=consumer,
                no_advance=no_advance,
                peek_only=peek,
                lease_epoch=lease_epoch if consumer else None,
                fanout_group=fanout_group,
                cancel_event=cancel_event,
                timeout=timeout,
                idle_timeout=idle_timeout,
                commit_callbacks=local_commits,
                delivery_checks=local_checks,
                local_state_dir=local_state_dir,
            )
            return registry.local_node_id, res, local_commits, local_checks
        assert local_tasks is not None
        res = await local_tasks.wait_multi(
            local_rows,
            driver_sessions=drv_local,
            inboxes=local_inboxes,
            inbox_kinds=inbox_kinds,
            markers=markers,
            marker_mode=marker_mode,
            consumer=consumer,
            no_advance=no_advance,
            peek_only=peek,
            lease_epoch=lease_epoch if consumer else None,
            fanout_group=fanout_group,
            cancel_event=cancel_event,
            actor=sender,
            timeout=timeout,
            idle_timeout=idle_timeout,
            commit_callbacks=local_commits,
            delivery_checks=local_checks,
            doorbell_mode=doorbell_mode,
        )
        return registry.local_node_id, res, local_commits, local_checks

    async def _run_remote(node_name: str, spec: NodeSpec, buckets: dict[str, list[Any]]) -> tuple[str, dict[str, Any], list, list]:
        transport = SshTransport(spec)
        remote_sessions = list(buckets.get("sessions") or [])
        driver_only = bool(remote_sessions) and not (buckets.get("threads") or buckets.get("names") or buckets.get("inboxes"))
        # On a shared bus, sibling branches use the same unqualified consumer + fanoutGroup so they share one lease.
        branch_consumer = consumer if registry.is_same_bus(spec) else remote_consumer
        if driver_only:
            wait_op = "driver.wait_peek"
            commit_op = "driver.wait_commit"
            wait_args: dict[str, Any] = {
                "sessions": remote_sessions,
                "wakeOnMarker": markers,
                "markerMatch": marker_mode,
                "consumer": branch_consumer,
                "noAdvance": no_advance,
                "peek": True,
                "leaseEpoch": lease_epoch if branch_consumer else None,
                "fanoutGroup": fanout_group if branch_consumer else None,
                "timeout": timeout,
                "idleTimeout": idle_timeout,
            }
        else:
            wait_op = "wait"
            commit_op = "commit"
            wait_args = {
                "thread": buckets.get("threads", []),
                "name": buckets.get("names", []),
                "session": remote_sessions,
                "provider": provider,
                "inbox": buckets.get("inboxes", []),
                "inboxKind": inbox_kinds,
                "wakeOnMarker": markers,
                "markerMatch": marker_mode,
                "consumer": branch_consumer,
                "noAdvance": no_advance,
                "peek": True,
                "leaseEpoch": lease_epoch if branch_consumer else None,
                "fanoutGroup": fanout_group if branch_consumer else None,
                "timeout": timeout,
                "idleTimeout": idle_timeout,
                **({"doorbell": doorbell_mode} if doorbell_mode is not None else {}),
            }
        res = await transport.call_wait(
            wait_args,
            op=wait_op,
            sender=qualified_sender,
            origin_node=registry.local_node_id,
            external=external,
            cancel_event=cancel_event,
            timeout=timeout,
        )
        remote_commits: list = []
        token = res.get("commitToken")
        if consumer and not no_advance and not peek:
            def _commit_remote():
                # Run after local stdout flush (at-least-once + event-id dedup).
                try:
                    if not token:
                        raise RuntimeFailure("The remote wait returned no commit token")
                    result = asyncio.run(
                        transport.call(
                            commit_op,
                            {"token": token},
                            sender=qualified_sender,
                            origin_node=registry.local_node_id,
                            timeout=15.0,
                        )
                    )
                    if result.get("committed") is not True:
                        raise RuntimeFailure("The remote node did not confirm the commit")
                except Exception as error:
                    raise RuntimeFailure(f"Cursor commit failed on {node_name}: {error}") from error
            remote_commits.append(_commit_remote)
        return node_name, res, remote_commits, []

    coro_tasks: list[asyncio.Task] = []
    if local_rows or local_inboxes or drv_local:
        coro_tasks.append(asyncio.create_task(_run_local(), name="wait-node-local"))
    for node_name, buckets in remote_targets.items():
        spec = registry.get(node_name)
        coro_tasks.append(asyncio.create_task(_run_remote(node_name, spec, buckets), name=f"wait-node-{node_name}"))

    winner: tuple[str, dict[str, Any], list, list] | None = None
    pending: set[asyncio.Task] = set(coro_tasks)
    errors: list[dict[str, Any]] = []
    merged_threads: dict[str, Any] = {}
    merged_sessions: dict[str, Any] = {}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    errors.append({"task": task.get_name(), "error": str(exc)})
                    continue
                branch = task.result()
                b_node, b_res = branch[0], branch[1]
                for tk, tv in (b_res.get("threads") or {}).items():
                    merged_threads[tk] = tv
                for sk, sv in (b_res.get("sessions") or {}).items():
                    merged_sessions[sk] = sv
                if winner is None and b_res.get("status") == "events" and b_res.get("events"):
                    winner = branch
            if winner is not None:
                break
    finally:
        cancel_event.set()
        for task in pending:
            task.cancel()
        for task in pending:
            with suppress(asyncio.CancelledError, Exception):
                await task

    if winner is not None:
        node_name, res, commits, checks = winner
        remote = node_name != registry.local_node_id
        pending_commit = remote and bool(commits) and commit_callbacks is not None
        tagged_events = [{**ev, "node": ev.get("node") or node_name} for ev in res.get("events") or []]
        if delivery_checks is not None:
            delivery_checks.extend(checks)
        else:
            for check in checks:
                await asyncio.to_thread(check)
        if commit_callbacks is not None:
            commit_callbacks.extend(commits)
        else:
            for cb in commits:
                await asyncio.to_thread(cb)
        out = {
            "status": "events",
            "worst": res.get("worst", "info"),
            "node": node_name,
            "events": tagged_events,
            "threads": res.get("threads") or {},
            **({"sessions": res["sessions"]} if res.get("sessions") else {}),
            "cursor": {
                "consumer": consumer,
                "advanced": bool(consumer and not no_advance and not peek and not pending_commit),
                "twoPhaseCommit": remote,
                **({"commitPending": True} if pending_commit else {}),
                **({"peek": True} if peek else {}),
            },
        }
        if (peek or pending_commit) and res.get("commitToken"):
            out["commitToken"] = res["commitToken"]
        if errors:
            out["nodeErrors"] = errors
        return out

    if errors and len(errors) == len(coro_tasks):
        raise TransportError(errors[0]["error"])
    out = {
        "status": "timeout",
        "worst": "info",
        "events": [],
        "threads": merged_threads,
        "sessions": merged_sessions,
        "cursor": {"consumer": consumer, "advanced": False, **({"peek": True} if peek else {})},
    }
    if errors:
        out["nodeErrors"] = errors
    return out


async def probe_node(registry: NodeRegistry, spec: NodeSpec, *, probe_bus: bool = False, local_options: dict | None = None) -> dict[str, Any]:
    """Run SSH + RPC handshake, clock skew, CODEX_HOME check, and optional two-node bus lock probe."""
    t0 = time.time()
    transport = SshTransport(spec)
    try:
        ping = await transport.call("ping", {}, origin_node=registry.local_node_id, timeout=20.0)
    except Exception as error:
        return {
            "node": spec.name,
            "target": spec.target,
            "ok": False,
            "error": str(error),
        }
    t1 = time.time()
    rtt_ms = round((t1 - t0) * 1000.0, 1)
    mid = (t0 + t1) / 2.0
    skew_s = round(float(ping.get("serverTime", mid)) - mid, 2)
    warnings: list[str] = []
    if abs(skew_s) > 30.0:
        warnings.append(f"Clock skew between local and '{spec.name}' is {skew_s}s (>30s); presence TTL may drift")
    if ping.get("codexHomeNetworkFs"):
        warnings.append(
            f"Remote CODEX_HOME ({ping.get('codexHome')}) is on network filesystem '{ping['codexHomeNetworkFs']}'; "
            f"do not share CODEX_HOME across hosts"
        )
    out: dict[str, Any] = {
        "node": spec.name,
        "target": spec.target,
        "ok": True,
        "rttMs": rtt_ms,
        "clockSkewSeconds": skew_s,
        "protoVersion": ping.get("protoVersion"),
        "version": ping.get("version"),
        "remoteNodeId": ping.get("node"),
        "remoteOs": ping.get("os"),
        "remoteBus": ping.get("bus"),
        "sameBusAsLocal": registry.is_same_bus(spec),
        "codexHome": ping.get("codexHome"),
        "busDir": ping.get("busDir"),
        **({"capabilities": ping["capabilities"]} if isinstance(ping.get("capabilities"), dict) else {}),
    }
    if probe_bus:
        local_rt = Runtime(require_binary=False, bus_only=True, **(local_options or {}))
        if not registry.is_same_bus(spec):
            out["busProbe"] = {
                "ok": False,
                "reason": "Local node and target node do not share a configured bus name",
            }
        else:
            tok = f"probe-{uuid.uuid4().hex[:10]}"
            try:
                await transport.call("bus.probe", {"mode": "write", "token": tok}, origin_node=registry.local_node_id, timeout=15.0)
                probe_path = local_rt.bus_dir / ".bus-probe" / f"{tok}.json"
                lock_path = local_rt.bus_dir / ".bus-probe" / "probe.lock"
                async with locked(lock_path, timeout=10, shared_fs=True):
                    local_seen = read_json(probe_path)
                # Reverse probe: write locally, read remotely + clean up.
                tok2 = f"probe-{uuid.uuid4().hex[:10]}"
                probe_path2 = local_rt.bus_dir / ".bus-probe" / f"{tok2}.json"
                async with locked(lock_path, timeout=10, shared_fs=True):
                    atomic_json(probe_path2, {"token": tok2, "node": local_rt.node_id, "ts": time.time()})
                remote_seen = await transport.call(
                    "bus.probe",
                    {"mode": "read", "token": tok2, "cleanup": True},
                    origin_node=registry.local_node_id,
                    timeout=15.0,
                )
                # Verify real cross-host lock exclusion while local node holds the lock.
                lock_contention: bool | None = None
                try:
                    async with locked(lock_path, timeout=10, shared_fs=True):
                        lock_probe = await transport.call(
                            "bus.probe",
                            {"mode": "try_lock"},
                            origin_node=registry.local_node_id,
                            timeout=15.0,
                        )
                    lock_contention = not bool(lock_probe.get("acquired"))
                except RemoteRpcError as lock_err:
                    # Older remote nodes pre-v0.6.1 do not implement mode='try_lock'.
                    if "try_lock" in str(lock_err) or "requires mode" in str(lock_err):
                        lock_contention = None
                    else:
                        raise
                with suppress(OSError):
                    probe_path.unlink(missing_ok=True)
                bus_ok = bool(
                    isinstance(local_seen, dict)
                    and remote_seen.get("found")
                    and (lock_contention is not False)
                )
                if lock_contention is False:
                    warnings.append(
                        f"Shared bus ({local_rt.bus_dir}) did not enforce cross-host POSIX file locking; "
                        f"avoid concurrent writers on this mount or switch to NFSv4/CephFS with flock/lockf enabled"
                    )
                out["busProbe"] = {
                    "ok": bus_ok,
                    "remoteToLocalVisible": isinstance(local_seen, dict),
                    "localToRemoteVisible": bool(remote_seen.get("found")),
                    "crossHostLockContention": lock_contention,
                    "localBusDir": str(local_rt.bus_dir),
                    "remoteBusDir": ping.get("busDir"),
                }
            except Exception as error:
                out["busProbe"] = {"ok": False, "error": str(error)}
    if warnings:
        out["warnings"] = warnings
    return out
