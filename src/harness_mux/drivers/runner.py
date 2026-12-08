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
from ..state import atomic_json, private_dir, read_json
from .base import ACTIVE_SESSION_STATUSES, TERMINAL_SESSION_STATUSES
from .store import SessionOverlayStore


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
    """Build safe argv for spawning a CLI binary without shell=True.

    On Windows, resolves npm `.cmd` shims pointing to `node_modules/.../*.js`
    directly to `[node.exe, script.js, *args]` so `cmd.exe` never parses argv.
    For Python `.py` mock scripts, runs `[sys.executable, binary, *args]`.
    """
    bpath = Path(binary)
    suffix = bpath.suffix.lower()
    if suffix == ".py":
        return [sys.executable, str(bpath), *args]
    if os.name == "nt" and suffix in {".cmd", ".bat"}:
        # Try resolving standard npm shim -> [node, <js>, *args]
        try:
            text = bpath.read_text(encoding="utf-8", errors="ignore")[:4096]
            match = re.search(r'"%dp0%\\([^"]+\.(?:js|cjs|mjs))"', text, re.IGNORECASE)
            if match:
                script = (bpath.parent / match.group(1)).resolve()
                node_exe = shutil.which("node") or str(bpath.parent / "node.exe")
                if script.is_file() and Path(node_exe).is_file():
                    return [str(node_exe), str(script), *args]
        except OSError:
            pass
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/d", "/c", str(bpath), *args]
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
        updated = store.update_session(
            harness,
            session_id,
            {
                "status": new_status,
                "activeTurnId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastError": reason,
            },
            _locked=True,
        )
    store.append_event(
        harness,
        session_id,
        {
            "kind": "turn_failed" if new_status == "failed" else "delivery_unknown",
            "severity": "error",
            "turnId": rec.get("activeTurnId"),
            "status": new_status,
            "summary": reason,
        },
    )
    return updated


