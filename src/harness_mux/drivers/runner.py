"""Detached turn runner (`_driver-run`), dual-PID lifecycle, Windows Job Object / POSIX pgid termination."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

import psutil

from ..config import ConfigUsageError
from ..state import atomic_json, build_hmux_subprocess_argv, private_dir, read_json
from .base import ACTIVE_SESSION_STATUSES, TERMINAL_SESSION_STATUSES
from .store import SessionOverlayStore

MAX_STDOUT_LINE_BYTES = 262_144  # 256 KiB per NDJSON frame
MAX_COLLECTED_TEXT_BYTES = 262_144  # 256 KiB rolling cap for assistant text accumulation
MAX_RAW_PLAIN_BYTES = 8192
_STARTING_RESERVATION_GRACE_SECS = 15.0


def _pid_create_time(pid: int | None) -> float | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError):
        return None


def pid_matches_alive(pid: int | None, expected_created: float | None) -> bool:
    """Verify PID is alive AND matches expected creation timestamp (guards against PID reuse)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        with suppress(psutil.Error):
            if proc.status() == psutil.STATUS_ZOMBIE:
                return False
        if expected_created is not None:
            actual = float(proc.create_time())
            if abs(actual - float(expected_created)) > 2.5:
                return False
        return True
    except (psutil.Error, OSError):
        return False


def _normalize_prompt_bytes(prompt: str) -> bytes:
    """Normalize prompt text to binary UTF-8 with LF line endings."""
    normalized = prompt.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.encode("utf-8")


def write_private_temp_file(path: Path, data: bytes) -> Path:
    """Write a 0600 private temporary file (prompt or runner spec)."""
    private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(path, 0o600)
    return path


def resolve_executable_argv(binary: str, args: list[str]) -> list[str]:
    """Build safe argv for spawning a CLI binary without shell=True or cmd.exe parsing.

    On Windows, resolves npm `.cmd`/`.bat` shims pointing to `node_modules/.../*.js`
    directly to `[node.exe, script.js, *args]`. Refuses unresolved `.cmd`/`.bat`
    wrappers rather than handing untrusted arguments to `cmd.exe /d /c`.
    For Python `.py` scripts, runs `[sys.executable, binary, *args]`.
    """
    bpath = Path(binary)
    suffix = bpath.suffix.lower()
    if suffix == ".py":
        return [sys.executable, str(bpath), *args]
    if os.name == "nt" and suffix in {".cmd", ".bat"}:
        # Resolve standard npm / Node shim -> [node, <js>, *args]
        try:
            text = bpath.read_text(encoding="utf-8", errors="ignore")[:8192]
            match = re.search(
                r'["\']?%(?:~)?dp0%\\([^"\'\r\n]+?\.(?:js|cjs|mjs))["\']?',
                text,
                re.IGNORECASE,
            )
            if match:
                script = (bpath.parent / match.group(1)).resolve()
                node_candidates = [bpath.parent / "node.exe"]
                which_node = shutil.which("node")
                if which_node:
                    node_candidates.append(Path(which_node))
                for node_exe in node_candidates:
                    if script.is_file() and node_exe.is_file():
                        return [str(node_exe), str(script), *args]
        except OSError:
            pass
        raise ConfigUsageError(
            f"Refusing to execute unresolved Windows batch wrapper '{bpath}' via cmd.exe "
            "(shell metacharacter injection risk). Configure the underlying .exe or Node script "
            "directly via HMUX_*_BINARY or `hmux config set --driver-binary <harness>=<path>`."
        )
    if os.name == "nt" and suffix == ".ps1":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
        return [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(bpath), *args]
    return [str(bpath), *args]


# ---------------------------------------------------------------------------
# Windows Job Object (best-effort KILL_ON_JOB_CLOSE for child process tree)
# ---------------------------------------------------------------------------

