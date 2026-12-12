"""Existing Codex connections and completion-ordered, read-only node probes."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from itertools import islice
import json
import os
from pathlib import Path
import random
import stat
import sys
import threading
import time

from .compat import HOME_STATE_NAME, RUNTIME_PREFIX, env_get
from .nodes import NodeSpec
from .rpc import SshTransport, build_ssh_argv
from .runtime import Endpoint, Runtime, doorbell_base
from .socket_acl import inspect_socket_directory
from .state import key, read_json
from .transport import Rpc


class Unsupported(Exception):
    """No positive evidence for the requested read."""


# A stalled filesystem must neither hold up asyncio.run shutdown nor accumulate
# another blocked worker on every refresh. Workers only perform read operations.
_slots = threading.BoundedSemaphore(6)


async def on_disk(fn, *args):
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    if not _slots.acquire(blocking=False):
        raise TimeoutError

    def finish(value, error):
        if not result.done():
            if error is None:
                result.set_result(value)
            else:
                result.set_exception(error)

    def read():
        try:
            value = fn(*args)
        except BaseException as exc:
            outcome = (None, exc)
        else:
            outcome = (value, None)
        finally:
            _slots.release()
        with suppress(RuntimeError):  # loop already closed after cancellation
            loop.call_soon_threadsafe(finish, *outcome)

    try:
        threading.Thread(target=read, daemon=True).start()
    except RuntimeError:
        _slots.release()
        raise
    return await result


def _trusted_socket(path):
    info = path.lstat()
    return (stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
            and inspect_socket_directory(path.parent).get("private") is True)


def _trusted_app_socket(path):
    """Allow Codex's official app-server-control.sock symlink when both link and target dirs are private."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        if info.st_uid != os.getuid() or inspect_socket_directory(path.parent).get("private") is not True:
            return None
        resolved = path.resolve(strict=True)
        return resolved if _trusted_socket(resolved) else None
    return path if _trusted_socket(path) else None


def _discover(resolved, app_socket, warnings):
    home, state = resolved["codexHome"], resolved["effectiveStateDir"]
    user = str(os.getuid())
    seed = str(home) + user if state == home / HOME_STATE_NAME else f"{home}\0{state}\0{user}"
    root = Path(env_get("HMUX_RUNTIME_DIR") or doorbell_base()) / (RUNTIME_PREFIX + key(seed)[:12])
    app = Path(app_socket or os.getenv("CODEX_APP_SERVER_SOCKET")
               or home / "app-server-control" / "app-server-control.sock")
    endpoints = []
    try:
        trusted_app = _trusted_app_socket(app)
        if trusted_app is not None:
            endpoints.append(Endpoint("", str(trusted_app), ""))
        else:
            warnings.append("unsafeEndpoint")
    except FileNotFoundError:
        pass
    except OSError:
        warnings.append("unsafeEndpoint")
    try:
        root.lstat()
    except FileNotFoundError:
        return endpoints
    except OSError:
        warnings.append("unsafeEndpoint")
        return endpoints
    if not inspect_socket_directory(root).get("private"):
        warnings.append("unsafeEndpoint")
        return endpoints
    for i, path in enumerate(islice(root.glob("*.json"), 17)):
        if i >= 16:
            warnings.append("truncated")
            break
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                raise ValueError
            rec = read_json(path)
            provider = rec["provider"]
            sock = root / (key(provider)[:12] + ".sock")
            if (not provider or path.stem != key(provider) or rec["socket"] != str(sock)
                    or type(rec.get("pid")) is not int or rec["pid"] <= 0
                    or not Runtime.process_matches(rec) or not _trusted_socket(sock)):
                raise ValueError
            if all(ep.socket != str(sock) for ep in endpoints):
                endpoints.append(Endpoint(provider, str(sock), "", owned=True, pid=rec["pid"]))
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            warnings.append("unsafeEndpoint")
    return endpoints


@asynccontextmanager
async def open_existing(resolved, *, app_socket=None, warnings=None):
    """Yield verified (Endpoint, connection) pairs. No legacy locks or proxy launch."""
    warnings = warnings if warnings is not None else []
    if sys.platform == "win32" or env_get("HMUX_FORCE_PROXY") == "1":
        warnings.append("proxyUnsupported")
        yield []
        return
    candidates = await on_disk(_discover, resolved, app_socket, warnings)
    async with AsyncExitStack() as stack:
        connections = []
        for ep in candidates:
            try:
                conn = await stack.enter_async_context(Rpc(ep.socket, "", timeout=1))
                cfg = (await conn.request("config/read", {"includeLayers": False}))["config"]
                provider = cfg.get("model_provider") or "openai"
                if not isinstance(provider, str) or (ep.owned and provider != ep.provider):
                    raise ValueError
                ep.provider = provider
                connections.append((ep, conn))
            except Exception:
                warnings.append("endpointUnavailable")
        if not connections:
            warnings.append("noEndpoint")
        yield connections


