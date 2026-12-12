"""Universal Agent Client Protocol (ACP) SessionDriver (`--harness acp --agent <profile>`).

Pure Python stdlib JSON-RPC 2.0 over stdio executed inside the detached `_driver-run`
worker so ACP sessions share the exact same SessionOverlayStore, 3-state receipts,
exclusive locks, `wait`/`watch` event stream, and SSH `driver.*` RPC as native drivers.

Enforces 5 mandatory lifecycle invariants:
1. Zero runtime `npx`/network downloads by default; separate `initTimeout` for handshake.
2. Strict `session/load` history replay suppression (no duplicate events or false wakes).
3. Non-blocking `session/request_permission` evaluation (default conservative `deny`),
   recorded into `events.jsonl`.
4. Upfront `initialize` capability caching (`loadSession` -> `singleTurnOnly`) on create.
5. Zero client `fs`/`terminal` capabilities; graceful `session/cancel` before process-tree kill.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time
from typing import Any
import uuid

import psutil

from .. import __version__
from ..config import ConfigUsageError, VALID_ACP_PERMISSION_POLICIES
from ..runtime import RuntimeFailure
from .acp_profiles import (
    DEFAULT_ACP_INIT_TIMEOUT,
    _resolve_command_binary,
    merged_acp_profiles,
    probe_acp_profiles,
    resolve_acp_profile,
    select_acp_permission_option,
)
from .base import (
    ACTIVE_SESSION_STATUSES,
    DriverCapabilities,
    HarnessNotInstalledError,
    TERMINAL_SESSION_STATUSES,
    UnsupportedCapabilityError,
)
from .detached import DetachedCliDriver
from .runner import (
    MAX_COLLECTED_TEXT_BYTES,
    MAX_STDOUT_LINE_BYTES,
    _WindowsJobHandle,
    _append_bounded,
    _cleanup_posix_pgid,
    _pid_create_time,
    _terminate_pid_tree,
    _update_session_if_turn_owned,
    acp_completion_fields,
    acp_session_patch,
    interrupt_session_process,
    merge_deferred_receipt,
    pid_matches_alive,
    reconcile_session_liveness,
    resolve_executable_argv,
    spawn_detached_turn,
    wait_for_turn_completion,
    write_private_temp_file,
)
from .store import SessionOverlayStore

_ACP_PROTOCOL_VERSION = 1
_CANCEL_GRACE_SECS = 1.5
_INTERRUPT_WAIT_SECS = 2.5
MAX_ACP_FRAME_BYTES = 2 * 1024 * 1024  # 2 MiB per JSON-RPC frame


class _AcpCancelledError(Exception):
    pass


class _AcpEofError(RuntimeError):
    pass


def _readline_checked(stream, max_bytes: int = MAX_ACP_FRAME_BYTES) -> tuple[bytes, bool]:
    """Read one newline-terminated line up to `max_bytes`, returning `(data, truncated)`.

    Reports overflow IMMEDIATELY without blocking for a trailing newline or EOF so a stalled
    adapter sending an oversized frame can never hang the worker.
    """
    chunk = stream.readline(max_bytes + 1)
    if not chunk:
        return b"", False
    if len(chunk) > max_bytes and not chunk.endswith(b"\n"):
        return chunk[:max_bytes], True
    return chunk, False


def _wait_unreaped_exit(pid: int, timeout: float) -> bool:
    """Wait on POSIX for a child process to reach ZOMBIE without reaping it (keeps PID/PGID reserved)."""
    if os.name != "posix" or pid <= 0:
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        try:
            proc = psutil.Process(pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
            return True
        time.sleep(0.05)
    return False


def _validate_acp_protocol_version(init_result: dict[str, Any]) -> None:
    """Validate negotiated ACP protocolVersion (must be integer 1)."""
    if "protocolVersion" not in init_result:
        return
    ver = init_result.get("protocolVersion")
    if isinstance(ver, bool) or ver != _ACP_PROTOCOL_VERSION:
        raise RuntimeFailure(
            f"Incompatible ACP protocolVersion {ver!r}; harness-mux requires protocolVersion {_ACP_PROTOCOL_VERSION}"
        )


def _probe_acp_initialize(
    *,
    binary: str,
    cli_args: list[str],
    cwd: str,
    env_overrides: dict[str, str] | None,
    init_timeout: float,
) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
    """Run a bounded `initialize`-only ACP handshake for promptless `create` and clean up process group."""
    argv = resolve_executable_argv(binary, list(cli_args))
    env = {**os.environ, **(env_overrides or {})}
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    job = _WindowsJobHandle()
    child: subprocess.Popen[bytes] | None = None
    child_created: float | None = None
    child_pgid: int | None = None
    try:
        child = subprocess.Popen(argv, **popen_kwargs)
        child_created = _pid_create_time(child.pid)
        if os.name == "posix":
            with suppress(OSError):
                child_pgid = os.getpgid(child.pid)
        else:
            job.assign(child.pid)
        assert child.stdin is not None and child.stdout is not None

        inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _reader() -> None:
            assert child is not None and child.stdout is not None
            try:
                while True:
                    raw, truncated = _readline_checked(child.stdout, MAX_ACP_FRAME_BYTES)
                    if not raw:
                        break
                    if truncated:
                        inbox.put({"__hmux_acp_frame_overflow__": True, "limit": MAX_ACP_FRAME_BYTES})
                        return
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        frame = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(frame, dict):
                        inbox.put(frame)
            except OSError:
                pass
            finally:
                inbox.put(None)

        t = threading.Thread(target=_reader, name="hmux-acp-init-probe", daemon=True)
        t.start()
        wire = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": _ACP_PROTOCOL_VERSION,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "harness-mux", "version": __version__},
                    },
                },
                ensure_ascii=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        child.stdin.write(wire)
        child.stdin.flush()

        deadline = time.monotonic() + max(0.2, float(init_timeout))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"ACP initialize timed out after {init_timeout:.1f}s")
            try:
                msg = inbox.get(timeout=min(0.05, rem))
            except queue.Empty:
                continue
            if msg is None:
                raise RuntimeFailure("ACP adapter closed stdout before answering initialize")
            if msg.get("__hmux_acp_frame_overflow__"):
                raise RuntimeFailure(f"ACP initialize frame exceeded {msg.get('limit')} byte limit")
            # Per JSON-RPC 2.0 rules, dispatch method-bearing frames before matching response IDs.
            if "method" in msg:
                if "id" in msg:
                    err_reply = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": msg.get("id"),
                                "error": {
                                    "code": -32601,
                                    "message": f"Method '{msg.get('method')}' is not enabled by harness-mux ACP client",
                                },
                            },
                            ensure_ascii=True,
                            separators=(",", ":"),
                        )
                        + "\n"
                    ).encode("utf-8")
                    with suppress(BrokenPipeError, OSError):
                        child.stdin.write(err_reply)
                        child.stdin.flush()
                continue
            if msg.get("id") == 1:
                if "error" in msg and msg["error"]:
                    err = msg["error"]
                    raise RuntimeFailure(f"ACP initialize failed: {err.get('message') if isinstance(err, dict) else err}")
                init_res = msg.get("result")
                if not isinstance(init_res, dict):
                    raise RuntimeFailure("ACP initialize response did not contain a valid JSON object result")
                _validate_acp_protocol_version(init_res)
                caps = dict(init_res["agentCapabilities"]) if isinstance(init_res.get("agentCapabilities"), dict) else {}
                info = dict(init_res["agentInfo"]) if isinstance(init_res.get("agentInfo"), dict) else None
                single_turn = not bool(caps.get("loadSession", False))
                return caps, info, single_turn
    finally:
        if child is not None:
            with suppress(OSError):
                if child.stdin:
                    child.stdin.close()
            if os.name == "posix":
                # Keep child unreaped while cleaning its process group so PGID cannot be reused!
                _wait_unreaped_exit(child.pid, 0.3)
                _cleanup_posix_pgid(child_pgid, grace=0.2)
                try:
                    child.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
                    with suppress(subprocess.TimeoutExpired):
                        child.wait(timeout=1.0)
            else:
                if child.poll() is None:
                    try:
                        child.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
        job.close()


def _extract_content_text(content: Any) -> str:
    """Extract plain text from ACP content blocks (dict, list of dicts, or str)."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        ctype = str(content.get("type") or "").lower()
        if ctype in ("", "text") and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), (dict, list, str)):
            return _extract_content_text(content["content"])
        return ""
    if isinstance(content, list):
        parts = [_extract_content_text(item) for item in content]
        return "".join(p for p in parts if p)
    return ""


