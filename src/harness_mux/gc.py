"""Safe garbage collection for stale mutation receipts, finished watches, and optional inbox trimming."""
from __future__ import annotations

from contextlib import contextmanager
import math
from pathlib import Path
import time

import psutil

from .config import ConfigUsageError, default_local_node_id
from .inbox import InboxStore
from .presence import PresenceStore
from .state import FileLock, read_json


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


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    return psutil.pid_exists(pid)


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
    dry_run: bool = False,
    now: float | None = None,
) -> dict:
    """Clean expired receipts/watches without touching mail, cursors, or active locks."""
    validate_gc_days(max_age_days, trim_inbox_days)
    current_time = time.time() if now is None else now
    cutoff = current_time - max_age_days * 86400.0

    receipts_removed = 0
    watches_removed = 0
    commits_removed = 0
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
                if not ok or (isinstance(data, dict) and data.get("state") == "pending"):
                    skipped_active += 1
                    continue
                if bus_only and (not isinstance(data, dict) or data.get("storage") != "bus"):
                    continue
                receipts_removed += remove(path)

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
        "watchesFilesRemoved": watches_removed,
        "commitsFilesRemoved": commits_removed,
        "presenceFilesRemoved": presence_removed,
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
        f"- Watches files removed: {data['watchesFilesRemoved']}",
        f"- Commit tokens removed: {data['commitsFilesRemoved']}",
        f"- Inbox events trimmed: {data['inboxEventsTrimmed']} (across {data['inboxChannelsTrimmed']} channels)",
        f"- Space freed: {kb:.1f} KiB ({data['bytesFreed']} bytes) | skippedActive={data['skippedActive']}",
        f"- Preserved untouched: {', '.join(data['preserved'])}",
    ]
    return "\n".join(lines)
