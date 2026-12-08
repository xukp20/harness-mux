"""Append-only file-backed inboxes, best-effort AF_UNIX doorbells, and consumer cursors."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import time
import uuid

from .config import default_local_node_id, validate_doorbell_mode
from .mail import closest_matches
from .presence import PresenceStore, pid_namespace
from .state import (
    FileLock,
    append_jsonl,
    atomic_json,
    atomic_replace,
    decode_jsonl,
    detect_network_fs,
    key,
    locked,
    open_shared_read,
    private_dir,
    read_json,
)


UNIX_DGRAM_SUPPORTED = os.name == "posix" and hasattr(socket, "AF_UNIX")
_MARKER_BOUNDARY_CHARS = frozenset(" \t:|]-),.;!?")
MAX_INBOX_EVENT_BYTES = 16 * 1024


class ConsumerBusyError(RuntimeError):
    """Another wait process already holds the lease for this consumer."""


class InboxUsageError(ValueError):
    """Semantic validation error for inbox operations (maps to CLI exit code 2)."""


def _epoch_is_newer(candidate: int, previous: int) -> bool:
    """Compare wall-clock epochs across the millisecond and microsecond formats."""
    if 10**11 <= candidate < 10**14 <= previous < 10**17:
        candidate *= 1_000
    elif 10**11 <= previous < 10**14 <= candidate < 10**17:
        previous *= 1_000
    return candidate > previous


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


def poke_doorbells(run_dir: Path, channel: str, *, bus_dir: Path | None = None, node_id: str | None = None,
                   legacy_dir: Path | None = None) -> int:
    """Ring receiver declarations first, then scan the legacy local directory."""
    if not UNIX_DGRAM_SUPPORTED:
        return 0
    node_id = node_id or default_local_node_id()
    paths = []
    if bus_dir is not None:
        with suppress(OSError):
            paths.extend(PresenceStore(bus_dir, node_id).doorbell_paths(channel))
    for directory in dict.fromkeys((run_dir, legacy_dir)):
        if directory is not None:
            with suppress(OSError):
                paths.extend(directory.glob(f"{doorbell_prefix(channel)}*.sock"))
    notified = 0
    seen = set()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            for path in paths:
                try:
                    target = path.resolve(strict=True)
                    if target in seen or not target.is_socket():
                        continue
                    seen.add(target)
                    identity = path.lstat()
                    try:
                        sock.sendto(b"1", str(path))
                    except ConnectionRefusedError:
                        # Never infer liveness from a PID in another namespace.
                        if path.name.startswith("ibx-"):
                            current = path.lstat()
                            if (current.st_dev, current.st_ino, current.st_uid) == (
                                identity.st_dev, identity.st_ino, os.getuid()
                            ):
                                path.unlink()
                    else:
                        notified += 1
                except (OSError, ValueError, RuntimeError):
                    continue
    except OSError:
        pass  # The event is already durable.
    return notified


def _socket_path_fits(path: Path) -> bool:
    limit = 103 if sys.platform == "darwin" else 107
    return len(os.fsencode(path)) <= limit


def _private_bell_directory(path: Path) -> None:
    if path.resolve() != path.absolute():
        raise OSError(f"Doorbell directory must be a physical path without symlinks: {path}")
    private_dir(path)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or not os.access(path, os.W_OK | os.X_OK)):
        raise OSError(f"Doorbell directory must be writable and private to the current user: {path}")


class InboxDoorbell:
    """File polling guarantees delivery across filesystems and sandbox namespaces."""

    def __init__(
        self,
        run_dir: Path,
        state_dir: Path,
        channels: list[str],
        *,
        poll_interval: float = 0.25,
        hybrid_poll: bool = False,
        mode: str = "auto",
        socket_dir: Path | None = None,
        legacy_dir: Path | None = None,
    ):
        self.run_dir = run_dir
        self.state_dir = state_dir
        self.channels = list(dict.fromkeys(validate_name(ch, "channel") for ch in channels))
        self.poll_interval = poll_interval
        self.shared_bus = hybrid_poll
        self.mode = validate_doorbell_mode(mode)
        self.socket_dir = socket_dir
        self.legacy_dir = legacy_dir
        self.event = asyncio.Event()
        self._socket: socket.socket | None = None
        self._socket_path: Path | None = None
        self._aliases: list[Path] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._snapshots: dict[str, tuple[int, int, int, int]] = {}

    @property
    def socket_paths(self) -> list[str]:
        return [str(self._socket_path)] if self._socket_path is not None else []

    def declaration(self, node_id: str) -> dict:
        if self._socket_path is not None:
            return {"kind": "unix", "host": node_id, "path": str(self._socket_path)}
        return {"kind": "poll", "host": node_id}

    def _stat_snapshot(self, channel: str) -> tuple[int, int, int, int]:
        root = self.state_dir / "inboxes"
        stem = key(channel)
        stamps = []
        for name in (f"{stem}.jsonl", f"{stem}.meta.json"):
            try:
                info = (root / name).stat()
                stamps.extend((info.st_size, info.st_mtime_ns))
            except FileNotFoundError:
                stamps.extend((0, 0))
        return tuple(stamps)

    def _choose_directory(self, name: str) -> Path:
        network = detect_network_fs(self.state_dir, distinguish_local=True)
        if self.mode == "auto" and (network or (network is None and self.shared_bus)):
            raise OSError(f"Automatic datagram doorbells require a local bus: {self.state_dir}")
        if self.socket_dir is not None:
            return self.socket_dir
        in_bus = self.state_dir / ".sock"
        if not network and _socket_path_fits(in_bus / name):
            return in_bus
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if xdg:
            return Path(xdg).expanduser().absolute() / "hmux" / key(str(self.state_dir))[:12]
        return self.run_dir.absolute()

    def _bind(self) -> None:
        suffix = f"{os.getpid()}-{uuid.uuid4().hex[:6]}.sock"
        name = doorbell_prefix(self.channels[0]) + suffix
        directory = self._choose_directory(name)
        path = directory / name
        if not _socket_path_fits(path):
            raise OSError(f"Doorbell socket path is too long: {path}")
        if detect_network_fs(directory, distinguish_local=True):
            raise OSError(f"Doorbell socket directory is on a network filesystem: {directory}")
        _private_bell_directory(directory)
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._socket.setblocking(False)
        self._socket.bind(str(path))
        self._socket_path = path
        os.chmod(path, 0o600)
        self._loop.add_reader(self._socket.fileno(), self._on_readable, self._socket)

        # Old senders scan for a per-channel socket in their local runtime dir.
        # A symlink rings the same listener without creating duplicate readers.
        for directory in dict.fromkeys((self.run_dir, self.legacy_dir)):
            if directory is None:
                continue
            directory = directory.absolute()
            for channel in self.channels:
                alias = directory / (doorbell_prefix(channel) + suffix)
                if alias != path and _socket_path_fits(alias):
                    with suppress(OSError):
                        _private_bell_directory(directory)
                        alias.symlink_to(path)
                        self._aliases.append(alias)

    async def __aenter__(self):
        self._loop = asyncio.get_running_loop()
        self._snapshots = {channel: self._stat_snapshot(channel) for channel in self.channels}
        if UNIX_DGRAM_SUPPORTED and self.mode != "poll" and self.channels:
            try:
                self._bind()
            except (OSError, ValueError, RuntimeError) as error:
                await self.__aexit__()
                if self.mode == "dgram":
                    raise OSError(f"Cannot arm datagram doorbell: {error}") from error
        return self

    def _on_readable(self, sock: socket.socket):
        while True:
            try:
                sock.recv(1024)
            except OSError:
                break
        self.event.set()

    def _check_stat_changes(self) -> bool:
        snapshots = {channel: self._stat_snapshot(channel) for channel in self.channels}
        changed = snapshots != self._snapshots
        self._snapshots = snapshots
        return changed

    async def wait(self, timeout: float | None = None) -> bool:
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            if self._check_stat_changes() or self.event.is_set():
                self.event.clear()
                return True
            remaining = deadline - time.monotonic() if deadline is not None else self.poll_interval
            if remaining <= 0:
                return False
            step = min(self.poll_interval, remaining)
            if self._socket is None:
                await asyncio.sleep(step)
            else:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.event.wait(), step)

    async def __aexit__(self, *_):
        if self._socket is not None:
            with suppress(Exception):
                self._loop.remove_reader(self._socket.fileno())
            self._socket.close()
            self._socket = None
        for path in self._aliases + ([self._socket_path] if self._socket_path is not None else []):
            with suppress(OSError):
                path.unlink(missing_ok=True)
        self._aliases.clear()
        self._socket_path = None


class InboxStore:
    """Append-only JSONL inbox channels with monotonic high-watermark sequence numbers."""

    def __init__(self, state_dir: Path, run_dir: Path, *, shared_fs: bool = False, node_id: str | None = None,
                 legacy_dir: Path | None = None):
        self.state_dir = state_dir
        self.node_id = node_id
        self.legacy_dir = legacy_dir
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

    def _iter_lines(self, channel: str):
        path = self.events_path(channel)
        if not path.is_file():
            return
        with open_shared_read(path, mode="rb") as stream:
            for raw in stream:
                parsed = decode_jsonl(raw)
                if parsed is not None and isinstance(parsed.get("seq"), int):
                    yield parsed

    def _read_lines(self, channel: str) -> list[dict]:
        return list(self._iter_lines(channel))

    def _meta_seq(self, channel: str) -> int:
        meta = read_json(self.meta_path(channel), {}) or {}
        return int(meta.get("lastSeq") or 0)

    def latest_seq(self, channel: str) -> int:
        high = self._meta_seq(channel)
        # Appends and trims preserve order. Recover an append that reached disk
        # before its metadata update by finding the last readable row.
        try:
            stream = open_shared_read(self.events_path(channel), mode="rb")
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
        recover_legacy_request: bool = True,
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
                if recover_legacy_request:
                    # A retained event proves a successful delivery even if the
                    # receipt expired or was written in an older runtime's stateDir.
                    event_fields = record.keys() - {"id", "seq", "ts"}
                    for previous in self._iter_lines(channel):
                        if previous.get("requestId") != request_id:
                            continue
                        payload_fields = event_fields | (previous.keys() - {"id", "seq", "ts"})
                        previous_body = {field: previous.get(field) for field in payload_fields}
                        request_body = {field: record.get(field) for field in payload_fields}
                        options = {"sort_keys": True, "separators": (",", ":")}
                        if json.dumps(previous_body, **options) != json.dumps(request_body, **options):
                            raise InboxUsageError("Request ID already belongs to a different inbox event")
                        return {**previous, "notifiedListeners": 0, "reusedReceipt": True}
            serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            if len(serialized.encode("utf-8")) > MAX_INBOX_EVENT_BYTES:
                raise InboxUsageError(
                    f"Inbox event exceeds {MAX_INBOX_EVENT_BYTES} bytes; write large content to a workspace file and pass --details-path instead"
                )
            append_jsonl(self.events_path(channel), [serialized])
            atomic_json(self.meta_path(channel), {"channel": channel, "lastSeq": seq, "updatedAt": now})
        notified = poke_doorbells(self.run_dir, channel, bus_dir=self.state_dir, node_id=self.node_id,
                                  legacy_dir=self.legacy_dir)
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
        lock_file = self.lock_path(channel)
        if dry_run:
            # Never create lock files or fail on read-only buses during a dry-run preview.
            if lock_file.is_file() and os.access(lock_file, os.W_OK):
                lock_ctx = FileLock(lock_file, timeout=30, shared_fs=self.shared_fs, create=False)
            else:
                lock_ctx = nullcontext()
        else:
            lock_ctx = FileLock(lock_file, timeout=30, shared_fs=self.shared_fs)
        with lock_ctx:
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
                    atomic_replace(tmp_name, events_file)
                finally:
                    if os.path.exists(tmp_name):
                        with suppress(OSError):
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
            return {"consumer": consumer, "inboxes": {}, "threads": {}, "sessions": {}}
        data = copy.deepcopy(raw)
        data["consumer"] = consumer
        data.setdefault("inboxes", {})
        data.setdefault("threads", {})
        data.setdefault("sessions", {})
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

    async def anchor_session(
        self,
        consumer: str,
        session_key: str,
        *,
        node: str,
        harness: str,
        session_id: str,
        last_seq: int = 0,
        log_generation: int = 1,
        only_if_missing: bool = False,
    ) -> dict:
        consumer = validate_name(consumer, "consumer")
        async with locked(self.lock_path(consumer), timeout=30, shared_fs=self.shared_fs):
            data = self.load(consumer)
            existing = data["sessions"].get(session_key)
            if isinstance(existing, dict):
                if only_if_missing:
                    return existing
                prev_seq = int(existing.get("lastSeq") or 0)
                if prev_seq >= int(last_seq):
                    return existing
            entry = {
                "node": node,
                "harness": harness,
                "sessionId": session_id,
                "lastSeq": int(last_seq),
                "logGeneration": int(log_generation),
            }
            data["sessions"][session_key] = entry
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
                name: {"before": (baseline.get(section) or {}).get(name), "after": value}
                for name, value in (working_cursor.get(section) or {}).items()
                if value != (baseline.get(section) or {}).get(name)
            }
            for section in ("inboxes", "threads", "sessions")
        }

    def _merge_changes(self, consumer: str, current: dict, changes: dict) -> None:
        changed = False
        for section in ("inboxes", "threads", "sessions"):
            current.setdefault(section, {})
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
        *, bus_only: bool = False,
    ) -> str:
        """Stage cursor changes and their baselines for a two-phase wait commit."""
        prefix = "cmt-bus-" if bus_only else "cmt-"
        token = prefix + uuid.uuid4().hex
        commit_path = local_state_dir / "commits" / f"{token}.json"
        changes = self._changes(baseline, working_cursor)
        with FileLock(self.lock_path(consumer), shared_fs=self.shared_fs):
            self._require_lease(consumer, lease_id)
            atomic_json(commit_path, {
                "token": token,
                "consumer": consumer,
                "leaseId": lease_id,
                "cursorDir": str(self.state_dir),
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
        async with locked(commit_path.with_suffix(".lock"), timeout=30,
                          shared_fs=self.shared_fs and cleaned.startswith("cmt-bus-")):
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
                        "sessions": {
                            sk: state for sk, state in (staged.get("sessions") or {}).items()
                            if isinstance(state, dict)
                        },
                    })
                self._merge_changes(consumer, current, changes)
            record["committed"] = True
            record["committedAt"] = time.time()
            atomic_json(commit_path, record)
            return {"token": cleaned, "consumer": consumer, "committed": True, "alreadyCommitted": False}

    @asynccontextmanager
    async def lease(
        self,
        consumer: str,
        *,
        epoch: int | None = None,
        fanout_group: str | None = None,
        stale_after: float = 3600.0,
    ):
        consumer = validate_name(consumer, "consumer")
        import psutil

        meta_path = self.lease_meta_path(consumer)
        lock_path = self.lock_path(consumer)
        holder_id = uuid.uuid4().hex
        lease_id = uuid.uuid4().hex
        now = time.time()
        my_epoch = int(epoch) if epoch is not None else int(now * 1000)
        namespace = pid_namespace()
        try:
            my_boot = float(psutil.boot_time())
        except Exception:
            my_boot = 0.0

        async with locked(lock_path, timeout=15, shared_fs=self.shared_fs):
            existing = read_json(meta_path)
            joined_fanout = False
            if (
                fanout_group
                and isinstance(existing, dict)
                and existing.get("fanoutGroup") == fanout_group
                and int(existing.get("epoch") or 0) == my_epoch
                and not _epoch_is_newer(int(existing.get("lastEpoch") or 0), my_epoch)
            ):
                # Sibling branch of the same coordinated multi-node fan-out on a shared bus:
                # allow both concurrent overlap AND late-arriving siblings after an earlier sibling
                # timed out/released, provided no strictly newer epoch has superseded this group.
                lease_id = str(existing.get("leaseId") or lease_id)
                holders = list(existing.get("holders") or [])
                holders.append(holder_id)
                existing["holders"] = holders
                existing["active"] = True
                existing["updatedAt"] = now
                atomic_json(meta_path, existing)
                joined_fanout = True

            if not joined_fanout:
                last_epoch = None
                ex_epoch = 0
                if isinstance(existing, dict):
                    ex_epoch = int(existing.get("epoch") or 0)
                    last_epoch = int(existing.get("lastEpoch", ex_epoch))
                    if _epoch_is_newer(ex_epoch, last_epoch):
                        last_epoch = ex_epoch
                    if epoch is not None and not _epoch_is_newer(my_epoch, last_epoch):
                        raise ConsumerBusyError(
                            f"Consumer '{consumer}' rejected stale epoch {my_epoch}; highest seen is {last_epoch}"
                        )
                if isinstance(existing, dict) and existing.get("active"):
                    ex_node = existing.get("node")
                    ex_pid = existing.get("pid")
                    ex_boot = float(existing.get("bootTime") or 0.0)
                    ex_updated = float(existing.get("updatedAt") or 0.0)
                    same_node = ex_node == self.node_id
                    alive = True
                    same_namespace = namespace and existing.get("pidNamespace") == namespace
                    if same_node and (same_namespace or sys.platform != "linux"):
                        same_boot = my_boot == 0.0 or ex_boot == 0.0 or abs(my_boot - ex_boot) < 5.0
                        alive = same_boot and isinstance(ex_pid, int) and ex_pid > 0 and psutil.pid_exists(ex_pid)
                    else:
                        alive = (now - ex_updated) < stale_after
                    if alive:
                        # Strictly higher explicit epoch from the same consumer cleanly preempts
                        # stale/orphaned leases after half-open network partitions.
                        can_preempt = epoch is not None and _epoch_is_newer(my_epoch, ex_epoch)
                        if not can_preempt:
                            raise ConsumerBusyError(
                                f"Consumer '{consumer}' is already locked by another wait process "
                                f"(node={ex_node}, epoch={ex_epoch})"
                            )
                atomic_json(meta_path, {
                    "consumer": consumer,
                    "leaseId": lease_id,
                    "epoch": my_epoch,
                    "lastEpoch": my_epoch if last_epoch is None or _epoch_is_newer(my_epoch, last_epoch) else last_epoch,
                    "fanoutGroup": fanout_group,
                    "holders": [holder_id],
                    "node": self.node_id,
                    "pid": os.getpid(),
                    "bootTime": my_boot,
                    "pidNamespace": namespace,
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
                        holders = [h for h in (current.get("holders") or []) if h != holder_id]
                        current["holders"] = holders
                        if not holders:
                            current["active"] = False
                            current["releasedAt"] = time.time()
                        atomic_json(meta_path, current)
