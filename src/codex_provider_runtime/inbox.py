"""Append-only file-backed inboxes, zero-polling AF_UNIX doorbells, and consumer cursors."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import uuid

from .mail import closest_matches
from .state import FileLock, append_jsonl, atomic_json, decode_jsonl, key, locked, private_dir, read_json


UNIX_DGRAM_SUPPORTED = os.name != "nt" and hasattr(socket, "AF_UNIX")
_MARKER_BOUNDARY_CHARS = frozenset(" \t:|]-),.;!?")
MAX_INBOX_EVENT_BYTES = 16 * 1024


class ConsumerBusyError(RuntimeError):
    """Another wait process already holds the lease for this consumer."""


class InboxUsageError(ValueError):
    """Semantic validation error for inbox operations (maps to CLI exit code 2)."""


def validate_name(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or len(cleaned) > 128 or any(ord(ch) < 32 for ch in cleaned):
        raise InboxUsageError(f"Invalid {label}: must be 1-128 printable characters")
    return cleaned


def extract_non_fenced_lines(text: str) -> list[str]:
    """Return lines outside Markdown triple-backtick or triple-tilde code fences."""
    lines: list[str] = []
    fence: str | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.lstrip()
        if fence is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                continue
            lines.append(raw_line)
        elif stripped.startswith(fence):
            fence = None
    return lines


def match_markers(text: str, markers: list[str], *, mode: str = "line") -> list[tuple[str, str]]:
    """Match configured markers in agent message text.

    In ``line`` mode (default), only lines outside Markdown code fences that start
    with the marker token match, preventing accidental triggers from inline prose
    mentions or quoted examples.
    """
    if not text or not markers:
        return []
    matches: list[tuple[str, str]] = []
    if mode == "substring":
        for marker in markers:
            if marker and marker in text:
                line = next((ln.strip() for ln in text.splitlines() if marker in ln), marker)
                matches.append((marker, line))
        return matches

    for raw_line in extract_non_fenced_lines(text):
        candidate = raw_line.strip()
        if not candidate:
            continue
        for marker in markers:
            if not marker or not candidate.startswith(marker):
                continue
            if len(candidate) == len(marker) or candidate[len(marker)] in _MARKER_BOUNDARY_CHARS:
                matches.append((marker, candidate))
                break
    return matches


def doorbell_prefix(channel: str) -> str:
    return f"ibx-{key(channel)[:8]}-"


def poke_doorbells(run_dir: Path, channel: str) -> int:
    """Best-effort wake all active AF_UNIX DGRAM doorbells for ``channel``."""
    if not UNIX_DGRAM_SUPPORTED or not run_dir.is_dir():
        return 0
    prefix = doorbell_prefix(channel)
    notified = 0
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        for path in run_dir.glob(f"{prefix}*.sock"):
            try:
                sock.sendto(b"1", str(path))
                notified += 1
            except ConnectionRefusedError:
                # Only remove provably dead listener sockets.
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            except (FileNotFoundError, BlockingIOError, OSError):
                continue
    finally:
        sock.close()
    return notified


class InboxDoorbell:
    """Zero-polling AF_UNIX DGRAM listener on POSIX; hybrid stat-wake for shared bus; stat-polling fallback on Windows."""

    def __init__(
        self,
        run_dir: Path,
        state_dir: Path,
        channels: list[str],
        *,
        poll_interval: float = 0.25,
        hybrid_poll: bool = False,
    ):
        self.run_dir = run_dir
        self.state_dir = state_dir
        self.channels = list(dict.fromkeys(validate_name(ch, "channel") for ch in channels))
        self.poll_interval = poll_interval
        self.hybrid_poll = bool(hybrid_poll)
        self.event = asyncio.Event()
        self._sockets: list[tuple[socket.socket, Path]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._snapshots: dict[str, tuple[int, int, int, int]] = {}

    @property
    def socket_paths(self) -> list[str]:
        return [str(p) for _, p in self._sockets]

    def _jsonl_path(self, channel: str) -> Path:
        return self.state_dir / "inboxes" / f"{key(channel)}.jsonl"

    def _meta_path(self, channel: str) -> Path:
        return self.state_dir / "inboxes" / f"{key(channel)}.meta.json"

    def _stat_snapshot(self, channel: str) -> tuple[int, int, int, int]:
        try:
            st1 = self._jsonl_path(channel).stat()
            s1, m1 = st1.st_size, st1.st_mtime_ns
        except FileNotFoundError:
            s1, m1 = 0, 0
        try:
            st2 = self._meta_path(channel).stat()
            s2, m2 = st2.st_size, st2.st_mtime_ns
        except FileNotFoundError:
            s2, m2 = 0, 0
        return (s1, m1, s2, m2)

    async def __aenter__(self):
        self._loop = asyncio.get_running_loop()
        if UNIX_DGRAM_SUPPORTED:
            private_dir(self.run_dir)
            for channel in self.channels:
                sock_path = self.run_dir / f"{doorbell_prefix(channel)}{os.getpid()}-{uuid.uuid4().hex[:6]}.sock"
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.setblocking(False)
                try:
                    sock.bind(str(sock_path))
                    os.chmod(sock_path, 0o600)
                except BaseException:
                    sock.close()
                    with suppress(OSError):
                        sock_path.unlink(missing_ok=True)
                    raise
                self._sockets.append((sock, sock_path))
                self._loop.add_reader(sock.fileno(), self._on_readable, sock)
        if not UNIX_DGRAM_SUPPORTED or self.hybrid_poll:
            for channel in self.channels:
                self._snapshots[channel] = self._stat_snapshot(channel)
        return self

    def _on_readable(self, sock: socket.socket):
        while True:
            try:
                sock.recv(1024)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
        self.event.set()

    def _check_stat_changes(self) -> bool:
        changed = False
        for channel in self.channels:
            current = self._stat_snapshot(channel)
            if current != self._snapshots.get(channel):
                self._snapshots[channel] = current
                changed = True
        return changed

    async def wait(self, timeout: float | None = None) -> bool:
        if UNIX_DGRAM_SUPPORTED and not self.hybrid_poll:
            try:
                if timeout is None:
                    await self.event.wait()
                else:
                    await asyncio.wait_for(self.event.wait(), timeout)
                self.event.clear()
                return True
            except asyncio.TimeoutError:
                return False

        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            if self._check_stat_changes() or self.event.is_set():
                self.event.clear()
                return True
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                sleep_for = min(self.poll_interval, remaining)
            else:
                sleep_for = self.poll_interval
            if UNIX_DGRAM_SUPPORTED:
                try:
                    await asyncio.wait_for(self.event.wait(), sleep_for)
                    self.event.clear()
                    return True
                except asyncio.TimeoutError:
                    continue
            else:
                await asyncio.sleep(sleep_for)

    async def __aexit__(self, *_):
        for sock, sock_path in self._sockets:
            if self._loop is not None:
                with suppress(Exception):
                    self._loop.remove_reader(sock.fileno())
            with suppress(OSError):
                sock.close()
            with suppress(OSError):
                sock_path.unlink(missing_ok=True)
        self._sockets.clear()


class InboxStore:
    """Append-only JSONL inbox channels with monotonic high-watermark sequence numbers."""

    def __init__(self, state_dir: Path, run_dir: Path, *, shared_fs: bool = False):
        self.state_dir = state_dir
        self.run_dir = run_dir
        self.shared_fs = bool(shared_fs)
        self.root = state_dir / "inboxes"

    def events_path(self, channel: str) -> Path:
        return self.root / f"{key(validate_name(channel, 'channel'))}.jsonl"

    def meta_path(self, channel: str) -> Path:
        return self.root / f"{key(validate_name(channel, 'channel'))}.meta.json"

    def lock_path(self, channel: str) -> Path:
        return self.root / f"{key(validate_name(channel, 'channel'))}.lock"

    def known_channels(self) -> list[str]:
        if not self.root.is_dir():
            return []
        names: set[str] = set()
        for meta_file in self.root.glob("*.meta.json"):
            try:
                meta = read_json(meta_file)
            except (json.JSONDecodeError, OSError):
                continue
            if isinstance(meta, dict) and isinstance(meta.get("channel"), str) and meta["channel"].strip():
                names.add(meta["channel"])
        return sorted(names)

    def _read_lines(self, channel: str) -> list[dict]:
        path = self.events_path(channel)
        if not path.is_file():
            return []
        rows: list[dict] = []
        with path.open("rb") as stream:
            for raw in stream:
                parsed = decode_jsonl(raw)
                if parsed is not None and isinstance(parsed.get("seq"), int):
                    rows.append(parsed)
        return rows

    def _meta_seq(self, channel: str) -> int:
        meta = read_json(self.meta_path(channel), {}) or {}
        return int(meta.get("lastSeq") or 0)

    def latest_seq(self, channel: str) -> int:
        high = self._meta_seq(channel)
        # Appends and trims preserve order. Recover an append that reached disk
        # before its metadata update by finding the last readable row.
        try:
            stream = self.events_path(channel).open("rb")
        except FileNotFoundError:
            return high
        with stream:
            pos = stream.seek(0, os.SEEK_END)
            partial = b""
            while pos:
                end = pos
                pos = max(0, end - 8192)
                stream.seek(pos)
                lines = (stream.read(end - pos) + partial).split(b"\n")
                if pos:
                    partial = lines.pop(0)
                for raw in reversed(lines):
                    row = decode_jsonl(raw)
                    if row is not None and isinstance(row.get("seq"), int):
                        return max(high, row["seq"])
        return high

    async def push(
        self,
        channel: str,
        *,
        kind: str,
        summary: str,
        sender: str | None = None,
        thread_id: str | None = None,
        phase: str | None = None,
        details_path: str | None = None,
        payload=None,
        request_id: str | None = None,
    ) -> dict:
        channel = validate_name(channel, "channel")
        kind = validate_name(kind, "kind")
        if not summary or not summary.strip():
            raise InboxUsageError("Inbox summary must be non-empty")
        ch_key = key(channel)
        private_dir(self.root)
        new_channel_warning: str | None = None
        async with locked(self.lock_path(channel), timeout=30, shared_fs=self.shared_fs):
            existed = self.meta_path(channel).is_file() or self.events_path(channel).is_file()
            if not existed:
                existing = self.known_channels()
                similar = closest_matches(channel, existing)
                if similar:
                    new_channel_warning = (
                        f"Created new inbox channel '{channel}'; similar existing channel(s): {', '.join(similar)}"
                    )
            seq = self.latest_seq(channel) + 1
            now = time.time()
            record: dict = {
                "id": f"ibx:{ch_key[:8]}:{seq}",
                "seq": seq,
                "ts": now,
                "channel": channel,
                "kind": kind,
                "summary": summary,
            }
            if sender is not None:
                record["sender"] = sender
            if thread_id is not None:
                record["threadId"] = thread_id
            if phase is not None:
                record["phase"] = phase
            if details_path is not None:
                record["detailsPath"] = details_path
            if payload is not None:
                record["payload"] = payload
            if request_id is not None:
                record["requestId"] = request_id
            serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            if len(serialized.encode("utf-8")) > MAX_INBOX_EVENT_BYTES:
                raise InboxUsageError(
                    f"Inbox event exceeds {MAX_INBOX_EVENT_BYTES} bytes; write large content to a workspace file and pass --details-path instead"
                )
            append_jsonl(self.events_path(channel), [serialized])
            atomic_json(self.meta_path(channel), {"channel": channel, "lastSeq": seq, "updatedAt": now})
        notified = poke_doorbells(self.run_dir, channel)
        result = {**record, "notifiedListeners": notified}
        if new_channel_warning is not None:
            result["warning"] = new_channel_warning
        return result

    def trim_before(self, channel: str, cutoff_ts: float, *, dry_run: bool = False) -> dict:
        """Trim events older than cutoff_ts while strictly preserving high-watermark lastSeq."""
        channel = validate_name(channel, "channel")
        events_file = self.events_path(channel)
        if not events_file.is_file():
            return {"channel": channel, "removedEvents": 0, "keptEvents": 0, "bytesFreed": 0}
        with FileLock(self.lock_path(channel), timeout=30, shared_fs=self.shared_fs):
            if not events_file.is_file():
                return {"channel": channel, "removedEvents": 0, "keptEvents": 0, "bytesFreed": 0}
            old_size = events_file.stat().st_size
            rows = self._read_lines(channel)
            high = max(self._meta_seq(channel), max((row["seq"] for row in rows), default=0))
            kept = [row for row in rows if float(row.get("ts") or 0) >= cutoff_ts]
            removed = len(rows) - len(kept)
            if removed <= 0:
                return {"channel": channel, "removedEvents": 0, "keptEvents": len(rows), "bytesFreed": 0}
            rendered = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in kept)
            new_size = len(rendered.encode("utf-8"))
            bytes_freed = max(0, old_size - new_size)
            if not dry_run:
                fd, tmp_name = tempfile.mkstemp(prefix=".trim-", dir=events_file.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        stream.write(rendered)
                        stream.flush()
                        os.fsync(stream.fileno())
                    # Persist the high-watermark before discarding any rows.
                    atomic_json(self.meta_path(channel), {"channel": channel, "lastSeq": high, "updatedAt": time.time()})
                    os.replace(tmp_name, events_file)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
            return {"channel": channel, "removedEvents": removed, "keptEvents": len(kept), "bytesFreed": bytes_freed}

    def read(
        self,
        channel: str,
        *,
        after_seq: int = 0,
        kinds: list[str] | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict], int]:
        channel = validate_name(channel, "channel")
        high = self._meta_seq(channel)
        rows = self._read_lines(channel)
        if rows:
            high = max(high, max(r["seq"] for r in rows))
        kind_set = set(kinds) if kinds else None
        matched = [
            row
            for row in rows
            if row["seq"] > after_seq and (kind_set is None or row.get("kind") in kind_set)
        ]
        if limit is not None and limit >= 0:
            matched = matched[-limit:] if limit > 0 else []
        return matched, high


def format_inbox_list_text(data: dict) -> str:
    cursor_part = f" | cursorSeq={data['cursorSeq']}" if data.get("cursorSeq") is not None else ""
    lines = [
        f"Inbox | channel={data['channel']} | lastSeq={data['lastSeq']}{cursor_part}",
    ]
    messages = data.get("messages") or []
    if not messages:
        lines.append("(empty)")
        return "\n".join(lines)
    for item in messages:
        ts_str = datetime.fromtimestamp(item["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if item.get("ts") else "-"
        sender = f" from={item['sender']}" if item.get("sender") else ""
        lines.append(f"- #{item['seq']} [{item['kind']}] ({ts_str}){sender} | {item['summary']}")
        if item.get("detailsPath"):
            lines.append(f"    details={item['detailsPath']}")
    return "\n".join(lines)


class CursorStore:
    """Unified consumer watermark store, epoch-capable lease, and two-phase commit staging."""

    def __init__(self, state_dir: Path, run_dir: Path, *, shared_fs: bool = False, node_id: str = "local"):
        self.state_dir = state_dir
        self.run_dir = run_dir
        self.shared_fs = bool(shared_fs)
        self.node_id = node_id
        self.root = state_dir / "cursors"

    def path(self, consumer: str) -> Path:
        return self.root / f"{key(validate_name(consumer, 'consumer'))}.json"

    def lock_path(self, consumer: str) -> Path:
        return self.root / f"{key(validate_name(consumer, 'consumer'))}.lock"

    def lease_meta_path(self, consumer: str) -> Path:
        return self.root / f"consumer-{key(validate_name(consumer, 'consumer'))}.lease.json"

    def load(self, consumer: str) -> dict:
        consumer = validate_name(consumer, "consumer")
        raw = read_json(self.path(consumer))
        if not isinstance(raw, dict):
            return {"consumer": consumer, "inboxes": {}, "threads": {}}
        data = copy.deepcopy(raw)
        data["consumer"] = consumer
        data.setdefault("inboxes", {})
        data.setdefault("threads", {})
        return data

    def save_sync(self, consumer: str, data: dict) -> None:
        consumer = validate_name(consumer, "consumer")
        payload = copy.deepcopy(data)
        payload["consumer"] = consumer
        payload["updatedAt"] = time.time()
        with FileLock(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
            atomic_json(self.path(consumer), payload)

    async def save(self, consumer: str, data: dict) -> None:
        consumer = validate_name(consumer, "consumer")
        payload = copy.deepcopy(data)
        payload["consumer"] = consumer
        payload["updatedAt"] = time.time()
        async with locked(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
            atomic_json(self.path(consumer), payload)

    async def ack_inbox(self, consumer: str, channel: str, seq: int) -> dict:
        consumer = validate_name(consumer, "consumer")
        channel = validate_name(channel, "channel")
        if seq < 0:
            raise ValueError("Sequence number must be nonnegative")
        async with locked(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
            data = self.load(consumer)
            data["inboxes"][channel] = {"lastSeq": seq}
            data["updatedAt"] = time.time()
            atomic_json(self.path(consumer), data)
            return {"consumer": consumer, "channel": channel, "lastSeq": seq}

    async def anchor_thread(
        self,
        consumer: str,
        thread_id: str,
        *,
        baseline_turn_id: str | None,
        acked_state: dict | None = None,
        seen_item_counts: dict[str, int] | None = None,
    ) -> dict:
        consumer = validate_name(consumer, "consumer")
        async with locked(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
            data = self.load(consumer)
            entry = {
                "baselineTurnId": baseline_turn_id,
                "seenItemCounts": dict(seen_item_counts or {}),
                "ackedState": acked_state,
                "disconnected": False,
            }
            data["threads"][thread_id] = entry
            data["updatedAt"] = time.time()
            atomic_json(self.path(consumer), data)
            return entry

    def _require_lease(self, consumer: str, lease_id: str) -> None:
        record = read_json(self.lease_meta_path(consumer), {}) or {}
        if record.get("leaseId") != lease_id:
            raise ConsumerBusyError(f"Consumer '{consumer}' wait lease has been superseded")

    def verify_lease(self, consumer: str, lease_id: str) -> None:
        with FileLock(self.lock_path(consumer), shared_fs=self.shared_fs):
            self._require_lease(consumer, lease_id)

    @staticmethod
    def _changes(baseline: dict, working_cursor: dict) -> dict:
        return {
            section: {
                name: {"before": baseline[section].get(name), "after": value}
                for name, value in working_cursor[section].items()
                if value != baseline[section].get(name)
            }
            for section in ("inboxes", "threads")
        }

    def _merge_changes(self, consumer: str, current: dict, changes: dict) -> None:
        changed = False
        for section in ("inboxes", "threads"):
            for name, change in changes.get(section, {}).items():
                if current[section].get(name) == change["before"]:
                    current[section][name] = change["after"]
                    changed = True
        if changed:
            current["updatedAt"] = time.time()
            atomic_json(self.path(consumer), current)

    def commit_changes(self, consumer: str, lease_id: str, baseline: dict, working_cursor: dict) -> None:
        changes = self._changes(baseline, working_cursor)
        with FileLock(self.lock_path(consumer), shared_fs=self.shared_fs):
            self._require_lease(consumer, lease_id)
            self._merge_changes(consumer, self.load(consumer), changes)

    def stage_commit(
        self, local_state_dir: Path, consumer: str, lease_id: str, baseline: dict, working_cursor: dict,
    ) -> str:
        """Stage cursor changes and their baselines for a two-phase wait commit."""
        token = f"cmt-{uuid.uuid4().hex}"
        commit_path = local_state_dir / "commits" / f"{token}.json"
        changes = self._changes(baseline, working_cursor)
        with FileLock(self.lock_path(consumer), shared_fs=self.shared_fs):
            self._require_lease(consumer, lease_id)
            atomic_json(commit_path, {
                "token": token,
                "consumer": consumer,
                "leaseId": lease_id,
                "changes": changes,
                "stagedAt": time.time(),
                "committed": False,
            })
        return token

    async def apply_commit(self, local_state_dir: Path, token: str) -> dict:
        """Atomically apply a previously staged two-phase wait commit token (idempotent)."""
        cleaned = (token or "").strip()
        if not cleaned or not cleaned.startswith("cmt-") or any(ch in cleaned for ch in "/\\.."):
            raise InboxUsageError("Invalid commit token")
        commit_path = local_state_dir / "commits" / f"{cleaned}.json"
        async with locked(commit_path.with_suffix(".lock"), timeout=30):
            record = read_json(commit_path)
            if not isinstance(record, dict) or not record.get("consumer"):
                raise InboxUsageError(f"Unknown or expired commit token: {cleaned}")
            if record.get("committed"):
                return {"token": cleaned, "consumer": record["consumer"], "committed": True, "alreadyCommitted": True}
            consumer = record["consumer"]
            async with locked(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
                current = self.load(consumer)
                lease_id = record.get("leaseId")
                if lease_id:
                    self._require_lease(consumer, lease_id)
                    changes = record["changes"]
                else:
                    # Pre-0.4.2 tokens carried full snapshots. Fence them against
                    # cursor updates and newer leases when the original baseline is absent.
                    lease = read_json(self.lease_meta_path(consumer), {}) or {}
                    updated_at = max(current.get("updatedAt", 0), lease.get("updatedAt", 0))
                    if updated_at > record.get("stagedAt", 0):
                        raise InboxUsageError(f"Stale commit token: {cleaned}")
                    staged = record.get("cursor") or {}
                    inboxes = {
                        ch: state for ch, state in (staged.get("inboxes") or {}).items()
                        if isinstance(state, dict) and state.get("lastSeq", 0) >=
                        (current["inboxes"].get(ch) or {}).get("lastSeq", 0)
                    }
                    changes = self._changes(current, {
                        "inboxes": inboxes,
                        "threads": {
                            tid: state for tid, state in (staged.get("threads") or {}).items()
                            if isinstance(state, dict)
                        },
                    })
                self._merge_changes(consumer, current, changes)
            record["committed"] = True
            record["committedAt"] = time.time()
            atomic_json(commit_path, record)
            return {"token": cleaned, "consumer": consumer, "committed": True, "alreadyCommitted": False}

    @asynccontextmanager
    async def lease(self, consumer: str, *, epoch: int | None = None, stale_after: float = 3600.0):
        consumer = validate_name(consumer, "consumer")
        import psutil

        meta_path = self.lease_meta_path(consumer)
        lock_path = self.lock_path(consumer)
        lease_id = uuid.uuid4().hex
        now = time.time()
        my_epoch = int(epoch) if epoch is not None else int(now * 1000)
        try:
            my_boot = float(psutil.boot_time())
        except Exception:
            my_boot = 0.0

        async with locked(lock_path, timeout=15, shared_fs=self.shared_fs):
            existing = read_json(meta_path)
            if isinstance(existing, dict) and existing.get("active"):
                ex_epoch = int(existing.get("epoch") or 0)
                ex_node = existing.get("node")
                ex_pid = existing.get("pid")
                ex_boot = float(existing.get("bootTime") or 0.0)
                ex_updated = float(existing.get("updatedAt") or 0.0)
                same_node = ex_node == self.node_id
                alive = True
                if same_node:
                    same_boot = my_boot == 0.0 or ex_boot == 0.0 or abs(my_boot - ex_boot) < 5.0
                    alive = same_boot and isinstance(ex_pid, int) and ex_pid > 0 and psutil.pid_exists(ex_pid)
                else:
                    alive = (now - ex_updated) < stale_after
                if alive:
                    # Strictly higher explicit epoch from the same consumer cleanly preempts
                    # stale/orphaned leases after half-open network partitions.
                    can_preempt = epoch is not None and my_epoch > ex_epoch
                    if not can_preempt:
                        raise ConsumerBusyError(
                            f"Consumer '{consumer}' is already locked by another wait process "
                            f"(node={ex_node}, epoch={ex_epoch})"
                        )
            atomic_json(meta_path, {
                "consumer": consumer,
                "leaseId": lease_id,
                "epoch": my_epoch,
                "node": self.node_id,
                "pid": os.getpid(),
                "bootTime": my_boot,
                "updatedAt": now,
                "active": True,
            })
        try:
            yield lease_id
        finally:
            with suppress(Exception):
                async with locked(lock_path, timeout=5, shared_fs=self.shared_fs):
                    current = read_json(meta_path)
                    if isinstance(current, dict) and current.get("leaseId") == lease_id:
                        current["active"] = False
                        current["releasedAt"] = time.time()
                        atomic_json(meta_path, current)