def interrupt_session_process(store: SessionOverlayStore, harness: str, session_id: str) -> dict[str, Any]:
    """Interrupt a running non-Codex driver session, uprooting both child tree and runner."""
    rec = reconcile_session_liveness(store, harness, session_id)
    if rec is None:
        raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")
    child_killed = _terminate_pid_tree(rec.get("childPid"), rec.get("childPidCreated"), pgid=rec.get("childPgid"))
    runner_killed = _terminate_pid_tree(rec.get("runnerPid"), rec.get("runnerPidCreated"))
    was_active = rec.get("status") in ACTIVE_SESSION_STATUSES or child_killed or runner_killed
    turn_id = rec.get("activeTurnId") or rec.get("lastTurnId")
    updated = store.update_session(
        harness,
        session_id,
        {
            "status": "interrupted" if was_active else rec.get("status", "idle"),
            "activeTurnId": None,
            "runnerPid": None,
            "runnerPidCreated": None,
            "childPid": None,
            "childPidCreated": None,
            "childPgid": None,
        },
    )
    if was_active:
        store.append_event(
            harness,
            session_id,
            {
                "kind": "turn_interrupted",
                "severity": "warning",
                "turnId": turn_id,
                "status": "interrupted",
                "summary": "Session interrupted by user",
            },
        )
    return {
        "harness": harness,
        "sessionId": session_id,
        "turnId": turn_id,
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
    """Persist 0600 prompt + runner spec and launch detached `_driver-run` process."""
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

    # Mark session starting under lock before spawn; reject concurrent turn on same session!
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
            if runner_alive or child_alive:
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
                "lastTurnId": turn_id,
                "turnCount": int(current.get("turnCount") or 0) + 1,
                "lastError": None,
            },
            _locked=True,
        )

    spawn_cmd = [sys.executable, "-m", "harness_mux.cli", "_driver-run", str(spec_path)]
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

    proc = subprocess.Popen(spawn_cmd, **popen_kwargs)
    created = _pid_create_time(proc.pid)
    store.update_session(
        harness,
        session_id,
        {
            "runnerPid": proc.pid,
            "runnerPidCreated": created,
        },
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
_GENERIC_TEXT_KEYS = ("response", "result", "text", "text_delta", "delta", "output")


def _extract_generic_json_fallback(raw_line: str) -> tuple[str | None, str | None, bool]:
    """Shallow (depth <= 2) schema-drift fallback for unrecognized JSON frames.

    Returns `(native_session_id, fallback_text, is_json)`.
    Never depends on volatile internal event names or tool schemas.
    """
    try:
        obj = json.loads(raw_line)
    except json.JSONDecodeError:
        return (None, None, False)
    if not isinstance(obj, dict):
        return (None, None, True)

    found_id: str | None = None
    found_text: str | None = None

    def _scan(mapping: dict[str, Any], depth: int) -> None:
        nonlocal found_id, found_text
        role = str(mapping.get("role") or mapping.get("step_type") or "").lower()
        is_user_frame = role in {"user", "user_input", "system"}
        if found_id is None:
            for k in _GENERIC_ID_KEYS:
                val = mapping.get(k)
                if isinstance(val, str) and val.strip():
                    found_id = val.strip()
                    break
        if found_text is None and not is_user_frame:
            for k in _GENERIC_TEXT_KEYS:
                val = mapping.get(k)
                if isinstance(val, str) and val.strip():
                    found_text = val
                    break
        if depth < 2 and (found_id is None or found_text is None):
            for v in mapping.values():
                if isinstance(v, dict):
                    _scan(v, depth + 1)

    _scan(obj, 0)
    return (found_id, found_text, True)


def _parse_frame_for_harness(harness: str, raw_line: str) -> dict[str, Any] | None:
    """Delegate frame parsing to the matching driver's static parser."""
    from .registry import parse_harness_frame

    return parse_harness_frame(harness, raw_line)


def run_driver_worker(spec_path: Path) -> dict[str, Any]:
    """Entrypoint for detached `hmux _driver-run <spec_path>`.

    Reads and IMMEDIATELY unlinks the 0600 prompt file, holds the exclusive native
    session lock, streams child stdout NDJSON -> events.jsonl, isolates stderr -> stderr.log,
    and updates session.json + 3-state receipt cleanly.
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
    store.update_session(
        harness,
        session_id,
        {
            "status": "running",
            "activeTurnId": turn_id,
            "runnerPid": my_pid,
            "runnerPidCreated": my_created,
        },
    )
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

    argv = resolve_executable_argv(spec["binary"], cli_args)
    env = {**os.environ, **(spec.get("envOverrides") or {})}
    cwd = spec.get("cwd") or str(Path.cwd())

    job = _WindowsJobHandle()
    child: subprocess.Popen[bytes] | None = None
    final_status = "failed"
    final_error: str | None = None
    last_text_chunks: list[str] = []
    fallback_json_texts: list[str] = []
    raw_plain_lines: list[str] = []
    raw_plain_bytes = 0
    final_result_text: str | None = None
    discovered_native_id: str | None = spec.get("nativeSessionId")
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

    try:
        with store.lock_native_session(harness, native_root, native_sid, timeout=0.0):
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
            child_pgid = None
            if os.name == "posix":
                with suppress(OSError):
                    child_pgid = os.getpgid(child.pid)
            else:
                job.assign(child.pid)

            store.update_session(
                harness,
                session_id,
                {
                    "childPid": child.pid,
                    "childPidCreated": child_created,
                    "childPgid": child_pgid,
                },
            )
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

            # Deliver binary UTF-8 LF prompt to stdin and CLOSE stdin immediately (prevents Windows wrapper hangs).
            if prompt_delivery == "stdin" and child.stdin is not None:
                try:
                    if prompt_bytes:
                        child.stdin.write(prompt_bytes)
                        child.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    with suppress(OSError):
                        child.stdin.close()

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
            for raw_bytes in iter(child.stdout.readline, b""):
                line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line.strip():
                    continue
                parsed = _parse_frame_for_harness(harness, line)
                if not parsed:
                    fb_id, fb_text, is_json = _extract_generic_json_fallback(line)
                    if fb_id and not discovered_native_id:
                        discovered_native_id = fb_id
                        store.update_session(harness, session_id, {"nativeSessionId": discovered_native_id})
                    if fb_text:
                        fallback_json_texts.append(fb_text)
                    elif not is_json and raw_plain_bytes < 8192:
                        raw_plain_lines.append(line)
                        raw_plain_bytes += len(line.encode("utf-8", errors="ignore"))
                    continue
                if parsed.get("nativeSessionId") and not discovered_native_id:
                    discovered_native_id = str(parsed["nativeSessionId"])
                    store.update_session(harness, session_id, {"nativeSessionId": discovered_native_id})
                kind = parsed.get("kind")
                text = parsed.get("text")
                if kind in {"assistant_delta", "assistant_message", "tool_event", "system_event"}:
                    if text and kind in {"assistant_delta", "assistant_message"}:
                        last_text_chunks.append(str(text))
                    store.append_event(
                        harness,
                        session_id,
                        {
                            "kind": kind,
                            "severity": parsed.get("severity", "info"),
                            "turnId": turn_id,
                            "text": text,
                            "summary": parsed.get("summary") or (str(text)[:200] if text else kind),
                            **({"payload": parsed["payload"]} if "payload" in parsed else {}),
                        },
                    )
                elif kind in {"turn_completed", "turn_failed", "permission_denied", "waitingForInput"}:
                    saw_terminal_frame = True
                    if text:
                        final_result_text = str(text)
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
        job.close()

    # Check if we were already marked interrupted by `hmux interrupt`
    cur = store.read_session(harness, session_id) or {}
    if cur.get("status") == "interrupted":
        final_status = "interrupted"

    schema_fallback = False
    preview_text = (final_result_text or "\n".join(ch for ch in last_text_chunks if ch)).strip()
    if not preview_text and fallback_json_texts:
        preview_text = "\n".join(ch for ch in fallback_json_texts if ch).strip()
        schema_fallback = bool(preview_text)
    if not preview_text and raw_plain_lines:
        preview_text = "\n".join(raw_plain_lines).strip()
        schema_fallback = bool(preview_text)
    preview = preview_text[-2000:] if preview_text else None
    store.update_session(
        harness,
        session_id,
        {
            "status": final_status,
            "nativeSessionId": discovered_native_id or cur.get("nativeSessionId"),
            "activeTurnId": None,
            "runnerPid": None,
            "runnerPidCreated": None,
            "childPid": None,
            "childPidCreated": None,
            "childPgid": None,
            "lastExitCode": exit_code,
            "lastError": final_error,
            **({"lastAssistantPreview": preview} if preview else {}),
            **({"schemaFallback": True} if schema_fallback else {}),
        },
    )

    if final_status != "interrupted":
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
    """Wait locally for a specific detached driver turn to reach a terminal status."""
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        rec = reconcile_session_liveness(store, harness, session_id)
        if rec is None:
            return {"harness": harness, "sessionId": session_id, "turnId": turn_id, "status": "failed"}
        if rec.get("activeTurnId") != turn_id and rec.get("status") in TERMINAL_SESSION_STATUSES:
            events, _, _ = store.read_events(harness, session_id)
            turn_events = [e for e in events if e.get("turnId") == turn_id]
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
