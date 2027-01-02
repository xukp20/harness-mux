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
from ..state import FileLock, atomic_json, build_hmux_subprocess_argv, private_dir, read_json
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
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(path, 0o600)
    return path


def _is_windows() -> bool:
    return os.name == "nt"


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
    if _is_windows() and suffix in {".cmd", ".bat"}:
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
    if _is_windows() and suffix == ".ps1":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
        return [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(bpath), *args]
    return [str(bpath), *args]


def is_launchable_binary(path: Path) -> bool:
    """Return True if an auto-discovered binary exists and can be safely launched."""
    try:
        if not path.is_file():
            return False
        if not _is_windows():
            return os.access(path, os.X_OK)
        if path.suffix.lower() in {".cmd", ".bat"}:
            resolve_executable_argv(str(path), [])
        return True
    except (OSError, ConfigUsageError):
        return False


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


def _cleanup_posix_pgid(pgid: int | None, *, grace: float = 0.5) -> bool:
    """Terminate any lingering descendant processes in a worker-owned POSIX process group.

    Safe to call even after the group leader (`child.pid`) has already exited, because
    the process group ID was created via `start_new_session=True` (`pgid == child.pid != our pgid`).
    """
    if os.name != "posix" or not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        if pgid == os.getpgrp():
            return False
    except OSError:
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    deadline = time.monotonic() + max(0.05, grace)
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            return True
        time.sleep(0.05)
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGKILL)
    return True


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


_TERMINAL_EVENT_KINDS = frozenset({
    "turn_completed",
    "turn_failed",
    "turn_interrupted",
    "permission_denied",
    "waiting_for_input",
    "delivery_unknown",
})


_ACP_COMPLETION_KEYS = {
    "stopReason": "lastStopReason",
    "truncated": "lastTruncated",
    "completionWarning": "lastCompletionWarning",
}


def acp_session_patch(completion: dict[str, Any]) -> dict[str, Any]:
    patch = {name: completion.get(key) for key, name in _ACP_COMPLETION_KEYS.items()}
    patch["acpConfigFailure"] = _config_failure(completion)
    return patch


def _config_failure(event: dict) -> dict | None:
    if event.get("failedOption") and event.get("promptSent") is False:
        return {key: event[key] for key in ("applied", "failedOption", "availableValues", "promptSent") if key in event}
    return None


def acp_completion_fields(
    event: dict[str, Any] | None, session: dict[str, Any] | None = None, turn_id: str | None = None
) -> dict[str, Any]:
    """Prefer durable turn data. Empty session fields also occur before a prompt succeeds."""
    if event and (failure := _config_failure(event)):
        return failure
    if event and ("stopReason" in event or "truncated" in event or "completionWarning" in event):
        return {key: event[key] for key in _ACP_COMPLETION_KEYS if key in event}
    if session and turn_id and session.get("lastTurnId") == turn_id and session.get("acpConfigFailure"):
        return session["acpConfigFailure"]
    if session and turn_id and session.get("lastTurnId") == turn_id and (
        session.get("lastStopReason") is not None or session.get("lastCompletionWarning")
    ):
        return {
            key: session[name] for key, name in _ACP_COMPLETION_KEYS.items()
            if name in session and (key != "completionWarning" or session[name])
        }
    return {}


def _find_terminal_event_for_turn(
    store: SessionOverlayStore, harness: str, session_id: str, turn_id: str | None
) -> dict[str, Any] | None:
    if not turn_id:
        return None
    ev_list, _, _ = store.read_events(harness, session_id)
    return next(
        (e for e in reversed(ev_list) if e.get("turnId") == turn_id and e.get("kind") in _TERMINAL_EVENT_KINDS),
        None,
    )


def _status_from_terminal_event(ev: dict[str, Any]) -> str:
    ev_kind = str(ev.get("kind") or "")
    return str(
        ev.get("status")
        or {
            "turn_completed": "completed",
            "turn_failed": "failed",
            "turn_interrupted": "interrupted",
            "permission_denied": "permission_denied",
            "waiting_for_input": "waitingForInput",
            "delivery_unknown": "delivery_unknown",
        }.get(ev_kind, "failed")
    )


