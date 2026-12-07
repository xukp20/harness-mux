"""Daemon-free agent presence records stored in the Layer 2 bus directory.

Presence files are written opportunistically whenever an agent arms/disarms a
wait listener or invokes a CPR command. No background heartbeat thread is used.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
import uuid

import psutil

from .compat import env_get
from .state import FileLock, atomic_json, key, read_json


DEFAULT_PRESENCE_TTL = 300.0
VALID_HARNESSES = frozenset({"codex", "claude", "gemini", "script"})


def infer_harness(explicit: str | None = None) -> str:
    raw = (explicit or env_get("HMUX_HARNESS") or "").strip().lower()
    if raw in VALID_HARNESSES:
        return raw
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SANDBOX"):
        return "codex"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("AGY_CONVERSATION_ID") or os.environ.get("GEMINI_CLI"):
        return "gemini"
    return "script"


def infer_instance_id(harness: str, node_id: str, explicit: str | None = None) -> str:
    raw = (
        explicit
        or env_get("HMUX_INSTANCE_ID")
        or os.environ.get("CODEX_THREAD_ID")
        or os.environ.get("AGY_CONVERSATION_ID")
        or ""
    ).strip()
    if raw:
        return f"{harness}:{node_id}:{raw}" if ":" not in raw else raw
    return f"{harness}:{node_id}:pid-{os.getpid()}"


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
                preserve_listener = prev.get("armed") and (
                    prev.get("node") != self.node_id or self._local_listener_alive(prev)
                )
                record = {
                    "agent": agent or prev.get("agent"),
                    "instanceId": resolved_instance,
                    "node": self.node_id,
                    "harness": resolved_harness,
                    "pid": os.getpid(),
                    "bootTime": current_boot_time(),
                    "channels": merged_channels,
                    "armed": bool(armed),
                    "socketPaths": list(socket_paths or []) if armed else [],
                    "lastSeen": now,
                    "ttl": float(ttl),
                }
                if armed:
                    record.update(listenerId=uuid.uuid4().hex, armedAt=now)
                elif preserve_listener:
                    for field in ("node", "pid", "bootTime", "armed", "socketPaths", "listenerId", "ttl"):
                        if field in prev:
                            record[field] = prev[field]
                    record["armedAt"] = prev.get("armedAt", prev.get("lastSeen", now))
                atomic_json(record_path, record)
                return record
        except (ValueError, OSError):
            return None

    @staticmethod
    def _local_listener_alive(record: dict) -> bool:
        local_boot = current_boot_time()
        rec_boot = float(record.get("bootTime") or 0.0)
        same_boot = local_boot == 0.0 or rec_boot == 0.0 or abs(local_boot - rec_boot) < 5.0
        pid = record.get("pid")
        return same_boot and isinstance(pid, int) and pid > 0 and psutil.pid_exists(pid)

    @staticmethod
    def _remote_listener_recent(record: dict, now: float) -> bool:
        armed_at = float(record.get("armedAt") or record.get("lastSeen") or 0.0)
        return now - armed_at <= float(record.get("ttl") or DEFAULT_PRESENCE_TTL)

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
                prev.update(armed=False, socketPaths=[], lastSeen=time.time())
                prev.pop("listenerId", None)
                prev.pop("armedAt", None)
                atomic_json(record_path, prev)
        except (ValueError, OSError):
            pass

    def list_instances(self, *, now: float | None = None) -> list[dict]:
        if not self.root.is_dir():
            return []
        current_now = time.time() if now is None else now
        items: list[dict] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                rec = read_json(path)
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(rec, dict) or not rec.get("instanceId"):
                continue
            last_seen = float(rec.get("lastSeen") or 0.0)
            ttl = float(rec.get("ttl") or DEFAULT_PRESENCE_TTL)
            age = max(0.0, current_now - last_seen)
            is_local = rec.get("node") == self.node_id
            status = "stale"
            if is_local and rec.get("armed"):
                sockets = rec.get("socketPaths") or []
                sock_ok = (not sockets) or any(Path(p).exists() for p in sockets)
                if self._local_listener_alive(rec) and sock_ok:
                    status = "armed"
                elif age <= ttl:
                    status = "recent"
            elif rec.get("armed") and self._remote_listener_recent(rec, current_now):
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
                if rec.get("armed"):
                    if rec.get("node") == self.node_id:
                        if self._local_listener_alive(rec):
                            return None
                    elif self._remote_listener_recent(rec, now):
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