class _WindowsJobHandle:
    """Wraps a Win32 Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32
            ]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [(f, ctypes.c_uint64) for f in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class _BASIC_LIMIT_INFO(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _EXTENDED_LIMIT_INFO(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT_INFO),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
            JobObjectExtendedLimitInformation = 9
            info = _EXTENDED_LIMIT_INFO()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
            )
            if ok:
                self._handle = int(handle)
            else:
                kernel32.CloseHandle(handle)
        except Exception:
            self._handle = None

    def assign(self, pid: int) -> bool:
        if os.name != "nt" or not self._handle:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            PROCESS_SET_QUOTA = 0x0100
            PROCESS_TERMINATE = 0x0001
            proc_handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, int(pid))
            if not proc_handle:
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), proc_handle))
            finally:
                kernel32.CloseHandle(proc_handle)
        except Exception:
            return False

    def close(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None


def _terminate_pid_tree(pid: int | None, expected_created: float | None, *, pgid: int | None = None) -> bool:
    """Safely terminate a verified PID (and its process group / children) without hitting reused PIDs."""
    if not pid_matches_alive(pid, expected_created):
        return False
    assert pid is not None
    if os.name == "posix":
        # Prefer verified POSIX process group kill when child started in its own session.
        if isinstance(pgid, int) and pgid > 0:
            try:
                if os.getpgid(pid) == pgid:
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and pid_matches_alive(pid, expected_created):
            time.sleep(0.05)
        if pid_matches_alive(pid, expected_created):
            if isinstance(pgid, int) and pgid > 0:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    if os.getpgid(pid) == pgid:
                        os.killpg(pgid, signal.SIGKILL)
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        return True

    # Windows: kill tree via psutil children + taskkill /T /F fallback
    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for ch in children:
            with suppress(psutil.Error):
                ch.terminate()
        with suppress(psutil.Error):
            proc.terminate()
        gone, alive = psutil.wait_procs([*children, proc], timeout=2.0)
        for p in alive:
            with suppress(psutil.Error):
                p.kill()
    except psutil.Error:
        pass
    if pid_matches_alive(pid, expected_created):
        with suppress(Exception):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    return True


def reconcile_session_liveness(store: SessionOverlayStore, harness: str, session_id: str) -> dict[str, Any] | None:
    """Check if a supposedly active session's runner/child died unexpectedly and reconcile cleanly."""
    rec = store.read_session(harness, session_id)
    if rec is None:
        return None
    if rec.get("status") not in ACTIVE_SESSION_STATUSES:
        return rec
    runner_alive = pid_matches_alive(rec.get("runnerPid"), rec.get("runnerPidCreated"))
    child_alive = pid_matches_alive(rec.get("childPid"), rec.get("childPidCreated"))
    if runner_alive or child_alive:
        return rec

    # Give a brief grace window for 'starting' before the detached runner writes its PID.
    if rec.get("status") == "starting" and rec.get("runnerPid") is None:
        if time.time() - float(rec.get("updatedAt") or 0.0) < 5.0:
            return rec

    # Both runner and child are dead while status was still active -> reconcile to delivery_unknown / failed!
    with store.lock_session(harness, session_id):
        fresh = store.read_session(harness, session_id)
        if fresh is None or fresh.get("status") not in ACTIVE_SESSION_STATUSES:
            return fresh
        if pid_matches_alive(fresh.get("runnerPid"), fresh.get("runnerPidCreated")) or pid_matches_alive(
            fresh.get("childPid"), fresh.get("childPidCreated")
        ):
            return fresh
        new_status = "failed" if fresh.get("runnerPid") is not None else "delivery_unknown"
        reason = "Runner process exited unexpectedly before recording turn completion"
        active_tid = fresh.get("activeTurnId")
        active_req_id = fresh.get("activeRequestId")
        updated = store.update_session(
            harness,
            session_id,
            {
                "status": new_status,
                "activeTurnId": None,
                "activeRequestId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastError": reason,
            },
            _locked=True,
        )
    if active_req_id:
        store.update_receipt(
            str(active_req_id),
            state="delivery_unknown" if new_status == "delivery_unknown" else "finished",
            session_id=session_id,
            result={
                "harness": harness,
                "sessionId": session_id,
                "turnId": active_tid,
                "status": new_status,
                "accepted": True,
            },
            error=reason,
        )
    store.append_event(
        harness,
        session_id,
        {
            "kind": "turn_failed" if new_status == "failed" else "delivery_unknown",
            "severity": "error",
            "turnId": active_tid,
            "status": new_status,
            "summary": reason,
        },
    )
    return updated


