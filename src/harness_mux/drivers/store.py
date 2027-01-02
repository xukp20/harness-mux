"""Node-local session overlay store, exclusive native-session locks, and 3-state receipts."""
from __future__ import annotations

import base64
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any
import uuid

from ..attribution import check_legacy, receipt_fields
from ..config import CANONICAL_HARNESSES, ConfigUsageError, normalize_harness_name
from ..organization import normalize_tags
from ..state import FileLock, atomic_json, key, private_dir, read_json
from .acp_profiles import BUILTIN_ACP_PROFILES
from .base import ACTIVE_SESSION_STATUSES, DriverDeliveryUnknownError

SESSION_SCHEMA_VERSION = 1
DEFAULT_MAX_EVENTS_BYTES = 10 * 1024 * 1024  # 10 MiB before rotation
DEFAULT_MAX_STDERR_BYTES = 2 * 1024 * 1024   # 2 MiB before rotation

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_INVALID_SESSION_ID_CHARS = set('/\\<>:"|?*\x00')
_RECEIPT_STATE_RANK = {
    "pending": 0,
    "running": 1,
    "delivery_unknown": 2,
    "interrupted": 3,
    "finished": 3,
}


def validate_filters(tags: list[str] | None, origin: str | None) -> list[str]:
    if origin not in (None, "external", "hmux", "unknown"):
        raise ConfigUsageError("Expected origin external, hmux or unknown")
    return normalize_tags(tags)


def _organization(record: dict) -> dict:
    org = record.get("organization")
    return org if isinstance(org, dict) else {}


def _public_organization(org: dict) -> dict:
    origin = org.get("origin")
    tags = org.get("tags")
    return {
        "origin": origin if origin in ("external", "hmux") else "unknown",
        "tags": [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
    }


def matches_organization(org: dict, tags: list[str], origin: str | None) -> bool:
    fields = _public_organization(org)
    return (origin is None or fields["origin"] == origin) and all(tag in fields["tags"] for tag in tags)


def validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str):
        raise ConfigUsageError(f"Invalid session ID: {session_id!r}")
    cleaned = session_id.strip()
    if (
        not cleaned
        or cleaned != session_id
        or len(cleaned) > 128
        or cleaned in {".", ".."}
        or ".." in cleaned
        or cleaned.endswith((".", " "))
        or any(ch in _INVALID_SESSION_ID_CHARS or ord(ch) < 32 for ch in cleaned)
    ):
        raise ConfigUsageError(f"Invalid session ID: {session_id!r}")
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_DEVICE_NAMES:
        raise ConfigUsageError(f"Invalid session ID (reserved device name): {session_id!r}")
    return cleaned


