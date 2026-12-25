"""Small atomic records and cross-process locks, without a second database."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from weakref import WeakValueDictionary


# These paths are shared with existing installations, including live 0.x processes.
HOME_STATE_NAME = "provider-runtime"
RUNTIME_PREFIX = "cpr-"
INSTALL_LOCK_NAME = ".codex-provider-runtime-install.lock"


_NETWORK_FS_TYPES = frozenset({
    "ceph",
    "nfs",
    "nfs4",
    "cifs",
    "smb",
    "smb2",
    "smb3",
    "smbfs",
    "lustre",
    "glusterfs",
    "fuse.sshfs",
    "fuse.ceph",
    "fuse.glusterfs",
    "fuse.s3fs",
    "fuse.rclone",
    "afs",
    "gpfs",
    "panfs",
    "beegfs",
})


def env_get(primary: str) -> str | None:
    """Reject retired aliases without exposing either environment value."""
    legacy = "CPR_" + primary.removeprefix("HMUX_")
    if legacy in os.environ:
        if primary not in os.environ:
            from .config import ConfigUsageError

            raise ConfigUsageError(f"{legacy} is no longer supported. Rename it to {primary}.")
        print(f"Warning: {legacy} is deprecated and ignored. Using {primary}.", file=sys.stderr)
    return os.environ.get(primary)


def check_config_env() -> None:
    # Check addressing settings before resolving any paths or node identities.
    for suffix in ("CONFIG_FILE", "STATE_DIR", "BUS_DIR", "BUS", "NODE", "NODE_ID", "SOCKET_DIR",
                   "DEFAULT_PROVIDER_MODE", "AGENT", "SCOPE", "RUNTIME_DIR", "CODEX_BINARY",
                   "FORCE_PROXY", "HARNESS", "INSTANCE_ID"):
        env_get("HMUX_" + suffix)


def key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


_WIN_GENERIC_READ = 0x80000000
_WIN_DELETE = 0x00010000
_WIN_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004  # READ | WRITE | DELETE
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_NORMAL = 0x80
_WIN_FILE_RENAME_INFO_EX = 22
_WIN_FILE_RENAME_POSIX_REPLACE = 0x00000001 | 0x00000002  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _windows_posix_rename(src: str | Path, dst: str | Path) -> bool:
    """Atomically replace dst with src even while dst has open FILE_SHARE_DELETE readers."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.SetFileInformationByHandle.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateFileW(
        str(src),
        _WIN_DELETE,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is None or handle == _WIN_INVALID_HANDLE_VALUE:
        return False
    try:
        target_utf16 = str(Path(dst).resolve()).encode("utf-16-le")

        class _FILE_RENAME_INFO_EX(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("RootDirectory", wintypes.HANDLE),
                ("FileNameLength", wintypes.DWORD),
                ("FileName", ctypes.c_ubyte * (len(target_utf16) + 2)),
            ]

        info = _FILE_RENAME_INFO_EX(
            Flags=_WIN_FILE_RENAME_POSIX_REPLACE,
            RootDirectory=None,
            FileNameLength=len(target_utf16),
        )
        ctypes.memmove(
            ctypes.addressof(info) + _FILE_RENAME_INFO_EX.FileName.offset,
            target_utf16,
            len(target_utf16),
        )
        return bool(
            kernel32.SetFileInformationByHandle(
                handle, _WIN_FILE_RENAME_INFO_EX, ctypes.byref(info), ctypes.sizeof(info)
            )
        )
    finally:
        kernel32.CloseHandle(handle)


def open_shared_read(path: Path, mode: str = "rb", *, encoding: str | None = None):
    """Open an existing file for reading without blocking concurrent atomic replace on Windows."""
    if os.name != "nt":
        return path.open(mode, encoding=encoding) if "b" not in mode else path.open(mode)
    from ctypes import wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateFileW(
        str(path),
        _WIN_GENERIC_READ,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is None or handle == _WIN_INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise FileNotFoundError(err, f"File not found: {path}", str(path))
        raise OSError(err, f"CreateFileW failed for {path} (Win32 error {err})", str(path))
    try:
        flags = os.O_RDONLY | (getattr(os, "O_BINARY", 0) if "b" in mode else 0)
        fd = msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, mode, encoding=encoding) if "b" not in mode else os.fdopen(fd, mode)