def _cancel_sentinel_path(store: SessionOverlayStore, session_id: str, turn_id: str) -> Path:
    return store.session_dir("acp", session_id) / f".cancel-{turn_id}"


def _prompt_completion(raw: Any) -> dict[str, Any]:
    reason = raw if isinstance(raw, str) else None
    key = reason.strip().lower() if reason else ""
    fields = {"stopReason": reason, "truncated": False}
    if key in {"max_tokens", "max_turn_requests"}:
        limit = "token" if key == "max_tokens" else "turn request"
        fields.update(truncated=True, completionWarning=f"Reached the {limit} limit. The answer may be incomplete.")
    elif key not in {"end_turn", "cancelled", "refusal"}:
        problem = "Unknown" if key else "Missing or invalid"
        fields.update(truncated=None, completionWarning=f"{problem} stop reason. Normal completion is unconfirmed.")
    return fields


def run_acp_worker(
    store: SessionOverlayStore,
    spec: dict[str, Any],
    prompt_bytes: bytes,
    my_pid: int,
    my_created: float | None,
) -> dict[str, Any]:
    """Execute one ACP JSON-RPC 2.0 turn inside the detached `_driver-run` worker."""
    harness = "acp"
    session_id = str(spec["sessionId"])
    turn_id = str(spec["turnId"])
    request_id = spec.get("requestId")
    reservation_id = spec.get("reservationId")
    acp_spec = dict(spec.get("acpSpec") or {})
    agent_name = str(acp_spec.get("agent") or "acp")
    init_timeout = float(acp_spec.get("initTimeout") or DEFAULT_ACP_INIT_TIMEOUT)
    permission_policy = str(acp_spec.get("permissionPolicy") or "deny")
    requested_model = acp_spec.get("model")
    cwd = spec.get("cwd") or str(Path.cwd())
    cli_args = list(spec.get("cliArgs") or [])
    env = {**os.environ, **(spec.get("envOverrides") or {})}
    prompt_text = prompt_bytes.decode("utf-8", errors="replace")

    cancel_path = _cancel_sentinel_path(store, session_id, turn_id)
    cancel_event = threading.Event()
    prev_sigterm = None
    if os.name == "posix":
        def _on_sigterm(_signum, _frame):
            cancel_event.set()
        with suppress(ValueError, OSError):
            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    def _is_cancel_requested() -> bool:
        if cancel_event.is_set():
            return True
        if cancel_path.exists():
            cancel_event.set()
            return True
        return False

    store.append_event(
        harness,
        session_id,
        {
            "kind": "turn_started",
            "severity": "info",
            "turnId": turn_id,
            "summary": f"Started acp ({agent_name}) turn {turn_id}",
        },
    )

    initial_sess = store.read_session(harness, session_id) or {}
    native_session_id: str | None = spec.get("nativeSessionId") or initial_sess.get("nativeSessionId")
    lock_native_id = spec.get("lockNativeSessionId") or native_session_id or session_id
    native_root = spec.get("nativeStorageRoot")

    job = _WindowsJobHandle()
    child: subprocess.Popen[bytes] | None = None
    child_created: float | None = None
    child_pgid: int | None = None
    final_status = "failed"
    final_error: str | None = None
    completion: dict[str, Any] = {}
    last_text_chunks: list[str] = []
    last_text_bytes = 0
    exit_code: int | None = None
    denied_permissions = 0
    suppressed_replay_count = 0
    single_turn_only: bool | None = initial_sess.get("singleTurnOnly")
    acp_capabilities: dict[str, Any] | None = initial_sess.get("acpCapabilities")
    acp_agent_info: dict[str, Any] | None = initial_sess.get("acpAgentInfo")
    acp_modes: Any = initial_sess.get("acpModes")
    acp_models: Any = initial_sess.get("acpModels")

    def _receipt_result() -> dict[str, Any]:
        return {
            "harness": harness,
            "agent": agent_name,
            "sessionId": session_id,
            "nativeSessionId": native_session_id,
            "turnId": turn_id,
            "status": final_status,
            "singleTurnOnly": single_turn_only,
            "accepted": True,
            **completion,
        }

    def _finish_receipt(state: str, err: str | None = None) -> bool:
        if not request_id:
            return True
        try:
            store.update_receipt(
                request_id,
                state=state,
                session_id=session_id,
                result=_receipt_result(),
                error=err,
                reservation_id=reservation_id,
            )
            return True
        except Exception:
            return False

    try:
        argv = resolve_executable_argv(spec["binary"], cli_args)
        with store.lock_native_session(harness, native_root, lock_native_id, timeout=0.0):
            if os.name == "nt":
                env.setdefault("PYTHONUTF8", "1")
                env.setdefault("PYTHONIOENCODING", "utf-8")
            popen_kwargs: dict[str, Any] = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_kwargs["start_new_session"] = True

            child = subprocess.Popen(argv, **popen_kwargs)
            child_created = _pid_create_time(child.pid)
            if os.name == "posix":
                with suppress(OSError):
                    child_pgid = os.getpgid(child.pid)
            else:
                job.assign(child.pid)

            owned_after_spawn = _update_session_if_turn_owned(
                store,
                harness,
                session_id,
                turn_id,
                {
                    "childPid": child.pid,
                    "childPidCreated": child_created,
                    "childPgid": child_pgid,
                },
            )
            if owned_after_spawn is None:
                _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
                final_status = "interrupted"
                final_error = "Turn interrupted during child startup handoff"
                _finish_receipt("interrupted", final_error)
                return {
                    "ok": False,
                    "harness": harness,
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "status": "interrupted",
                    "exitCode": None,
                }
            if request_id:
                with suppress(Exception):
                    store.update_receipt(
                        request_id,
                        state="running",
                        session_id=session_id,
                        result={
                            "harness": harness,
                            "agent": agent_name,
                            "sessionId": session_id,
                            "turnId": turn_id,
                            "runnerPid": my_pid,
                            "childPid": child.pid,
                            "accepted": True,
                            "status": "running",
                        },
                        reservation_id=reservation_id,
                    )

            assert child.stdin is not None and child.stdout is not None and child.stderr is not None

            # Concurrent stderr drain -> isolated stderr.log
            def _drain_stderr() -> None:
                assert child is not None and child.stderr is not None
                try:
                    while True:
                        chunk = child.stderr.read(4096)
                        if not chunk:
                            break
                        store.append_stderr(harness, session_id, chunk)
                except OSError:
                    pass

            stderr_thread = threading.Thread(target=_drain_stderr, name="hmux-acp-stderr", daemon=True)
            stderr_thread.start()

            # Concurrent stdout JSON-RPC line reader -> thread-safe queue (works identically on Linux/macOS/Windows)
            inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()

            def _read_stdout() -> None:
                assert child is not None and child.stdout is not None
                try:
                    while True:
                        raw_bytes, truncated = _readline_checked(child.stdout, MAX_ACP_FRAME_BYTES)
                        if not raw_bytes:
                            break
                        if truncated:
                            inbox.put({"__hmux_acp_frame_overflow__": True, "limit": MAX_ACP_FRAME_BYTES})
                            return
                        line = raw_bytes.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            frame = json.loads(line)
                        except json.JSONDecodeError:
                            # Non-JSON banner noise goes to stderr log so protocol stays uncorrupted.
                            store.append_stderr(harness, session_id, (line + "\n").encode("utf-8", errors="replace"))
                            continue
                        if isinstance(frame, dict):
                            inbox.put(frame)
                except OSError:
                    pass
                finally:
                    inbox.put(None)

            stdout_thread = threading.Thread(target=_read_stdout, name="hmux-acp-stdout", daemon=True)
            stdout_thread.start()

            write_lock = threading.Lock()
            next_rpc_id = 0
            cancel_sent_at: float | None = None

            def _send_json(payload: dict[str, Any]) -> None:
                assert child is not None and child.stdin is not None
                wire = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
                with write_lock:
                    child.stdin.write(wire)
                    child.stdin.flush()

            def _send_request(method: str, params: dict[str, Any]) -> int:
                nonlocal next_rpc_id
                next_rpc_id += 1
                rid = next_rpc_id
                _send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                return rid

            def _send_notification(method: str, params: dict[str, Any]) -> None:
                _send_json({"jsonrpc": "2.0", "method": method, "params": params})

            def _maybe_send_cancel() -> None:
                nonlocal cancel_sent_at
                if cancel_sent_at is not None:
                    return
                cancel_sent_at = time.monotonic()
                if native_session_id:
                    with suppress(BrokenPipeError, OSError):
                        _send_notification("session/cancel", {"sessionId": native_session_id})
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": "system_event",
                            "severity": "warning",
                            "turnId": turn_id,
                            "summary": f"Sent ACP session/cancel for {native_session_id}",
                            "payload": {"acpEvent": "cancel_sent", "nativeSessionId": native_session_id},
                        },
                    )

            def _handle_server_request(msg: dict[str, Any]) -> None:
                nonlocal denied_permissions
                req_id = msg.get("id")
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if method == "session/request_permission":
                    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                    options = params.get("options") if isinstance(params.get("options"), list) else []
                    # Per ACP cancellation rules, never grant pending permissions once cancellation has started.
                    if _is_cancel_requested():
                        outcome: dict[str, Any] = {"outcome": "cancelled"}
                        decision = "cancelled"
                    else:
                        outcome, decision = select_acp_permission_option(permission_policy, tool_call, options)
                        if decision == "denied":
                            denied_permissions += 1
                    _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
                    tc_title = str(tool_call.get("title") or tool_call.get("kind") or "tool")
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": "system_event",
                            "severity": "warning" if decision != "allowed" else "info",
                            "turnId": turn_id,
                            "summary": f"ACP permission {decision} ({permission_policy}): {tc_title}",
                            "payload": {
                                "acpEvent": "permission_decision",
                                "policy": permission_policy,
                                "decision": decision,
                                "outcome": outcome,
                                "toolCall": tool_call,
                            },
                        },
                    )
                    return
                # Invariant #5: zero client fs/terminal capabilities — reject unsupported callbacks immediately.
                _send_json({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"Method '{method}' is not enabled by harness-mux ACP client",
                    },
                })

            def _handle_session_update(params: dict[str, Any], *, suppress_updates: bool) -> None:
                nonlocal last_text_bytes, suppressed_replay_count
                if suppress_updates:
                    # Invariant #2: discard all replayed history notifications during session/load.
                    suppressed_replay_count += 1
                    return
                update = params.get("update")
                if not isinstance(update, dict):
                    return
                utype = str(update.get("sessionUpdate") or update.get("type") or "").strip()
                if utype == "agent_message_chunk":
                    text = _extract_content_text(update.get("content"))
                    if text:
                        last_text_bytes = _append_bounded(
                            last_text_chunks, text, last_text_bytes, MAX_COLLECTED_TEXT_BYTES
                        )
                        # One ACP frame may exceed the per-event text limit.
                        for offset in range(0, len(text), MAX_STDOUT_LINE_BYTES):
                            part = text[offset:offset + MAX_STDOUT_LINE_BYTES]
                            store.append_event(
                                harness,
                                session_id,
                                {
                                    "kind": "assistant_delta",
                                    "severity": "info",
                                    "turnId": turn_id,
                                    "text": part,
                                    "summary": part[:200],
                                },
                            )
                elif utype == "agent_thought_chunk":
                    thought = _extract_content_text(update.get("content"))
                    if thought:
                        store.append_event(
                            harness,
                            session_id,
                            {
                                "kind": "system_event",
                                "severity": "info",
                                "turnId": turn_id,
                                "summary": f"thought: {thought[:180]}",
                                "payload": {"acpUpdate": utype},
                            },
                        )
                elif utype in {"tool_call", "tool_call_update"}:
                    tc_title = str(update.get("title") or update.get("toolCallId") or utype)
                    tc_status = str(update.get("status") or "").strip()
                    summary = f"{tc_title} ({tc_status})" if tc_status else tc_title
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": "tool_event",
                            "severity": "info",
                            "turnId": turn_id,
                            "summary": summary[:200],
                            "payload": {
                                "acpUpdate": utype,
                                "toolCallId": update.get("toolCallId"),
                                "kind": update.get("kind"),
                                "status": tc_status or None,
                            },
                        },
                    )
                elif utype:
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": "system_event",
                            "severity": "info",
                            "turnId": turn_id,
                            "summary": f"ACP update: {utype}",
                            "payload": {"acpUpdate": utype},
                        },
                    )

            def _await_response(
                req_id: int,
                *,
                phase: str,
                timeout: float | None,
                suppress_updates: bool = False,
            ) -> dict[str, Any]:
                deadline = (time.monotonic() + timeout) if timeout is not None else None
                while True:
                    if _is_cancel_requested():
                        _maybe_send_cancel()
                        if not native_session_id:
                            raise _AcpCancelledError("Turn cancelled during ACP handshake")
                        if cancel_sent_at is not None and (time.monotonic() - cancel_sent_at) >= _CANCEL_GRACE_SECS:
                            raise _AcpCancelledError("ACP adapter did not acknowledge session/cancel within grace window")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(f"ACP {phase} timed out after {timeout:.1f}s")
                    try:
                        msg = inbox.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if msg is None:
                        if _is_cancel_requested():
                            raise _AcpCancelledError("ACP adapter exited after session/cancel")
                        raise _AcpEofError(f"ACP adapter closed stdout before answering {phase}")
                    if msg.get("__hmux_acp_frame_overflow__"):
                        raise RuntimeError(
                            f"ACP JSON-RPC frame exceeded {msg.get('limit')} byte limit during {phase}"
                        )
                    if "method" in msg and "id" in msg:
                        _handle_server_request(msg)
                        continue
                    if "method" in msg:
                        if msg.get("method") == "session/update":
                            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                            _handle_session_update(params, suppress_updates=suppress_updates)
                        continue
                    if msg.get("id") == req_id:
                        return msg

            # 1. Handshake: initialize (Invariant #1 & #4 & #5)
            init_rid = _send_request(
                "initialize",
                {
                    "protocolVersion": _ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "harness-mux", "version": __version__},
                },
            )
            init_resp = _await_response(init_rid, phase="initialize", timeout=init_timeout, suppress_updates=True)
            if "error" in init_resp and init_resp["error"]:
                err = init_resp["error"]
                raise RuntimeError(f"ACP initialize failed: {err.get('message') if isinstance(err, dict) else err}")
            init_result = init_resp.get("result") if isinstance(init_resp.get("result"), dict) else {}
            _validate_acp_protocol_version(init_result)
            agent_caps = init_result.get("agentCapabilities")
            acp_capabilities = dict(agent_caps) if isinstance(agent_caps, dict) else {}
            agent_info = init_result.get("agentInfo")
            acp_agent_info = dict(agent_info) if isinstance(agent_info, dict) else None
            supports_load_session = bool(acp_capabilities.get("loadSession", False))
            single_turn_only = not supports_load_session
            # Publish discovered capabilities immediately so non-`--wait` `create` can surface singleTurnOnly!
            _update_session_if_turn_owned(
                store,
                harness,
                session_id,
                turn_id,
                {
                    "acpCapabilities": acp_capabilities,
                    "acpAgentInfo": acp_agent_info,
                    "singleTurnOnly": single_turn_only,
                },
            )

            # 2. Create or load ACP session (Invariant #2 & #4)
            if not native_session_id:
                new_rid = _send_request("session/new", {"cwd": cwd, "mcpServers": []})
                new_resp = _await_response(new_rid, phase="session/new", timeout=init_timeout, suppress_updates=True)
                if "error" in new_resp and new_resp["error"]:
                    err = new_resp["error"]
                    raise RuntimeError(f"ACP session/new failed: {err.get('message') if isinstance(err, dict) else err}")
                new_result = new_resp.get("result") if isinstance(new_resp.get("result"), dict) else {}
                new_sid = new_result.get("sessionId")
                if not isinstance(new_sid, str) or not new_sid.strip():
                    raise RuntimeError("ACP session/new response did not include a valid sessionId")
                native_session_id = new_sid.strip()
                acp_modes = new_result.get("modes")
                acp_models = new_result.get("models")
                _update_session_if_turn_owned(
                    store,
                    harness,
                    session_id,
                    turn_id,
                    {
                        "nativeSessionId": native_session_id,
                        "nativeSessionIdSource": "native",
                        "acpCapabilities": acp_capabilities,
                        "acpAgentInfo": acp_agent_info,
                        "singleTurnOnly": single_turn_only,
                        **({"acpModes": acp_modes} if acp_modes is not None else {}),
                        **({"acpModels": acp_models} if acp_models is not None else {}),
                    },
                )
            else:
                if not supports_load_session:
                    raise RuntimeError(
                        f"ACP agent '{agent_name}' does not advertise loadSession (singleTurnOnly)"
                    )
                load_rid = _send_request(
                    "session/load",
                    {"sessionId": native_session_id, "cwd": cwd, "mcpServers": []},
                )
                # Strict replay suppression while session/load is in flight!
                load_resp = _await_response(
                    load_rid,
                    phase="session/load",
                    timeout=init_timeout,
                    suppress_updates=True,
                )
                if "error" in load_resp and load_resp["error"]:
                    err = load_resp["error"]
                    raise RuntimeError(f"ACP session/load failed: {err.get('message') if isinstance(err, dict) else err}")

            # 3. Optional model override via session/set_model
            if requested_model:
                sm_rid = _send_request(
                    "session/set_model",
                    {"sessionId": native_session_id, "modelId": str(requested_model)},
                )
                sm_resp = _await_response(
                    sm_rid,
                    phase="session/set_model",
                    timeout=init_timeout,
                    suppress_updates=False,
                )
                if "error" in sm_resp and sm_resp["error"]:
                    err = sm_resp["error"]
                    raise RuntimeError(
                        f"ACP session/set_model '{requested_model}' failed: "
                        f"{err.get('message') if isinstance(err, dict) else err}"
                    )

            # 4. Execute turn via session/prompt
            prompt_rid = _send_request(
                "session/prompt",
                {
                    "sessionId": native_session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
            )
            prompt_resp = _await_response(
                prompt_rid,
                phase="session/prompt",
                timeout=None,
                suppress_updates=False,
            )
            if "error" in prompt_resp and prompt_resp["error"]:
                err = prompt_resp["error"]
                if _is_cancel_requested():
                    final_status = "interrupted"
                    final_error = "Session interrupted by user"
                else:
                    final_status = "failed"
                    final_error = f"ACP session/prompt error: {err.get('message') if isinstance(err, dict) else err}"
            else:
                p_result = prompt_resp.get("result")
                if not isinstance(p_result, dict):
                    raise RuntimeError("ACP session/prompt returned an invalid result")
                completion = _prompt_completion(p_result.get("stopReason"))
                stop_reason = (completion["stopReason"] or "").strip().lower()
                if stop_reason == "cancelled":
                    final_status = "interrupted"
                    final_error = "Session interrupted by user"
                elif stop_reason == "refusal":
                    final_status = "permission_denied" if denied_permissions > 0 else "failed"
                    final_error = (
                        "ACP adapter refused tool execution after permission denial"
                        if denied_permissions > 0
                        else "ACP adapter returned stopReason=refusal"
                    )
                else:
                    final_status = "completed"

            # Graceful shutdown of ACP adapter stdio after turn finishes.
            # On POSIX, defer reaping (`child.wait`) until `finally` cleans up `child_pgid`,
            # keeping the leader's PID/PGID strictly reserved in the kernel against reuse!
            with suppress(OSError):
                child.stdin.close()
            if os.name == "posix":
                _wait_unreaped_exit(child.pid, 1.5)
            else:
                try:
                    exit_code = child.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
                    with suppress(subprocess.TimeoutExpired):
                        exit_code = child.wait(timeout=1.5)
                stdout_thread.join(timeout=1.0)
                stderr_thread.join(timeout=1.0)

    except _AcpCancelledError:
        final_status = "interrupted"
        final_error = "Session interrupted by user"
    except TimeoutError as error:
        final_status = "failed"
        final_error = str(error)
    except Exception as error:
        if _is_cancel_requested():
            final_status = "interrupted"
            final_error = "Session interrupted by user"
        else:
            final_status = "failed"
            final_error = str(error)
    finally:
        if child is not None:
            with suppress(OSError):
                if child.stdin:
                    child.stdin.close()
            if os.name == "posix":
                # Leader is still unreaped here -> `child_pgid` is guaranteed kernel-pinned to our child!
                _cleanup_posix_pgid(child_pgid, grace=0.5)
                try:
                    exit_code = child.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
                    with suppress(subprocess.TimeoutExpired):
                        exit_code = child.wait(timeout=1.0)
            else:
                if child.poll() is None:
                    _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
                with suppress(subprocess.TimeoutExpired):
                    exit_code = child.wait(timeout=1.0)
        job.close()
        with suppress(OSError):
            cancel_path.unlink(missing_ok=True)
        if os.name == "posix" and prev_sigterm is not None:
            with suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)

    preview_text = "".join(ch for ch in last_text_chunks if ch).strip()
    if len(preview_text) > MAX_COLLECTED_TEXT_BYTES:
        preview_text = preview_text[-MAX_COLLECTED_TEXT_BYTES:]
    preview = preview_text[-2000:] if preview_text else None

    # Commit terminal event BEFORE exposing terminal status atomically under the same session lock,
    # so `watch`/`read`/`wait` never observe terminal status before the terminal event is durable.
    with store.lock_session(harness, session_id):
        cur = store.read_session(harness, session_id) or {}
        already_marked_interrupted = (
            cur.get("status") == "interrupted" and cur.get("lastTurnId") == turn_id and cur.get("activeTurnId") is None
        )
        if already_marked_interrupted:
            final_status = "interrupted"
        owns_session = (cur.get("activeTurnId") == turn_id) or (
            cur.get("activeTurnId") is None and cur.get("lastTurnId") == turn_id
        )
        if owns_session:
            final_native_id = native_session_id or cur.get("nativeSessionId")
            native_session_id = final_native_id
            if not already_marked_interrupted:
                sev = (
                    ("warning" if completion.get("completionWarning") else "info")
                    if final_status == "completed"
                    else ("warning" if final_status in {"interrupted", "waitingForInput", "permission_denied"} else "error")
                )
                ev_kind = {
                    "completed": "turn_completed",
                    "failed": "turn_failed",
                    "interrupted": "turn_interrupted",
                    "permission_denied": "permission_denied",
                    "waitingForInput": "waiting_for_input",
                }.get(final_status, "turn_failed")
                store.append_event(
                    harness,
                    session_id,
                    {
                        "kind": ev_kind,
                        "severity": sev,
                        "turnId": turn_id,
                        "status": final_status,
                        "exitCode": exit_code,
                        "text": preview_text or None,
                        "summary": (preview_text[:200] if preview_text else (final_error or f"Turn {turn_id} {final_status}")),
                        **({"error": final_error} if final_error else {}),
                        **completion,
                    },
                    _locked=True,
                )
            patch: dict[str, Any] = {
                "status": final_status,
                "nativeSessionId": final_native_id,
                **({"nativeSessionIdSource": "native"} if final_native_id else {}),
                "activeTurnId": None,
                "activeRequestId": None,
                "activeReservationId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastExitCode": exit_code,
                "lastError": final_error,
                "lastAssistantPreview": preview,
                "acpSuppressedReplays": suppressed_replay_count,
                "acpDeniedPermissions": denied_permissions,
                **acp_session_patch(completion),
            }
            if acp_capabilities is not None:
                patch["acpCapabilities"] = acp_capabilities
            if acp_agent_info is not None:
                patch["acpAgentInfo"] = acp_agent_info
            if single_turn_only is not None:
                patch["singleTurnOnly"] = single_turn_only
            if acp_modes is not None:
                patch["acpModes"] = acp_modes
            if acp_models is not None:
                patch["acpModels"] = acp_models
            # Finalize receipt BEFORE clearing `activeRequestId` in session.json so a crash between
            # the two can never leave a terminal session with an orphaned `running` receipt. If receipt
            # persistence fails (e.g. PermissionError), still publish the terminal outcome and record a
            # deferred receipt entry separate from active turn ownership.
            receipt_state = "interrupted" if final_status == "interrupted" else "finished"
            receipt_ok = _finish_receipt(receipt_state, final_error)
            if not receipt_ok and (request_id or cur.get("activeRequestId")):
                patch["deferredReceipts"] = merge_deferred_receipt(
                    cur.get("deferredReceipts"),
                    request_id=str(request_id or cur.get("activeRequestId")),
                    state=receipt_state,
                    result=_receipt_result(),
                    error=final_error,
                    reservation_id=reservation_id or cur.get("activeReservationId"),
                )
            store.update_session(harness, session_id, patch, _locked=True)
    if not owns_session:
        receipt_state = "interrupted" if final_status == "interrupted" else "finished"
        _finish_receipt(receipt_state, final_error)
    return {
        "ok": final_status == "completed",
        "harness": harness,
        "agent": agent_name,
        "sessionId": session_id,
        "turnId": turn_id,
        "status": final_status,
        "exitCode": exit_code,
        **completion,
    }