def encode_event_cursor(
    *,
    seq: int,
    log_generation: int = 1,
    segment: str | None = None,
    offset: int = 0,
    segment_generation: int | None = None,
) -> str:
    """Encode an opaque, URL-safe read/watch incremental event cursor."""
    payload: dict[str, Any] = {
        "v": 1,
        "seq": max(0, int(seq)),
        "gen": max(1, int(log_generation)),
    }
    if segment is not None:
        payload["seg"] = str(segment)
        payload["off"] = max(0, int(offset))
        if segment_generation is not None:
            payload["sgen"] = int(segment_generation)
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_event_cursor(cursor: str) -> dict[str, Any]:
    """Decode an opaque read/watch cursor produced by `encode_event_cursor`."""
    if not isinstance(cursor, str) or not cursor.strip():
        raise ConfigUsageError("Cursor must be a non-empty opaque token")
    token = cursor.strip()
    padding = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode((token + padding).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ConfigUsageError(f"Invalid --cursor token: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("v") != 1:
        raise ConfigUsageError("Invalid or unsupported --cursor token version")
    seq = obj.get("seq")
    gen = obj.get("gen", 1)
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise ConfigUsageError("Invalid --cursor token: seq must be a nonnegative integer")
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
        raise ConfigUsageError("Invalid --cursor token: gen must be a positive integer")
    out: dict[str, Any] = {"seq": seq, "gen": gen}
    if isinstance(obj.get("seg"), str) and obj["seg"]:
        off = obj.get("off", 0)
        if not isinstance(off, int) or isinstance(off, bool) or off < 0:
            raise ConfigUsageError("Invalid --cursor token: off must be a nonnegative integer")
        out["seg"] = obj["seg"]
        out["off"] = off
        sgen = obj.get("sgen")
        if isinstance(sgen, int) and not isinstance(sgen, bool) and sgen >= 1:
            out["sgen"] = sgen
    return out


def _stable_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SessionOverlayStore:
    """Node-local lightweight runtime overlay for non-Codex driver sessions.

    Layout under `<stateDir>/sessions/<harness>/<sessionId>/`:
      - session.json   : atomic metadata (schemaVersion, sessionId, nativeSessionId, cwd, PIDs, status)
      - events.jsonl   : normalized append-only NDJSON event stream (monotonic `seq` + `logGeneration`)
      - stderr.log     : isolated child stderr (never mixed into NDJSON parsing)
      - session.lock   : per-session advisory FileLock
    """

    def __init__(self, state_dir: Path, *, max_events_bytes: int = DEFAULT_MAX_EVENTS_BYTES):
        self.state_dir = Path(state_dir)
        self.failure_target: dict[str, str | None] | None = None
        self.sessions_root = self.state_dir / "sessions"
        self.receipts_root = self.state_dir / "receipts"
        self.max_events_bytes = max_events_bytes

    def harness_dir(self, harness: str) -> Path:
        canonical = normalize_harness_name(harness)
        if canonical == "codex":
            raise ConfigUsageError("Codex sessions use native app-server SSOT, not SessionOverlayStore")
        return self.sessions_root / canonical

    def session_dir(self, harness: str, session_id: str) -> Path:
        root = self.harness_dir(harness)
        sid = validate_session_id(session_id)
        target = root / sid
        # Verify resolved path stays strictly inside the harness root (guards against alias tricks).
        root_res = root.resolve()
        target_res = target.resolve()
        if target_res.parent != root_res:
            raise ConfigUsageError(f"Invalid session ID (path escapes harness root): {session_id!r}")
        return target

    def meta_path(self, harness: str, session_id: str) -> Path:
        return self.session_dir(harness, session_id) / "session.json"

    def events_path(self, harness: str, session_id: str) -> Path:
        return self.session_dir(harness, session_id) / "events.jsonl"

    def stderr_path(self, harness: str, session_id: str) -> Path:
        return self.session_dir(harness, session_id) / "stderr.log"

    def session_lock_path(self, harness: str, session_id: str) -> Path:
        return self.session_dir(harness, session_id) / "session.lock"

    def native_lock_path(self, harness: str, native_storage_root: str | None, native_session_id: str) -> Path:
        canonical = normalize_harness_name(harness)
        root_key = str(Path(native_storage_root).resolve()) if native_storage_root else "default"
        digest = hashlib.sha256(f"{canonical}\0{root_key}\0{native_session_id}".encode("utf-8")).hexdigest()[:32]
        return self.harness_dir(canonical) / ".native-locks" / f"{digest}.lock"

    @contextmanager
    def lock_session(self, harness: str, session_id: str, *, timeout: float = 15.0):
        private_dir(self.session_dir(harness, session_id))
        with FileLock(self.session_lock_path(harness, session_id), timeout=timeout):
            yield

    @contextmanager
    def lock_native_session(
        self,
        harness: str,
        native_storage_root: str | None,
        native_session_id: str,
        *,
        timeout: float = 0.0,
    ):
        lock_file = self.native_lock_path(harness, native_storage_root, native_session_id)
        private_dir(lock_file.parent)
        with FileLock(lock_file, timeout=timeout):
            yield

    def create_session(
        self,
        harness: str,
        *,
        session_id: str | None = None,
        native_session_id: str | None = None,
        native_storage_root: str | None = None,
        title: str | None = None,
        cwd: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        parent_session_id: str | None = None,
        ephemeral: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id or uuid.uuid4().hex[:16])
        now = time.time()
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else str(Path.cwd().resolve())
        record: dict[str, Any] = {
            "schemaVersion": SESSION_SCHEMA_VERSION,
            "harness": canonical,
            "sessionId": sid,
            "nativeSessionId": native_session_id,
            "nativeStorageRoot": native_storage_root,
            "title": title,
            "cwd": resolved_cwd,
            "provider": provider,
            "model": model,
            "effort": effort,
            "permissionMode": permission_mode,
            "parentSessionId": parent_session_id,
            "ephemeral": bool(ephemeral),
            "status": "idle",
            "createdAt": now,
            "updatedAt": now,
            "turnCount": 0,
            "activeTurnId": None,
            "lastTurnId": None,
            "lastSeq": 0,
            "logGeneration": 1,
            "runnerPid": None,
            "runnerPidCreated": None,
            "childPid": None,
            "childPidCreated": None,
            "childPgid": None,
            "lastExitCode": None,
            "lastError": None,
            "lastAssistantPreview": None,
        }
        if extra:
            record.update(extra)
        with self.lock_session(canonical, sid):
            if self.meta_path(canonical, sid).exists():
                raise ConfigUsageError(f"Session '{sid}' already exists for harness '{canonical}'")
            atomic_json(self.meta_path(canonical, sid), record)
        return record

    def purge_session(
        self,
        harness: str,
        session_id: str,
        *,
        expected_turn_id: str | None = None,
    ) -> bool:
        """Race-safe purge of an inactive session's overlay directory (used for `--ephemeral` and `gc`).

        Unlinks `session.json` while holding `session.lock` after verifying no active or newer turn
        owns the session, so a concurrent `send` can never reserve a turn into a directory about to be deleted.
        """
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id)
        sdir = self.session_dir(canonical, sid)
        if not sdir.exists():
            return False
        mpath = self.meta_path(canonical, sid)
        with self.lock_session(canonical, sid, timeout=5.0):
            cur = self.read_session(canonical, sid)
            if cur is None:
                return False
            if cur.get("status") in ACTIVE_SESSION_STATUSES or cur.get("activeTurnId") is not None:
                return False
            if cur.get("deferredReceipts") or cur.get("activeRequestId") is not None:
                return False
            if expected_turn_id is not None and cur.get("lastTurnId") != expected_turn_id:
                return False
            # Atomically retire session visibility under the same lock used by spawn_detached_turn.
            # Never touch logs/directory if retiring session.json fails (e.g., Windows sharing violation).
            retired = False
            for _ in range(4):
                try:
                    mpath.unlink(missing_ok=True)
                    retired = not mpath.exists()
                    if retired:
                        break
                except OSError:
                    time.sleep(0.05)
            if not retired:
                return False
        # Remove the remaining directory tree after releasing session.lock (Windows-safe).
        try:
            shutil.rmtree(sdir)
            return True
        except OSError:
            for child in list(sdir.iterdir()):
                if child.name == "session.lock":
                    continue
                with suppress(OSError):
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink(missing_ok=True)
            with suppress(OSError):
                (sdir / "session.lock").unlink(missing_ok=True)
            with suppress(OSError):
                sdir.rmdir()
            return not mpath.exists()

    @staticmethod
    def _sanitize_session_record(data: Any) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        if "acpEnv" in data:
            cleaned = dict(data)
            cleaned.pop("acpEnv", None)
            return cleaned
        return data

    @staticmethod
    def public_session(record: dict[str, Any]) -> dict[str, Any]:
        """Project only public organization fields and safe adapter arguments."""
        public = dict(record)
        if public.get("harness") == "agy":
            public.setdefault("backend", "cli")
        for field in ("appProject", "appRequest", "organization", "rawTitle", "clientIds", "lastSentAt", "acpEnv",
                      "acpArgs", "acpCredentials", "acpToken", "acpApiKey", "acpAuth"):
            public.pop(field, None)
        public.update(_public_organization(_organization(record)))
        if "acpCommand" in public:
            command = public["acpCommand"]
            builtin = BUILTIN_ACP_PROFILES.get(str(public.get("acpAgent")))
            if not builtin or command != builtin["command"]:
                public["acpCommand"] = command[:1] if isinstance(command, list) else []
        return public

    def read_session(self, harness: str, session_id: str) -> dict[str, Any] | None:
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id)
        data = read_json(self.meta_path(canonical, sid))
        return self._sanitize_session_record(data)

    def update_session(
        self, harness: str, session_id: str, patch: dict[str, Any], *, _locked: bool = False
    ) -> dict[str, Any]:
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id)

        def _do_update() -> dict[str, Any]:
            current = self.read_session(canonical, sid)
            if current is None:
                raise ConfigUsageError(f"Unknown session '{sid}' for harness '{canonical}'")
            updated = {**current, **patch, "updatedAt": time.time()}
            # The runner reserves each turn once under this lock, after rejecting busy sessions.
            client_id = patch.get("activeRequestId")
            if patch.get("status") == "starting" and client_id:
                org = _organization(current)
                ids = list(org.get("clientIds") or [])
                if client_id not in ids:
                    ids.append(client_id)
                updated["organization"] = {**org, "clientIds": ids, "lastSentAt": int(updated["updatedAt"])}
            atomic_json(self.meta_path(canonical, sid), updated)
            return updated

        if _locked:
            return _do_update()
        with self.lock_session(canonical, sid):
            return _do_update()

    def validate_rename(self, harness: str, session_id: str, title: str) -> None:
        if session_id == "last" or not isinstance(title, str) or not title.strip():
            raise ConfigUsageError("Rename requires a full session ID and a non-empty title")
        if not self.meta_path(harness, session_id).is_file():
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")

    def rename_session(self, harness: str, session_id: str, title: str) -> dict[str, Any]:
        self.validate_rename(harness, session_id, title)
        with self.lock_session(harness, session_id):
            current = self.read_session(harness, session_id)
            if current is None or current.get("sessionId") != session_id:
                raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{harness}'")
            patch: dict[str, Any] = {"title": title}
            if isinstance(current.get("organization"), dict):
                patch["organization"] = {**current["organization"], "rawTitle": title}
            return self.update_session(harness, session_id, patch, _locked=True)

    def _records(self, harness: str | None) -> Iterator[dict[str, Any]]:
        if not self.sessions_root.is_dir():
            return
        harnesses = (
            [normalize_harness_name(harness)]
            if harness and harness != "all"
            else [h for h in CANONICAL_HARNESSES if h != "codex"]
        )
        for h in harnesses:
            hdir = self.sessions_root / h
            if not hdir.is_dir():
                continue
            for child in sorted(hdir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                rec = self._sanitize_session_record(read_json(child / "session.json"))
                if rec is not None:
                    yield rec

    def list_sessions(
        self,
        harness: str | None = None,
        *,
        name: str | None = None,
        provider: str | None = None,
        tags: list[str] | None = None,
        origin: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        required = validate_filters(tags, origin)
        rows = []
        for rec in self._records(harness):
            if provider and rec.get("provider") != provider:
                continue
            org = _organization(rec)
            if name and name != org.get("rawTitle") and name.casefold() not in (rec.get("title") or "").casefold():
                continue
            if (origin or required) and not matches_organization(org, required, origin):
                continue
            rows.append(rec)
        rows.sort(key=lambda r: float(r.get("updatedAt") or 0.0), reverse=True)
        if limit is not None and limit >= 0:
            rows = rows[:limit]
        return [self.public_session(row) for row in rows]

    def find_session(
        self,
        *,
        harness: str | None = None,
        session_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        if session_id:
            sid = validate_session_id(session_id)
            if sid == "last":
                rows = self.list_sessions(harness=harness)
                if not rows:
                    scope_msg = f" for harness '{harness}'" if harness and harness != "all" else ""
                    raise ConfigUsageError(f"No sessions found{scope_msg}")
                return rows[0]

            if harness and harness != "all":
                rec = self.read_session(harness, sid)
                if rec is not None:
                    return self.public_session(rec)
                # Fallback to unique prefix match within the requested harness
                rows = self.list_sessions(harness=harness)
                pref = [r for r in rows if str(r.get("sessionId") or "").startswith(sid)]
                if len(pref) == 1:
                    return pref[0]
                if len(pref) > 1:
                    cands = ", ".join(str(m["sessionId"]) for m in pref[:8])
                    raise ConfigUsageError(
                        f"Ambiguous session prefix '{sid}' for harness '{harness}' "
                        f"(matches: {cands}); specify a longer prefix or full session ID"
                    )
                raise ConfigUsageError(f"Unknown session '{sid}' for harness '{harness}'")

            matches = []
            for h in CANONICAL_HARNESSES:
                if h == "codex":
                    continue
                rec = self.read_session(h, sid)
                if rec is not None:
                    matches.append(rec)
            if len(matches) == 1:
                return self.public_session(matches[0])
            if len(matches) > 1:
                names = ", ".join(m["harness"] for m in matches)
                raise ConfigUsageError(f"Session '{sid}' exists in multiple harnesses ({names}); specify --harness")

            # Fallback to unique prefix match across all non-Codex overlay harnesses
            rows = self.list_sessions(harness=None)
            pref = [r for r in rows if str(r.get("sessionId") or "").startswith(sid)]
            if len(pref) == 1:
                return pref[0]
            if len(pref) > 1:
                cands = ", ".join(f"{m['harness']}:{m['sessionId']}" for m in pref[:8])
                raise ConfigUsageError(
                    f"Ambiguous session prefix '{sid}' (matches: {cands}); "
                    "specify a longer prefix, full session ID, or --harness"
                )
            raise ConfigUsageError(f"Unknown session '{sid}'")

        if name:
            rows = list(self._records(harness))
            exact = [r for r in rows if name in (r.get("title"), _organization(r).get("rawTitle"))]
            if len(exact) == 1:
                return self.public_session(exact[0])
            if len(exact) > 1:
                raise ConfigUsageError(f"Multiple sessions share exact title {name!r}; specify --session")
            folded = [r for r in rows if (r.get("title") or "").casefold() == name.casefold()]
            if len(folded) == 1:
                return self.public_session(folded[0])
            partial = [r for r in rows if name.casefold() in (r.get("title") or "").casefold()]
            if len(partial) == 1:
                return self.public_session(partial[0])
            if len(partial) > 1:
                raise ConfigUsageError(f"Ambiguous session name {name!r}; specify --session")
            raise ConfigUsageError(f"No session matches name {name!r}")

        raise ConfigUsageError("Specify --session or --name")

    def _event_segment_paths(self, harness: str, session_id: str) -> list[Path]:
        """Return all retained event log segments in chronological generation order."""
        sdir = self.session_dir(harness, session_id)
        if not sdir.is_dir():
            return []
        rotated: list[tuple[int, Path]] = []
        for cand in sdir.glob("events.jsonl.*"):
            suffix = cand.name[len("events.jsonl."):]
            if suffix.isdigit():
                rotated.append((int(suffix), cand))
        rotated.sort(key=lambda pair: pair[0])
        paths = [p for _, p in rotated]
        active = self.events_path(harness, session_id)
        if active.is_file():
            paths.append(active)
        return paths

    @staticmethod
    def _scan_tail_highest_seq_and_newline(path: Path) -> tuple[int, bool]:
        """Inspect the tail of an event log using doubling window back-scan to recover durable seq even for >64 KiB events."""
        try:
            size = path.stat().st_size
            if size <= 0:
                return 0, False
            needs_newline = False
            with path.open("rb") as fh:
                fh.seek(size - 1)
                needs_newline = fh.read(1) != b"\n"
                window = 65536
                while True:
                    read_len = min(size, window)
                    fh.seek(size - read_len)
                    tail = fh.read(read_len)
                    max_seq = 0
                    for raw_line in tail.splitlines():
                        if not raw_line.strip():
                            continue
                        try:
                            obj = json.loads(raw_line.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(obj, dict):
                            seq = int(obj.get("seq") or 0)
                            if seq > max_seq:
                                max_seq = seq
                    if max_seq > 0 or read_len >= size:
                        return max_seq, needs_newline
                    window *= 4
        except OSError:
            return 0, False

    def append_event(
        self,
        harness: str,
        session_id: str,
        event: dict[str, Any],
        *,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Append a normalized event with monotonic `seq`, crash recovery, and log-rotation awareness."""
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id)

        def _do_append() -> dict[str, Any]:
            current = self.read_session(canonical, sid)
            if current is None:
                raise ConfigUsageError(f"Unknown session '{sid}' for harness '{canonical}'")
            ev_path = self.events_path(canonical, sid)
            gen = int(current.get("logGeneration") or 1)
            durable_seq = int(current.get("lastSeq") or 0)
            needs_newline = False
            active_tail_seq = 0

            if ev_path.exists():
                active_tail_seq, needs_newline = self._scan_tail_highest_seq_and_newline(ev_path)
                if active_tail_seq > durable_seq:
                    durable_seq = active_tail_seq
            # Whenever active log is missing OR empty/contains no complete record (e.g. crash right after rotation),
            # always reconcile seq and generation against the latest non-empty rotated segment.
            if active_tail_seq == 0:
                segs = self._event_segment_paths(canonical, sid)
                for seg in reversed(segs):
                    if seg == ev_path:
                        continue
                    seg_seq, _ = self._scan_tail_highest_seq_and_newline(seg)
                    if seg_seq > durable_seq:
                        durable_seq = seg_seq
                    try:
                        seg_gen = int(seg.name.rsplit(".", 1)[1])
                        if seg_gen >= gen:
                            gen = seg_gen + 1
                    except (ValueError, IndexError):
                        pass
                    if seg_seq > 0:
                        break
            if ev_path.exists():
                try:
                    if ev_path.stat().st_size >= self.max_events_bytes:
                        rotated = ev_path.with_name(f"events.jsonl.{gen}")
                        while rotated.exists():
                            gen += 1
                            rotated = ev_path.with_name(f"events.jsonl.{gen}")
                        ev_path.replace(rotated)
                        gen += 1
                        needs_newline = False
                except OSError:
                    pass

            seq = durable_seq + 1
            record = {
                "seq": seq,
                "logGeneration": gen,
                "ts": time.time(),
                "harness": canonical,
                "sessionId": sid,
                **event,
            }
            record.setdefault("id", f"drv:{canonical}:{sid}:{gen}:{seq}")
            prefix = b"\n" if needs_newline else b""
            line = prefix + (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
            private_dir(ev_path.parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
            fd = os.open(ev_path, flags, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
            current["lastSeq"] = seq
            current["logGeneration"] = gen
            current["updatedAt"] = record["ts"]
            atomic_json(self.meta_path(canonical, sid), current)
            return record

        if _locked:
            return _do_append()
        with self.lock_session(canonical, sid):
            return _do_append()

    def read_events_incremental(
        self,
        harness: str,
        session_id: str,
        *,
        after_seq: int = 0,
        start_segment: str | None = None,
        start_offset: int = 0,
        start_generation: int | None = None,
        max_events: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, list[dict[str, int]], str | None, int, int | None]:
        """Bounded incremental NDJSON event reader with generation-bound O(1) idle fast path and rotation safety.

        Returns `(events, highest_seq, log_generation, gaps, next_segment, next_offset, next_segment_generation)`.
        """
        canonical = normalize_harness_name(harness)
        sid = validate_session_id(session_id)
        meta = self.read_session(canonical, sid)
        gen = int((meta or {}).get("logGeneration") or 1)
        high_seq = int((meta or {}).get("lastSeq") or 0)
        segments = self._event_segment_paths(canonical, sid)
        if not segments:
            gaps = [{"fromSeq": after_seq + 1, "toSeq": high_seq}] if high_seq > after_seq else []
            return ([], high_seq, gen, gaps, None, 0, None)

        def _seg_generation(seg_name: str) -> int:
            if seg_name == "events.jsonl":
                return gen
            try:
                return int(seg_name.rsplit(".", 1)[1])
            except (ValueError, IndexError):
                return gen

        # O(1) idle fast-path: only valid when active segment's generation still matches `start_generation`.
        last_seg = segments[-1]
        if (
            start_segment
            and start_segment == last_seg.name
            and start_generation is not None
            and _seg_generation(last_seg.name) == start_generation
            and after_seq > 0
            and high_seq <= after_seq
        ):
            try:
                cur_size = last_seg.stat().st_size
                if cur_size == start_offset:
                    return ([], high_seq, gen, [], start_segment, start_offset, start_generation)
            except OSError:
                pass

        # Resolve physical starting segment cleanly across rotations using (start_segment, start_generation).
        seg_start_idx = 0
        initial_offset = 0
        if start_segment and start_offset > 0 and after_seq > 0 and start_generation is not None:
            target_seg_name: str | None = None
            if start_segment == "events.jsonl":
                if start_generation == gen:
                    target_seg_name = "events.jsonl"
                elif start_generation < gen:
                    # Active file rotated from `start_generation` -> `events.jsonl.<start_generation>`!
                    target_seg_name = f"events.jsonl.{start_generation}"
            else:
                target_seg_name = start_segment

            if target_seg_name is not None:
                for idx, sp in enumerate(segments):
                    if sp.name == target_seg_name and _seg_generation(sp.name) == start_generation:
                        try:
                            sp_size = sp.stat().st_size
                            if start_offset <= sp_size:
                                valid_boundary = False
                                if start_offset == sp_size:
                                    valid_boundary = True
                                else:
                                    with sp.open("rb") as chk:
                                        chk.seek(start_offset - 1)
                                        valid_boundary = chk.read(1) == b"\n"
                                if valid_boundary:
                                    seg_start_idx = idx
                                    initial_offset = start_offset
                        except OSError:
                            pass
                        break

        events: list[dict[str, Any]] = []
        min_retained_seq: int | None = None
        max_retained_seq = 0
        last_seen_seq = 0
        expected_next = after_seq + 1
        gaps: list[dict[str, int]] = []
        next_segment: str | None = start_segment
        next_offset: int = start_offset
        next_seg_gen: int | None = start_generation
        capped = False
        used_fast_seek = initial_offset > 0

        for idx in range(seg_start_idx, len(segments)):
            seg_path = segments[idx]
            seg_gen = _seg_generation(seg_path.name)
            seek_pos = initial_offset if idx == seg_start_idx else 0
            # Skip rotated segments whose highest seq is already <= after_seq without parsing every line.
            if seek_pos == 0 and after_seq > 0 and seg_path != segments[-1]:
                seg_tail_seq, _ = self._scan_tail_highest_seq_and_newline(seg_path)
                if 0 < seg_tail_seq <= after_seq:
                    if seg_tail_seq > max_retained_seq:
                        max_retained_seq = seg_tail_seq
                    if seg_tail_seq > high_seq:
                        high_seq = seg_tail_seq
                    continue
            try:
                with seg_path.open("rb") as fh:
                    if seek_pos > 0:
                        fh.seek(seek_pos)
                    while True:
                        raw_line = fh.readline()
                        if not raw_line:
                            next_segment = seg_path.name
                            next_offset = fh.tell()
                            next_seg_gen = seg_gen
                            break
                        if not raw_line.endswith(b"\n"):
                            # Partial trailing line still being written; stop before it without advancing offset past it.
                            next_segment = seg_path.name
                            next_offset = fh.tell() - len(raw_line)
                            next_seg_gen = seg_gen
                            break
                        stripped = raw_line.strip()
                        if not stripped:
                            next_segment = seg_path.name
                            next_offset = fh.tell()
                            next_seg_gen = seg_gen
                            continue
                        try:
                            obj = json.loads(stripped.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            next_segment = seg_path.name
                            next_offset = fh.tell()
                            next_seg_gen = seg_gen
                            continue
                        if not isinstance(obj, dict):
                            next_segment = seg_path.name
                            next_offset = fh.tell()
                            next_seg_gen = seg_gen
                            continue
                        seq = int(obj.get("seq") or 0)
                        if seq <= 0:
                            next_segment = seg_path.name
                            next_offset = fh.tell()
                            next_seg_gen = seg_gen
                            continue
                        if min_retained_seq is None or seq < min_retained_seq:
                            min_retained_seq = seq
                        if seq > max_retained_seq:
                            max_retained_seq = seq
                        if seq > high_seq:
                            high_seq = seq
                        next_segment = seg_path.name
                        next_offset = fh.tell()
                        next_seg_gen = seg_gen
                        if seq > after_seq and seq > last_seen_seq:
                            if seq > expected_next:
                                gaps.append({"fromSeq": expected_next, "toSeq": seq - 1})
                            last_seen_seq = seq
                            expected_next = seq + 1
                            events.append(obj)
                            if max_events is not None and max_events > 0 and len(events) >= max_events:
                                capped = True
                                break
            except OSError:
                continue
            if capped:
                break

        # Safety net: NEVER report a gap or miss events based solely on a fast-seek offset;
        # always confirm against a full retained-segment scan first!
        if used_fast_seek and (gaps or (not capped and not events and high_seq > after_seq)):
            return self.read_events_incremental(
                harness,
                session_id,
                after_seq=after_seq,
                start_segment=None,
                start_offset=0,
                start_generation=None,
                max_events=max_events,
            )

        if not capped and not used_fast_seek:
            if min_retained_seq is None and max_retained_seq == 0 and high_seq > after_seq:
                gaps.append({"fromSeq": after_seq + 1, "toSeq": high_seq})
            elif high_seq > max_retained_seq and high_seq > after_seq:
                tail_from = max(expected_next, max_retained_seq + 1)
                if tail_from <= high_seq:
                    gaps.append({"fromSeq": tail_from, "toSeq": high_seq})

        return (events, high_seq, gen, gaps, next_segment, next_offset, next_seg_gen)

    def read_events_with_gaps(
        self,
        harness: str,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, list[dict[str, int]]]:
        """Streaming NDJSON event reader across all retained rotated generations + full gap detection.

        Detects prefix gaps (including from `after_seq == 0` when earliest retained seq > 1),
        interior missing sequence intervals (e.g. retained 1 and 3 with 2 missing), AND
        tail gaps when retained segments stop below durable metadata `lastSeq`.
        Returns `(events, highest_seq, log_generation, gaps)`.
        """
        events, high_seq, gen, gaps, _, _, _ = self.read_events_incremental(
            harness,
            session_id,
            after_seq=after_seq,
        )
        if limit is not None and limit > 0 and len(events) > limit:
            events = events[-limit:]
        return (events, high_seq, gen, gaps)

    def read_events_with_gap(
        self,
        harness: str,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, dict[str, int] | None]:
        """Backwards-compatible single-gap wrapper returning the first gap if any."""
        events, high_seq, gen, gaps = self.read_events_with_gaps(
            harness, session_id, after_seq=after_seq, limit=limit
        )
        return (events, high_seq, gen, gaps[0] if gaps else None)

    def read_events(
        self,
        harness: str,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Tolerant streaming NDJSON reader across all retained log segments.

        Returns `(events, highest_seq, log_generation)`.
        """
        events, high_seq, gen, _ = self.read_events_with_gap(
            harness, session_id, after_seq=after_seq, limit=limit
        )
        return (events, high_seq, gen)

    def append_stderr(self, harness: str, session_id: str, chunk: bytes) -> None:
        if not chunk:
            return
        path = self.stderr_path(harness, session_id)
        private_dir(path.parent)
        try:
            if path.exists() and path.stat().st_size >= DEFAULT_MAX_STDERR_BYTES:
                rotated = path.with_name(f"stderr.log.{int(time.time())}")
                path.replace(rotated)
        except OSError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, chunk)
        finally:
            os.close(fd)

    # ------------------------------------------------------------------
    # 3-state crash-safe request-id receipts
    # ------------------------------------------------------------------

    def find_session_by_native_id(self, harness: str, native_session_id: str) -> dict[str, Any] | None:
        canonical = normalize_harness_name(harness)
        target = str(native_session_id or "").strip()
        if not target:
            return None
        for rec in self._records(canonical):
            if rec.get("nativeSessionId") == target:
                return rec
        return None

    def read_receipt(self, request_id: str) -> dict[str, Any] | None:
        data = read_json(self.receipt_path(request_id))
        return data if isinstance(data, dict) else None

    def receipt_path(self, request_id: str) -> Path:
        return self.receipts_root / f"drv-{key(request_id)}.json"

    def check_external_receipt(self, request_id, attribution):
        # Reconciliation can flush deferred receipts even for an idle session.
        if request_id:
            check_legacy(read_json(self.receipt_path(request_id)), attribution is not None)

    def receipt_lock_path(self, request_id: str) -> Path:
        return self.receipts_root / f"drv-{key(request_id)}.lock"

    def _resolve_existing_receipt(
        self,
        request_id: str,
        existing: dict[str, Any],
        fp: str,
        *,
        harness: str,
        session_id: str | None,
    ) -> dict[str, Any]:
        if existing.get("fingerprint") != fp:
            raise ConfigUsageError(
                f"Request ID '{request_id}' was already used with a different payload"
            )
        state = existing.get("state")
        if state in {"running", "finished", "interrupted"} and isinstance(existing.get("result"), dict):
            return {**existing["result"], "idempotent": True}
        # pending (crashed mid-spawn) or delivery_unknown -> fail closed with exit 7!
        raise DriverDeliveryUnknownError(
            f"Request ID '{request_id}' is in ambiguous state '{state}'; "
            "inspect session status/read before retrying with a new request ID",
            harness=harness,
            session_id=existing.get("sessionId") or session_id,
            request_id=request_id,
        )

    @staticmethod
    def _same_receipt_reservation(first: dict[str, Any], second: dict[str, Any]) -> bool:
        """Verify two reads at the same receipt path belong to the same original reservation."""
        r1 = first.get("reservationId")
        r2 = second.get("reservationId")
        if r1 is not None or r2 is not None:
            return r1 == r2
        return (
            first.get("sessionId") == second.get("sessionId")
            and first.get("createdAt") == second.get("createdAt")
            and first.get("fingerprint") == second.get("fingerprint")
        )

    def _replay_from_disappeared_receipt(
        self,
        request_id: str,
        matched_existing: dict[str, Any],
        reconciled_rec: dict[str, Any] | None,
        fp: str,
        *,
        harness: str,
        session_id: str | None,
    ) -> dict[str, Any]:
        """Preserve a matched replay decision if GC removed (or replaced) the receipt during reconciliation.

        Never borrows a newer turn's session status: recovers the matched turn's own terminal event
        when available, or uses `reconciled_rec` only when it still matches the same turn, falling back
        to the original receipt snapshot otherwise.
        """
        target_harness = str(matched_existing.get("harness") or harness)
        target_sid = matched_existing.get("sessionId") or session_id
        orig_result = matched_existing.get("result") if isinstance(matched_existing.get("result"), dict) else {}
        matched_turn = orig_result.get("turnId")

        # 1. If we know the exact turnId, prefer its durable terminal event in events.jsonl.
        recovered_status: str | None = None
        ev = None
        if target_sid and matched_turn:
            from .runner import _find_terminal_event_for_turn, _status_from_terminal_event

            ev = _find_terminal_event_for_turn(self, target_harness, str(target_sid), str(matched_turn))
            if ev is not None:
                recovered_status = _status_from_terminal_event(ev)

        # 2. Only borrow `reconciled_rec["status"]` when ownership of this session & turn is established:
        #    - If `turnId` is known: `reconciled_rec["lastTurnId"]` must equal that exact `turnId`.
        #    - If `turnId` is absent: ONLY for `create`/`fork` reservations that uniquely own `target_sid`
        #      (never for a `send` whose turn never ran or was rejected!).
        if recovered_status is None and isinstance(reconciled_rec, dict) and reconciled_rec.get("status") not in ACTIVE_SESSION_STATUSES:
            if matched_turn:
                if reconciled_rec.get("lastTurnId") == matched_turn:
                    recovered_status = str(reconciled_rec.get("status"))
            elif (
                matched_existing.get("op") in {"create", "fork"}
                and reconciled_rec.get("sessionId") == target_sid
                and int(reconciled_rec.get("turnCount") or 0) <= 1
            ):
                recovered_status = str(reconciled_rec.get("status"))

        if recovered_status is not None:
            base = dict(orig_result)
            base.setdefault("harness", target_harness)
            base["sessionId"] = (reconciled_rec.get("sessionId") if isinstance(reconciled_rec, dict) else None) or target_sid
            if isinstance(reconciled_rec, dict) and reconciled_rec.get("nativeSessionId") is not None:
                base.setdefault("nativeSessionId", reconciled_rec.get("nativeSessionId"))
            if matched_turn is not None:
                base["turnId"] = matched_turn
            elif isinstance(reconciled_rec, dict) and reconciled_rec.get("lastTurnId") is not None:
                base.setdefault("turnId", reconciled_rec.get("lastTurnId"))
            base["status"] = recovered_status
            if target_harness == "acp":
                from .runner import acp_completion_fields

                base.update(acp_completion_fields(ev, reconciled_rec, base.get("turnId")))
            base.setdefault("accepted", True)
            base["idempotent"] = True
            return base
        return self._resolve_existing_receipt(
            request_id, matched_existing, fp, harness=harness, session_id=session_id
        )

    def lookup_receipt(
        self,
        request_id: str,
        *,
        harness: str,
        op: str,
        fingerprint_payload: dict[str, Any],
        session_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Locked, read-only replay check that never creates a new `pending` receipt.

        Safe under concurrent GC: if an expired receipt disappears before the lock is acquired,
        returns `(None, fp)` cleanly without stranding a pending record. Reconciles any matching
        nonterminal (`pending`/`running`) session outside the receipt lock before deciding replay,
        and preserves the replay decision if GC removes or replaces the receipt before reacquisition.
        """
        fp = _stable_hash({"harness": harness, "op": op, **fingerprint_payload})
        if not self.receipts_root.exists():
            return (None, fp)
        rpath = self.receipt_path(request_id)
        matched_existing: dict[str, Any] | None = None
        reconciled_rec: dict[str, Any] | None = None
        for attempt in range(2):
            reconcile_target: tuple[str, str] | None = None
            with FileLock(self.receipt_lock_path(request_id), timeout=15):
                existing = read_json(rpath)
                if isinstance(existing, dict):
                    check_legacy(existing, "attribution" in fingerprint_payload)
                    if matched_existing is not None and not self._same_receipt_reservation(matched_existing, existing):
                        return (
                            self._replay_from_disappeared_receipt(
                                request_id,
                                matched_existing,
                                reconciled_rec,
                                fp,
                                harness=harness,
                                session_id=session_id,
                            ),
                            fp,
                        )
                    if (
                        attempt == 0
                        and op != "rename"  # Overlay-only receipts have no worker to reconcile.
                        and existing.get("fingerprint") == fp
                        and existing.get("state") in {"pending", "running"}
                    ):
                        target_sid = existing.get("sessionId") or session_id
                        if target_sid:
                            matched_existing = existing
                            reconcile_target = (str(existing.get("harness") or harness), str(target_sid))
                    if reconcile_target is None:
                        return (
                            self._resolve_existing_receipt(
                                request_id, existing, fp, harness=harness, session_id=session_id
                            ),
                            fp,
                        )
                elif matched_existing is not None:
                    return (
                        self._replay_from_disappeared_receipt(
                            request_id,
                            matched_existing,
                            reconciled_rec,
                            fp,
                            harness=harness,
                            session_id=session_id,
                        ),
                        fp,
                    )
                else:
                    return (None, fp)
            if reconcile_target is not None:
                from .runner import reconcile_session_liveness

                with suppress(Exception):
                    reconciled_rec = reconcile_session_liveness(self, reconcile_target[0], reconcile_target[1])
        return (None, fp)

    def begin_receipt(
        self,
        request_id: str,
        *,
        harness: str,
        op: str,
        fingerprint_payload: dict[str, Any],
        session_id: str | None = None,
        extra: dict[str, Any] | None = None,
        reservation_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Begin or replay a 3-state mutation receipt.

        Returns `(existing_result_if_replayed, fingerprint)`.
        - If same request_id + same fingerprint + finished/running/interrupted: returns cached result.
        - If same request_id + same fingerprint + pending/delivery_unknown: raises DriverDeliveryUnknownError.
        - If same request_id + different fingerprint: raises ConfigUsageError.
        """
        private_dir(self.receipts_root)
        fp = _stable_hash({"harness": harness, "op": op, **fingerprint_payload})
        rpath = self.receipt_path(request_id)
        matched_existing: dict[str, Any] | None = None
        reconciled_rec: dict[str, Any] | None = None
        for attempt in range(2):
            reconcile_target: tuple[str, str] | None = None
            with FileLock(self.receipt_lock_path(request_id), timeout=15):
                existing = read_json(rpath)
                if isinstance(existing, dict):
                    check_legacy(existing, "attribution" in fingerprint_payload)
                    if matched_existing is not None and not self._same_receipt_reservation(matched_existing, existing):
                        return (
                            self._replay_from_disappeared_receipt(
                                request_id,
                                matched_existing,
                                reconciled_rec,
                                fp,
                                harness=harness,
                                session_id=session_id,
                            ),
                            fp,
                        )
                    if (
                        attempt == 0
                        and op != "rename"  # Overlay-only receipts have no worker to reconcile.
                        and existing.get("fingerprint") == fp
                        and existing.get("state") in {"pending", "running"}
                    ):
                        target_sid = existing.get("sessionId") or session_id
                        if target_sid:
                            matched_existing = existing
                            reconcile_target = (str(existing.get("harness") or harness), str(target_sid))
                    if reconcile_target is None:
                        return (
                            self._resolve_existing_receipt(
                                request_id, existing, fp, harness=harness, session_id=session_id
                            ),
                            fp,
                        )
                elif matched_existing is not None:
                    return (
                        self._replay_from_disappeared_receipt(
                            request_id,
                            matched_existing,
                            reconciled_rec,
                            fp,
                            harness=harness,
                            session_id=session_id,
                        ),
                        fp,
                    )
                else:
                    rec_payload: dict[str, Any] = {
                        "requestId": request_id,
                        "reservationId": reservation_id or uuid.uuid4().hex,
                        "storage": "local",
                        "harness": harness,
                        "op": op,
                        "sessionId": session_id,
                        "fingerprint": fp,
                        **receipt_fields(fingerprint_payload),
                        "state": "pending",
                        "createdAt": time.time(),
                        "updatedAt": time.time(),
                        "result": None,
                    }
                    if extra:
                        rec_payload.update(extra)
                    atomic_json(rpath, rec_payload)
                    return (None, fp)
            if reconcile_target is not None:
                from .runner import reconcile_session_liveness

                with suppress(Exception):
                    reconciled_rec = reconcile_session_liveness(self, reconcile_target[0], reconcile_target[1])
        return (None, fp)

    def update_receipt(
        self,
        request_id: str,
        *,
        state: str,
        session_id: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        reservation_id: str | None = None,
    ) -> None:
        if state not in _RECEIPT_STATE_RANK:
            raise ValueError(f"Invalid receipt state: {state}")
        rpath = self.receipt_path(request_id)
        private_dir(self.receipts_root)
        with FileLock(self.receipt_lock_path(request_id), timeout=15):
            rec = read_json(rpath)
            if not isinstance(rec, dict):
                return
            # Never overwrite a replacement receipt belonging to a different session or reservation.
            if session_id is not None and rec.get("sessionId") is not None and rec.get("sessionId") != session_id:
                return
            if reservation_id is not None and rec.get("reservationId") != reservation_id:
                return
            cur_state = str(rec.get("state") or "pending")
            # Enforce strictly monotonic receipt transitions: once a receipt reaches a terminal state
            # (`finished` or `interrupted`), it is immutable so a late startup failure can never
            # overwrite a committed `interrupted` receipt (nor vice versa).
            if cur_state in {"finished", "interrupted"}:
                return
            if _RECEIPT_STATE_RANK.get(state, 0) < _RECEIPT_STATE_RANK.get(cur_state, 0):
                return
            rec["state"] = state
            rec["updatedAt"] = time.time()
            if session_id is not None:
                rec["sessionId"] = session_id
            if result is not None:
                rec["result"] = copy.deepcopy(result)
            if error is not None:
                rec["error"] = error
            atomic_json(rpath, rec)
