"""Find the App endpoint; ensure at most one owned local server per provider."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import time
import tomllib

import psutil

from .config import resolve_state_dir, validate_default_provider_mode
from .socket_acl import (
    SocketAclError,
    ensure_private_socket_directory,
    inspect_socket_directory,
    windows_is_elevated,
)
from .state import (
    HOME_STATE_NAME, RUNTIME_PREFIX, atomic_json, detect_network_fs, env_get, key,
    locked, private_dir, read_json,
)
from .transport import Rpc, RpcError, TransportError


_MAX_LOADED_PAGES = 10_000


class RuntimeFailure(RuntimeError):
    pass


def doorbell_base() -> Path:
    # tempfile.gettempdir() tests candidates by creating files. Bus clients only
    # need the legacy path for best-effort notification, even when it is read-only.
    candidates = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
    if os.name != "nt":
        candidates.extend(("/tmp", "/var/tmp", "/usr/tmp"))
    for candidate in candidates:
        if candidate and Path(candidate).is_dir() and os.access(candidate, os.W_OK | os.X_OK):
            return Path(candidate).resolve()
    return Path("/tmp") if os.name != "nt" else Path.cwd()


def _resolve_windows_native_codex(wrapper: Path) -> Path | None:
    """Resolve an npm codex.cmd / codex.ps1 shim to its underlying native codex.exe."""
    if wrapper.suffix.lower() not in {".cmd", ".bat", ".ps1", ""}:
        return None
    arch = platform.machine().lower()
    preferred_pkgs = (
        ("codex-win32-arm64", "codex-win32-x64", "codex")
        if arch in {"arm64", "aarch64"}
        else ("codex-win32-x64", "codex-win32-arm64", "codex")
    )
    search_roots = [wrapper.parent / "node_modules" / "@openai"]
    try:
        text = wrapper.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        text = ""
    for match in re.finditer(r"node_modules[\\/]+@openai[\\/]+codex[^\s\"']*", text, re.IGNORECASE):
        rel = match.group(0).replace("\\", "/")
        idx = rel.lower().find("node_modules/@openai")
        if idx >= 0:
            candidate_root = (wrapper.parent / rel[: idx + len("node_modules/@openai")]).resolve()
            if candidate_root not in search_roots:
                search_roots.append(candidate_root)
    for openai_dir in search_roots:
        if not openai_dir.is_dir():
            continue
        for pkg in preferred_pkgs:
            pkg_dir = openai_dir / pkg
            if not pkg_dir.is_dir():
                continue
            for pattern in ("vendor/*/bin/codex.exe", "vendor/*/codex/codex.exe"):
                hits = sorted(
                    pkg_dir.glob(pattern),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if hits:
                    return hits[0]
            nested = pkg_dir / "node_modules" / "@openai"
            if nested.is_dir():
                for nested_pkg in preferred_pkgs:
                    for pattern in ("vendor/*/bin/codex.exe", "vendor/*/codex/codex.exe"):
                        nested_hits = sorted(
                            (nested / nested_pkg).glob(pattern),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if nested_hits:
                            return nested_hits[0]
    return None


def _is_windows_script_wrapper(path: Path) -> bool:
    return path.suffix.lower() in {".cmd", ".bat", ".ps1"}


def _parse_package_version_tuple(name: str) -> tuple[int, ...]:
    match = re.search(r"_(\d+(?:\.\d+)+)_", name)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _discover_windows_store_codex() -> Path | None:
    """Locate Microsoft Store MSIX Codex Desktop's bundled codex.exe without listing restricted WindowsApps."""
    candidates: list[tuple[tuple[int, ...], float, Path]] = []
    try:
        import winreg

        reg_path = (
            r"Software\Classes\Local Settings\Software\Microsoft\Windows"
            r"\CurrentVersion\AppModel\Repository\Packages"
        )
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as root_key:
            index = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(root_key, index)
                except OSError:
                    break
                index += 1
                if not subkey_name.casefold().startswith("openai.codex_"):
                    continue
                try:
                    with winreg.OpenKey(root_key, subkey_name) as pkg_key:
                        root_folder, _ = winreg.QueryValueEx(pkg_key, "PackageRootFolder")
                except OSError:
                    continue
                if not isinstance(root_folder, str) or not root_folder:
                    continue
                pkg_root = Path(root_folder)
                for rel in (("app", "resources", "codex.exe"), ("resources", "codex.exe")):
                    exe = pkg_root.joinpath(*rel)
                    try:
                        if exe.is_file():
                            candidates.append((_parse_package_version_tuple(subkey_name), exe.stat().st_mtime, exe))
                            break
                    except OSError:
                        continue
    except (ImportError, OSError):
        pass
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2]
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        try:
            winapps = Path(program_files) / "WindowsApps"
            hits = sorted(
                winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"),
                key=lambda p: (_parse_package_version_tuple(p.parents[2].name), p.stat().st_mtime),
                reverse=True,
            )
            if hits:
                return hits[0]
        except OSError:
            pass
    return None