class AcpDriver(DetachedCliDriver):
    """Universal ACP SessionDriver bridging any ACP-compliant agent via `--harness acp --agent <profile>`."""

    name = "acp"
    install_hint = (
        "Install any ACP-capable CLI (cursor-agent, opencode, copilot, gemini, qwen, droid) "
        "or configure custom profiles under `drivers.acp.profiles` in config.json."
    )
    capabilities = DriverCapabilities(
        harness="acp",
        transport="acp-stdio",
        supports_create=True,
        supports_send=True,
        supports_read=True,
        supports_status=True,
        supports_list=True,
        supports_interrupt=True,
        supports_fork=False,
        supports_multi_provider=False,
        supports_model=True,
        supports_effort=False,
        supports_permission_mode=True,
        supports_native_agents=False,
    )

    def probe(self, *, include_version: bool = False) -> dict[str, Any]:
        profiles = probe_acp_profiles(self.driver_config)
        installed_profiles = [p["name"] for p in profiles if p["installed"]]
        first_bin = next((p["binary"] for p in profiles if p["installed"]), None)
        return {
            "harness": "acp",
            "installed": bool(installed_profiles),
            "binary": first_bin,
            "version": None,
            "profiles": profiles,
            "installedProfiles": installed_profiles,
            "installHint": None if installed_profiles else self.install_hint,
            "capabilities": self.capabilities.to_dict(),
        }

    def _effective_permission_policy(self, permission_mode: str | None, profile_default: str | None) -> str:
        if permission_mode is not None:
            # Validates against VALID_DRIVER_PERMISSION_MODES
            self._validate_options(permission_mode=permission_mode)
            return permission_mode
        cfg_default = self.driver_config.get("permissionMode")
        cand = str(profile_default or cfg_default or "deny").strip().lower()
        return cand if cand in VALID_ACP_PERMISSION_POLICIES else "deny"

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        return None

    async def create(
        self,
        *,
        title: str | None = None,
        cwd: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        agent: str | None = None,
        ephemeral: bool = False,
        message: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        self._validate_options(provider=provider, model=model, effort=effort, permission_mode=permission_mode)
        profile = resolve_acp_profile(agent, self.driver_config)
        eff_policy = self._effective_permission_policy(permission_mode, profile.get("permissionPolicy"))

        req_id = request_id or str(uuid.uuid4())
        res_id = uuid.uuid4().hex
        session_id = f"acp-{uuid.uuid4().hex[:12]}"
        replayed, _ = self.store.begin_receipt(
            req_id,
            harness=self.name,
            op="create",
            session_id=session_id,
            reservation_id=res_id,
            fingerprint_payload={
                "agent": profile["name"],
                "title": title,
                "cwd": cwd,
                "model": model,
                "permissionPolicy": eff_policy,
                "ephemeral": bool(ephemeral),
                "message": message,
                "actor": actor,
            },
        )
        if replayed is not None:
            return replayed

        # Never persist profile `env` into session metadata (prevents secret disclosure via status/list/read).
        init_timeout = float(profile.get("initTimeout") or DEFAULT_ACP_INIT_TIMEOUT)
        probed_caps: dict[str, Any] | None = None
        probed_info: dict[str, Any] | None = None
        probed_single_turn: bool | None = None
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else str(Path.cwd().resolve())

        if message is None:
            try:
                probed_caps, probed_info, probed_single_turn = await asyncio.to_thread(
                    _probe_acp_initialize,
                    binary=profile["binary"],
                    cli_args=list(profile["args"]),
                    cwd=resolved_cwd,
                    env_overrides=dict(profile.get("env") or {}),
                    init_timeout=init_timeout,
                )
            except Exception as exc:
                self.store.update_receipt(
                    req_id,
                    state="finished",
                    result={
                        "harness": self.name,
                        "agent": profile["name"],
                        "accepted": False,
                        "created": False,
                        "status": "failed",
                    },
                    error=str(exc),
                    reservation_id=res_id,
                )
                if isinstance(exc, (RuntimeFailure, TimeoutError, ConfigUsageError)):
                    raise
                raise RuntimeFailure(str(exc)) from exc

        session = self.store.create_session(
            self.name,
            session_id=session_id,
            title=title,
            cwd=resolved_cwd,
            model=model,
            permission_mode=eff_policy,
            ephemeral=ephemeral,
            extra={
                "acpAgent": profile["name"],
                "acpCommand": list(profile["command"]),
                "acpPermissionPolicy": eff_policy,
                "acpInitTimeout": init_timeout,
                "singleTurnOnly": probed_single_turn,
                **({"acpCapabilities": probed_caps} if probed_caps is not None else {}),
                **({"acpAgentInfo": probed_info} if probed_info is not None else {}),
            },
        )
        result: dict[str, Any] = {
            "harness": self.name,
            "agent": profile["name"],
            "sessionId": session["sessionId"],
            "nativeSessionId": None,
            "title": session.get("title"),
            "cwd": session["cwd"],
            "model": session.get("model"),
            "permissionMode": eff_policy,
            "ephemeral": bool(ephemeral),
            "created": True,
            "status": "idle",
        }
        if probed_single_turn is not None:
            result["singleTurnOnly"] = probed_single_turn
            if probed_single_turn:
                result["warning"] = (
                    f"ACP agent '{profile['name']}' does not advertise loadSession; "
                    "this session is single-turn only."
                )
        if probed_caps is not None:
            result["acpCapabilities"] = probed_caps
        if probed_info is not None:
            result["acpAgentInfo"] = probed_info

        if message is None:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=session_id,
                result=result,
                reservation_id=res_id,
            )
            return result

        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        try:
            spawned = spawn_detached_turn(
                self.store,
                harness=self.name,
                session_id=session_id,
                turn_id=turn_id,
                binary=profile["binary"],
                cli_args=list(profile["args"]),
                prompt=message,
                prompt_delivery="stdin",
                cwd=session["cwd"],
                env_overrides=dict(profile.get("env") or {}),
                request_id=req_id,
                reservation_id=res_id,
                transport="acp",
                acp_spec={
                    "agent": profile["name"],
                    "permissionPolicy": eff_policy,
                    "initTimeout": init_timeout,
                    "model": model,
                },
            )
        except ConfigUsageError as exc:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=session_id,
                result={**result, "accepted": False, "status": "failed"},
                error=str(exc),
                reservation_id=res_id,
            )
            raise

        result.update(spawned)
        # Dispatch already succeeded; keep post-spawn foreground receipt updates best-effort so a
        # transient receipt I/O failure never misreports an accepted turn as failed or skips `--wait`.
        with suppress(Exception):
            self.store.update_receipt(
                req_id,
                state="running",
                session_id=session_id,
                result=result,
                reservation_id=res_id,
            )

        def _attach_caps(fresh: dict[str, Any] | None) -> None:
            if not isinstance(fresh, dict):
                return
            if fresh.get("singleTurnOnly") is not None:
                result["singleTurnOnly"] = bool(fresh["singleTurnOnly"])
                if fresh["singleTurnOnly"]:
                    result["warning"] = (
                        f"ACP agent '{profile['name']}' does not advertise loadSession; "
                        "this session is single-turn only."
                    )
            if fresh.get("acpCapabilities") is not None:
                result["acpCapabilities"] = fresh["acpCapabilities"]
            if fresh.get("acpAgentInfo") is not None:
                result["acpAgentInfo"] = fresh["acpAgentInfo"]

        if wait:
            waited = await wait_for_turn_completion(self.store, self.name, session_id, turn_id, timeout=timeout)
            result.update(waited)
            _attach_caps(self.store.read_session(self.name, session_id))
            if ephemeral and result.get("status") in TERMINAL_SESSION_STATUSES:
                result["purged"] = self.store.purge_session(self.name, session_id, expected_turn_id=turn_id)
        else:
            # Wait for the bounded `initialize` handshake to publish `singleTurnOnly` using the configured initTimeout.
            probe_deadline = time.monotonic() + (init_timeout + 1.0)
            worker_terminated_early = False
            while time.monotonic() < probe_deadline:
                fresh = self.store.read_session(self.name, session_id)
                if not isinstance(fresh, dict):
                    break
                if fresh.get("activeTurnId") != turn_id:
                    _attach_caps(fresh)
                    if fresh.get("lastTurnId") != turn_id:
                        break
                    worker_terminated_early = True
                    result.update(acp_completion_fields(None, fresh, turn_id))
                    result["status"] = fresh.get("status") or result.get("status")
                    if fresh.get("nativeSessionId"):
                        result["nativeSessionId"] = fresh["nativeSessionId"]
                    if fresh.get("lastExitCode") is not None:
                        result["exitCode"] = fresh["lastExitCode"]
                    if fresh.get("lastError"):
                        result["error"] = fresh["lastError"]
                    if fresh.get("lastAssistantPreview"):
                        result["lastAssistantPreview"] = fresh["lastAssistantPreview"]
                    break
                if fresh.get("singleTurnOnly") is not None:
                    _attach_caps(fresh)
                    break
                await asyncio.sleep(0.05)
            with suppress(Exception):
                self.store.update_receipt(
                    req_id,
                    state="finished" if worker_terminated_early else "running",
                    session_id=session_id,
                    result=result,
                    error=result.get("error") if worker_terminated_early else None,
                    reservation_id=res_id,
                )
        return result

    async def send(
        self,
        session_id: str,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        self._validate_options(provider=provider, model=model, effort=effort, permission_mode=permission_mode)
        session = reconcile_session_liveness(self.store, self.name, session_id)
        if session is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{self.name}'")

        agent_name = str(session.get("acpAgent") or "custom")
        cfg_profile = merged_acp_profiles(self.driver_config).get(agent_name) or {}
        eff_model = model if model is not None else session.get("model")
        eff_policy = self._effective_permission_policy(
            permission_mode,
            session.get("acpPermissionPolicy") or cfg_profile.get("permissionPolicy"),
        )
        req_id = request_id or str(uuid.uuid4())
        pre_seq = int(session.get("lastSeq") or 0)
        pre_gen = int(session.get("logGeneration") or 1)
        fp_payload = {
            "sessionId": session_id,
            "agent": agent_name,
            "model": eff_model,
            "permissionPolicy": eff_policy,
            "message": message,
            "actor": actor,
        }
        # Locked, lookup-only replay check BEFORE resolving the executable or applying the singleTurnOnly
        # guard: retries of finalized sends work even if the adapter binary was moved, and concurrent GC
        # deleting an expired receipt cannot cause a stray `pending` receipt to be created before dispatch.
        if request_id:
            replayed, _ = self.store.lookup_receipt(
                req_id,
                harness=self.name,
                op="send",
                session_id=session_id,
                fingerprint_payload=fp_payload,
            )
            if replayed is not None:
                return replayed

        # Invariant #4: reject follow-up send cleanly when a single-turn-only session has already executed a turn.
        # Promptless `create` (turnCount == 0 and no nativeSessionId yet) must still accept its first `send`.
        if session.get("singleTurnOnly") is True and (
            int(session.get("turnCount") or 0) >= 1 or bool(session.get("nativeSessionId"))
        ):
            raise UnsupportedCapabilityError(
                self.name,
                "multi_turn",
                f"ACP session '{session_id}' (agent '{agent_name}') is single-turn only "
                "because the adapter does not advertise `loadSession`.",
            )

        profile: dict[str, Any]
        try:
            profile = resolve_acp_profile(session.get("acpAgent"), self.driver_config)
        except ConfigUsageError:
            stored_cmd = session.get("acpCommand")
            if not isinstance(stored_cmd, list) or not stored_cmd:
                raise
            binary, searched = _resolve_command_binary(str(stored_cmd[0]))
            if not binary:
                raise HarnessNotInstalledError(
                    f"acp:{agent_name}",
                    f"ACP agent '{agent_name}' binary '{stored_cmd[0]}' could not be found.",
                    searched_paths=searched,
                )
            profile = {
                "name": agent_name,
                "command": list(stored_cmd),
                "binary": binary,
                "args": list(stored_cmd[1:]),
                "permissionPolicy": session.get("acpPermissionPolicy") or "deny",
                "initTimeout": float(session.get("acpInitTimeout") or DEFAULT_ACP_INIT_TIMEOUT),
                "env": {},
            }

        res_id = uuid.uuid4().hex
        replayed, _ = self.store.begin_receipt(
            req_id,
            harness=self.name,
            op="send",
            session_id=session_id,
            reservation_id=res_id,
            fingerprint_payload=fp_payload,
            extra={"preSeq": pre_seq, "preLogGeneration": pre_gen},
        )
        if replayed is not None:
            return replayed

        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        try:
            spawned = spawn_detached_turn(
                self.store,
                harness=self.name,
                session_id=session_id,
                turn_id=turn_id,
                binary=profile["binary"],
                cli_args=list(profile["args"]),
                prompt=message,
                prompt_delivery="stdin",
                cwd=session["cwd"],
                env_overrides=dict(profile.get("env") or {}),
                request_id=req_id,
                reservation_id=res_id,
                native_storage_root=session.get("nativeStorageRoot"),
                native_session_id=session.get("nativeSessionId"),
                transport="acp",
                acp_spec={
                    "agent": profile["name"],
                    "permissionPolicy": eff_policy,
                    "initTimeout": float(profile.get("initTimeout") or DEFAULT_ACP_INIT_TIMEOUT),
                    "model": eff_model,
                },
            )
        except ConfigUsageError as exc:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=session_id,
                result={
                    "harness": self.name,
                    "agent": profile["name"],
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "accepted": False,
                    "status": "failed",
                },
                error=str(exc),
                reservation_id=res_id,
            )
            raise

        spawned["agent"] = profile["name"]
        with suppress(Exception):
            self.store.update_receipt(
                req_id,
                state="running",
                session_id=session_id,
                result=spawned,
                reservation_id=res_id,
            )
        result = dict(spawned)
        if wait:
            waited = await wait_for_turn_completion(self.store, self.name, session_id, turn_id, timeout=timeout)
            result.update(waited)
        return result

    async def interrupt(self, session_id: str, *, turn_id: str | None = None) -> dict[str, Any]:
        """Invariant #5: Signal graceful ACP `session/cancel` first, then kill process tree if still alive."""
        rec = reconcile_session_liveness(self.store, self.name, session_id)
        if rec is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{self.name}'")
        active_turn = rec.get("activeTurnId")
        if turn_id is not None and active_turn != turn_id:
            return {
                "harness": self.name,
                "sessionId": session_id,
                "turnId": active_turn or rec.get("lastTurnId"),
                "requestedTurnId": turn_id,
                "interrupted": False,
                "reason": "turn_mismatch",
                "childKilled": False,
                "runnerKilled": False,
                "status": rec.get("status", "idle"),
            }
        if not active_turn or rec.get("status") not in ACTIVE_SESSION_STATUSES:
            # Session is idle / already terminal: return immediately so a newly started turn can never be killed.
            return {
                "harness": self.name,
                "sessionId": session_id,
                "turnId": active_turn or rec.get("lastTurnId"),
                "interrupted": False,
                "childKilled": False,
                "runnerKilled": False,
                "status": rec.get("status", "idle"),
            }
        cancel_sent = False
        target_turn_id = turn_id or active_turn
        if active_turn and rec.get("status") in ACTIVE_SESSION_STATUSES:
            sentinel = _cancel_sentinel_path(self.store, session_id, str(active_turn))
            with suppress(OSError):
                write_private_temp_file(sentinel, b"cancel\n")
                cancel_sent = True
            runner_pid = rec.get("runnerPid")
            runner_created = rec.get("runnerPidCreated")
            if os.name == "posix" and pid_matches_alive(runner_pid, runner_created):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.kill(int(runner_pid), signal.SIGTERM)
            deadline = time.monotonic() + _INTERRUPT_WAIT_SECS
            while time.monotonic() < deadline:
                fresh = self.store.read_session(self.name, session_id)
                if not isinstance(fresh, dict):
                    break
                cur_active = fresh.get("activeTurnId")
                if cur_active != active_turn:
                    # If a new replacement turn B already took ownership, NEVER kill turn B!
                    if cur_active is not None:
                        return {
                            "harness": self.name,
                            "sessionId": session_id,
                            "turnId": active_turn,
                            "activeTurnId": cur_active,
                            "interrupted": False,
                            "reason": "turn_superseded",
                            "cancelSent": cancel_sent,
                            "childKilled": False,
                            "runnerKilled": False,
                            "status": fresh.get("status", "running"),
                        }
                    r_alive = pid_matches_alive(fresh.get("runnerPid"), fresh.get("runnerPidCreated"))
                    c_alive = pid_matches_alive(fresh.get("childPid"), fresh.get("childPidCreated"))
                    if not r_alive and not c_alive:
                        was_int = fresh.get("status") == "interrupted"
                        return {
                            "harness": self.name,
                            "sessionId": session_id,
                            "turnId": active_turn,
                            "interrupted": was_int,
                            "cancelSent": cancel_sent,
                            "graceful": was_int,
                            "childKilled": False,
                            "runnerKilled": False,
                            "status": fresh.get("status", "interrupted"),
                        }
                await asyncio.sleep(0.05)

        res = interrupt_session_process(self.store, self.name, session_id, turn_id=target_turn_id)
        if res.get("reason") == "turn_mismatch":
            # Worker may have finished committing `interrupted` for our exact `active_turn` right at the grace boundary.
            fresh = self.store.read_session(self.name, session_id)
            if (
                isinstance(fresh, dict)
                and fresh.get("activeTurnId") is None
                and fresh.get("lastTurnId") == active_turn
                and fresh.get("status") == "interrupted"
            ):
                return {
                    "harness": self.name,
                    "sessionId": session_id,
                    "turnId": active_turn,
                    "interrupted": True,
                    "cancelSent": cancel_sent,
                    "graceful": False,
                    "childKilled": False,
                    "runnerKilled": False,
                    "status": "interrupted",
                }
        if cancel_sent:
            res["cancelSent"] = True
            res["graceful"] = False
        return res