def interrupt_session_process(
    store: SessionOverlayStore,
    harness: str,
    session_id: str,
    *,
    turn_id: str | None = None,
) -> dict[str, Any]:
    """Interrupt a running non-Codex driver session with optional turn ownership validation."""
    rec = reconcile_session_liveness(store, harness, session_id)
    if rec is None:
        raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")

    with store.lock_session(harness, session_id):
        fresh = store.read_session(harness, session_id)
        if fresh is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")
        active_turn = fresh.get("activeTurnId")
        if turn_id is not None and active_turn != turn_id:
            return {
                "harness": harness,
                "sessionId": session_id,
                "turnId": active_turn or fresh.get("lastTurnId"),
                "requestedTurnId": turn_id,
                "interrupted": False,
                "reason": "turn_mismatch",
                "childKilled": False,
                "runnerKilled": False,
                "status": fresh.get("status", "idle"),
            }
        child_killed = _terminate_pid_tree(
            fresh.get("childPid"), fresh.get("childPidCreated"), pgid=fresh.get("childPgid")
        )
        runner_killed = _terminate_pid_tree(fresh.get("runnerPid"), fresh.get("runnerPidCreated"))
        was_active = fresh.get("status") in ACTIVE_SESSION_STATUSES or child_killed or runner_killed
        eff_turn_id = active_turn or fresh.get("lastTurnId")
        active_req_id = fresh.get("activeRequestId")
        updated = store.update_session(
            harness,
            session_id,
            {
                "status": "interrupted" if was_active else fresh.get("status", "idle"),
                "activeTurnId": None,
                "activeRequestId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
            },
            _locked=True,
        )
    if was_active:
        if active_req_id:
            store.update_receipt(
                str(active_req_id),
                state="interrupted",
                session_id=session_id,
                result={
                    "harness": harness,
                    "sessionId": session_id,
                    "turnId": eff_turn_id,
                    "status": "interrupted",
                    "accepted": True,
                },
                error="Session interrupted by user",
            )
        store.append_event(
            harness,
            session_id,
            {
                "kind": "turn_interrupted",
                "severity": "warning",
                "turnId": eff_turn_id,
                "status": "interrupted",
                "summary": "Session interrupted by user",
            },
        )
    return {
        "harness": harness,
        "sessionId": session_id,
        "turnId": eff_turn_id,
        "interrupted": bool(was_active),
        "childKilled": child_killed,
        "runnerKilled": runner_killed,
        "status": updated["status"],
    }


def spawn_detached_turn(
    store: SessionOverlayStore,
    *,
    harness: str,
    session_id: str,
    turn_id: str,
    binary: str,
    cli_args: list[str],
    prompt: str,
    prompt_delivery: str,  # "stdin" | "argv"
    cwd: str,
    env_overrides: dict[str, str] | None = None,
    request_id: str | None = None,
    native_storage_root: str | None = None,
    native_session_id: str | None = None,
    lock_native_session_id: str | None = None,
    prompt_flag: str | None = None,
) -> dict[str, Any]:
    """Validate binary, reserve turn ownership under lock, and launch detached `_driver-run`."""
    # Pre-validate executable resolution before mutating session state (blocks cmd.exe batch fallbacks upfront).
    resolve_executable_argv(binary, list(cli_args))

    sdir = private_dir(store.session_dir(harness, session_id))
    prompt_path = sdir / f".prompt-{turn_id}.tmp"
    spec_path = sdir / f".run-{turn_id}.json"

    write_private_temp_file(prompt_path, _normalize_prompt_bytes(prompt))
    spec = {
        "stateDir": str(store.state_dir),
        "harness": harness,
        "sessionId": session_id,
        "turnId": turn_id,
        "requestId": request_id,
        "binary": binary,
        "cliArgs": list(cli_args),
        "promptPath": str(prompt_path),
        "promptDelivery": prompt_delivery,
        "promptFlag": prompt_flag,
        "cwd": cwd,
        "envOverrides": dict(env_overrides or {}),
        "nativeStorageRoot": native_storage_root,
        "nativeSessionId": native_session_id,
        "lockNativeSessionId": lock_native_session_id or native_session_id,
    }
    write_private_temp_file(spec_path, json.dumps(spec, ensure_ascii=True).encode("utf-8"))

    # Reserve exclusive turn ownership under lock BEFORE spawn (blocks concurrent dispatch even during `starting`).
    with store.lock_session(harness, session_id):
        current = store.read_session(harness, session_id)
        if current is None:
            with suppress(OSError):
                prompt_path.unlink(missing_ok=True)
                spec_path.unlink(missing_ok=True)
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")
        if current.get("status") in ACTIVE_SESSION_STATUSES:
            runner_alive = pid_matches_alive(current.get("runnerPid"), current.get("runnerPidCreated"))
            child_alive = pid_matches_alive(current.get("childPid"), current.get("childPidCreated"))
            starting_reserved = (
                current.get("status") == "starting"
                and current.get("runnerPid") is None
                and (time.time() - float(current.get("updatedAt") or 0.0)) < _STARTING_RESERVATION_GRACE_SECS
            )
            if runner_alive or child_alive or starting_reserved:
                with suppress(OSError):
                    prompt_path.unlink(missing_ok=True)
                    spec_path.unlink(missing_ok=True)
                raise ConfigUsageError(
                    f"Session '{session_id}' ({harness}) already has an active turn ({current.get('activeTurnId')}); "
                    "wait for completion or interrupt before sending another turn"
                )
        store.update_session(
            harness,
            session_id,
            {
                "status": "starting",
                "activeTurnId": turn_id,
                "activeRequestId": request_id,
                "lastTurnId": turn_id,
                "turnCount": int(current.get("turnCount") or 0) + 1,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastError": None,
                "lastAssistantPreview": None,
                "schemaFallback": False,
            },
            _locked=True,
        )

    spawn_cmd = build_hmux_subprocess_argv(["_driver-run", str(spec_path)])
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # On Windows, never combine DETACHED_PROCESS with CREATE_NO_WINDOW (MSDN prohibits mixing them
        # and DETACHED_PROCESS causes child console binaries to allocate visible popup windows).
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(spawn_cmd, **popen_kwargs)
    except Exception as exc:
        with suppress(OSError):
            prompt_path.unlink(missing_ok=True)
            spec_path.unlink(missing_ok=True)
        still_owned = False
        with store.lock_session(harness, session_id):
            fresh = store.read_session(harness, session_id)
            if isinstance(fresh, dict) and fresh.get("activeTurnId") == turn_id:
                still_owned = True
                store.update_session(
                    harness,
                    session_id,
                    {
                        "status": "failed",
                        "activeTurnId": None,
                        "activeRequestId": None,
                        "lastError": f"Failed to launch detached worker: {exc}",
                    },
                    _locked=True,
                )
        if request_id and still_owned:
            store.update_receipt(
                request_id,
                state="finished",
                session_id=session_id,
                result={
                    "harness": harness,
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "accepted": False,
                    "status": "failed",
                },
                error=f"Failed to launch detached worker: {exc}",
            )
        raise

    created = _pid_create_time(proc.pid)
    # Only record runnerPid if this turn is still active (a fast worker may already have reached a terminal state).
    with store.lock_session(harness, session_id):
        fresh = store.read_session(harness, session_id)
        if (
            isinstance(fresh, dict)
            and fresh.get("activeTurnId") == turn_id
            and fresh.get("status") in ACTIVE_SESSION_STATUSES
            and fresh.get("runnerPid") is None
        ):
            store.update_session(
                harness,
                session_id,
                {
                    "runnerPid": proc.pid,
                    "runnerPidCreated": created,
                },
                _locked=True,
            )
    return {
        "harness": harness,
        "sessionId": session_id,
        "turnId": turn_id,
        "runnerPid": proc.pid,
        "accepted": True,
        "status": "starting",
    }