def _read_file_tail(path: Path, max_bytes: int = 512) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _discover_windows_binary(home: Path | None = None) -> Path | None:
    codex_home = Path(home) if home is not None else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    daemons = sorted(
        codex_home.glob("packages/app-server-daemon/releases/*/bin/codex.exe"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if daemons:
        return daemons[0]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        root = Path(local_app_data)
        desktop_root = root / "OpenAI" / "Codex"
        found_app = sorted(
            (
                p
                for p in root.glob("OpenAI/Codex/**/codex.exe")
                if p.parent != desktop_root and not Runtime._is_desktop_app_exe(str(p))
            ),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if found_app:
            return found_app[0]
    return _discover_windows_store_codex()


_POSIX_CLI_DIRS = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/usr/bin"))
_MAC_APPLICATIONS = Path("/Applications")


def _posix_codex_paths(home: Path | None):
    """Known launchers only. Never launch the GUI or search a project for binaries."""
    user = Path.home()
    yield user / ".local" / "bin" / "codex"
    for folder in _POSIX_CLI_DIRS:
        yield folder / "codex"
    packages = Path(home or os.environ.get("CODEX_HOME") or user / ".codex").expanduser() / "packages"
    for package in ("standalone", "app-server-daemon"):
        yield packages / package / "current" / "bin" / "codex"
    if platform.system() == "Darwin":
        # Both the application name and the packaged CLI layout have changed.
        for folder in (_MAC_APPLICATIONS, user / "Applications"):
            for bundle in ("ChatGPT.app", "Codex.app"):
                resources = folder / bundle / "Contents" / "Resources"
                yield resources / "codex-cli" / "CodexCLI.app" / "Contents" / "MacOS" / "codex"
                yield resources / "codex-cli" / "bin" / "codex"
                yield resources / "codex"


def discover_binary(explicit: str | None = None, *, home: Path | None = None) -> str:
    configured = env_get("HMUX_CODEX_BINARY")
    candidate = explicit or configured
    if candidate:
        candidate = os.path.expanduser(candidate)
        found = shutil.which(candidate) or candidate
        found_path = Path(found)
        if not found_path.is_file():
            raise RuntimeFailure("Configured Codex binary does not exist")
        if os.name == "nt":
            native = _resolve_windows_native_codex(found_path.absolute())
            if native is not None:
                return str(native)
            if _is_windows_script_wrapper(found_path):
                raise RuntimeFailure(
                    f"Configured Codex binary is a Windows script wrapper ({found_path.absolute()}) whose native "
                    f"codex.exe could not be located; pass --binary or HMUX_CODEX_BINARY pointing to native codex.exe"
                )
        return str(found_path.absolute())
    # Prefer the App's actual bundled native daemon on Windows over an older PATH CLI.
    if os.name == "nt":
        win_codex = _discover_windows_binary(home=home)
        if win_codex is not None:
            return str(win_codex)
    found = shutil.which("codex")
    if not found and os.name != "nt":
        for path in _posix_codex_paths(home):
            try:
                if path.is_file() and os.access(path, os.X_OK):
                    return str(path.absolute())
            except OSError:
                continue  # A restricted or stale install must not hide another one.
    if not found:
        raise RuntimeFailure("Codex binary unavailable; use --binary or HMUX_CODEX_BINARY")
    if os.name == "nt":
        found_path = Path(found).absolute()
        native = _resolve_windows_native_codex(found_path)
        if native is not None:
            return str(native)
        if _is_windows_script_wrapper(found_path):
            raise RuntimeFailure(
                f"Resolved Codex on PATH is a Windows script wrapper ({found_path}) whose native codex.exe "
                f"could not be located; pass --binary or HMUX_CODEX_BINARY pointing to native codex.exe"
            )
    return found


def private_socket_directory(path: Path):
    try:
        return ensure_private_socket_directory(path)
    except SocketAclError as error:
        failure = RuntimeFailure(str(error))
        failure.status = error.status
        raise failure from error


@dataclass
class Endpoint:
    provider: str
    socket: str
    binary: str
    owned: bool = False
    pid: int | None = None
    version: str | None = None

    def rpc(self, timeout: float = 15):
        return Rpc(self.socket, self.binary, timeout)


@dataclass(frozen=True)
class ManagedService:
    endpoint: Endpoint
    record_path: Path
    record: dict
    reachable: bool


class Runtime:
    def __init__(self, home=None, binary=None, app_socket=None, *, state_dir=None, bus_dir=None,
                 config_path=None, require_binary: bool = True, bus_only: bool = False,
                 resolve_legacy_state: bool = False, strict_socket_dir: bool = True,
                 default_provider_mode: str | None = None):
        resolved = resolve_state_dir(home=home, state_dir=state_dir, bus_dir=bus_dir, config_path=config_path,
                                     bus_only=bus_only and not resolve_legacy_state)
        self.home = resolved["codexHome"]
        self.state = resolved["effectiveStateDir"]
        self.state_source = resolved["stateSource"]
        self.config_file = resolved["configFile"]
        self.bus_dir = resolved["effectiveBusDir"]
        self.bus_source = resolved["busSource"]
        self.bus_name = resolved["effectiveBus"]
        self.shared_bus = bool(resolved["sharedBus"])
        self.node_id = resolved["effectiveNodeId"]
        self.nodes_config = resolved["nodes"]
        self.organization = resolved["organization"]
        self.message_prefix = resolved["attribution"]["messagePrefix"]
        self.drivers_config = dict(resolved.get("drivers") or {})
        self.socket_dir = resolved["effectiveSocketDir"]
        self.doorbell_mode = resolved["doorbellMode"]
        self.default_provider_mode = (
            validate_default_provider_mode(default_provider_mode)
            if default_provider_mode is not None
            else resolved.get("defaultProviderMode", "managed")
        )
        # Keep the machine-local path compatible with existing senders and waiters.
        user = str(os.getuid() if hasattr(os, "getuid") else Path.home())
        runtime_dir = env_get("HMUX_RUNTIME_DIR")
        bell_base = Path(runtime_dir or doorbell_base())
        self.doorbell_dir = bell_base / (RUNTIME_PREFIX + "b" + key(f"{self.bus_dir}\0{user}")[:12])
        # v0.4.1 used one directory for both listener sockets and provider records.
        legacy_seed = self.bus_dir if self.bus_source != "state" else (
            self.state if resolved["usingCustomState"] else self.home
        )
        self.legacy_run = bell_base / (RUNTIME_PREFIX + key(str(legacy_seed) + user)[:12])
        if bus_only:
            return

        effective_binary = binary or (self.drivers_config.get("codex") or {}).get("binary")
        if require_binary:
            self.binary = discover_binary(effective_binary, home=self.home)
        else:
            try:
                self.binary = discover_binary(effective_binary, home=self.home)
            except RuntimeFailure:
                self.binary = effective_binary or "codex"
        self.app_socket = str(app_socket or os.environ.get("CODEX_APP_SERVER_SOCKET") or self.home/"app-server-control"/"app-server-control.sock")
        private_dir(self.state)
        home_state = self.home / HOME_STATE_NAME
        self.custom_state = str(self.state) if resolved["usingCustomState"] or self.state != home_state else None
        private_dir(self.bus_dir)
        # Keep AF_UNIX paths short. This is transient machine-local state.
        base = Path(runtime_dir or tempfile.gettempdir())
        run_seed = str(self.home) + user
        if self.state != home_state:
            run_seed = f"{self.home}\0{self.state}\0{user}"
        self.run = base / (RUNTIME_PREFIX + key(run_seed)[:12])
        self.run_security = None
        try:
            self.run_security = private_socket_directory(self.run)
        except RuntimeFailure as error:
            if strict_socket_dir:
                raise
            self.run_security = getattr(error, "status", None) or {
                "path": str(self.run),
                "platform": "windows" if os.name == "nt" else "posix",
                "private": False,
                "ownerMatches": False,
                "protected": False,
                "unexpectedPrincipals": [],
                "repaired": False,
                "removedPrincipals": [],
                "error": str(error),
                "remediation": None,
            }
        self.config = self._read_config()
        profile = self.config.get("profiles", {}).get(self.config.get("profile"), {})
        self.configured_default_provider = profile.get(
            "model_provider", self.config.get("model_provider", "openai")
        )
        self._app_provider: str | None = None
        self._app_checked = False

    @property
    def default_provider(self) -> str:
        return self._app_provider or self.configured_default_provider

    @default_provider.setter
    def default_provider(self, value: str) -> None:
        self.configured_default_provider = value

    def _read_config(self):
        try:
            return tomllib.loads((self.home/"config.toml").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    async def app(self) -> Endpoint:
        ep = Endpoint(self.default_provider, self.app_socket, self.binary)
        async with ep.rpc(timeout=3) as c:
            response = await c.request("config/read", {"includeLayers": False})
            provider = response.get("config", {}).get("model_provider") or self.configured_default_provider
            self._app_provider = provider
            ep.provider = provider
        self._app_checked = True
        return ep

    def record_path(self, provider):
        return self.run/(key(provider)+".json")

    def record(self, provider):
        return read_json(self.record_path(provider))

    @staticmethod
    def process_matches(record):
        if not record or not record.get("owned"):
            return False
        try:
            process = psutil.Process(record["pid"])
            cmdline = process.cmdline()
            sock = str(record["socket"])
            listen_arg = "unix://" + sock
            has_socket = listen_arg in cmdline or sock in cmdline
            return (
                abs(process.create_time() - record["created"]) < 0.01
                and has_socket
                and "app-server" in cmdline
            )
        except (psutil.Error, KeyError, TypeError, ValueError):
            return False

    def _owned_managed_identities(self) -> set[tuple[int, float]]:
        identities: set[tuple[int, float]] = set()
        for directory in (self.run, self.legacy_run):
            try:
                if not directory.is_dir():
                    continue
                paths = list(directory.glob("*.json"))
            except OSError:
                continue
            for path in paths:
                try:
                    rec = read_json(path)
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict) and self.process_matches(rec):
                    identities.add((int(rec["pid"]), float(rec["created"])))
        return identities

    @staticmethod
    def _normalize_unix_socket_path(raw: str) -> str:
        value = raw[len("unix://"):] if raw.lower().startswith("unix://") else raw
        if os.name == "nt" and len(value) >= 3 and value[0] == "/" and value[2] == ":":
            value = value[1:]
        if not value:
            return ""
        try:
            resolved = os.path.realpath(value)
        except OSError:
            resolved = os.path.normpath(value)
        return os.path.normcase(resolved)

    @classmethod
    def _classify_app_server_cmdline(cls, cmdline: list[str]) -> tuple[str | None, str | None]:
        """Classify an `app-server` process as ('unix'|'ws'|'stdio', normalized_socket_or_None).

        Returns ``(None, None)`` when argv is not an actual `app-server` server process
        (for example `app-server proxy`, `app-server daemon ...`, or `exec app-server`).
        """
        opts_with_value = {"-c", "--config", "-p", "--profile", "-m", "--model", "-C", "--cd"}
        idx = 1
        while idx < len(cmdline):
            token = cmdline[idx]
            if token in opts_with_value:
                idx += 2
                continue
            if token.startswith("-"):
                idx += 1
                continue
            if token != "app-server":
                return None, None
            rest = cmdline[idx + 1:]
            if rest and rest[0] in {"proxy", "daemon", "generate-ts", "generate-json-schema", "help"}:
                return None, None
            transport = "stdio"
            sock_path: str | None = None
            j = 0
            while j < len(rest):
                arg = rest[j]
                listen_val: str | None = None
                if arg == "--listen" and j + 1 < len(rest):
                    listen_val = rest[j + 1]
                    j += 2
                elif arg.startswith("--listen="):
                    listen_val = arg.split("=", 1)[1]
                    j += 1
                elif arg == "--managed-daemon":
                    transport = "unix"
                    j += 1
                else:
                    j += 1
                    continue
                if listen_val is not None:
                    lower = listen_val.lower()
                    if lower.startswith("unix://"):
                        transport = "unix"
                        suffix = listen_val[len("unix://"):]
                        sock_path = cls._normalize_unix_socket_path(listen_val) if suffix else None
                    elif lower.startswith(("ws://", "wss://")):
                        transport = "ws"
                        sock_path = None
                    elif lower.startswith("stdio://"):
                        transport = "stdio"
                        sock_path = None
            return transport, sock_path
        return None, None

    @classmethod
    def _is_app_server_cmdline(cls, cmdline: list[str]) -> bool:
        """True when argv's actual subcommand is `app-server` (not `app-server proxy` or `exec app-server`)."""
        return cls._classify_app_server_cmdline(cmdline)[0] is not None

    @staticmethod
    def _is_desktop_app_exe(exe_path: str) -> bool:
        norm = exe_path.replace("\\", "/").casefold()
        if norm.endswith("/codex.app/contents/macos/codex"):
            return True
        if norm.endswith("/openai/codex/codex.exe"):
            return True
        parts = [part for part in norm.split("/") if part]
        for idx, part in enumerate(parts[:-1]):
            if part == "windowsapps" and parts[idx + 1].startswith("openai.codex_"):
                leaf = parts[-1]
                middle = parts[idx + 2 : -1]
                if leaf == "chatgpt.exe":
                    return True
                if leaf == "codex.exe" and "resources" not in middle and "bin" not in middle:
                    return True
        return False

    def _detect_external_codex_app(self) -> tuple[list[dict], bool]:
        """Detect visible external Codex App / app-server processes for this user & home.

        Returns ``(matches, certain)``. Each match records ``pid``, ``kind``
        (``unix-daemon`` | ``stdio-desktop`` | ``ws-server`` | ``desktop-app``),
        ``name``, and optional normalized ``socket`` path.
        """
        owned = self._owned_managed_identities()
        my_pid = os.getpid()
        my_uid = os.getuid() if hasattr(os, "getuid") else None
        binary_names = {"codex", "codex.exe"}
        if self.binary:
            binary_names.add(Path(self.binary).name.casefold())

        matches: list[dict] = []
        certain = True
        try:
            iterator = list(psutil.process_iter(["pid", "name", "exe", "cmdline", "create_time"]))
        except (psutil.Error, OSError):
            return [], False

        for proc in iterator:
            try:
                pid = proc.pid
                if pid == my_pid:
                    continue
                info = proc.info
                created = info.get("create_time")
                if any(opid == pid and created is not None and abs(created - ocreated) < 0.01 for opid, ocreated in owned):
                    continue
                name = (info.get("name") or "").casefold()
                exe = info.get("exe") or ""
                cmdline = info.get("cmdline")
                exe_base = Path(exe).name.casefold() if exe else ""
                cmd_base = Path(cmdline[0]).name.casefold() if cmdline else ""
                looks_codex = name in binary_names or exe_base in binary_names or cmd_base in binary_names
                if not looks_codex and exe and self._is_desktop_app_exe(exe):
                    looks_codex = True
                if not looks_codex:
                    continue
                if my_uid is not None:
                    try:
                        if proc.uids().real != my_uid:
                            continue
                    except psutil.NoSuchProcess:
                        continue
                    except psutil.AccessDenied:
                        certain = False
                        continue
                if cmdline is None:
                    certain = False
                    continue
                transport, sock_path = self._classify_app_server_cmdline(cmdline)
                is_app_server = transport is not None
                is_desktop = bool(exe and self._is_desktop_app_exe(exe)) and not is_app_server
                if is_desktop and any(arg.startswith("--type=") for arg in cmdline[1:]):
                    # Skip Electron renderer/gpu/utility/crashpad child helpers.
                    continue
                if not (is_app_server or is_desktop):
                    continue
                target_sock = self._normalize_unix_socket_path(self.app_socket)
                proc_env: dict[str, str] | None = None
                try:
                    proc_env = proc.environ()
                except (psutil.Error, OSError, RuntimeError):
                    proc_env = None
                proc_home_raw = proc_env.get("CODEX_HOME") if isinstance(proc_env, dict) else None
                proc_home_path: Path | None = None
                if proc_home_raw:
                    try:
                        proc_home_path = Path(proc_home_raw).expanduser().resolve()
                    except OSError:
                        proc_home_path = None
                if is_app_server and transport == "unix":
                    if sock_path is not None:
                        # Explicit --listen path is authoritative even if CODEX_HOME differs.
                        if sock_path != target_sock and proc_home_path is not None and proc_home_path != self.home:
                            continue
                    elif proc_env is not None:
                        eff_home = proc_home_path if proc_home_path is not None else (Path.home() / ".codex").resolve()
                        sock_path = self._normalize_unix_socket_path(
                            str(eff_home / "app-server-control" / "app-server-control.sock")
                        )
                        if eff_home != self.home and sock_path != target_sock:
                            continue
                else:
                    # Skip only when we can affirmatively confirm a different CODEX_HOME.
                    if proc_home_path is not None and proc_home_path != self.home:
                        continue
                if is_app_server:
                    kind = (
                        "unix-daemon" if transport == "unix"
                        else "ws-server" if transport == "ws"
                        else "stdio-desktop"
                    )
                else:
                    kind = "desktop-app"
                matches.append({
                    "pid": pid,
                    "kind": kind,
                    "name": info.get("name") or exe_base or cmd_base,
                    "socket": sock_path,
                })
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                continue
            except (psutil.Error, OSError):
                certain = False
        return matches, certain

    def _conflicting_app_socket_daemons(self) -> list[dict]:
        """Return external unix-daemon processes bound to `self.app_socket`."""
        matches, _ = self._detect_external_codex_app()
        target_sock = self._normalize_unix_socket_path(self.app_socket)
        os_default_sock = self._normalize_unix_socket_path(
            str((Path.home() / ".codex").resolve() / "app-server-control" / "app-server-control.sock")
        )
        conflicts: list[dict] = []
        for item in matches:
            if item.get("kind") != "unix-daemon":
                continue
            sock = item.get("socket")
            if (sock is None and target_sock == os_default_sock) or (sock and sock == target_sock):
                conflicts.append(item)
        return conflicts

    async def loaded_threads(self, ep: Endpoint) -> set[str]:
        """Return all loaded thread IDs on ``ep``, paging through ``thread/loaded/list``."""
        ids: set[str] = set()
        cursor = None
        seen_cursors = set()
        async with ep.rpc() as c:
            for _ in range(_MAX_LOADED_PAGES):
                params = {"cursor": cursor} if cursor else {}
                resp = await c.request("thread/loaded/list", params)
                for tid in resp.get("data", []):
                    if isinstance(tid, str):
                        ids.add(tid)
                cursor = resp.get("nextCursor")
                if cursor is None or cursor == "":
                    return ids
                if not isinstance(cursor, str) or cursor in seen_cursors:
                    raise RuntimeFailure("Invalid or repeated thread/loaded/list cursor")
                seen_cursors.add(cursor)
        raise RuntimeFailure("Exceeded thread/loaded/list page limit")

    def _legacy_process_matches(self, record, provider: str, socket: Path) -> bool:
        if (not isinstance(record, dict) or record.get("provider") != provider
                or record.get("socket") != str(socket) or not self.process_matches(record)):
            return False
        # A legacy directory could be shared by two Codex homes via --bus-dir.
        try:
            home = psutil.Process(record["pid"]).environ().get("CODEX_HOME")
            return bool(home and Path(home).resolve() == self.home)
        except (psutil.Error, OSError, RuntimeError):
            return False

    def _has_legacy_dir(self) -> bool:
        try:
            return self.legacy_run.is_dir() and not self.legacy_run.samefile(self.run)
        except FileNotFoundError:
            return False

    @asynccontextmanager
    async def _provider_locks(self, provider: str):
        lock_name = key(provider) + ".lock"
        async with AsyncExitStack() as locks:
            await locks.enter_async_context(locked(self.run / lock_name))

            async def lock_legacy() -> bool:
                if not self._has_legacy_dir():
                    return False
                await locks.enter_async_context(locked(self.legacy_run / lock_name))
                return True

            yield lock_legacy

    async def _legacy_service(self, provider: str) -> ManagedService | None:
        path = self.legacy_run / (key(provider) + ".json")
        socket = self.legacy_run / (key(provider)[:12] + ".sock")
        diagnostic = f"Cannot verify v0.4.1 managed provider {provider} in {self.legacy_run}"
        try:
            record = read_json(path)
        except (OSError, ValueError) as error:
            raise RuntimeFailure(f"{diagnostic}: cannot read the provider record") from error
        pid = record.get("pid") if isinstance(record, dict) else None
        live = isinstance(pid, int) and pid > 0 and psutil.pid_exists(pid)
        if live:
            try:
                created = psutil.Process(pid).create_time()
            except psutil.NoSuchProcess:
                live = False
            except psutil.Error:
                pass  # An inaccessible PID is still an ownership conflict.
            else:
                old_created = record.get("created")
                if (type(old_created) in (int, float) and math.isfinite(old_created)
                        and math.isfinite(created) and abs(created - old_created) >= .01):
                    live = False  # The recorded service's PID has been reused.
        if live and not self._legacy_process_matches(record, provider, socket):
            raise RuntimeFailure(f"{diagnostic}: PID {pid} is alive but ownership is unclear; inspect the legacy service")
        if not live and not socket.exists():
            return None
        ep = Endpoint(provider, str(socket), self.binary, owned=live, pid=pid if live else None,
                      version=record.get("version") if live else None)
        try:
            await self._probe(ep)
        except (TransportError, OSError):
            return ManagedService(ep, path, record, False) if live else None
        except (RpcError, RuntimeFailure) as error:
            raise RuntimeFailure(f"{diagnostic}: {error}") from error
        if not self._legacy_process_matches(record, provider, socket):
            raise RuntimeFailure(f"{diagnostic}: an endpoint responded without matching process ownership")
        return ManagedService(ep, path, record, True)

    async def legacy_services(self):
        """Discover verifiably owned v0.4.1 services without taking write locks."""
        if not self._has_legacy_dir():
            return
        for path in sorted(self.legacy_run.glob("*.json")):
            try:
                record = read_json(path)
                provider = record.get("provider") if isinstance(record, dict) else None
                if not isinstance(provider, str) or not provider or path.name != key(provider) + ".json":
                    continue
                service = await self._legacy_service(provider)
            except (OSError, ValueError, RuntimeFailure):
                continue
            if service is not None:
                yield service

    async def _probe(self, ep: Endpoint):
        async with ep.rpc(timeout=3) as c:
            response = await c.request("config/read", {"includeLayers": False})
            actual = response.get("config", {}).get("model_provider") or "openai"
            if actual != ep.provider:
                raise RuntimeFailure(f"Endpoint provider mismatch: expected {ep.provider}, received {actual}")
        return ep

    async def _managed_endpoint(self, provider: str, *, start: bool, is_default: bool = False) -> Endpoint:
        providers = self.config.get("model_providers", {})
        if provider != "openai" and provider not in providers:
            raise RuntimeFailure(f"Unknown native provider ID: {provider}")
        async with self._provider_locks(provider) as lock_legacy:
            if is_default:
                # Re-check App inside the lock in case it came online while waiting.
                try:
                    app_ep = await self.app()
                    if app_ep.provider == provider:
                        return app_ep
                except (TransportError, RpcError, OSError):
                    self._app_provider = None
            record = self.record(provider)
            if record:
                ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
                owned_now = self.process_matches(record)
                if not is_default or owned_now:
                    try:
                        await self._probe(ep)
                        ep.owned = owned_now
                        return ep
                    except (TransportError, RpcError, OSError):
                        if owned_now:
                            raise RuntimeFailure(
                                f"Managed {provider} process is alive but unreachable; inspect server status"
                            )
                else:
                    try:
                        await self._probe(ep)
                    except (TransportError, RpcError, OSError):
                        pass
                    else:
                        raise RuntimeFailure(
                            f"Default provider socket {ep.socket} responded without verifiable ownership; inspect server status"
                        )
            if await lock_legacy():
                previous = await self._legacy_service(provider)
                if previous is not None:
                    if not previous.reachable:
                        raise RuntimeFailure(
                            f"v0.4.1 managed provider {provider} in {self.legacy_run} is alive but unreachable"
                        )
                    return previous.endpoint
            if not start:
                raise RuntimeFailure(f"No running local server for {provider}")
            if is_default:
                conflicts = self._conflicting_app_socket_daemons()
                if conflicts:
                    pids = ", ".join(str(item["pid"]) for item in conflicts[:4])
                    hint = (
                        " (running in an elevated Administrator terminal; re-run from a standard non-elevated terminal)"
                        if windows_is_elevated() is True
                        else " (check socket permissions, non-elevated terminal on Windows, or restart the daemon)"
                    )
                    raise RuntimeFailure(
                        f"Default App control socket {self.app_socket} is unreachable even though external unix daemon "
                        f"PID {pids} is running for {provider}{hint}"
                    )
            sock = str(self.run/(key(provider)[:12]+".sock"))
            same_as_app_socket = (
                self._normalize_unix_socket_path(sock) == self._normalize_unix_socket_path(self.app_socket)
            )
            if same_as_app_socket:
                raise RuntimeFailure(
                    f"Refusing to start or overwrite managed socket {sock}: path matches configured App control "
                    f"socket {self.app_socket}"
                )
            # A restored/missing record must not make an existing socket our process.
            try:
                existing = await self._probe(Endpoint(provider, sock, self.binary))
            except (TransportError, RpcError, OSError):
                existing = None
            if existing is not None:
                if is_default:
                    raise RuntimeFailure(
                        f"Unowned socket {sock} is already responding for default provider {provider}; inspect server status"
                    )
                return existing
            try:
                Path(sock).unlink(missing_ok=True)
            except OSError as error:
                raise RuntimeFailure("Cannot remove stale owned runtime socket") from error
            command = [self.binary, "-c", "model_provider="+json.dumps(provider), "app-server", "--listen", "unix://"+sock]
            env = {**os.environ, "CODEX_HOME": str(self.home)}
            kwargs = {"start_new_session": True} if os.name != "nt" else {
                "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
            log_path = self.run/(key(provider)+".log")
            with log_path.open("ab") as log:
                process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
            try:
                created = psutil.Process(process.pid).create_time()
                ver_kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") else {}
                version = subprocess.run(
                    [self.binary, "--version"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                    **ver_kwargs,
                ).stdout.strip()
                ep = Endpoint(provider, sock, self.binary, True, process.pid, version)
                record = {**asdict(ep), "created": created, "log": str(log_path)}
                atomic_json(self.record_path(provider), record)
                deadline = time.monotonic()+30
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        extra = ""
                        tail = _read_file_tail(log_path, 512)
                        if "non-elevated" in tail.lower():
                            extra = " (re-run from a non-elevated standard user terminal)"
                        raise RuntimeFailure(f"Native server exited ({process.returncode}); inspect {log_path}{extra}")
                    try:
                        return await self._probe(ep)
                    except (TransportError, RpcError, OSError):
                        await asyncio.sleep(.15)
                raise RuntimeFailure(f"Native server did not become ready; inspect {log_path}")
            except BaseException:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 10)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await asyncio.to_thread(process.wait)
                self.record_path(provider).unlink(missing_ok=True)
                if not same_as_app_socket:
                    Path(sock).unlink(missing_ok=True)
                raise

    def _app_only_unavailable_error(self, provider: str, app_error: Exception | None) -> RuntimeFailure:
        err_text = str(app_error or "").strip()
        is_elevated = windows_is_elevated() is True or "non-elevated" in err_text.lower()
        elev_note = (
            " Native codex.exe rejects elevated (Administrator) terminals; re-run from a standard non-elevated terminal."
            if is_elevated
            else ""
        )
        try:
            sock_exists: bool | None = Path(self.app_socket).exists()
            inspect_err: OSError | None = None
        except OSError as exc:
            sock_exists = None
            inspect_err = exc
        if sock_exists is True:
            detail = f" ({err_text})" if err_text else ""
            return RuntimeFailure(
                f"Default App endpoint {self.app_socket} exists on disk but is unreachable for {provider} "
                f"(defaultProviderMode=app-only){detail}.{elev_note} Check whether the control daemon is running "
                f"or switch to 'hmux config set --default-provider-mode managed'"
            )
        if sock_exists is None:
            detail = f" ({inspect_err})" if inspect_err else ""
            return RuntimeFailure(
                f"Default App endpoint {self.app_socket} could not be inspected for {provider} "
                f"(defaultProviderMode=app-only){detail}.{elev_note}"
            )
        if os.name == "nt":
            return RuntimeFailure(
                f"Default App endpoint unavailable for {provider} (defaultProviderMode=app-only). "
                f"Windows Codex Desktop uses a private stdio:// child and does not expose {self.app_socket}; "
                f"run 'hmux config set --default-provider-mode managed' (default) or start "
                f"'codex app-server daemon start'{elev_note}"
            )
        return RuntimeFailure(
            f"Default App endpoint unavailable for {provider} (defaultProviderMode=app-only); "
            f"connect the App control daemon or run 'hmux config set --default-provider-mode managed'{elev_note}"
        )

    async def endpoint(self, provider: str | None = None, *, start: bool = True) -> Endpoint:
        # Always probe the running App when needed, without clobbering configured_default_provider.
        app_ep: Endpoint | None = None
        app_error: Exception | None = None
        try:
            app_ep = await self.app()
        except (TransportError, RpcError, OSError) as error:
            self._app_provider = None
            self._app_checked = True
            app_error = error

        effective_provider = provider or (app_ep.provider if app_ep is not None else self.configured_default_provider)
        if app_ep is not None and effective_provider == app_ep.provider:
            return app_ep

        is_default = effective_provider == self.configured_default_provider
        if is_default:
            if self.default_provider_mode == "app-only":
                if app_ep is not None:
                    raise RuntimeFailure(
                        f"Default App endpoint is serving provider {app_ep.provider!r}, not configured default "
                        f"{effective_provider!r} (defaultProviderMode=app-only); switch the App provider or run "
                        f"'hmux config set --default-provider-mode managed'"
                    )
                raise self._app_only_unavailable_error(effective_provider, app_error) from app_error
            return await self._managed_endpoint(effective_provider, start=start, is_default=True)

        return await self._managed_endpoint(effective_provider, start=start, is_default=False)

    async def _owned_managed_for_provider(self, provider: str) -> Endpoint | None:
        record = self.record(provider)
        if isinstance(record, dict) and record.get("provider") == provider and self.process_matches(record):
            ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
            try:
                await self._probe(ep)
                ep.owned = True
                return ep
            except (TransportError, RpcError, OSError) as error:
                raise RuntimeFailure(
                    f"Managed {provider} process is alive but unreachable; inspect server status"
                ) from error
        if self._has_legacy_dir():
            legacy = await self._legacy_service(provider)
            if legacy is not None:
                if not legacy.reachable:
                    raise RuntimeFailure(
                        f"v0.4.1 managed provider {provider} in {self.legacy_run} is alive but unreachable"
                    )
                return legacy.endpoint
        return None

    async def endpoint_for_thread(self, provider: str, thread_id: str, *, start: bool = True) -> Endpoint:
        """Route an existing thread to the instance that actually holds it when both App and managed exist."""
        if provider == self.configured_default_provider and self.default_provider_mode == "app-only":
            return await self.endpoint(provider, start=start)

        managed_ep: Endpoint | None = None
        managed_error: RuntimeFailure | None = None
        try:
            managed_ep = await self._owned_managed_for_provider(provider)
        except RuntimeFailure as error:
            managed_error = error

        app_ep: Endpoint | None = None
        try:
            candidate = await self.app()
            if candidate.provider == provider:
                app_ep = candidate
        except (TransportError, RpcError, OSError):
            self._app_provider = None
            self._app_checked = True

        if managed_error is not None:
            if app_ep is not None:
                app_loaded = await self.loaded_threads(app_ep)
                if thread_id in app_loaded:
                    return app_ep
            raise managed_error

        if managed_ep is None:
            if app_ep is not None:
                return app_ep
            return await self.endpoint(provider, start=start)

        if app_ep is None:
            return managed_ep

        # Both App and an owned managed server are live for the same provider: route by loaded ownership.
        app_loaded, managed_loaded = await asyncio.gather(
            self.loaded_threads(app_ep),
            self.loaded_threads(managed_ep),
        )
        in_app = thread_id in app_loaded
        in_managed = thread_id in managed_loaded
        if in_app and in_managed:
            raise RuntimeFailure(
                f"Thread {thread_id} is loaded in both the Codex App and managed {provider} server; "
                f"stop the duplicate managed server with 'hmux server stop --provider {provider}'"
            )
        if in_managed:
            return managed_ep
        return app_ep

    async def catalog(self):
        try:
            return await self.app()
        except (TransportError, RpcError, OSError):
            for path in self.run.glob("*.json"):
                record = read_json(path)
                if not isinstance(record, dict) or not record.get("provider") or not record.get("socket"):
                    continue
                ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
                try:
                    return await self._probe(ep)
                except (TransportError, RpcError, OSError):
                    continue
            async for service in self.legacy_services():
                if service.reachable:
                    return service.endpoint
        raise RuntimeFailure("No reachable catalog endpoint; connect the App or ensure a provider server")

    async def status(self):
        rows = []
        try:
            rows.append({**asdict(await self.app()), "reachable": True, "kind": "app"})
        except (TransportError, RpcError, OSError):
            rows.append({"provider": self.default_provider, "socket": self.app_socket, "owned": False, "kind": "app", "reachable": False})
        if self.run_security is None or self.run_security.get("private", True):
            try:
                record_paths = sorted(self.run.glob("*.json")) if self.run.is_dir() else []
            except OSError:
                record_paths = []
            for path in record_paths:
                try:
                    record = read_json(path)
                except (OSError, ValueError):
                    continue
                if not isinstance(record, dict) or not record.get("provider") or not record.get("socket"):
                    continue
                ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
                try:
                    await self._probe(ep)
                    reachable = True
                except (TransportError, RpcError, OSError, RuntimeFailure):
                    reachable = False
                rows.append({**asdict(ep), "owned": self.process_matches(record), "reachable": reachable, "kind": "managed", "log": record.get("log")})
        async for service in self.legacy_services():
            rows.append({**asdict(service.endpoint), "reachable": service.reachable,
                         "kind": "managed", "log": service.record.get("log")})
        return rows

    async def stop(self, provider):
        # Stop is strictly restricted to our verified owned managed process identity;
        # the external Codex App server is never stopped by this tool.
        try:
            await self.app()
        except (TransportError, RpcError, OSError):
            self._app_provider = None
        async with self._provider_locks(provider) as lock_legacy:
            record = self.record(provider)
            legacy = None
            expected_sock = (self.run / (key(provider)[:12] + ".sock")).resolve()
            if (
                isinstance(record, dict)
                and record.get("provider") == provider
                and self.process_matches(record)
                and Path(record["socket"]).resolve() == expected_sock
            ):
                ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
                path = self.record_path(provider)
            elif await lock_legacy() and (legacy := await self._legacy_service(provider)) is not None:
                ep, path, record = legacy.endpoint, legacy.record_path, legacy.record
                if not legacy.reachable:
                    raise RuntimeFailure(f"Managed provider {provider} at {path} is unreachable; cannot check active tasks")
            else:
                if provider in {self.default_provider, self.configured_default_provider}:
                    raise RuntimeFailure("The default App server is never stopped by this tool")
                raise RuntimeFailure("No matching owned process; refusing to stop a foreign or stale PID")
            if Path(ep.socket).resolve() == Path(self.app_socket).resolve():
                raise RuntimeFailure("The default App server is never stopped by this tool")
            loaded = await self.loaded_threads(ep)
            async with ep.rpc() as c:
                for tid in loaded:
                    row = await c.request("thread/read", {"threadId": tid, "includeTurns": True})
                    if any(t.get("status") == "inProgress" for t in row["thread"].get("turns", [])):
                        raise RuntimeFailure("Owned server has active tasks; interrupt the intended task first")
            process = psutil.Process(record["pid"])
            matches = (self._legacy_process_matches(record, provider, Path(ep.socket))
                       if legacy is not None else self.process_matches(record))
            if not matches:
                raise RuntimeFailure("Managed process identity changed while checking active tasks")
            process.terminate()
            await asyncio.to_thread(process.wait, 15)
            path.unlink(missing_ok=True)
            Path(record["socket"]).unlink(missing_ok=True)
            return {"provider": provider, "stopped": True, "pid": record["pid"]}


async def build_doctor_report(
    runtime: Runtime,
    tasks,
    *,
    version: str,
    provider: str | None = None,
    include_app_checks: bool = True,
    install_meta: dict | None = None,
) -> dict:
    """Build a unified local/remote doctor or server-status report."""
    all_rows = await runtime.status()
    rows = [r for r in all_rows if r["provider"] == provider] if provider else list(all_rows)
    out: dict = {
        "version": version,
        "node": runtime.node_id,
        "bus": runtime.bus_name,
        "sharedBus": runtime.shared_bus,
        "home": str(runtime.home),
        "stateDirectory": str(runtime.state),
        "busDirectory": str(runtime.bus_dir),
        "stateSource": runtime.state_source,
        "configFile": str(runtime.config_file),
        "binary": runtime.binary,
        "runtimeDirectory": str(runtime.run),
        "defaultProvider": runtime.default_provider,
        "configuredDefaultProvider": runtime.configured_default_provider,
        "defaultProviderMode": runtime.default_provider_mode,
        "inboxChannelCount": len(tasks.inboxes.known_channels()),
        "mailScopes": tasks.mail.list_scopes(),
        "presenceCount": len([p for p in tasks.presence.list_instances() if p["status"] != "stale"]),
        "servers": rows,
    }
    if runtime.run_security is not None:
        out["runtimeDirectorySecurity"] = runtime.run_security
    elevated = windows_is_elevated()
    if elevated is not None:
        out["elevated"] = elevated

    warnings: list[str] = []
    if elevated is True:
        warnings.append(
            "Current Windows process is running elevated (Administrator). Native codex.exe app-server "
            "rejects elevated tokens ('daemon connection requires non-elevated current-user tokens'); "
            "re-run hmux from a standard non-elevated user terminal."
        )
    if runtime.run_security is not None and not runtime.run_security.get("private", True):
        detail = runtime.run_security.get("error") or (
            f"runtimeDirectory ({runtime.run}) is not private to the current user"
        )
        remediation = runtime.run_security.get("remediation")
        if remediation and remediation not in detail:
            detail = f"{detail} {remediation}"
        warnings.append(detail)

    if include_app_checks:
        if runtime._has_legacy_dir():
            legacy_sec = inspect_socket_directory(runtime.legacy_run)
            if not legacy_sec.get("private", True):
                principals = ", ".join(legacy_sec.get("unexpectedPrincipals") or [])
                reason = f" ({principals})" if principals else ""
                warnings.append(
                    f"Legacy runtimeDirectory ({runtime.legacy_run}) is not private to the current user{reason}; "
                    f"remove stale legacy sockets or restrict its permissions before reusing v0.4.1 daemons"
                )
        app_row = next((r for r in all_rows if r.get("kind") == "app"), None)
        if app_row is not None and app_row.get("reachable"):
            dup_managed = [
                r for r in all_rows
                if r.get("kind") == "managed"
                and r.get("owned")
                and r.get("provider") == app_row.get("provider")
                and r.get("socket") != app_row.get("socket")
            ]
            if dup_managed:
                warnings.append(
                    f"Both the Codex App and an owned managed server are running for default provider "
                    f"'{app_row.get('provider')}'. Once managed tasks finish, run "
                    f"'hmux server stop --provider {app_row.get('provider')}' to avoid split instances."
                )
        if app_row is not None and not app_row.get("reachable"):
            app_sock = Path(runtime.app_socket)
            try:
                app_sock_exists: bool | None = app_sock.exists()
                app_sock_err: OSError | None = None
            except OSError as exc:
                app_sock_exists = None
                app_sock_err = exc
            if app_sock_exists is False:
                if os.name == "nt":
                    mode_hint = (
                        " Switch back to 'hmux config set --default-provider-mode managed' (default) to let hmux "
                        "host an isolated default server automatically, or start 'codex app-server daemon start'."
                        if runtime.default_provider_mode == "app-only"
                        else " In 'managed' mode hmux starts an isolated default server automatically when needed "
                             "(threads created on a separate server appear in Codex Desktop after refresh/restart)."
                    )
                    warnings.append(
                        f"Default Codex App control socket ({runtime.app_socket}) was not found. "
                        f"Windows Codex Desktop uses a private stdio:// process and does not expose a local control "
                        f"socket (or set CODEX_APP_SERVER_SOCKET).{mode_hint}"
                    )
                else:
                    mode_hint = (
                        " Run 'hmux config set --default-provider-mode managed' (default) to allow an isolated "
                        "managed default server when no App control daemon is running."
                        if runtime.default_provider_mode == "app-only"
                        else " In 'managed' mode hmux starts an isolated default server automatically when needed."
                    )
                    warnings.append(
                        f"Default Codex App control socket ({runtime.app_socket}) was not found. "
                        f"Opening Codex Desktop App alone may not expose a local control socket unless its "
                        f"control daemon is enabled (or set CODEX_APP_SERVER_SOCKET). Managed non-default "
                        f"providers can still start independently.{mode_hint}"
                    )
            elif app_sock_exists is True:
                elev_hint = (
                    " Running elevated (Administrator) on Windows causes codex.exe to reject daemon connections."
                    if elevated is True
                    else " Check whether the control daemon exited (stale socket) or needs to be restarted."
                )
                warnings.append(
                    f"Default Codex App control socket ({runtime.app_socket}) exists on disk but is unreachable."
                    f"{elev_hint}"
                )
            else:
                warnings.append(
                    f"Default Codex App control socket ({runtime.app_socket}) could not be inspected ({app_sock_err})."
                )
            try:
                parent_is_dir = app_sock.parent.is_dir()
            except OSError:
                parent_is_dir = False
            if parent_is_dir:
                app_parent_sec = inspect_socket_directory(app_sock.parent)
                if not app_parent_sec.get("private", True):
                    principals = ", ".join(app_parent_sec.get("unexpectedPrincipals") or [])
                    reason = f" ({principals})" if principals else ""
                    if app_parent_sec.get("platform") == "windows":
                        warnings.append(
                            f"Codex App control socket directory ({app_sock.parent}) is not private to the "
                            f"current user{reason}; native codex app-server will reject it until restricted to your user"
                        )
                    else:
                        warnings.append(
                            f"Codex App control socket directory ({app_sock.parent}) has permissions broader than "
                            f"0700{reason}; run chmod 700 '{app_sock.parent}' if you want it strictly user-private"
                        )

    codex_net_fs = detect_network_fs(runtime.home)
    if codex_net_fs:
        warnings.append(
            f"CODEX_HOME ({runtime.home}) resides on network filesystem '{codex_net_fs}'; "
            f"never share CODEX_HOME across concurrent hosts"
        )
    state_net_fs = detect_network_fs(runtime.state)
    if state_net_fs and runtime.bus_dir == runtime.state and runtime.shared_bus:
        warnings.append(
            f"stateDir ({runtime.state}) is on network filesystem '{state_net_fs}' and shared with busDir; "
            f"set a node-local stateDir separate from shared busDir"
        )
    elif state_net_fs and not runtime.shared_bus:
        warnings.append(
            f"stateDir ({runtime.state}) is on network filesystem '{state_net_fs}'; "
            f"keep Layer 1 stateDir node-local and configure busDir separately for shared Layer 2"
        )

    if warnings:
        out["warnings"] = warnings
    if install_meta is not None:
        out["installMeta"] = install_meta
    return out
