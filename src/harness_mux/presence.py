"""Daemon-free agent presence records stored in the Layer 2 bus directory.

Presence files are written opportunistically whenever an agent arms/disarms a
wait listener or invokes a CPR command. No background heartbeat thread is used.
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import time
import uuid

import psutil

from .compat import env_get
from .state import FileLock, atomic_json, key, read_json


DEFAULT_PRESENCE_TTL = 300.0
VALID_HARNESSES = frozenset({"codex", "claude", "gemini", "pi", "dsh", "script"})

_SESSION_ENV = {
    "codex": "CODEX_THREAD_ID",
    "claude": "CLAUDE_SESSION_ID",
    "gemini": "AGY_CONVERSATION_ID",
    "pi": "PI_SESSION_ID",
    "dsh": "DSH_SESSION_ID",
}


def infer_harness(explicit: str | None = None) -> str:
    raw = (explicit or env_get("HMUX_HARNESS") or "").strip().lower()
    if raw in VALID_HARNESSES:
        return raw
    if os.environ.get("DSH_SHELL") == "1":
        return "dsh"
    if os.environ.get("AI_AGENT") == "pi" or os.environ.get("PI_CODING_AGENT"):
        return "pi"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("AGY_CONVERSATION_ID") or os.environ.get("GEMINI_CLI"):
        return "gemini"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SANDBOX"):
        return "codex"
    return "script"


def infer_instance_id(harness: str, node_id: str, explicit: str | None = None) -> str:
    override = (explicit or env_get("HMUX_INSTANCE_ID") or "").strip()
    if override:
        return override if ":" in override else f"{harness}:{node_id}:{override}"
    session = os.environ.get(_SESSION_ENV.get(harness, ""), "").strip()
    return f"{harness}:{node_id}:{session or f'pid-{os.getpid()}'}"


def pid_namespace() -> str | None:
    try:
        return Path("/proc/self/ns/pid").readlink().name
    except OSError:
        return None


def current_boot_time() -> float:
    try:
        return float(psutil.boot_time())
    except Exception:
        return 0.0


class PresenceStore:
    """Opportunistic, daemon-free presence registry inside `<bus_dir>/presence/`."""

    def __init__(self, bus_dir: Path, node_id: str, *, shared_fs: bool = False):
        self.bus_dir = bus_dir
        self.node_id = node_id
        self.shared_fs = bool(shared_fs)
        self.root = bus_dir / "presence"

    def path(self, instance_id: str) -> Path:
        return self.root / f"{key(instance_id)}.json"

    def touch(
        self,
        agent: str | None,
        *,
        channels: list[str] | None = None,
        armed: bool = False,
        socket_paths: list[str] | None = None,
        doorbell: dict | None = None,
        harness: str | None = None,
        instance_id: str | None = None,
        ttl: float = DEFAULT_PRESENCE_TTL,
    ) -> dict | None:
        """Best-effort atomic update of this instance's presence record."""
        if not agent and not channels:
            return None
        resolved_harness = infer_harness(harness)
        resolved_instance = infer_instance_id(resolved_harness, self.node_id, instance_id)
        now = time.time()
        record_path = self.path(resolved_instance)
        try:
            with FileLock(record_path.with_suffix(".lock"), shared_fs=self.shared_fs):
                prev = read_json(record_path)
                if not isinstance(prev, dict):
                    prev = {}
                merged_channels = list(dict.fromkeys([*(prev.get("channels") or []), *(channels or [])]))
                preserve_listener = self._listener_alive(prev, now)
                record = {
                    "agent": agent or prev.get("agent"),
                    "instanceId": resolved_instance,
                    "node": self.node_id,
                    "harness": resolved_harness,
                    "pid": os.getpid(),
                    "bootTime": current_boot_time(),
                    "pidNamespace": pid_namespace(),
                    "channels": merged_channels,
                    "armed": bool(armed),
                    "socketPaths": list(socket_paths or []) if armed else [],
                    "lastSeen": now,
                    "ttl": float(ttl),
                }
                if armed:
                    record.update(listenerId=uuid.uuid4().hex, armedAt=now, listenerChannels=list(channels or []))
                    if doorbell is not None:
                        record["doorbell"] = doorbell
                elif preserve_listener:
                    for field in ("node", "pid", "bootTime", "pidNamespace", "armed", "socketPaths",
                                  "listenerId", "listenerChannels", "doorbell", "ttl"):
                        if field in prev:
                            record[field] = prev[field]
                    record["armedAt"] = prev.get("armedAt", prev.get("lastSeen", now))
                atomic_json(record_path, record)
                return record
        except (ValueError, OSError):
            return None

    def _listener_alive(self, record: dict, now: float) -> bool:
        if not record.get("armed"):
            return False
        recent = now - float(record.get("lastSeen") or 0) <= float(record.get("ttl") or DEFAULT_PRESENCE_TTL)
        if record.get("node") != self.node_id:
            return recent
        # Connecting a datagram socket checks reachability without waking the waiter.
        paths = record.get("socketPaths") or []
        for path in paths:
            if not isinstance(path, str) or not hasattr(socket, "AF_UNIX"):
                continue
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
                    probe.setblocking(False)
                    probe.connect(path)
                    return True
            except (OSError, ValueError):
                continue
        namespace = pid_namespace()
        if not namespace or record.get("pidNamespace") != namespace or record.get("container"):
            return recent
        local_boot = current_boot_time()
        rec_boot = float(record.get("bootTime") or 0.0)
        same_boot = local_boot == 0.0 or rec_boot == 0.0 or abs(local_boot - rec_boot) < 5.0
        pid = record.get("pid")
        legacy_socket = record.get("doorbell") is None and any(
            isinstance(path, str) and Path(path).exists() for path in paths
        )
        return (same_boot and (not paths or legacy_socket) and isinstance(pid, int)
                and pid > 0 and psutil.pid_exists(pid))

    def doorbell_paths(self, channel: str):
        for record in self._records():
            doorbell = record.get("doorbell")
            channels = record.get("listenerChannels", record.get("channels"))
            if (record.get("armed") and isinstance(channels, list) and channel in channels
                    and isinstance(doorbell, dict) and doorbell.get("kind") == "unix"
                    and doorbell.get("host") == self.node_id):
                path = doorbell.get("path")
                if isinstance(path, str) and Path(path).is_absolute():
                    yield Path(path)

    def disarm(
        self, instance_id: str | None = None, *, harness: str | None = None, listener_id: str | None = None,
    ) -> None:
        resolved_harness = infer_harness(harness)
        resolved_instance = infer_instance_id(resolved_harness, self.node_id, instance_id)
        record_path = self.path(resolved_instance)
        try:
            with FileLock(record_path.with_suffix(".lock"), shared_fs=self.shared_fs):
                prev = read_json(record_path)
                if not isinstance(prev, dict) or prev.get("node") != self.node_id or prev.get("pid") != os.getpid():
                    return
                if listener_id is not None and prev.get("listenerId") != listener_id:
                    return
                if prev.get("pidNamespace") and prev["pidNamespace"] != pid_namespace():
                    return
                prev.update(armed=False, socketPaths=[], lastSeen=time.time())
                prev.pop("listenerId", None)
                prev.pop("armedAt", None)
                prev.pop("listenerChannels", None)
                prev.pop("doorbell", None)
                atomic_json(record_path, prev)
        except (ValueError, OSError):
            pass

    def refresh_listener(self, listener: dict) -> None:
        path = self.path(listener["instanceId"])
        try:
            with FileLock(path.with_suffix(".lock"), shared_fs=self.shared_fs):
                record = read_json(path)
                if isinstance(record, dict) and record.get("listenerId") == listener["listenerId"]:
                    record["lastSeen"] = time.time()
                    atomic_json(path, record)
        except (ValueError, OSError):
            pass

    def _records(self):
        for path in sorted(self.root.glob("*.json")):
            try:
                rec = read_json(path)
            except (ValueError, OSError):
                continue
            if isinstance(rec, dict):
                yield rec

    def list_instances(self, *, now: float | None = None) -> list[dict]:
        current_now = time.time() if now is None else now
        items: list[dict] = []
        for rec in self._records():
            if not rec.get("instanceId"):
                continue
            last_seen = float(rec.get("lastSeen") or 0.0)
            ttl = float(rec.get("ttl") or DEFAULT_PRESENCE_TTL)
            age = max(0.0, current_now - last_seen)
            status = "stale"
            if self._listener_alive(rec, current_now):
                status = "armed"
            elif age <= ttl:
                status = "recent"
            items.append({
                "agent": rec.get("agent"),
                "instanceId": rec.get("instanceId"),
                "node": rec.get("node"),
                "harness": rec.get("harness", "script"),
                "channels": rec.get("channels") or [],
                "status": status,
                "armed": status == "armed",
                "lastSeen": last_seen,
                "ageSeconds": round(age, 1),
                "ttl": ttl,
                **({"doorbell": rec["doorbell"]} if status == "armed" and "doorbell" in rec else {}),
            })
        items.sort(key=lambda x: (0 if x["status"] == "armed" else (1 if x["status"] == "recent" else 2), -x["lastSeen"]))
        return items

    def prune_stale(self, max_age_seconds: float, *, dry_run: bool = False) -> tuple[int, int]:
        if not self.root.is_dir():
            return 0, 0
        now = time.time()
        cutoff = now - max_age_seconds
        removed = 0
        bytes_freed = 0

        def stale_size(path: Path) -> int | None:
            rec = read_json(path)
            if rec is None:
                return None
            if isinstance(rec, dict):
                if self._listener_alive(rec, now):
                    return None
                last_seen = float(rec.get("lastSeen") or 0.0)
            else:
                last_seen = path.stat().st_mtime
            return path.stat().st_size if last_seen < cutoff else None

        for path in self.root.glob("*.json"):
            try:
                size = stale_size(path)
                if size is None:
                    continue
                if not dry_run:
                    with FileLock(path.with_suffix(".lock"), timeout=0, shared_fs=self.shared_fs):
                        size = stale_size(path)
                        if size is None:
                            continue
                        path.unlink()
                removed += 1
                bytes_freed += size
            except (ValueError, OSError):
                continue
        return removed, bytes_freed