def ssh_argv(spec: NodeSpec):
    return build_ssh_argv(spec, connect_timeout=4, read_only=True)


@asynccontextmanager
async def _ssh_process(argv):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            # Drain any buffered bytes so a paused pipe cannot prevent wait().
            while await proc.stdout.read(65536):
                pass
            await proc.wait()


async def _exchange(spec, envelope):
    # A jump's child ssh does not inherit our -o options. Check the effective
    # route (including Host/Include) before disabling jumps, never silently dial direct.
    probe = build_ssh_argv(replace(spec, ssh_multiplex=False), multiplex=False, connect_timeout=4)
    async with _ssh_process(["ssh", "-G", *probe[1:]]) as proc:
        proc.stdin.close()
        while line := await proc.stdout.readline():
            parts = line.lower().split(None, 1)
            if (parts and parts[0] in (b"proxyjump", b"proxycommand")
                    and (len(parts) != 2 or parts[1].strip() != b"none")):
                raise Unsupported("proxyUnsupported")
        if await proc.wait() != 0:
            raise Unsupported("proxyUnsupported")
    async with _ssh_process(ssh_argv(spec)) as proc:
        proc.stdin.write(json.dumps(envelope).encode() + b"\n")
        await proc.stdin.drain()
        proc.stdin.close()
        line = await proc.stdout.readline()
        if await proc.stdout.read(1):
            raise ValueError
        code = await proc.wait()
        packet = json.loads(line)
        if packet.get("error") in ("doubleLoaded", "incompleteCoverage"):
            raise Unsupported(packet["error"])
        if code != 0 or packet.get("ok") is not True or not isinstance(packet.get("result"), dict):
            raise ValueError
        return packet["result"]


async def remote(spec, op, args, *, origin_node=None, external=False):
    capability = {"snapshot.get": "readOnlySnapshotV1", "snapshot.tail": "readOnlyTailV1"}[op]
    transport = SshTransport(spec)

    async def call(method, params):
        return await _exchange(spec, transport._build_envelope(
            method, params, origin_node=origin_node, external=external))

    ping = await call("ping", {})
    caps = ping.get("capabilities")
    if ping.get("protoVersion", 1) != 1 or not isinstance(caps, dict) or caps.get(capability) is not True:
        raise Unsupported
    return await call(op, args)


async def iter_node_results(nodes, fetch, *, repeat=False, timeout=4, interval=5,
                            concurrency=6, clock=time.monotonic, wall=time.time):
    """Yield pending then timed results. One independent retry loop per route."""
    routes = list(dict.fromkeys(nodes))
    for route in routes:
        yield {"routeNode": route, "refresh": 0, "health": "pending"}
    ready = asyncio.Queue(maxsize=max(1, len(routes)))
    slots = asyncio.Semaphore(concurrency)

    async def worker(route):
        refresh = failures = 0
        while True:
            async with slots:
                refresh += 1
                start, t0 = clock(), wall()
                frame = {"routeNode": route, "refresh": refresh}
                try:
                    async with asyncio.timeout(timeout):
                        data = await fetch(route)
                    if not isinstance(data, dict):
                        raise ValueError
                    frame.update(health="ok", result=data)
                    failures = 0
                except Unsupported as error:
                    reason = "proxyUnsupported" if str(error) == "proxyUnsupported" else "upgradeRequired"
                    frame.update(health="unsupported", reason=reason)
                except TimeoutError:
                    frame.update(health="offline", reason="timeout")
                except Exception:
                    frame.update(health="offline", reason="unavailable")
                end, t1 = clock(), wall()
                frame.update(receivedAt=t1, receivedMono=end, startedAt=t0,
                             rttMs=max(0, end - start) * 1000)
            await ready.put(frame)
            if not repeat:
                return
            if frame["health"] != "ok":
                failures = min(5, failures + 1)
            delay = min(60, interval * 2**failures * random.uniform(.9, 1.1)) if failures else interval
            await asyncio.sleep(max(0, delay - (clock() - start)))

    tasks = [asyncio.create_task(worker(route)) for route in routes]
    try:
        remaining = len(tasks)
        while tasks and (repeat or remaining):
            yield await ready.get()
            remaining -= 1
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