_GENERIC_ID_KEYS = ("conversation_id", "conversationId", "session_id", "sessionId")
_EXCLUDED_ID_SUBKEYS = frozenset({
    "tool", "tool_call", "tool_use", "tool_result", "arguments", "args",
    "input", "params", "parameters", "function", "user", "system",
})
_GENERIC_TEXT_KEYS = ("response", "result", "text", "text_delta", "delta", "output")
_EXCLUDED_ROLES = frozenset({"user", "user_input", "system", "tool", "tool_call", "tool_result", "function"})
_SAFE_FALLBACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{3,127}$")


def _extract_generic_json_fallback(raw_line: str) -> tuple[str | None, str | None, bool]:
    """Shallow (depth <= 2) schema-drift fallback for unrecognized JSON frames.

    - Propagates user/system/tool frame exclusions down child dicts so nested objects never bypass filters.
    - Extracts candidate session IDs only from non-excluded top-level or 1-level envelope dicts with valid ID shape.
    """
    try:
        obj = json.loads(raw_line)
    except json.JSONDecodeError:
        return (None, None, False)
    if not isinstance(obj, dict):
        return (None, None, True)

    found_id: str | None = None
    found_text: str | None = None

    def _scan(mapping: dict[str, Any], depth: int, *, allow_id: bool, excluded: bool) -> None:
        nonlocal found_id, found_text
        role_raw = mapping.get("role") or mapping.get("step_type") or mapping.get("sender")
        role = role_raw.lower() if isinstance(role_raw, str) else ""
        type_raw = mapping.get("type") or mapping.get("event")
        ftype = type_raw.lower() if isinstance(type_raw, str) else ""
        is_excluded = excluded or role in _EXCLUDED_ROLES or ftype in {"tool_use", "tool_result", "tool_call", "user", "system"}

        if allow_id and not is_excluded and found_id is None:
            for k in _GENERIC_ID_KEYS:
                val = mapping.get(k)
                if isinstance(val, str):
                    cand = val.strip()
                    if _SAFE_FALLBACK_ID_RE.match(cand):
                        found_id = cand
                        break
        if found_text is None and not is_excluded:
            for k in _GENERIC_TEXT_KEYS:
                val = mapping.get(k)
                if isinstance(val, str) and val.strip():
                    found_text = val
                    break
        if depth < 2 and not is_excluded and ((allow_id and found_id is None) or found_text is None):
            for k, v in mapping.items():
                if isinstance(v, dict):
                    k_low = str(k).lower()
                    child_allow_id = allow_id and depth == 0 and (k_low not in _EXCLUDED_ID_SUBKEYS)
                    child_excluded = is_excluded or (k_low in _EXCLUDED_ID_SUBKEYS)
                    _scan(v, depth + 1, allow_id=child_allow_id, excluded=child_excluded)

    _scan(obj, 0, allow_id=True, excluded=False)
    return (found_id, found_text, True)