def atomic_replace(src: str | Path, dst: str | Path) -> None:
    """Replace dst with src, using Windows POSIX rename semantics when dst has active readers."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    if _windows_posix_rename(src, dst):
        return
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, None) or attempt == 9:
                raise
            time.sleep(0.005 * (attempt + 1))


def read_json(path: Path, default=None):
    try:
        with open_shared_read(path, mode="r", encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def atomic_json(path: Path, value) -> None:
    private_dir(path.parent)
    fd, name = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(name, path)
    finally:
        if os.path.exists(name):
            with suppress(OSError):
                os.unlink(name)


def decode_jsonl(raw: bytes) -> dict | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def append_jsonl(path: Path, lines) -> None:
    """Append serialized rows while the caller holds the log's write lock."""
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        for line in lines:
            stream.write(line.encode("utf-8") + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def detect_network_fs(path: Path, *, distinguish_local: bool = False) -> str | bool | None:
    """Best-effort diagnostic check for network filesystems on Linux (/proc/mounts).

    Used strictly for doctor diagnostics and guardrails — never to silently switch
    locking semantics without explicit configuration.
    """
    if os.name == "nt" or not Path("/proc/mounts").is_file():
        return None
    try:
        target = path.expanduser().resolve()
    except OSError:
        target = path.expanduser()
    # Walk up until an existing parent is found so mounts match even before creation.
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    probe_str = str(probe)
    best_mount = ""
    best_fstype: str | None = None
    try:
        lines = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mount_point = parts[1].replace("\\040", " ")
        fstype = parts[2].lower()
        if mount_point == "/" or probe_str == mount_point or probe_str.startswith(mount_point.rstrip("/") + "/"):
            if len(mount_point) > len(best_mount):
                best_mount = mount_point
                best_fstype = fstype
    if best_fstype in _NETWORK_FS_TYPES:
        return best_fstype
    if distinguish_local and best_fstype is not None:
        return False
    return None


_local_locks = WeakValueDictionary()
_local_locks_guard = threading.Lock()


class FileLock:
    def __init__(self, path: Path, timeout: float = 30, *, shared_fs: bool = False, create: bool = True,
                 legacy_flock: bool = False):
        self.path = path
        self.timeout = timeout
        self.shared_fs = bool(shared_fs)
        self.legacy_flock = legacy_flock
        self.create = create
        self.stream = None
        self.local_lock = None

    def acquire(self):
        deadline = time.monotonic() + self.timeout
        if (self.shared_fs or self.legacy_flock) and os.name != "nt":
            # lockf locks are process-wide. Serialize local callers before opening the file.
            path = self.path.resolve()
            with _local_locks_guard:
                local_lock = _local_locks.get(path)
                if local_lock is None:
                    local_lock = _local_locks[path] = threading.Lock()
            if not local_lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise TimeoutError(f"Lock is busy: {self.path}")
            self.local_lock = local_lock
        try:
            if self.create:
                private_dir(self.path.parent)
                self.stream = self.path.open("a+b")
                if self.stream.seek(0, os.SEEK_END) == 0:
                    self.stream.write(b"\0")
                    self.stream.flush()
            else:
                self.stream = self.path.open("r+b")
            return self._acquire_file(deadline)
        except BaseException:
            self._close()
            raise

    def _acquire_file(self, deadline):
        # Shared-bus receipts also exclude v0.4.2's flock-only writers on Linux.
        # On macOS/BSD, flock and fcntl(F_SETLK) share the same kernel lock table
        # (and taking both on the same fd conflicts with EAGAIN), so lockf alone
        # already excludes flock writers. On Linux NFS, flock is emulated by POSIX locks.
        take_flock = not self.shared_fs or (
            self.legacy_flock
            and sys.platform.startswith("linux")
            and detect_network_fs(self.path) not in {"nfs", "nfs4"}
        )
        while True:
            try:
                self.stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    if take_flock:
                        fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if self.shared_fs:
                        # POSIX F_SETLK record lock propagates across NFSv4 / CephFS clients.
                        fcntl.lockf(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Lock is busy: {self.path}")
                time.sleep(.05)

    def release(self):
        if self.stream is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                if self.shared_fs:
                    fcntl.lockf(self.stream.fileno(), fcntl.LOCK_UN)
                else:
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self._close()

    def _close(self):
        try:
            if self.stream is not None:
                # Closing also releases a compatibility flock (or one acquired
                # before a POSIX lock timed out).
                self.stream.close()
                self.stream = None
        finally:
            if self.local_lock is not None:
                self.local_lock.release()
                self.local_lock = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()


@asynccontextmanager
async def locked(path: Path, timeout: float = 30, *, shared_fs: bool = False, legacy_flock: bool = False):
    lock = FileLock(path, timeout, shared_fs=shared_fs, legacy_flock=legacy_flock)
    # Shield acquisition: even repeated cancellations must release once acquire finishes.
    task = asyncio.create_task(asyncio.to_thread(lock.acquire))
    try:
        await asyncio.shield(task)
    except BaseException:
        def _release_on_done(done_task: asyncio.Task):
            with suppress(BaseException):
                done_task.exception()
            lock.release()

        task.add_done_callback(_release_on_done)
        try:
            await asyncio.shield(task)
        except BaseException:
            pass
        raise
    try:
        yield
    finally:
        lock.release()


def build_hmux_subprocess_argv(
    subcommand_args: list[str],
    *,
    python_executable: str | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    bus_dir: Path | None = None,
) -> list[str]:
    """Build a reliable argv to launch an internal hmux helper subprocess across all install layouts.

    - Source checkout & portable installs (`scripts/install.py`): `<root>/src/harness_mux` + `<root>/scripts/run.py`
      (adds both `src/` and `runtime-deps/` to `sys.path`).
    - Wheel / editable / site-packages installs: `python -B -m harness_mux.cli`.
    """
    py = python_executable or sys.executable
    pkg_dir = Path(__file__).resolve().parent
    src_parent = pkg_dir.parent
    run_py = src_parent.parent / "scripts" / "run.py"
    if src_parent.name == "src" and run_py.is_file():
        argv = [py, "-I", "-B", str(run_py)]
    else:
        argv = [py, "-B", "-m", "harness_mux.cli"]

    if home_dir is not None:
        argv.extend(["--home", str(home_dir)])
    if config_path is not None:
        argv.extend(["--config-file", str(config_path)])
    if state_dir is not None:
        argv.extend(["--state-dir", str(state_dir)])
    if bus_dir is not None:
        argv.extend(["--bus-dir", str(bus_dir)])
    argv.extend(subcommand_args)
    return argv