def inspect_session_liveness(store: SessionOverlayStore, harness: str, session_id: str) -> dict[str, Any] | None:
    """Strictly read-only liveness check (never mutates session.json, receipts, or events.jsonl).

    If a terminal writer (worker or `interrupt_session_process`) currently holds `session.lock`
    after killing the processes and before finishing its atomic event+status commit, defer
    synthesizing `failed` so `watch` observes the real committed outcome on its next poll.
    If the worker crashed after persisting a durable terminal event for `activeTurnId`, recover
    that event's status in memory rather than reporting a contradictory `failed`.
    """
    rec = store.read_session(harness, session_id)
    if rec is None:
        return None
    if rec.get("status") not in ACTIVE_SESSION_STATUSES:
        return rec
    runner_alive = pid_matches_alive(rec.get("runnerPid"), rec.get("runnerPidCreated"))
    child_alive = pid_matches_alive(rec.get("childPid"), rec.get("childPidCreated"))
    if runner_alive or child_alive:
        return rec
    if rec.get("status") == "starting" and rec.get("runnerPid") is None:
        if time.time() - float(rec.get("updatedAt") or 0.0) < 5.0:
            return rec

    # Non-mutating check: if `session.lock` exists and is currently held by a committing writer,
    # treat the session as still transitioning rather than inferring `failed` prematurely.
    lock_path = store.session_lock_path(harness, session_id)
    if lock_path.exists():
        probe_lock = FileLock(lock_path, timeout=0, create=False)
        try:
            probe_lock.acquire()
        except TimeoutError:
            return rec
        except OSError:
            pass
        else:
            probe_lock.release()
            # Re-read in case the writer just finished committing right before we acquired the lock!
            fresh = store.read_session(harness, session_id)
            if fresh is None or fresh.get("status") not in ACTIVE_SESSION_STATUSES:
                return fresh
            rec = fresh
            if pid_matches_alive(rec.get("runnerPid"), rec.get("runnerPidCreated")) or pid_matches_alive(
                rec.get("childPid"), rec.get("childPidCreated")
            ):
                return rec

    recovered_ev = _find_terminal_event_for_turn(store, harness, session_id, rec.get("activeTurnId"))
    if recovered_ev is not None:
        rec_status = _status_from_terminal_event(recovered_ev)
        rec_text = recovered_ev.get("text")
        rec_preview = str(rec_text)[-2000:] if isinstance(rec_text, str) and rec_text else rec.get("lastAssistantPreview")
        return {
            **rec,
            **(acp_session_patch(recovered_ev) if harness == "acp" else {}),
            "status": rec_status,
            "lastError": recovered_ev.get("error"),
            "lastAssistantPreview": rec_preview,
        }

    if harness == "agy" and rec.get("backend") == "app":
        from .. import agy_app

        app_rec = agy_app.reconcile_turn(rec, request_id=rec.get("activeRequestId"))
        app_status = app_rec.get("status")
        if app_status == "completed":
            rec_text = app_rec.get("reply")
            rec_preview = str(rec_text)[-2000:] if isinstance(rec_text, str) and rec_text else rec.get("lastAssistantPreview")
            return {
                **rec,
                "status": "completed",
                "lastError": None,
                "lastAssistantPreview": rec_preview,
                "lastTruncated": bool(app_rec.get("truncated")),
                "lastCompletionWarning": app_rec.get("completionWarning") or None,
            }
        if app_status == "failed":
            return {
                **rec,
                "status": "failed",
                "lastError": app_rec.get("error") or app_rec.get("terminationReason") or "App turn failed",
            }
        return {
            **rec,
            "status": "delivery_unknown",
            "deliveryState": app_rec.get("deliveryState", "delivery_unknown"),
            "lastError": (
                app_rec.get("error")
                or (
                    "Runner exited while App turn is still running or awaiting Stop; inspect hmux recover --request-id"
                    if app_rec.get("deliveryState") == "delivered"
                    else "App delivery unconfirmed after runner exit; inspect hmux recover --request-id"
                )
            ),
        }

    new_status = "failed" if rec.get("runnerPid") is not None else "delivery_unknown"
    return {
        **rec,
        "status": new_status,
        "lastError": rec.get("lastError") or "Runner process exited unexpectedly before recording turn completion",
    }


def _receipt_state_for_status(status: str) -> str:
    if status == "delivery_unknown":
        return "delivery_unknown"
    if status == "interrupted":
        return "interrupted"
    return "finished"


def _try_update_receipt(
    store: SessionOverlayStore,
    request_id: str | None,
    *,
    state: str,
    session_id: str,
    result: dict[str, Any],
    error: str | None = None,
    reservation_id: str | None = None,
) -> bool:
    """Best-effort receipt finalization that returns False on I/O/permission failure."""
    if not request_id:
        return True
    try:
        store.update_receipt(
            str(request_id),
            state=state,
            session_id=session_id,
            result=result,
            error=error,
            reservation_id=reservation_id,
        )
        return True
    except Exception:
        return False


