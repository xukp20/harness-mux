"""Safe garbage collection for stale mutation receipts, finished watches, and optional inbox trimming."""
from __future__ import annotations

from contextlib import contextmanager
import math
from pathlib import Path
import re
import shutil
import time

import psutil

from .config import ConfigUsageError, default_local_node_id, normalize_harness_name
from .drivers.store import SessionOverlayStore
from .inbox import InboxStore
from .presence import PresenceStore
from .state import FileLock, atomic_json, read_json

_TUNNEL_LOG_RE = re.compile(r"^(?P<base>.+)\.log(?:\.\d+)?$")


def _safe_read_json(path: Path):
    try:
        return read_json(path), True
    except (ValueError, OSError):
        return None, False


@contextmanager
def _cleanup_lock(path: Path, *, dry_run: bool, shared_fs: bool = False, legacy_flock: bool = False):
    lock = FileLock(path, timeout=0, create=not dry_run, shared_fs=shared_fs, legacy_flock=legacy_flock)
    try:
        lock.acquire()
    except FileNotFoundError:
        # A dry run may inspect records that have never had a lock file.
        yield dry_run
    except OSError:
        yield False
    else:
        try:
            yield True
        finally:
            lock.release()


def _old_file(path: Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime <= cutoff
    except OSError:
        return False


def validate_gc_days(max_age_days: float, trim_inbox_days: float | None) -> None:
    if not math.isfinite(max_age_days) or max_age_days < 0:
        raise ConfigUsageError("--max-age-days must be finite and nonnegative")
    if trim_inbox_days is not None and (not math.isfinite(trim_inbox_days) or trim_inbox_days < 0):
        raise ConfigUsageError("--trim-inbox-days must be finite and nonnegative")


def _pid_alive(pid: int | None, expected_created: float | None = None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_created is not None and abs(float(proc.create_time()) - float(expected_created)) > 3.0:
            return False
        return True
    except (psutil.Error, OSError):
        return False


def _validate_driver_retention_days(retention_map: dict[str, float] | None) -> dict[str, float]:
    if not retention_map:
        return {}
    out: dict[str, float] = {}
    for raw_k, raw_v in retention_map.items():
        if raw_v is None:
            continue
        if isinstance(raw_v, bool):
            raise ConfigUsageError(f"Invalid logRetentionDays for '{raw_k}': must be finite and nonnegative")
        try:
            days = float(raw_v)
        except (TypeError, ValueError) as exc:
            raise ConfigUsageError(f"Invalid logRetentionDays for '{raw_k}': must be finite and nonnegative") from exc
        if not math.isfinite(days) or days < 0:
            raise ConfigUsageError(f"Invalid logRetentionDays for '{raw_k}': must be finite and nonnegative")
        out[normalize_harness_name(str(raw_k))] = days
    return out


def run_gc(
    state_dir: Path,
    run_dir: Path,
    *,
    bus_dir: Path | None = None,
    bus_only: bool = False,
    shared_fs: bool = False,
    node_id: str | None = None,
    max_age_days: float = 14.0,
    trim_inbox_days: float | None = None,
    driver_log_retention_days: dict[str, float] | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> dict:
    """Clean expired receipts/watches without touching mail, cursors, or active locks."""
    validate_gc_days(max_age_days, trim_inbox_days)
    per_harness_retention = _validate_driver_retention_days(driver_log_retention_days)
    current_time = time.time() if now is None else now
    cutoff = current_time - max_age_days * 86400.0

    receipts_removed = 0
    watches_removed = 0
    commits_removed = 0
    session_logs_removed = 0
    tunnel_logs_removed = 0
    bytes_freed = 0
    skipped_active = 0

    def remove(path: Path) -> int:
        nonlocal bytes_freed
        try:
            size = path.stat().st_size
            if not dry_run:
                path.unlink()
        except OSError:
            return 0
        bytes_freed += size
        return 1

    effective_bus_dir = bus_dir or state_dir
    roots = [effective_bus_dir]
    if not bus_only and state_dir != effective_bus_dir:
        try:
            same_directory = state_dir.samefile(effective_bus_dir)
        except OSError:
            same_directory = state_dir.resolve() == effective_bus_dir.resolve()
        if not same_directory:
            roots.append(state_dir)
    for root in roots:
        for path in sorted((root / "receipts").glob("*.json")):
            if not _old_file(path, cutoff):
                continue
            data, ok = _safe_read_json(path)
            if not ok:
                skipped_active += 1
                continue
            bus_record = isinstance(data, dict) and data.get("storage") == "bus"
            if bus_only and not bus_record:
                continue
            shared_receipts = shared_fs and (root == effective_bus_dir or bus_record)
            with _cleanup_lock(path.with_suffix(".lock"), dry_run=dry_run, shared_fs=shared_receipts,
                               legacy_flock=True) as free:
                if not free:
                    skipped_active += 1
                    continue
                if not _old_file(path, cutoff):
                    continue
                data, ok = _safe_read_json(path)
                if not ok or (
                    isinstance(data, dict)
                    and data.get("state") in {"pending", "running", "delivery_unknown", "uncertain"}
                ):
                    skipped_active += 1
                    continue
                if bus_only and (not isinstance(data, dict) or data.get("storage") != "bus"):
                    continue
                receipts_removed += remove(path)

    # Keep replay evidence until the entire batch is closed. Never age out
    # unacknowledged events or ambiguous deliveries, even with a zero cutoff.
    event_receipts = 0
    if not bus_only:
        for path in (state_dir / "queue-batches").glob("*.json"):
            with _cleanup_lock(path.with_suffix(".lock"), dry_run=dry_run) as free:
                if not free:
                    skipped_active += 1
                    continue
                data, ok = _safe_read_json(path)
                if (not ok or not isinstance(data, dict) or not isinstance(data.get("receipts"), dict)
                        or not isinstance(data.get("batches"), dict)):
                    skipped_active += 1
                    continue
                receipts = data["receipts"]
                expired = [k for k, r in receipts.items() if isinstance(r, dict)
                           and r.get("accepted") is True and type(r.get("ackedAt")) in (int, float)
                           and r["ackedAt"] <= cutoff and isinstance(r.get("batchId"), str)
                           and r["batchId"] not in data["batches"]]
                if expired and not dry_run:
                    before = path.stat().st_size
                    for k in expired:
                        del receipts[k]
                    atomic_json(path, data)
                    bytes_freed += max(0, before - path.stat().st_size)
                event_receipts += len(expired)

    watches_dir = state_dir / "watches"
    watch_paths = set()
    if not bus_only:
        watch_paths.update(watches_dir.glob("*.json"))
        watch_paths.update(path.with_suffix(".json") for path in watches_dir.glob("*.log"))
    for path in sorted(watch_paths):
        log = path.with_suffix(".log")
        candidate = path if path.exists() else log
        if not _old_file(candidate, cutoff):
            continue
        with _cleanup_lock(path.with_suffix(".launch.lock"), dry_run=dry_run) as launch_free:
            if not launch_free:
                skipped_active += 1
                continue
            with _cleanup_lock(path.with_suffix(".lock"), dry_run=dry_run) as free:
                if not free:
                    skipped_active += 1
                    continue
                if not path.exists():
                    if _old_file(log, cutoff):
                        watches_removed += remove(log)
                    continue
                if not _old_file(path, cutoff):
                    continue
                data, ok = _safe_read_json(path)
                if not ok or (isinstance(data, dict) and (
                    data.get("state") == "pending"
                    or (data.get("state") == "running" and _pid_alive(data.get("pid")))
                )):
                    skipped_active += 1
                    continue
                if remove(path):
                    watches_removed += 1 + remove(log)

    for root in roots:
        for path in sorted((root / "commits").glob("*.json")):
            bus_token = path.name.startswith("cmt-bus-")
            if (bus_only and not bus_token) or not _old_file(path, cutoff):
                continue
            with _cleanup_lock(path.with_suffix(".lock"), dry_run=dry_run,
                               shared_fs=bus_token and shared_fs) as free:
                if not free:
                    skipped_active += 1
                    continue
                if not _old_file(path, cutoff):
                    continue
                _, ok = _safe_read_json(path)
                if ok:
                    commits_removed += remove(path)
                else:
                    skipped_active += 1

    presence_removed, presence_bytes = PresenceStore(effective_bus_dir, node_id or default_local_node_id(), shared_fs=shared_fs).prune_stale(
        max_age_seconds=max_age_days * 86400.0,
        dry_run=dry_run,
    )
    bytes_freed += presence_bytes

    if not bus_only:
        sessions_root = state_dir / "sessions"
        ephemeral_to_purge: list[tuple[str, str, str | None, int, int]] = []
        if sessions_root.is_dir():
            for harness_dir in sorted(sessions_root.iterdir()):
                if not harness_dir.is_dir() or harness_dir.name.startswith("."):
                    continue
                h_days = per_harness_retention.get(harness_dir.name, max_age_days)
                h_cutoff = current_time - h_days * 86400.0
                for sdir in sorted(harness_dir.iterdir()):
                    if not sdir.is_dir() or sdir.name.startswith("."):
                        continue
                    with _cleanup_lock(sdir / "session.lock", dry_run=dry_run) as free:
                        if not free:
                            skipped_active += 1
                            continue
                        meta, ok = _safe_read_json(sdir / "session.json")
                        active = (
                            not ok
                            or (
                                isinstance(meta, dict)
                                and (
                                    meta.get("status") in {"starting", "running"}
                                    or _pid_alive(meta.get("runnerPid"), meta.get("runnerPidCreated"))
                                    or _pid_alive(meta.get("childPid"), meta.get("childPidCreated"))
                                )
                            )
                        )
                        # Always eligible for rotated logs once older than per-harness cutoff
                        for rot in sorted(list(sdir.glob("events.jsonl.*")) + list(sdir.glob("stderr.log.*"))):
                            if _old_file(rot, h_cutoff):
                                session_logs_removed += remove(rot)
                        if active:
                            skipped_active += 1
                            continue
                        if isinstance(meta, dict) and meta.get("ephemeral") is True:
                            ephemeral_cutoff = current_time - min(h_days * 86400.0, 60.0)
                            if _old_file(sdir / "session.json", ephemeral_cutoff):
                                fcount = 0
                                fbytes = 0
                                for child in sdir.rglob("*"):
                                    if child.is_file():
                                        fcount += 1
                                        try:
                                            fbytes += child.stat().st_size
                                        except OSError:
                                            pass
                                ephemeral_to_purge.append(
                                    (harness_dir.name, sdir.name, meta.get("lastTurnId"), fcount, fbytes)
                                )
                                continue
                        for log_file in (sdir / "stderr.log",):
                            if log_file.exists() and _old_file(log_file, h_cutoff):
                                session_logs_removed += remove(log_file)
        if ephemeral_to_purge:
            from .drivers.runner import reconcile_session_liveness

            overlay_store = SessionOverlayStore(state_dir)
            for hname, sid, last_tid, fcount, fbytes in ephemeral_to_purge:
                if dry_run:
                    cur_meta = overlay_store.read_session(hname, sid)
                    if cur_meta and (cur_meta.get("deferredReceipts") or cur_meta.get("activeRequestId")):
                        continue
                    session_logs_removed += fcount
                    bytes_freed += fbytes
                else:
                    reconcile_session_liveness(overlay_store, hname, sid)
                    if overlay_store.purge_session(hname, sid, expected_turn_id=last_tid):
                        session_logs_removed += fcount
                        bytes_freed += fbytes

        tunnels_root = state_dir / "tunnels"
        tunnel_log_dirs = [tunnels_root / "active", tunnels_root / "autostart", tunnels_root]
        for tdir in tunnel_log_dirs:
            if not tdir.is_dir():
                continue
            is_autostart_dir = tdir.name == "autostart"
            for log_file in sorted(tdir.iterdir()):
                if not log_file.is_file():
                    continue
                m_log = _TUNNEL_LOG_RE.match(log_file.name)
                if not m_log or not _old_file(log_file, cutoff):
                    continue
                base = m_log.group("base")
                state_path = tdir / f"{base}.json"
                runtime_candidates = [tdir / "runtime" / f"{base}.json", tdir / f"{base}.runtime.json"]
                lock_path = tdir / f"{base}.lock"
                with _cleanup_lock(lock_path, dry_run=dry_run) as free:
                    if not free:
                        skipped_active += 1
                        continue
                    if not _old_file(log_file, cutoff):
                        continue
                    is_active_tunnel = False
                    if state_path.exists():
                        tdata, ok = _safe_read_json(state_path)
                        if not ok or (
                            isinstance(tdata, dict)
                            and (
                                tdata.get("status") in {"deregister_pending", "cleanup_pending"}
                                or (is_autostart_dir and tdata.get("desired") != "stopped")
                                or _pid_alive(tdata.get("pid"), tdata.get("created"))
                                or _pid_alive(tdata.get("supervisorPid"), tdata.get("supervisorCreated"))
                                or _pid_alive(tdata.get("servicePid"), tdata.get("serviceCreated"))
                            )
                        ):
                            is_active_tunnel = True
                    if not is_active_tunnel:
                        for runtime_path in runtime_candidates:
                            if runtime_path.exists():
                                rdata, rok = _safe_read_json(runtime_path)
                                if runtime_path.parent.name != "runtime" and isinstance(rdata, dict) and ("bridge" in rdata or "remotePort" in rdata):
                                    continue
                                if not rok or (
                                    isinstance(rdata, dict)
                                    and _pid_alive(rdata.get("servicePid"), rdata.get("serviceCreated"))
                                ):
                                    is_active_tunnel = True
                                    break
                    if is_active_tunnel:
                        skipped_active += 1
                        continue
                    tunnel_logs_removed += remove(log_file)

    inbox_trimmed_events = 0
    inbox_channels_trimmed = 0
    if trim_inbox_days is not None:
        inbox_cutoff = current_time - trim_inbox_days * 86400.0
        store = InboxStore(effective_bus_dir, run_dir, shared_fs=shared_fs)
        for channel in store.known_channels():
            res = store.trim_before(channel, inbox_cutoff, dry_run=dry_run)
            if res["removedEvents"] > 0:
                inbox_channels_trimmed += 1
                inbox_trimmed_events += res["removedEvents"]
                bytes_freed += res["bytesFreed"]

    return {
        "stateDir": str(state_dir),
        "busDir": str(effective_bus_dir),
        "busOnly": bus_only,
        "dryRun": dry_run,
        "maxAgeDays": max_age_days,
        "trimInboxDays": trim_inbox_days,
        "receiptsFilesRemoved": receipts_removed,
        "eventReceiptsRemoved": event_receipts,
        "watchesFilesRemoved": watches_removed,
        "commitsFilesRemoved": commits_removed,
        "presenceFilesRemoved": presence_removed,
        "sessionLogsRemoved": session_logs_removed,
        "tunnelLogsRemoved": tunnel_logs_removed,
        "inboxChannelsTrimmed": inbox_channels_trimmed,
        "inboxEventsTrimmed": inbox_trimmed_events,
        "bytesFreed": bytes_freed,
        "skippedActive": skipped_active,
        "preserved": ["mail", "cursors", "initial", "contexts"],
    }


def format_gc_text(data: dict) -> str:
    mode = "DRY RUN" if data["dryRun"] else "APPLIED"
    kb = data["bytesFreed"] / 1024.0
    lines = [
        f"GC [{mode}] | bus={data['busDir']} | maxAgeDays={data['maxAgeDays']}",
        f"- Receipts files removed: {data['receiptsFilesRemoved']}",
        f"- Event receipts removed: {data.get('eventReceiptsRemoved', 0)}",
        f"- Watches files removed: {data['watchesFilesRemoved']}",
        f"- Commit tokens removed: {data['commitsFilesRemoved']}",
        f"- Session logs removed: {data.get('sessionLogsRemoved', 0)}",
        f"- Tunnel logs removed: {data.get('tunnelLogsRemoved', 0)}",
        f"- Inbox events trimmed: {data['inboxEventsTrimmed']} (across {data['inboxChannelsTrimmed']} channels)",
        f"- Space freed: {kb:.1f} KiB ({data['bytesFreed']} bytes) | skippedActive={data['skippedActive']}",
        f"- Preserved untouched: {', '.join(data['preserved'])}",
    ]
    return "\n".join(lines)
