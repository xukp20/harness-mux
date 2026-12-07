"""Find the App endpoint; ensure at most one owned local server per provider."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
import csv
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import tomllib

import psutil

from .compat import HOME_STATE_NAME, RUNTIME_PREFIX, env_get
from .config import resolve_state_dir
from .state import atomic_json, key, locked, private_dir, read_json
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


def discover_binary(explicit: str | None = None) -> str:
    candidate = explicit or env_get("HMUX_CODEX_BINARY")
    if candidate:
        found = shutil.which(candidate) or candidate
        if not Path(found).is_file():
            raise RuntimeFailure("Configured Codex binary does not exist")
        return str(Path(found).absolute())
    # Prefer the App's actual bundled native daemon on Windows over an older PATH CLI.
    if os.name == "nt":
        home = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
        daemons = sorted(home.glob("packages/app-server-daemon/releases/*/bin/codex.exe"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        if daemons:
            return str(daemons[0])
        root = Path(os.environ.get("LOCALAPPDATA", ""))
        found = sorted(root.glob("OpenAI/Codex/**/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
        if found:
            return str(found[0])
    found = shutil.which("codex")
    if not found:
        raise RuntimeFailure("Codex binary unavailable; use --binary or HMUX_CODEX_BINARY")
    return found


def private_socket_directory(path: Path):
    if path.is_symlink():
        raise RuntimeFailure("Runtime socket directory must not be a symbolic link")
    private_dir(path)
    if os.name == "nt":
        # Native Windows AF_UNIX validates owner and ACL, not Python's mode bits.
        identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True)
        sid = next(csv.reader(identity.stdout.strip().splitlines()))[-1]
        subprocess.run(["icacls", str(path), "/setowner", "*"+sid], capture_output=True, check=True)
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", "*"+sid+":(OI)(CI)F"], capture_output=True, check=True)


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


class Runtime:
    def __init__(self, home=None, binary=None, app_socket=None, *, state_dir=None, bus_dir=None,
                 config_path=None, require_binary: bool = True, bus_only: bool = False,
                 resolve_legacy_state: bool = False):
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
            self.binary = discover_binary(binary)
        else:
            try:
                self.binary = discover_binary(binary)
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
        private_socket_directory(self.run)
        self.config = self._read_config()
        profile = self.config.get("profiles", {}).get(self.config.get("profile"), {})
        self.default_provider = profile.get("model_provider", self.config.get("model_provider", "openai"))
        self._app_checked = False

    def _read_config(self):
        try:
            return tomllib.loads((self.home/"config.toml").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    async def app(self) -> Endpoint:
        ep = Endpoint(self.default_provider, self.app_socket, self.binary)
        async with ep.rpc(timeout=3) as c:
            response = await c.request("config/read", {"includeLayers": False})
            provider = response.get("config", {}).get("model_provider") or self.default_provider
            self.default_provider = provider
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
            return (abs(process.create_time()-record["created"]) < .01
                    and record["socket"] in " ".join(process.cmdline())
                    and "app-server" in process.cmdline())
        except (psutil.Error, KeyError, TypeError, ValueError):
            return False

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

    async def _legacy_endpoint(self, provider: str) -> Endpoint | None:
        path = self.legacy_run / (key(provider) + ".json")
        socket = self.legacy_run / (key(provider)[:12] + ".sock")
        diagnostic = f"Cannot verify v0.4.1 managed provider {provider} in {self.legacy_run}"
        try:
            record = read_json(path)
        except (OSError, ValueError) as error:
            raise RuntimeFailure(f"{diagnostic}: cannot read the provider record") from error
        pid = record.get("pid") if isinstance(record, dict) else None
        live = isinstance(pid, int) and pid > 0 and psutil.pid_exists(pid)
        if live and not self._legacy_process_matches(record, provider, socket):
            raise RuntimeFailure(f"{diagnostic}: PID {pid} is alive but ownership is unclear; inspect the legacy service")
        if not live and not socket.exists():
            return None
        ep = Endpoint(provider, str(socket), self.binary, owned=live, pid=pid if live else None,
                      version=record.get("version") if live else None)
        try:
            await self._probe(ep)
        except (TransportError, RpcError, OSError) as error:
            if not live:
                return None
            raise RuntimeFailure(f"{diagnostic}: the owned process is alive but its endpoint is unreachable") from error
        except RuntimeFailure as error:
            raise RuntimeFailure(f"{diagnostic}: {error}") from error
        if not self._legacy_process_matches(record, provider, socket):
            raise RuntimeFailure(f"{diagnostic}: an endpoint responded without matching process ownership")
        return ep

    async def _probe(self, ep: Endpoint):
        async with ep.rpc(timeout=3) as c:
            response = await c.request("config/read", {"includeLayers": False})
            actual = response.get("config", {}).get("model_provider") or "openai"
            if actual != ep.provider:
                raise RuntimeFailure(f"Endpoint provider mismatch: expected {ep.provider}, received {actual}")
        return ep

    async def endpoint(self, provider: str, *, start: bool = True) -> Endpoint:
        # Check the running App's effective provider, including startup overrides.
        if not self._app_checked:
            try:
                await self.app()
            except (TransportError, RpcError, OSError):
                self._app_checked = True
        if provider == self.default_provider:
            try:
                return await self.app()
            except (TransportError, RpcError, OSError) as error:
                raise RuntimeFailure(f"Default App endpoint unavailable for {provider}; reconnect the App") from error
        providers = self.config.get("model_providers", {})
        if provider != "openai" and provider not in providers:
            raise RuntimeFailure(f"Unknown native provider ID: {provider}")
        async with AsyncExitStack() as locks:
            lock_name = key(provider) + ".lock"
            await locks.enter_async_context(locked(self.run / lock_name))
            record = self.record(provider)
            if record:
                ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
                try:
                    await self._probe(ep)
                    ep.owned = self.process_matches(record)
                    return ep
                except (TransportError, RpcError, OSError):
                    if self.process_matches(record):
                        raise RuntimeFailure(f"Managed {provider} process is alive but unreachable; inspect server status")
            if self.legacy_run.is_dir() and not self.legacy_run.samefile(self.run):
                await locks.enter_async_context(locked(self.legacy_run / lock_name))
                previous = await self._legacy_endpoint(provider)
                if previous is not None:
                    return previous
            if not start:
                raise RuntimeFailure(f"No running local server for {provider}")
            sock = str(self.run/(key(provider)[:12]+".sock"))
            # A restored/missing record must not make an existing socket our process.
            try:
                return await self._probe(Endpoint(provider, sock, self.binary))
            except (TransportError, RpcError, OSError):
                pass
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
        raise RuntimeFailure("No reachable catalog endpoint; connect the App or ensure a provider server")

    async def status(self):
        rows = []
        try:
            rows.append({**asdict(await self.app()), "reachable": True, "kind": "app"})
        except (TransportError, RpcError, OSError):
            rows.append({"provider": self.default_provider, "socket": self.app_socket, "owned": False, "kind": "app", "reachable": False})
        for path in self.run.glob("*.json"):
            record = read_json(path)
            if not isinstance(record, dict) or not record.get("provider") or not record.get("socket"):
                continue
            ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
            try:
                await self._probe(ep)
                reachable = True
            except (TransportError, RpcError, OSError):
                reachable = False
            rows.append({**asdict(ep), "owned": self.process_matches(record), "reachable": reachable, "kind": "managed", "log": record.get("log")})
        return rows

    async def stop(self, provider):
        # Stop is deliberately restricted to our recorded process identity.
        try:
            await self.app()
        except (TransportError, RpcError, OSError):
            pass
        if provider == self.default_provider:
            raise RuntimeFailure("The default App server is never stopped by this tool")
        async with locked(self.run/(key(provider)+".lock")):
            record = self.record(provider)
            if not self.process_matches(record):
                raise RuntimeFailure("No matching owned process; refusing to stop a foreign or stale PID")
            ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
            async with ep.rpc() as c:
                r = await c.request("thread/loaded/list", {})
                for tid in r.get("data", []):
                    row = await c.request("thread/read", {"threadId": tid, "includeTurns": True})
                    if any(t.get("status") == "inProgress" for t in row["thread"].get("turns", [])):
                        raise RuntimeFailure("Owned server has active tasks; interrupt the intended task first")
            process = psutil.Process(record["pid"])
            process.terminate()
            await asyncio.to_thread(process.wait, 15)
            self.record_path(provider).unlink(missing_ok=True)
            Path(record["socket"]).unlink(missing_ok=True)
            return {"provider": provider, "stopped": True, "pid": record["pid"]}
