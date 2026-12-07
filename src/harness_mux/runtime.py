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

from .compat import HOME_STATE_NAME, RUNTIME_PREFIX, env_get
from .config import resolve_state_dir, validate_default_provider_mode
from .socket_acl import (
    SocketAclError,
    ensure_private_socket_directory,
    inspect_socket_directory,
)
from .state import atomic_json, detect_network_fs, key, locked, private_dir, read_json
from .transport import Rpc, RpcError, TransportError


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


def discover_binary(explicit: str | None = None, *, home: Path | None = None) -> str:
    candidate = explicit or env_get("HMUX_CODEX_BINARY")
    if candidate:
        found = shutil.which(candidate) or candidate
        found_path = Path(found)
        if not found_path.is_file():
            raise RuntimeFailure("Configured Codex binary does not exist")
        if os.name == "nt":
            native = _resolve_windows_native_codex(found_path.absolute())
            if native is not None:
                return str(native)
        return str(found_path.absolute())
    # Prefer the App's actual bundled native daemon on Windows over an older PATH CLI.
    if os.name == "nt":
        codex_home = Path(home) if home is not None else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        daemons = sorted(codex_home.glob("packages/app-server-daemon/releases/*/bin/codex.exe"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        if daemons:
            return str(daemons[0])
        root = Path(os.environ.get("LOCALAPPDATA", ""))
        found_app = sorted(root.glob("OpenAI/Codex/**/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
        if found_app:
            return str(found_app[0])
    found = shutil.which("codex")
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
        self.socket_dir = resolved["effectiveSocketDir"]
        self.doorbell_mode = resolved["doorbellMode"]
        self.default_provider_mode = (
            validate_default_provider_mode(default_provider_mode)
            if default_provider_mode is not None
            else resolved.get("defaultProviderMode", "app-only")
        )
        # Keep the machine-local path compatible with existing senders and waiters.
        user = str(os.getuid() if hasattr(os, "getuid") else Path.home())
        bell_base = Path(env_get("HMUX_RUNTIME_DIR") or doorbell_base())
        self.doorbell_dir = bell_base / (RUNTIME_PREFIX + "b" + key(f"{self.bus_dir}\0{user}")[:12])
        # v0.4.1 used one directory for both listener sockets and provider records.
        legacy_base = Path(os.environ.get("CPR_RUNTIME_DIR") or doorbell_base())
        legacy_seed = self.bus_dir if self.bus_source != "state" else (
            self.state if resolved["usingCustomState"] else self.home
        )
        self.legacy_run = legacy_base / (RUNTIME_PREFIX + key(str(legacy_seed) + user)[:12])
        if bus_only:
            return

        if require_binary:
            self.binary = discover_binary(binary, home=self.home)
        else:
            try:
                self.binary = discover_binary(binary, home=self.home)
            except RuntimeFailure:
                self.binary = binary or "codex"
        self.app_socket = str(app_socket or os.environ.get("CODEX_APP_SERVER_SOCKET") or self.home/"app-server-control"/"app-server-control.sock")
        private_dir(self.state)
        home_state = self.home / HOME_STATE_NAME
        self.custom_state = str(self.state) if resolved["usingCustomState"] or self.state != home_state else None
        private_dir(self.bus_dir)
        # Keep AF_UNIX paths short. This is transient machine-local state.
        base = Path(env_get("HMUX_RUNTIME_DIR") or tempfile.gettempdir())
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
    def _is_app_server_cmdline(cmdline: list[str]) -> bool:
        """True when argv's actual subcommand is `app-server` (not `app-server proxy` or `exec app-server`)."""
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
            if token == "app-server":
                nxt = cmdline[idx + 1] if idx + 1 < len(cmdline) else None
                return nxt != "proxy"
            return False
        return False

    @staticmethod
    def _is_desktop_app_exe(exe_path: str) -> bool:
        norm = exe_path.replace("\\", "/").casefold()
        if norm.endswith("/codex.app/contents/macos/codex"):
            return True
        if norm.endswith("/openai/codex/codex.exe"):
            return True
        if "/windowsapps/openai.codex" in norm and norm.endswith("/codex.exe"):
            return True
        return False

    def _detect_external_codex_app(self) -> tuple[list[dict], bool]:
        """Detect visible external Codex App / app-server processes for this user & home.

        Returns ``(matches, certain)``. If process enumeration fails or a candidate
        Codex process cannot be inspected (e.g. AccessDenied on cmdline), ``certain``
        is ``False`` so ``auto`` mode refuses to silently start a duplicate daemon.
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
                is_app_server = self._is_app_server_cmdline(cmdline)
                is_desktop = bool(exe and self._is_desktop_app_exe(exe)) and not is_app_server
                if not (is_app_server or is_desktop):
                    continue
                # Skip only when we can affirmatively confirm a different CODEX_HOME.
                try:
                    proc_home = proc.environ().get("CODEX_HOME")
                    if proc_home and Path(proc_home).expanduser().resolve() != self.home:
                        continue
                except (psutil.Error, OSError, RuntimeError):
                    pass
                matches.append({
                    "pid": pid,
                    "kind": "app-server" if is_app_server else "desktop-app",
                    "name": info.get("name") or exe_base or cmd_base,
                })
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                continue
            except (psutil.Error, OSError):
                certain = False
        return matches, certain

    async def loaded_threads(self, ep: Endpoint) -> set[str]:
        """Return all loaded thread IDs on ``ep``, paging through ``thread/loaded/list``."""
        ids: set[str] = set()
        cursor = None
        async with ep.rpc() as c:
            while True:
                params = {"cursor": cursor} if cursor else {}
                resp = await c.request("thread/loaded/list", params)
                for tid in resp.get("data", []):
                    if isinstance(tid, str):
                        ids.add(tid)
                cursor = resp.get("nextCursor")
                if not cursor:
                    return ids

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
            if is_default and self.default_provider_mode == "auto":
                external, certain = self._detect_external_codex_app()
                if not certain:
                    raise RuntimeFailure(
                        f"Default App endpoint unavailable for {provider}, and process inspection was incomplete; "
                        f"reconnect the App or run 'hmux config set --default-provider-mode managed' to start an isolated managed server"
                    )
                if external:
                    pids = ", ".join(str(item["pid"]) for item in external[:4])
                    raise RuntimeFailure(
                        f"Default App endpoint unavailable for {provider}, and external Codex process(es) (PID {pids}) "
                        f"are running without exposing {self.app_socket}. Reconnect the App or run "
                        f"'hmux config set --default-provider-mode managed' to start an isolated managed server"
                    )
            sock = str(self.run/(key(provider)[:12]+".sock"))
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
                version = subprocess.run([self.binary, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
                ep = Endpoint(provider, sock, self.binary, True, process.pid, version)
                record = {**asdict(ep), "created": created, "log": str(log_path)}
                atomic_json(self.record_path(provider), record)
                deadline = time.monotonic()+30
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeFailure(f"Native server exited ({process.returncode}); inspect {log_path}")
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
                Path(sock).unlink(missing_ok=True)
                raise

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
        if is_default and app_ep is None:
            if self.default_provider_mode == "app-only":
                raise RuntimeFailure(
                    f"Default App endpoint unavailable for {effective_provider}; reconnect the App, "
                    f"or configure 'hmux config set --default-provider-mode auto' (headless/no App) "
                    f"or 'managed' (isolated server alongside an App without a control socket)"
                ) from app_error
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
        managed_ep = await self._owned_managed_for_provider(provider)
        if managed_ep is None:
            return await self.endpoint(provider, start=start)

        app_ep: Endpoint | None = None
        try:
            candidate = await self.app()
            if candidate.provider == provider:
                app_ep = candidate
        except (TransportError, RpcError, OSError):
            self._app_provider = None
            self._app_checked = True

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

    warnings: list[str] = []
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
            if not app_sock.exists():
                mode_hint = (
                    " Set 'hmux config set --default-provider-mode auto' (headless/no App) or 'managed' "
                    "(isolated managed server alongside a desktop App without a control socket) if needed."
                    if runtime.default_provider_mode == "app-only"
                    else f" Current defaultProviderMode is '{runtime.default_provider_mode}'."
                )
                warnings.append(
                    f"Default Codex App control socket ({runtime.app_socket}) was not found. "
                    f"Opening Codex Desktop App alone may not expose a local control socket unless its "
                    f"control daemon is enabled (or set CODEX_APP_SERVER_SOCKET). Managed non-default "
                    f"providers can still start independently.{mode_hint}"
                )
            if app_sock.parent.is_dir():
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