def merge_deferred_receipt(
    existing: Any,
    *,
    request_id: str | None,
    state: str,
    result: dict[str, Any],
    error: str | None = None,
    reservation_id: str | None = None,
) -> list[dict[str, Any]]:
    """Append or replace a deferred receipt entry (kept separate from `activeRequestId`)."""
    items: list[dict[str, Any]] = [
        dict(e) for e in (existing if isinstance(existing, list) else []) if isinstance(e, dict) and e.get("requestId")
    ]
    if not request_id:
        return items
    rid = str(request_id)
    entry: dict[str, Any] = {
        "requestId": rid,
        "reservationId": reservation_id,
        "state": state,
        "result": dict(result),
        "error": error,
    }
    items = [
        e for e in items
        if not (str(e.get("requestId")) == rid and e.get("reservationId") == reservation_id)
    ]
    items.append(entry)
    return items


def _flush_deferred_terminal_receipt(
    store: SessionOverlayStore,
    harness: str,
    session_id: str,
    rec: dict[str, Any],
) -> dict[str, Any]:
    """Retry any deferred terminal receipt writes (and legacy terminal `activeRequestId` links)."""
    deferred = rec.get("deferredReceipts")
    has_deferred = isinstance(deferred, list) and bool(deferred)
    has_legacy_link = rec.get("status") not in ACTIVE_SESSION_STATUSES and bool(rec.get("activeRequestId"))
    if not has_deferred and not has_legacy_link:
        return rec
    with store.lock_session(harness, session_id):
        fresh = store.read_session(harness, session_id)
        if fresh is None:
            return rec
        cur_deferred = fresh.get("deferredReceipts")
        patch: dict[str, Any] = {}
        changed = False
        if isinstance(cur_deferred, list) and cur_deferred:
            remaining: list[dict[str, Any]] = []
            for entry in cur_deferred:
                if not isinstance(entry, dict) or not entry.get("requestId"):
                    changed = True
                    continue
                rid = str(entry["requestId"])
                st = str(entry.get("state") or "finished")
                res = entry.get("result") if isinstance(entry.get("result"), dict) else {
                    "harness": harness,
                    "sessionId": session_id,
                    "status": str(fresh.get("status") or "failed"),
                    "accepted": True,
                }
                if _try_update_receipt(
                    store,
                    rid,
                    state=st,
                    session_id=session_id,
                    result=res,
                    error=entry.get("error"),
                    reservation_id=entry.get("reservationId"),
                ):
                    changed = True
                else:
                    remaining.append(entry)
            if changed:
                patch["deferredReceipts"] = remaining
        # Backward compatibility: flush legacy terminal `activeRequestId` links written before `deferredReceipts`.
        if fresh.get("status") not in ACTIVE_SESSION_STATUSES and fresh.get("activeRequestId"):
            legacy_req = str(fresh["activeRequestId"])
            legacy_res_id = fresh.get("activeReservationId")
            status = str(fresh.get("status") or "failed")
            last_err = fresh.get("lastError")
            accepted = not (
                status == "failed" and str(last_err or "").startswith("Failed to launch detached worker:")
            )
            legacy_res: dict[str, Any] = {
                "harness": harness,
                "sessionId": session_id,
                "turnId": fresh.get("lastTurnId"),
                "status": status,
                "accepted": accepted,
            }
            if fresh.get("nativeSessionId") is not None:
                legacy_res["nativeSessionId"] = fresh.get("nativeSessionId")
            if harness == "acp":
                legacy_res.update(acp_completion_fields(None, fresh, fresh.get("lastTurnId")))
                if fresh.get("acpAgent") is not None:
                    legacy_res["agent"] = fresh.get("acpAgent")
                if "singleTurnOnly" in fresh:
                    legacy_res["singleTurnOnly"] = fresh.get("singleTurnOnly")
            legacy_state = _receipt_state_for_status(status)
            if _try_update_receipt(
                store,
                legacy_req,
                state=legacy_state,
                session_id=session_id,
                result=legacy_res,
                error=last_err,
                reservation_id=legacy_res_id,
            ):
                patch["activeRequestId"] = None
                patch["activeReservationId"] = None
                changed = True
            else:
                # Migrate unflushable legacy link into `deferredReceipts` under session.lock so a
                # subsequent follow-up turn or idle interrupt can never overwrite or drop it!
                base_deferred = patch.get("deferredReceipts", fresh.get("deferredReceipts"))
                patch["deferredReceipts"] = merge_deferred_receipt(
                    base_deferred,
                    request_id=legacy_req,
                    state=legacy_state,
                    result=legacy_res,
                    error=last_err,
                    reservation_id=legacy_res_id,
                )
                patch["activeRequestId"] = None
                patch["activeReservationId"] = None
                changed = True
        if changed:
            return store.update_session(
                harness,
                session_id,
                patch,
                _locked=True,
            )
        return fresh


