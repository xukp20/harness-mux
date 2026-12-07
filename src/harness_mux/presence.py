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
_LISTENER_FIELDS = ("node", "pid", "bootTime", "pidNamespace", "ttl", "armedAt", "listenerSeen",
                    "listenerChannels", "socketPaths", "doorbell", "container")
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

    @staticmethod
    def _last_activity(record: dict) -> float:
        return max(float(record.get("lastSeen") or 0), float(record.get("activitySeen") or 0))

    @staticmethod
    def _listeners(record: dict) -> dict[str, dict]:
        listeners = record.get("listeners")
        if isinstance(listeners, dict):
            result = {identity: dict(entry) for identity, entry in listeners.items() if isinstance(entry, dict)}
            top_seen = float(record.get("lastSeen") or 0)
            activity_seen = float(record.get("activitySeen") or 0)
            if record.get("armed") and top_seen > activity_seen:
                top_id = record.get("listenerId") or "legacy"
                entry = result.get(top_id)
                if (isinstance(entry, dict)
                        and entry.get("pid") == record.get("pid")
                        and entry.get("armedAt") == record.get("armedAt")):
                    entry["listenerSeen"] = max(float(entry.get("listenerSeen") or 0), top_seen)
            return result
        if not record.get("armed"):
            return {}
        # Pre-0.6 records exposed a single listener at the top level.
        listener = {field: record[field] for field in _LISTENER_FIELDS if field in record}
        listener["listenerChannels"] = record.get("listenerChannels", record.get("channels") or [])
        listener["listenerSeen"] = record.get("lastSeen") or record.get("armedAt") or 0
        return {record.get("listenerId") or "legacy": listener}

    @staticmethod
    def _publish_listeners(record: dict, listeners: dict[str, dict]) -> None:
        record["listeners"] = listeners
        record["armed"] = bool(listeners)
        # Keep a single-listener projection for older presence readers.
        for field in ("listenerId", "listenerSeen", "armedAt", "listenerChannels", "doorbell"):
            record.pop(field, None)
        record["socketPaths"] = []
        if listeners:
            identity = max(listeners, key=lambda key: listeners[key].get("armedAt") or 0)
            record.update(listeners[identity], listenerId=identity)
        else:
            record.pop("activitySeen", None)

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
        """Update activity and optionally register a new independent listener."""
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
                if not armed and prev.get("armed") and "listeners" not in prev:
                    # Legacy waiters own the top-level heartbeat.
                    prev["activitySeen"] = now
                    atomic_json(record_path, prev)
                    return prev
                listeners = {identity: entry for identity, entry in self._listeners(prev).items()
                             if self._listener_alive(entry, now)}
                identity_fields = {
                    "node": self.node_id,
                    "pid": os.getpid(),
                    "bootTime": current_boot_time(),
                    "pidNamespace": pid_namespace(),
                    "ttl": float(ttl),
                }
                record = {
                    **identity_fields,
                    "agent": agent or prev.get("agent"),
                    "instanceId": resolved_instance,
                    "harness": resolved_harness,
                    "channels": list(dict.fromkeys([*(prev.get("channels") or []), *(channels or [])])),
                    "lastSeen": now,
                    "activitySeen": now,
                }
                listener_id = None
                if armed:
                    listener_id = uuid.uuid4().hex
                    listeners[listener_id] = {
                        **identity_fields,
                        "armedAt": now,
                        "listenerSeen": now,
                        "listenerChannels": list(channels or []),
                        "socketPaths": list(socket_paths or []),
                        **({"doorbell": doorbell} if doorbell is not None else {}),
                    }
                self._publish_listeners(record, listeners)
                atomic_json(record_path, record)
                return {**record, "listenerId": listener_id} if armed else record
        except (ValueError, OSError):
            return None

    def _listener_alive(self, listener: dict, now: float) -> bool:
        recent = now - float(listener.get("listenerSeen") or 0) <= float(listener.get("ttl") or DEFAULT_PRESENCE_TTL)
        namespace = pid_namespace()
        if (listener.get("node") != self.node_id or not namespace
                or listener.get("pidNamespace") != namespace or listener.get("container")):
            return recent
        # Connecting a datagram socket checks reachability without waking the waiter.
        paths = listener.get("socketPaths") or []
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
        local_boot = current_boot_time()
        rec_boot = float(listener.get("bootTime") or 0.0)
        same_boot = local_boot == 0.0 or rec_boot == 0.0 or abs(local_boot - rec_boot) < 5.0
        pid = listener.get("pid")
        legacy_socket = listener.get("doorbell") is None and any(
            isinstance(path, str) and Path(path).exists() for path in paths
        )
        return (same_boot and (not paths or legacy_socket) and isinstance(pid, int)
                and pid > 0 and psutil.pid_exists(pid))

    def doorbell_paths(self, channel: str):
        for record in self._records():
            for listener in self._listeners(record).values():
                channels = listener.get("listenerChannels")
                if listener.get("node") != self.node_id or not isinstance(channels, list) or channel not in channels:
                    continue
                doorbell = listener.get("doorbell")
                if isinstance(doorbell, dict):
                    if doorbell.get("kind") != "unix" or doorbell.get("host") != self.node_id:
                        continue
                    paths = [doorbell.get("path")]
                else:
                    paths = listener.get("socketPaths") or []
                for path in paths:
                    if isinstance(path, str) and Path(path).is_absolute():
                        yield Path(path)

    def _owns_listener(self, listener: dict) -> bool:
        return (listener.get("node") == self.node_id and listener.get("pid") == os.getpid()
                and (not listener.get("pidNamespace") or listener["pidNamespace"] == pid_namespace()))

    def disarm(
        self, instance_id: str | None = None, *, harness: str | None = None, listener_id: str | None = None,
    ) -> None:
        resolved_harness = infer_harness(harness)
        resolved_instance = infer_instance_id(resolved_harness, self.node_id, instance_id)
        record_path = self.path(resolved_instance)
        try:
            with FileLock(record_path.with_suffix(".lock"), shared_fs=self.shared_fs):
                record = read_json(record_path)
                if not isinstance(record, dict):
                    return
                listeners = self._listeners(record)
                identity = listener_id or record.get("listenerId") or "legacy"
                if identity not in listeners or not self._owns_listener(listeners[identity]):
                    return
                del listeners[identity]
                now = time.time()
                record["lastSeen"] = now
                record["activitySeen"] = now
                self._publish_listeners(record, listeners)
                atomic_json(record_path, record)
        except (ValueError, OSError):
            pass

    def refresh_listener(self, listener: dict) -> None:
        path = self.path(listener["instanceId"])
        try:
            with FileLock(path.with_suffix(".lock"), shared_fs=self.shared_fs):
                record = read_json(path)
                if not isinstance(record, dict):
                    return
                listeners = self._listeners(record)
                entry = listeners.get(listener["listenerId"])
                if entry is not None and self._owns_listener(entry):
                    entry["listenerSeen"] = time.time()
                    self._publish_listeners(record, listeners)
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
            last_seen = self._last_activity(rec)
            ttl = float(rec.get("ttl") or DEFAULT_PRESENCE_TTL)
            age = max(0.0, current_now - last_seen)
            status = "stale"
            live = [listener for listener in self._listeners(rec).values() if self._listener_alive(listener, current_now)]
            if live:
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
                **({"doorbell": live[-1]["doorbell"]} if live and "doorbell" in live[-1] else {}),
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
                if any(self._listener_alive(listener, now) for listener in self._listeners(rec).values()):
                    return None
                last_seen = self._last_activity(rec)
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