def _readline_bounded(stream, max_bytes: int = MAX_STDOUT_LINE_BYTES) -> bytes:
    """Read one newline-terminated line capped at `max_bytes`, discarding excess bytes until LF."""
    chunk = stream.readline(max_bytes + 1)
    if not chunk:
        return b""
    if len(chunk) > max_bytes and not chunk.endswith(b"\n"):
        # Discard the remainder of the oversized line without buffering it in memory.
        while True:
            extra = stream.readline(65536)
            if not extra or extra.endswith(b"\n"):
                break
        return chunk[:max_bytes] + b"\n"
    return chunk


def _append_bounded(chunks: list[str], text: str, current_bytes: int, limit_bytes: int) -> int:
    if not text:
        return current_bytes
    encoded_len = len(text.encode("utf-8", errors="ignore"))
    chunks.append(text)
    current_bytes += encoded_len
    while current_bytes > limit_bytes and len(chunks) > 1:
        dropped = chunks.pop(0)
        current_bytes -= len(dropped.encode("utf-8", errors="ignore"))
    if current_bytes > limit_bytes and chunks:
        # Single huge chunk: keep tail within budget.
        chunks[0] = chunks[0][-(limit_bytes // 2):]
        current_bytes = len(chunks[0].encode("utf-8", errors="ignore"))
    return current_bytes


def _parse_frame_for_harness(harness: str, raw_line: str) -> dict[str, Any] | None:
    """Delegate frame parsing to the matching driver's static parser with per-frame resilience."""
    from .registry import parse_harness_frame

    try:
        return parse_harness_frame(harness, raw_line)
    except Exception:
        return None


def _update_session_if_turn_owned(
    store: SessionOverlayStore,
    harness: str,
    session_id: str,
    turn_id: str,
    patch: dict[str, Any],
    *,
    allow_if_last_turn: bool = False,
) -> dict[str, Any] | None:
    """Atomically update session metadata ONLY if `turn_id` still owns this session."""
    with store.lock_session(harness, session_id):
        cur = store.read_session(harness, session_id)
        if not isinstance(cur, dict):
            return None
        active_turn = cur.get("activeTurnId")
        last_turn = cur.get("lastTurnId")
        owned = (active_turn == turn_id) or (allow_if_last_turn and active_turn is None and last_turn == turn_id)
        if not owned:
            return None
        return store.update_session(harness, session_id, patch, _locked=True)


def run_driver_worker(spec_path: Path) -> dict[str, Any]:
    """Entrypoint for detached `hmux _driver-run <spec_path>`.

    Reads and IMMEDIATELY unlinks the 0600 prompt file, holds the exclusive native
    session lock, concurrently feeds stdin / drains stdout & stderr with memory caps,
    and updates session.json + monotonic 3-state receipt with strict turn ownership.
    """
    spec = read_json(spec_path)
    with suppress(OSError):
        spec_path.unlink(missing_ok=True)
    if not isinstance(spec, dict):
        return {"ok": False, "error": "Invalid runner spec"}

    store = SessionOverlayStore(Path(spec["stateDir"]))
    harness = spec["harness"]
    session_id = spec["sessionId"]
    turn_id = spec["turnId"]
    request_id = spec.get("requestId")
    prompt_path = Path(spec["promptPath"])

    # 1. Read prompt bytes and IMMEDIATELY unlink the 0600 temp file.
    prompt_bytes = b""
    try:
        prompt_bytes = prompt_path.read_bytes()
    finally:
        with suppress(OSError):
            prompt_path.unlink(missing_ok=True)

    my_pid = os.getpid()
    my_created = _pid_create_time(my_pid)
    owned_rec = _update_session_if_turn_owned(
        store,
        harness,
        session_id,
        turn_id,
        {
            "status": "running",
            "activeTurnId": turn_id,
            "runnerPid": my_pid,
            "runnerPidCreated": my_created,
        },
    )
    if owned_rec is None:
        # Turn was already interrupted or superseded before this worker even started; ensure receipt converges cleanly.
        if request_id:
            store.update_receipt(
                request_id,
                state="interrupted",
                session_id=session_id,
                result={
                    "harness": harness,
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "status": "interrupted",
                    "accepted": True,
                },
                error="Turn interrupted or superseded before worker started",
            )
        return {
            "ok": False,
            "harness": harness,
            "sessionId": session_id,
            "turnId": turn_id,
            "status": "superseded",
        }

    store.append_event(
        harness,
        session_id,
        {
            "kind": "turn_started",
            "severity": "info",
            "turnId": turn_id,
            "summary": f"Started {harness} turn {turn_id}",
        },
    )

    native_sid = spec.get("lockNativeSessionId") or spec.get("nativeSessionId") or session_id
    native_root = spec.get("nativeStorageRoot")
    cli_args = list(spec.get("cliArgs") or [])
    prompt_delivery = spec.get("promptDelivery") or "stdin"
    if prompt_delivery == "argv":
        flag = spec.get("promptFlag")
        text = prompt_bytes.decode("utf-8", errors="replace")
        if flag:
            cli_args.extend([flag, text])
        else:
            cli_args.append(text)

    env = {**os.environ, **(spec.get("envOverrides") or {})}
    cwd = spec.get("cwd") or str(Path.cwd())

    job = _WindowsJobHandle()
    child: subprocess.Popen[bytes] | None = None
    child_created: float | None = None
    child_pgid: int | None = None
    final_status = "failed"
    final_error: str | None = None
    last_text_chunks: list[str] = []
    last_text_bytes = 0
    fallback_json_texts: list[str] = []
    fallback_json_bytes = 0
    raw_plain_lines: list[str] = []
    raw_plain_bytes = 0
    final_result_text: str | None = None
    initial_sess = store.read_session(harness, session_id) or {}
    discovered_native_id: str | None = spec.get("nativeSessionId") or initial_sess.get("nativeSessionId")
    native_id_from_fallback = initial_sess.get("nativeSessionIdSource") == "fallback"
    exit_code: int | None = None
    saw_terminal_frame = False

    def _finish_receipt(state: str, err: str | None = None) -> None:
        if not request_id:
            return
        store.update_receipt(
            request_id,
            state=state,
            session_id=session_id,
            result={
                "harness": harness,
                "sessionId": session_id,
                "nativeSessionId": discovered_native_id,
                "turnId": turn_id,
                "status": final_status,
                "accepted": True,
            },
            error=err,
        )

    def _record_native_id(candidate: str, *, from_fallback: bool) -> None:
        nonlocal discovered_native_id, native_id_from_fallback
        if not candidate:
            return
        # Native parser header always supersedes an earlier fallback guess; fallback never overwrites confirmed IDs.
        if discovered_native_id and (from_fallback or not native_id_from_fallback):
            return
        with store.lock_session(harness, session_id):
            cur = store.read_session(harness, session_id)
            if not isinstance(cur, dict) or cur.get("activeTurnId") != turn_id:
                return
            existing_id = cur.get("nativeSessionId")
            existing_src = cur.get("nativeSessionIdSource") or ("native" if existing_id else None)
            if existing_id and (from_fallback or existing_src == "native"):
                discovered_native_id = str(existing_id)
                native_id_from_fallback = existing_src == "fallback"
                return
            discovered_native_id = candidate
            native_id_from_fallback = from_fallback
            store.update_session(
                harness,
                session_id,
                {
                    "nativeSessionId": discovered_native_id,
                    "nativeSessionIdSource": "fallback" if from_fallback else "native",
                },
                _locked=True,
            )

    try:
        argv = resolve_executable_argv(spec["binary"], cli_args)
        with store.lock_native_session(harness, native_root, native_sid, timeout=0.0):
            if os.name == "nt":
                # Ensure Python-based CLI drivers/scripts decode our binary UTF-8 LF stdin as UTF-8
                # even on legacy ANSI codepage Windows hosts (e.g. cp1252).
                env.setdefault("PYTHONUTF8", "1")
                env.setdefault("PYTHONIOENCODING", "utf-8")
            popen_kwargs: dict[str, Any] = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.PIPE if prompt_delivery == "stdin" else subprocess.DEVNULL,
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
                # Interrupted during the narrow Popen -> childPid handoff window: terminate child immediately.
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
                store.update_receipt(
                    request_id,
                    state="running",
                    session_id=session_id,
                    result={
                        "harness": harness,
                        "sessionId": session_id,
                        "turnId": turn_id,
                        "runnerPid": my_pid,
                        "childPid": child.pid,
                        "accepted": True,
                        "status": "running",
                    },
                )

            # Write binary UTF-8 LF prompt to stdin concurrently so large inputs can never deadlock stdout/stderr.
            stdin_thread: threading.Thread | None = None
            if prompt_delivery == "stdin" and child.stdin is not None:
                def _feed_stdin() -> None:
                    assert child is not None and child.stdin is not None
                    try:
                        if prompt_bytes:
                            child.stdin.write(prompt_bytes)
                            child.stdin.flush()
                    except (BrokenPipeError, OSError):
                        pass
                    finally:
                        with suppress(OSError):
                            child.stdin.close()

                stdin_thread = threading.Thread(target=_feed_stdin, name="hmux-drv-stdin", daemon=True)
                stdin_thread.start()

            # Drain stderr concurrently to isolated stderr.log so pipes never deadlock.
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

            stderr_thread = threading.Thread(target=_drain_stderr, name="hmux-drv-stderr", daemon=True)
            stderr_thread.start()

            assert child.stdout is not None
            while True:
                raw_bytes = _readline_bounded(child.stdout, MAX_STDOUT_LINE_BYTES)
                if not raw_bytes:
                    break
                line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line.strip():
                    continue
                parsed = _parse_frame_for_harness(harness, line)
                if not parsed:
                    fb_id, fb_text, is_json = _extract_generic_json_fallback(line)
                    if fb_id:
                        _record_native_id(fb_id, from_fallback=True)
                    if fb_text:
                        fallback_json_bytes = _append_bounded(
                            fallback_json_texts, fb_text, fallback_json_bytes, MAX_COLLECTED_TEXT_BYTES
                        )
                    elif not is_json and raw_plain_bytes < MAX_RAW_PLAIN_BYTES:
                        remaining = MAX_RAW_PLAIN_BYTES - raw_plain_bytes
                        clipped = line[:remaining]
                        raw_plain_lines.append(clipped)
                        raw_plain_bytes += len(clipped.encode("utf-8", errors="ignore"))
                    continue
                if parsed.get("nativeSessionId"):
                    _record_native_id(str(parsed["nativeSessionId"]), from_fallback=False)
                kind = parsed.get("kind")
                text = parsed.get("text")
                if kind in {"assistant_delta", "assistant_message", "tool_event", "system_event"}:
                    if text and kind in {"assistant_delta", "assistant_message"}:
                        last_text_bytes = _append_bounded(
                            last_text_chunks, str(text), last_text_bytes, MAX_COLLECTED_TEXT_BYTES
                        )
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": kind,
                            "severity": parsed.get("severity", "info"),
                            "turnId": turn_id,
                            "text": str(text)[:MAX_STDOUT_LINE_BYTES] if text is not None else None,
                            "summary": parsed.get("summary") or (str(text)[:200] if text else kind),
                            **({"payload": parsed["payload"]} if "payload" in parsed else {}),
                        },
                    )
                elif kind in {"turn_completed", "turn_failed", "permission_denied", "waitingForInput"}:
                    saw_terminal_frame = True
                    if text:
                        final_result_text = str(text)[-MAX_COLLECTED_TEXT_BYTES:]
                    if kind == "turn_completed":
                        final_status = "completed"
                    elif kind == "permission_denied":
                        final_status = "permission_denied"
                        final_error = parsed.get("error") or parsed.get("summary")
                    elif kind == "waitingForInput":
                        final_status = "waitingForInput"
                        final_error = parsed.get("error") or parsed.get("summary")
                    else:
                        final_status = "failed"
                        final_error = parsed.get("error") or parsed.get("summary")

            exit_code = child.wait()
            if stdin_thread is not None:
                stdin_thread.join(timeout=2.0)
            stderr_thread.join(timeout=2.0)

            if not saw_terminal_frame:
                if exit_code == 0:
                    final_status = "completed"
                elif exit_code in (-signal.SIGTERM, -signal.SIGKILL, 130, 143):
                    final_status = "interrupted"
                else:
                    final_status = "failed"
                    final_error = f"{harness} exited with code {exit_code}"
            elif final_status == "completed" and exit_code != 0:
                final_status = "failed"
                final_error = f"{harness} exited with non-zero code {exit_code}"

    except TimeoutError:
        final_status = "failed"
        final_error = (
            f"Native session lock busy for {harness} ({native_sid}); "
            "another turn or interactive process is already accessing this session"
        )
    except Exception as error:
        final_status = "failed"
        final_error = str(error)
    finally:
        if child is not None and child.poll() is None:
            _terminate_pid_tree(child.pid, child_created, pgid=child_pgid)
        job.close()

    schema_fallback = False
    preview_text = (final_result_text or "\n".join(ch for ch in last_text_chunks if ch)).strip()
    if not preview_text and fallback_json_texts:
        preview_text = "\n".join(ch for ch in fallback_json_texts if ch).strip()
        schema_fallback = bool(preview_text)
    if not preview_text and raw_plain_lines:
        preview_text = "\n".join(raw_plain_lines).strip()
        schema_fallback = bool(preview_text)
    if len(preview_text) > MAX_COLLECTED_TEXT_BYTES:
        preview_text = preview_text[-MAX_COLLECTED_TEXT_BYTES:]
    preview = preview_text[-2000:] if preview_text else None

    # Commit terminal session metadata atomically ONLY if this turn still owns the session.
    committed_terminal = False
    with store.lock_session(harness, session_id):
        cur = store.read_session(harness, session_id) or {}
        if cur.get("status") == "interrupted" and cur.get("lastTurnId") == turn_id:
            final_status = "interrupted"
        owns_session = (cur.get("activeTurnId") == turn_id) or (
            cur.get("activeTurnId") is None and cur.get("lastTurnId") == turn_id
        )
        if owns_session:
            final_native_id = cur.get("nativeSessionId") if (native_id_from_fallback and cur.get("nativeSessionId")) else (
                discovered_native_id or cur.get("nativeSessionId")
            )
            discovered_native_id = final_native_id
            store.update_session(
                harness,
                session_id,
                {
                    "status": final_status,
                    "nativeSessionId": final_native_id,
                    **({"nativeSessionIdSource": cur.get("nativeSessionIdSource") or ("fallback" if native_id_from_fallback else "native")} if final_native_id else {}),
                    "activeTurnId": None,
                    "activeRequestId": None,
                    "runnerPid": None,
                    "runnerPidCreated": None,
                    "childPid": None,
                    "childPidCreated": None,
                    "childPgid": None,
                    "lastExitCode": exit_code,
                    "lastError": final_error,
                    "lastAssistantPreview": preview,
                    "schemaFallback": bool(schema_fallback),
                },
                _locked=True,
            )
            committed_terminal = True

    if committed_terminal and final_status != "interrupted":
        sev = (
            "info"
            if final_status == "completed"
            else ("warning" if final_status in {"waitingForInput", "permission_denied"} else "error")
        )
        ev_kind = {
            "completed": "turn_completed",
            "failed": "turn_failed",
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
                **({"schemaFallback": True} if schema_fallback else {}),
            },
        )

    receipt_state = "interrupted" if final_status == "interrupted" else "finished"
    _finish_receipt(receipt_state, final_error)
    return {
        "ok": final_status == "completed",
        "harness": harness,
        "sessionId": session_id,
        "turnId": turn_id,
        "status": final_status,
        "exitCode": exit_code,
    }


