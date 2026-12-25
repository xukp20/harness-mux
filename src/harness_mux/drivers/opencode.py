"""Drive a local OpenCode run using native session IDs and JSON events."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import stat
import time

from ..config import ConfigUsageError
from .base import DriverCapabilities
from .detached import DetachedCliDriver


def opencode_home() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base).absolute() / "opencode"


def opencode_db() -> Path:
    # Stable builds use opencode.db. For a separate channel, use its explicit
    # OPENCODE_DB instead of guessing from the databases present on disk.
    db = os.environ.get("OPENCODE_DB") or "opencode.db"
    if db == ":memory:":
        return Path(db)
    return Path(os.path.abspath(opencode_home() / db))


def valid_session_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"ses_[A-Za-z0-9][A-Za-z0-9_-]{0,123}", value))


def _regular_file(path: Path) -> os.stat_result | None:
    """Ignore symlinks, Windows junctions/reparse points, pipes and directories."""
    try:
        info = path.lstat()
    except (OSError, ValueError):
        return None
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _valid_ts(value) -> int:
    return value if type(value) is int and 0 < value < 10**14 else 0


@contextmanager
def _readonly_db(path: Path):
    """Open OpenCode SQLite DB read-only without creating WAL sidecars or executing schemas."""
    import sqlite3

    wal, shm = (Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
    for sidecar in (wal, shm):
        if os.path.lexists(sidecar) and not _regular_file(sidecar):
            raise ValueError("Unsafe OpenCode database sidecar")
    active_wal = _regular_file(wal)
    uri = path.absolute().as_uri() + "?mode=ro"
    if not active_wal or not active_wal.st_size:
        uri += "&immutable=1"
    elif not _regular_file(shm):
        raise ValueError("OpenCode database is not ready. Reopen OpenCode and try again.")
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        deadline = time.monotonic() + 3.0
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        db.execute("BEGIN")
        yield db


def validate_resume(native_id: str, cwd: str | None) -> bool:
    """Verify the target OpenCode session exists, is idle/unarchived, and matches cwd."""
    if not valid_session_id(native_id) or not isinstance(cwd, str) or not cwd:
        return False
    db_path = opencode_db()
    if db_path == Path(":memory:") or not _regular_file(db_path):
        return False
    try:
        import sqlite3
    except ImportError:
        return False
    try:
        target_cwd = Path(cwd)
        if not target_cwd.is_absolute() or not target_cwd.is_dir():
            return False
        resolved_cwd = target_cwd.resolve()
        with _readonly_db(db_path) as db:
            v2_cols = {row["name"] for row in db.execute("PRAGMA table_info(session_v2)")}
            table = "session_v2" if v2_cols else "session"
            cols = v2_cols if v2_cols else {row["name"] for row in db.execute("PRAGMA table_info(session)")}
            if not {"id", "directory", "time_updated"} <= cols:
                return False
            select_cols = ["id", "directory"]
            select_cols.extend(k for k in ("time_busy", "time_idle", "time_compacting", "time_suspended") if k in cols)
            clauses = [f"{k} IS NULL" for k in ("parent_id", "time_archived") if k in cols]
            clauses.append("id=? COLLATE BINARY")
            rows = db.execute(
                f"SELECT {', '.join(select_cols)} FROM {table} WHERE {' AND '.join(clauses)} LIMIT 2",
                (native_id,),
            ).fetchall()
        if len(rows) != 1:
            return False
        entry = dict(rows[0])
        if (entry.get("time_compacting") or entry.get("time_suspended")
                or _valid_ts(entry.get("time_busy")) > _valid_ts(entry.get("time_idle"))):
            return False
        sess_dir = entry.get("directory")
        if not isinstance(sess_dir, str) or not sess_dir:
            return False
        return Path(sess_dir).resolve() == resolved_cwd
    except (sqlite3.Error, ValueError, RuntimeError, OSError):
        return False


class OpenCodeDriver(DetachedCliDriver):
    name = "opencode"
    env_binary_var = "HMUX_OPENCODE_BINARY"
    install_hint = "Install OpenCode CLI or set HMUX_OPENCODE_BINARY to the opencode executable."
    prompt_delivery = "stdin"
    capabilities = DriverCapabilities(harness=name, transport="detached-cli")

    def candidate_binary_paths(self):
        home = Path.home()
        if os.name == "nt":
            # Avoid npm/opencode.cmd: opencode-ai's npm shim targets an extensionless
            # bin script that runner.py intentionally refuses to invoke via cmd.exe.
            return [home / ".opencode/bin/opencode.exe", home / ".local/bin/opencode.exe",
                    home / "scoop/shims/opencode.exe"]
        return [home / ".opencode/bin/opencode", home / ".local/bin/opencode",
                Path("/opt/homebrew/bin/opencode"), Path("/usr/local/bin/opencode")]

    def native_storage_root(self):
        path = opencode_db()
        if not path.is_absolute():
            raise ConfigUsageError("OpenCode needs a persistent database for native sessions.")
        return str(path.resolve())

    def _validate_options(self, **options):
        self.native_storage_root()  # Reject an in-memory DB before reserving a create receipt.
        return super()._validate_options(**options)

    def validate_session(self, session):
        if session.get("nativeStorageRoot") != self.native_storage_root():
            raise ConfigUsageError("OpenCode database changed. Restore the original OpenCode profile.")
        sid = session.get("nativeSessionId")
        if sid is None and not session.get("turnCount"):
            return
        if not valid_session_id(sid) or session.get("nativeSessionIdSource") == "fallback":
            raise ConfigUsageError("An exact OpenCode session ID is required for follow-up.")
        # OpenCode run --session may create a new conversation with the
        # supplied ID if the original disappeared. Check even hmux-created IDs.
        if not validate_resume(sid, session.get("cwd")):
            raise ConfigUsageError("The original OpenCode session is unavailable, busy or in another project.")

    def build_env_overrides(self, *, session):
        # Resolve relative env paths before the worker switches to the project.
        return {"XDG_DATA_HOME": str(opencode_home().parent), "OPENCODE_DB": self.native_storage_root()}

    def build_cli_args(self, *, session, is_first_turn, model=None, **_):
        # Do not use --attach or --server. Stable 1.x rejects --standalone.
        args = ["run", "--format", "json"]
        if not is_first_turn:
            sid = session.get("nativeSessionId")
            if not valid_session_id(sid):
                raise ConfigUsageError("Expected a full OpenCode session ID.")
            args.extend(["--session", sid])
        if model:
            args.append(f"--model={model}")
        return args

    @staticmethod
    def parse_frame(raw_line):
        try:
            event = json.loads(raw_line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        sid = event.get("sessionID")
        part = event.get("part")
        if kind == "error":
            error = event.get("error")
            error = error.get("data", error) if isinstance(error, dict) else {}
            detail = error.get("message") if isinstance(error, dict) else None
            return {"kind": "turn_failed", "nativeSessionId": sid if valid_session_id(sid) else None,
                    "error": detail[:500] if isinstance(detail, str) else "OpenCode failed"}
        if kind not in ("step_start", "step_finish", "text", "tool_use") or not isinstance(part, dict):
            return None
        if not valid_session_id(sid) or part.get("sessionID", sid) != sid:
            return {"kind": "turn_failed", "error": "OpenCode reported an invalid or inconsistent session ID."}
        if kind == "step_start":
            return {"kind": "system_event", "nativeSessionId": sid, "summary": "OpenCode step started"}
        if kind == "text":
            text = part.get("text")
            if part.get("type", "text") == "text" and isinstance(text, str) and text:
                return {"kind": "assistant_message", "nativeSessionId": sid, "text": text}
            return None
        if kind == "tool_use":
            return {"kind": "tool_event", "nativeSessionId": sid, "summary": "OpenCode tool activity"}
        reason = part.get("reason")
        if reason in ("tool-calls", "tool_calls"):
            return {"kind": "system_event", "nativeSessionId": sid, "summary": "OpenCode waiting for tools"}
        if reason in ("stop", "end_turn"):
            return {"kind": "turn_completed", "nativeSessionId": sid}
        return {"kind": "turn_failed", "nativeSessionId": sid, "error": "OpenCode step ended without a full reply."}