def reconcile_session_liveness(store: SessionOverlayStore, harness: str, session_id: str) -> dict[str, Any] | None:
    """Check if a supposedly active session's runner/child died unexpectedly and reconcile cleanly."""
    rec = store.read_session(harness, session_id)
    if rec is None:
        return None
    rec = _flush_deferred_terminal_receipt(store, harness, session_id, rec)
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
        active_tid = fresh.get("activeTurnId")
        active_req_id = fresh.get("activeRequestId")
        active_res_id = fresh.get("activeReservationId")
        # WAL crash recovery: if a durable terminal event for `active_tid` already exists in events.jsonl
        # (worker crashed between append_event and atomic_json(session.json)), recover from it rather
        # than synthesizing a contradictory `turn_failed`!
        recovered_ev = _find_terminal_event_for_turn(store, harness, session_id, active_tid)

        if recovered_ev is not None:
            new_status = _status_from_terminal_event(recovered_ev)
            reason = recovered_ev.get("error")
            rec_text = recovered_ev.get("text")
            rec_preview = str(rec_text)[-2000:] if isinstance(rec_text, str) and rec_text else fresh.get("lastAssistantPreview")
            rec_exit = recovered_ev.get("exitCode") if "exitCode" in recovered_ev else fresh.get("lastExitCode")
            patch_meta = {
                "status": new_status,
                **(acp_session_patch(recovered_ev) if harness == "acp" else {}),
                "activeTurnId": None,
                "activeRequestId": None,
                "activeReservationId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastExitCode": rec_exit,
                "lastError": reason,
                "lastAssistantPreview": rec_preview,
            }
        elif harness == "agy" and fresh.get("backend") == "app":
            from .. import agy_app

            app_rec = agy_app.reconcile_turn(fresh, request_id=active_req_id)
            app_status = app_rec.get("status")
            if app_status == "completed":
                new_status = "completed"
                reason = None
                rec_text = app_rec.get("reply") or ""
                rec_preview = str(rec_text)[-2000:] if rec_text else fresh.get("lastAssistantPreview")
                ev_extra = {}
                if app_rec.get("truncated"):
                    ev_extra["truncated"] = True
                if app_rec.get("completionWarning"):
                    ev_extra["completionWarning"] = app_rec["completionWarning"]
                store.append_event(
                    harness,
                    session_id,
                    {
                        "kind": "turn_completed",
                        "severity": "warning" if ev_extra.get("completionWarning") else "info",
                        "turnId": active_tid,
                        "status": "completed",
                        "exitCode": 0,
                        "text": rec_text or None,
                        "summary": rec_text[:200] if rec_text else f"Turn {active_tid} completed (reconciled)",
                        **ev_extra,
                    },
                    _locked=True,
                )
                patch_meta = {
                    "status": "completed",
                    "activeTurnId": None,
                    "activeRequestId": None,
                    "activeReservationId": None,
                    "runnerPid": None,
                    "runnerPidCreated": None,
                    "childPid": None,
                    "childPidCreated": None,
                    "childPgid": None,
                    "lastExitCode": 0,
                    "lastError": None,
                    "lastAssistantPreview": rec_preview,
                    "lastTruncated": bool(ev_extra.get("truncated")),
                    "lastCompletionWarning": ev_extra.get("completionWarning") or None,
                    **({"observedModel": app_rec["observedModel"]} if app_rec.get("observedModel") else {}),
                }
                recovered_ev = ev_extra or None
            elif app_status == "failed":
                new_status = "failed"
                reason = app_rec.get("error") or app_rec.get("terminationReason") or "App turn failed"
                store.append_event(
                    harness,
                    session_id,
                    {
                        "kind": "turn_failed",
                        "severity": "error",
                        "turnId": active_tid,
                        "status": "failed",
                        "summary": reason,
                        "error": reason,
                    },
                    _locked=True,
                )
                patch_meta = {
                    "status": "failed",
                    "activeTurnId": None,
                    "activeRequestId": None,
                    "activeReservationId": None,
                    "runnerPid": None,
                    "runnerPidCreated": None,
                    "childPid": None,
                    "childPidCreated": None,
                    "childPgid": None,
                    "lastError": reason,
                }
            else:
                new_status = "delivery_unknown"
                dstate = app_rec.get("deliveryState") or "delivery_unknown"
                reason = (
                    app_rec.get("error")
                    or (
                        "Runner exited while App turn is still running or awaiting Stop; inspect hmux recover --request-id"
                        if dstate == "delivered"
                        else "App delivery unconfirmed after runner exit; inspect hmux recover --request-id"
                    )
                )
                store.append_event(
                    harness,
                    session_id,
                    {
                        "kind": "delivery_unknown",
                        "severity": "warning" if dstate == "delivered" else "error",
                        "turnId": active_tid,
                        "status": "delivery_unknown",
                        "deliveryState": dstate,
                        "summary": reason,
                        "error": reason,
                    },
                    _locked=True,
                )
                patch_meta = {
                    "status": "delivery_unknown",
                    "activeTurnId": None,
                    "activeRequestId": None,
                    "activeReservationId": None,
                    "runnerPid": None,
                    "runnerPidCreated": None,
                    "childPid": None,
                    "childPidCreated": None,
                    "childPgid": None,
                    "lastError": reason,
                }
        else:
            new_status = "failed" if fresh.get("runnerPid") is not None else "delivery_unknown"
            reason = "Runner process exited unexpectedly before recording turn completion"
            # Append terminal event BEFORE exposing terminal status under the same lock so `watch` never misses it.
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
                _locked=True,
            )
            patch_meta = {
                "status": new_status,
                "activeTurnId": None,
                "activeRequestId": None,
                "activeReservationId": None,
                "runnerPid": None,
                "runnerPidCreated": None,
                "childPid": None,
                "childPidCreated": None,
                "childPgid": None,
                "lastError": reason,
            }
        # Finalize receipt BEFORE clearing `activeRequestId` in session.json so a crash between the two
        # can never leave a terminal session with an orphaned `running` receipt. If receipt I/O fails
        # (e.g. PermissionError), still publish the terminal status and queue a deferred receipt entry.
        rec_state = _receipt_state_for_status(new_status)
        rec_result = {
            "harness": harness,
            "sessionId": session_id,
            "turnId": active_tid,
            "status": new_status,
            "accepted": True,
            **acp_completion_fields(recovered_ev),
        }
        receipt_ok = _try_update_receipt(
            store,
            str(active_req_id) if active_req_id else None,
            state=rec_state,
            session_id=session_id,
            result=rec_result,
            error=reason,
            reservation_id=active_res_id,
        )
        patch_meta["activeReservationId"] = None
        if not receipt_ok and active_req_id:
            patch_meta["deferredReceipts"] = merge_deferred_receipt(
                fresh.get("deferredReceipts"),
                request_id=str(active_req_id),
                state=rec_state,
                result=rec_result,
                error=reason,
                reservation_id=active_res_id,
            )
        updated = store.update_session(
            harness,
            session_id,
            patch_meta,
            _locked=True,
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
        active_res_id = fresh.get("activeReservationId")
        receipt_ok = True
        int_receipt_result = {
            "harness": harness,
            "sessionId": session_id,
            "turnId": eff_turn_id,
            "status": "interrupted",
            "accepted": True,
        }
        if was_active:
            # Append turn_interrupted BEFORE exposing terminal status under the same lock so `watch` never misses it.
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
                _locked=True,
            )
            # Finalize receipt BEFORE clearing `activeRequestId` in session.json so a crash between
            # the two can never leave a terminal `interrupted` session with a `running` receipt.
            receipt_ok = _try_update_receipt(
                store,
                str(active_req_id) if active_req_id else None,
                state="interrupted",
                session_id=session_id,
                result=int_receipt_result,
                error="Session interrupted by user",
                reservation_id=active_res_id,
            )
        int_patch: dict[str, Any] = {
            "status": "interrupted" if was_active else fresh.get("status", "idle"),
            "activeTurnId": None,
            "activeRequestId": None,
            "activeReservationId": None,
            "runnerPid": None,
            "runnerPidCreated": None,
            "childPid": None,
            "childPidCreated": None,
            "childPgid": None,
        }
        if was_active and not receipt_ok and active_req_id:
            int_patch["deferredReceipts"] = merge_deferred_receipt(
                fresh.get("deferredReceipts"),
                request_id=str(active_req_id),
                state="interrupted",
                result=int_receipt_result,
                error="Session interrupted by user",
                reservation_id=active_res_id,
            )
        updated = store.update_session(
            harness,
            session_id,
            int_patch,
            _locked=True,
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
    reservation_id: str | None = None,
    native_storage_root: str | None = None,
    native_session_id: str | None = None,
    lock_native_session_id: str | None = None,
    prompt_flag: str | None = None,
    expected_app_request: str | None = None,
    transport: str = "cli",
    acp_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate binary, reserve turn ownership under lock, and launch detached `_driver-run`."""
    if acp_spec is not None and acp_spec.keys() - {
        "agent", "permission", "permissionPolicy", "initTimeout", "legacySetModel", "model",
        "acpMode", "effort", "acpSpeed", "mcpProfile", "mcpConfigPath", "mcpConfigRevision",
    }:
        raise ConfigUsageError("Unexpected ACP launch fields")
    # Pre-validate executable resolution before mutating session state (blocks cmd.exe batch fallbacks upfront).
    resolve_executable_argv(binary, list(cli_args))

    # On MCP turns even the adapter arguments and environment stay in target config.
    reload_adapter = acp_spec is not None and acp_spec.get("mcpProfile") is not None
    sdir = private_dir(store.session_dir(harness, session_id))
    prompt_path = sdir / f".prompt-{turn_id}.tmp"
    spec_path = sdir / f".run-{turn_id}.json"

    write_private_temp_file(prompt_path, _normalize_prompt_bytes(prompt))
    eff_reservation_id = reservation_id or (
        (read_json(store.receipt_path(request_id)) or {}).get("reservationId") if request_id else None
    )
    spec = {
        "stateDir": str(store.state_dir),
        "harness": harness,
        "transport": transport,
        **({"failureTarget": store.failure_target} if store.failure_target else {}),
        "sessionId": session_id,
        "turnId": turn_id,
        "requestId": request_id,
        "reservationId": eff_reservation_id,
        "binary": binary,
        "cliArgs": [] if reload_adapter else list(cli_args),
        "promptPath": str(prompt_path),
        "promptDelivery": prompt_delivery,
        "promptFlag": prompt_flag,
        "cwd": cwd,
        "envOverrides": {} if reload_adapter else dict(env_overrides or {}),
        "nativeStorageRoot": native_storage_root,
        "nativeSessionId": native_session_id,
        "lockNativeSessionId": lock_native_session_id or native_session_id,
        **({"acpSpec": dict(acp_spec)} if acp_spec is not None else {}),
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
        if harness == "agy" and current.get("backend") == "app" and (
            current.get("appRequest") != expected_app_request
            or (current.get("turnCount") and not current.get("nativeSessionId"))
        ):
            prompt_path.unlink(missing_ok=True)
            spec_path.unlink(missing_ok=True)
            raise ConfigUsageError("App turn changed or unconfirmed. Check status before retrying")
        if current.get("ephemeral") is True and int(current.get("turnCount") or 0) >= 1:
            with suppress(OSError):
                prompt_path.unlink(missing_ok=True)
                spec_path.unlink(missing_ok=True)
            raise ConfigUsageError(
                f"Session '{session_id}' ({harness}) is ephemeral (one-shot) and cannot accept follow-up turns"
            )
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
                "activeReservationId": eff_reservation_id,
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
                **(acp_session_patch({}) if harness == "acp" else {}),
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
        with store.lock_session(harness, session_id):
            fresh = store.read_session(harness, session_id)
            if isinstance(fresh, dict) and fresh.get("activeTurnId") == turn_id:
                launch_err = f"Failed to launch detached worker: {exc}"
                launch_res = {
                    "harness": harness,
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "accepted": False,
                    "status": "failed",
                }
                receipt_ok = _try_update_receipt(
                    store,
                    request_id,
                    state="finished",
                    session_id=session_id,
                    result=launch_res,
                    error=launch_err,
                    reservation_id=eff_reservation_id,
                )
                fail_patch: dict[str, Any] = {
                    "status": "failed",
                    "activeTurnId": None,
                    "activeRequestId": None,
                    "activeReservationId": None,
                    "lastError": launch_err,
                }
                if not receipt_ok and request_id:
                    fail_patch["deferredReceipts"] = merge_deferred_receipt(
                        fresh.get("deferredReceipts"),
                        request_id=request_id,
                        state="finished",
                        result=launch_res,
                        error=launch_err,
                        reservation_id=eff_reservation_id,
                    )
                store.update_session(
                    harness,
                    session_id,
                    fail_patch,
                    _locked=True,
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


def notify_turn_failure(store: SessionOverlayStore, spec: dict[str, Any], status: str) -> None:
    """Publish after terminal commit, outside both locks. Never forward driver output."""
    target = spec.get("failureTarget")
    if not target or status not in {"failed", "permission_denied", "delivery_unknown"}:
        return
    harness, sid, turn = spec["harness"], spec["sessionId"], spec["turnId"]
    args = ["--node", "local"]
    if target.get("socket"):
        args.extend(["--app-socket", target["socket"]])
    args.extend(["queue", "publish", "--thread", target["thread"], "--topic", "driver",
                 "--kind", "failure", "--request-id", f"driver-failure-{turn}",
                 "--message", f"{harness} session={sid} turn={turn} status={status}"])
    argv = build_hmux_subprocess_argv(args, home_dir=target.get("home"), config_path=target.get("config"),
                                      state_dir=store.state_dir, bus_dir=target.get("bus"))
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=30, check=True)
        if json.loads(result.stdout).get("accepted"):
            return
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    with suppress(OSError):
        store.append_event(harness, sid, {
            "kind": "system_event", "severity": "warning", "turnId": turn,
            "summary": "Failure notification delivery unconfirmed",
        })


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
    reservation_id = spec.get("reservationId")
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
        _try_update_receipt(
            store,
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
            reservation_id=reservation_id,
        )
        return {
            "ok": False,
            "harness": harness,
            "sessionId": session_id,
            "turnId": turn_id,
            "status": "superseded",
        }

    if spec.get("transport") == "acp" or harness == "acp":
        from .acp import run_acp_worker

        return run_acp_worker(store, spec, prompt_bytes, my_pid, my_created)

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
    # Native OpenCode streams identify each event explicitly; generic JSON fallback
    # could misread unrelated tool output as the resumed conversation.
    strict_stream = harness == "opencode"
    verified_stream = False

    def _finish_receipt(state: str, err: str | None = None) -> bool:
        return _try_update_receipt(
            store,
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
            reservation_id=reservation_id,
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
            if harness == "agy" and initial_sess.get("backend") == "app":
                from ..agy_app import run_turn

                def accepted(cid):
                    _record_native_id(cid, from_fallback=False)
                    _update_session_if_turn_owned(store, harness, session_id, turn_id,
                                                  {"appRequest": request_id})
                    store.append_event(harness, session_id, {
                        "kind": "system_event", "severity": "info", "turnId": turn_id,
                        "summary": "App accepted the turn",
                    })

                result = run_turn(initial_sess, request_id, cli_args[0] if cli_args else None,
                                  prompt_bytes.decode("utf-8"), accepted)
                final_status = result["status"]
                if final_status == "completed":
                    final_result_text = result["reply"]
                    exit_code = 0
                else:
                    final_error = result.get("error") or result.get("terminationReason") or "App turn unconfirmed"
                    if final_status != "delivery_unknown":
                        final_status = "failed"
                app_truncation_fields: dict[str, Any] = {}
                if result.get("truncated"):
                    app_truncation_fields["truncated"] = True
                if result.get("completionWarning"):
                    app_truncation_fields["completionWarning"] = result["completionWarning"]
                if result.get("fullTranscriptPath"):
                    app_truncation_fields["fullTranscriptPath"] = result["fullTranscriptPath"]
                _update_session_if_turn_owned(store, harness, session_id, turn_id,
                                              {"observedModel": result.get("observedModel")})
            else:
                app_truncation_fields = {}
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
                _try_update_receipt(
                    store,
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
                    reservation_id=reservation_id,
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
                        if strict_stream:
                            continue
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
                        candidate = str(parsed["nativeSessionId"])
                        if strict_stream and discovered_native_id and candidate != discovered_native_id:
                            raise ValueError(f"{harness} returned a different native session ID")
                        _record_native_id(candidate, from_fallback=False)
                        verified_stream = True
                    if strict_stream and saw_terminal_frame and final_status != "completed":
                        # A trailing result cannot override an explicit protocol error.
                        continue
                    kind = parsed.get("kind")
                    text = parsed.get("text")
                    if kind in {"assistant_delta", "assistant_message", "tool_event", "system_event"}:
                        if (strict_stream and saw_terminal_frame and final_status == "completed"
                                and (kind != "system_event" or parsed.get("severity") != "warning")):
                            # New activity after a prior completion invalidates that completion until a fresh terminal frame arrives.
                            saw_terminal_frame = False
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
                            if strict_stream and not verified_stream:
                                final_status = "failed"
                                final_error = f"{harness} completed before confirming its native session ID"
                            else:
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
                    if exit_code == 0 and strict_stream:
                        final_status = "failed"
                        final_error = f"{harness} did not confirm completion of this turn"
                    elif exit_code == 0:
                        final_status = "completed"
                    elif exit_code in (-signal.SIGTERM, -signal.SIGKILL, 130, 143):
                        final_status = "interrupted"
                    else:
                        final_status = "failed"
                        final_error = f"{harness} exited with code {exit_code}"
                elif final_status == "completed" and exit_code != 0:
                    final_status = "failed"
                    final_error = f"{harness} exited with non-zero code {exit_code}"
                elif strict_stream and final_status == "completed" and not verified_stream:
                    final_status = "failed"
                    final_error = f"{harness} did not confirm its native session ID"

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

    # Commit terminal event BEFORE exposing terminal status atomically under the same session lock,
    # so readers (`watch`/`read`/`wait`) never observe terminal status before the terminal event is durable.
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
            if final_status != "interrupted":
                extra_trunc = app_truncation_fields if "app_truncation_fields" in locals() else {}
                sev = (
                    "warning"
                    if final_status == "completed" and extra_trunc.get("completionWarning")
                    else (
                        "info"
                        if final_status == "completed"
                        else ("warning" if final_status in {"waitingForInput", "permission_denied"} else "error")
                    )
                )
                ev_kind = {
                    "completed": "turn_completed",
                    "delivery_unknown": "delivery_unknown",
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
                        **extra_trunc,
                    },
                    _locked=True,
                )
            # Finalize receipt BEFORE clearing `activeRequestId` in session.json so a crash between
            # the two can never leave a terminal session with an orphaned `running` receipt. If receipt
            # persistence fails (e.g. PermissionError), still publish the terminal session state and
            # record a deferred receipt entry separate from active turn ownership.
            receipt_state = _receipt_state_for_status(final_status)
            receipt_ok = _finish_receipt(receipt_state, final_error)
            extra_trunc_meta = app_truncation_fields if "app_truncation_fields" in locals() else {}
            done_patch: dict[str, Any] = {
                "status": final_status,
                "nativeSessionId": final_native_id,
                **({"nativeSessionIdSource": cur.get("nativeSessionIdSource") or ("fallback" if native_id_from_fallback else "native")} if final_native_id else {}),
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
                "schemaFallback": bool(schema_fallback),
                **({"lastTruncated": True} if extra_trunc_meta.get("truncated") else {"lastTruncated": False} if harness == "agy" and cur.get("backend") == "app" else {}),
                **({"lastCompletionWarning": extra_trunc_meta["completionWarning"]} if extra_trunc_meta.get("completionWarning") else {"lastCompletionWarning": None} if harness == "agy" and cur.get("backend") == "app" else {}),
            }
            if not receipt_ok and (request_id or cur.get("activeRequestId")):
                done_patch["deferredReceipts"] = merge_deferred_receipt(
                    cur.get("deferredReceipts"),
                    request_id=str(request_id or cur.get("activeRequestId")),
                    state=receipt_state,
                    result={
                        "harness": harness,
                        "sessionId": session_id,
                        "nativeSessionId": final_native_id,
                        "turnId": turn_id,
                        "status": final_status,
                        "accepted": True,
                    },
                    error=final_error,
                    reservation_id=reservation_id or cur.get("activeReservationId"),
                )
            store.update_session(
                harness,
                session_id,
                done_patch,
                _locked=True,
            )
    if not owns_session:
        receipt_state = "interrupted" if final_status == "interrupted" else "finished"
        _finish_receipt(receipt_state, final_error)
    else:
        notify_turn_failure(store, spec, final_status)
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
    cancel_event: asyncio.Event | None = None,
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
        if cancel_event is not None and cancel_event.is_set():
            return {
                "harness": harness,
                "sessionId": session_id,
                "turnId": turn_id,
                "status": "cancelled",
            }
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
                    **acp_completion_fields(term_ev, rec, turn_id),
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
                    **acp_completion_fields(None, rec, turn_id),
                }
        if deadline is not None and time.monotonic() >= deadline:
            return {
                "harness": harness,
                "sessionId": session_id,
                "turnId": turn_id,
                "status": "timeout",
            }
        step = poll_interval if deadline is None else min(poll_interval, max(0.02, deadline - time.monotonic()))
        if cancel_event is not None:
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=step)
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(step)