async def wait_for_turn_completion(
    store: SessionOverlayStore,
    harness: str,
    session_id: str,
    turn_id: str,
    *,
    timeout: float = 3600.0,
    poll_interval: float = 0.15,
) -> dict[str, Any]:
    """Wait locally for a specific detached driver turn and return that exact turn's persisted result."""
    terminal_kinds = {
        "turn_completed",
        "turn_failed",
        "turn_interrupted",
        "permission_denied",
        "waiting_for_input",
        "delivery_unknown",
    }
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        rec = reconcile_session_liveness(store, harness, session_id)
        if rec is None:
            return {"harness": harness, "sessionId": session_id, "turnId": turn_id, "status": "failed"}
        if rec.get("activeTurnId") != turn_id:
            events, _, _ = store.read_events(harness, session_id)
            turn_events = [e for e in events if e.get("turnId") == turn_id]
            term_ev = next((e for e in reversed(turn_events) if e.get("kind") in terminal_kinds), None)
            if term_ev is not None:
                ev_text = term_ev.get("text")
                preview = str(ev_text)[-2000:] if ev_text else (
                    rec.get("lastAssistantPreview") if rec.get("lastTurnId") == turn_id else None
                )
                return {
                    "harness": harness,
                    "sessionId": session_id,
                    "nativeSessionId": rec.get("nativeSessionId"),
                    "turnId": turn_id,
                    "status": term_ev.get("status") or ("completed" if term_ev.get("kind") == "turn_completed" else "failed"),
                    "exitCode": term_ev.get("exitCode") if "exitCode" in term_ev else (rec.get("lastExitCode") if rec.get("lastTurnId") == turn_id else None),
                    "error": term_ev.get("error"),
                    "lastAssistantPreview": preview,
                    "events": turn_events[-20:],
                }
            if rec.get("status") in TERMINAL_SESSION_STATUSES and rec.get("lastTurnId") == turn_id:
                return {
                    "harness": harness,
                    "sessionId": session_id,
                    "nativeSessionId": rec.get("nativeSessionId"),
                    "turnId": turn_id,
                    "status": rec["status"],
                    "exitCode": rec.get("lastExitCode"),
                    "error": rec.get("lastError"),
                    "lastAssistantPreview": rec.get("lastAssistantPreview"),
                    "events": turn_events[-20:],
                }
        if deadline is not None and time.monotonic() >= deadline:
            return {
                "harness": harness,
                "sessionId": session_id,
                "turnId": turn_id,
                "status": "timeout",
            }
        step = poll_interval if deadline is None else min(poll_interval, max(0.02, deadline - time.monotonic()))
        await asyncio.sleep(step)
