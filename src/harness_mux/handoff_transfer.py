"""Single-file handoff exports and the separate bytes-v1 stdio exchange."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
import errno
import hashlib
import io
import os
from pathlib import Path
import re
import secrets
import select
import sys
import time

from . import handoff as h
from .config import ConfigUsageError
from .rpc import build_ssh_argv
from .runtime import RuntimeFailure

MAX_FILE = 16 << 20
MAX_TOTAL = 64 << 20
MAX_EXPORTS = 64
TTL = 3600
TIMEOUT = 60
HEADER = 512
STREAM = "bytes-v1"
OP = "handoff.fetch"


def supported():
    return (h.supported() and {os.mkdir, os.unlink, os.link} <= os.supports_dir_fd
            and os.link in os.supports_follow_symlinks and os.listdir in os.supports_fd)


def _require_handles():
    if not supported():
        raise ConfigUsageError("Secure export and publication handles unavailable")


def _line(obj):
    return h._json(obj).encode("utf-8") + b"\n"


def _identity(ref):
    args = {key: ref.get(key) for key in ("exportId", "size", "sha256")}
    h.check_export(args["exportId"], 1)
    h.check_digest(args["size"], args["sha256"])
    if args["size"] > MAX_FILE:
        raise ConfigUsageError("Export exceeds file quota")
    return args


def _request(request):
    h._fields(request, ("protoVersion", "op", "stream", "args"))
    if (type(request["protoVersion"]) is not int or request["protoVersion"] != 1
            or request["op"] != OP or request["stream"] != STREAM):
        raise ConfigUsageError("Invalid handoff stream")
    h._fields(request["args"], ("exportId", "size", "sha256"))
    return _identity(request["args"])


@contextmanager
def _exports(state_dir, *, create):
    _require_handles()
    import fcntl

    with ExitStack() as stack:
        if create:
            Path(state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = stack.enter_context(h.directory(state_dir, private=True))
        for part in ("handoff", "exports"):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            fd = stack.enter_context(h._open_at(fd, part, folder=True))
            h._private(fd)
        # Readers cannot observe an unfinished header or race a quota sweep.
        mode = fcntl.LOCK_EX if create else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        yield fd


def _metadata(fd, export_id):
    h._private(fd)
    raw = os.read(fd, HEADER)
    record = h.decode(raw)
    h._fields(record, ("node", "exportId", "size", "sha256", "expiresAt"))
    h.check_export(record["exportId"], record["expiresAt"])
    _identity(record)
    if (record["exportId"] != export_id or len(raw) != HEADER
            or os.fstat(fd).st_size != HEADER + record["size"]):
        raise ConfigUsageError("Invalid staged export")
    return record


def _quota(folder, now):
    count = total = 0
    for entry in os.listdir(folder):
        if not re.fullmatch("[0-9a-f]{32}", entry):
            continue
        with h._open_at(folder, entry) as fd:
            record = _metadata(fd, entry)
        if record["expiresAt"] <= now:
            os.unlink(entry, dir_fd=folder)
        else:
            total += record["size"]
            count += 1
    if count >= MAX_EXPORTS:
        raise ConfigUsageError("Export count quota reached")
    return min(MAX_FILE, MAX_TOTAL - total)


def _write(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if not written:
            raise OSError("Short file write")
        view = view[written:]


def _sync_directory(fd):
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise


def _unlink_own(folder, name, fd):
    with suppress(FileNotFoundError):
        if os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=folder, follow_symlinks=False)):
            os.unlink(name, dir_fd=folder)


def stage(state_dir, root, path, doc):
    """Hash and copy from one handle. Publish only a complete, representable document."""
    h.path_parts(path)
    doc = h.normalize(doc)
    node = doc["source"]["node"]
    with _exports(state_dir, create=True) as folder:
        now = int(time.time())
        limit = _quota(folder, now)
        export_id = secrets.token_hex(16)
        fd = os.open(export_id, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        try:
            os.lseek(fd, HEADER, os.SEEK_SET)
            size, digest = h.inspect_file(root, path, sink=lambda data: _write(fd, data), max_size=limit)
            record = dict(node=node, size=size, sha256=digest, exportId=export_id, expiresAt=now + TTL)
            prepared = h.normalize(dict(doc, refs=[dict(record, path=path)]))
            header = _line(record)
            if len(header) > HEADER:
                raise ConfigUsageError("Export metadata too large")
            os.lseek(fd, 0, os.SEEK_SET)
            _write(fd, header.ljust(HEADER))
            os.fsync(fd)
            h._same(os.fstat(fd), os.stat(export_id, dir_fd=folder, follow_symlinks=False))
            _sync_directory(folder)
            return prepared
        except BaseException:
            _unlink_own(folder, export_id, fd)
            raise
        finally:
            os.close(fd)


def _send(stream, data, deadline):
    if isinstance(stream, io.BytesIO):
        stream.write(data)
        return
    fd = stream.fileno()
    view = memoryview(data)
    while view:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
            raise TimeoutError
        # POSIX guarantees a pipe write of at most PIPE_BUF after writable readiness.
        count = os.write(fd, view[:getattr(select, "PIPE_BUF", 512)])
        if not count:
            raise BrokenPipeError
        view = view[count:]


def serve_stdio(request, *, state_dir, node_id, stdout=None):
    """Synchronous special case before ordinary RPC dispatch. Return the process exit code."""
    out = sys.stdout.buffer if stdout is None else stdout
    deadline = time.monotonic() + TIMEOUT
    started = False
    try:
        if isinstance(request, bytes):
            if len(request) > HEADER or not request.endswith(b"\n"):
                raise ConfigUsageError("Invalid handoff header")
            request = h.decode(request)
        args = _request(request)
        with _exports(state_dir, create=False) as folder, h._open_at(folder, args["exportId"]) as fd:
            record = _metadata(fd, args["exportId"])
            if (record["expiresAt"] <= time.time() or record["node"] != node_id
                    or _identity(record) != args):
                raise ConfigUsageError("Unavailable export")
            started = True
            _send(out, _line(dict(args, ok=True, stream=STREAM)), deadline)
            digest = hashlib.sha256()
            remaining = args["size"]
            while remaining:
                chunk = os.read(fd, min(h.BLOCK, remaining))
                if not chunk:
                    raise OSError("Truncated export")
                _send(out, chunk, deadline)
                remaining -= len(chunk)
                digest.update(chunk)
            if os.read(fd, 1) or digest.hexdigest() != args["sha256"] or record["expiresAt"] <= time.time():
                return 1
            out.flush()
        return 0
    except (ValueError, OSError):
        if not started:
            with suppress(ValueError, OSError):
                _send(out, _line({"ok": False, "stream": STREAM}), deadline)
                out.flush()
        return 1


async def _drain(stderr):
    budget = 64 << 10
    while chunk := await stderr.read(4096):
        budget -= len(chunk)
        if budget < 0:
            raise RuntimeFailure("Excessive SSH diagnostics")


async def _exchange(argv, request, consume, spawn):
    proc = await spawn(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                       stderr=asyncio.subprocess.PIPE, limit=64 << 10)

    async def exchange():
        proc.stdin.write(_line(request))
        await proc.stdin.drain()
        proc.stdin.close()
        result = await consume(proc.stdout)
        if await proc.stdout.read(1) or await proc.wait() != 0:
            raise RuntimeFailure("Extra stream data or unsuccessful SSH exit")
        return result

    drain = asyncio.create_task(_drain(proc.stderr))
    transfer = asyncio.create_task(exchange())
    try:
        result, _ = await asyncio.gather(transfer, drain)
        return result
    finally:
        transfer.cancel()
        drain.cancel()
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 2)
        await asyncio.gather(transfer, drain, return_exceptions=True)


async def _header(reader, limit):
    line = await reader.readline()
    if len(line) > limit or not line.startswith(b"{") or not line.endswith(b"\n"):
        raise RuntimeFailure("Invalid SSH header")
    obj = h.decode(line)
    if not isinstance(obj, dict) or obj.get("ok") is not True:
        raise RuntimeFailure("Remote request unavailable")
    return obj


async def _ping(reader):
    return (await _header(reader, 64 << 10)).get("result")


async def _receive(reader, args, fd):
    header = await _header(reader, HEADER)
    if header != dict(args, stream=STREAM, ok=True) or type(header.get("size")) is not int:
        raise RuntimeFailure("Mismatched export header")
    digest = hashlib.sha256()
    remaining = args["size"]
    while remaining:
        chunk = await reader.read(min(h.BLOCK, remaining))
        if not chunk:
            raise RuntimeFailure("Truncated handoff")
        remaining -= len(chunk)
        digest.update(chunk)
        _write(fd, chunk)
    if digest.hexdigest() != args["sha256"]:
        raise RuntimeFailure("Handoff digest mismatch")


def _existing(dest, name, ref):
    try:
        size, digest = h.inspect_file(dest, name, max_size=MAX_FILE, expected_size=ref["size"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "conflict"
    return "existing" if (size, digest) == (ref["size"], ref["sha256"]) else "conflict"


async def fetch(registry, from_node, ref, dest, *, name=None, spawn=asyncio.create_subprocess_exec):
    """Only a receiver-selected L1 alias and a private directory can authorize fetch."""
    _require_handles()
    h.check_export(ref.get("exportId"), ref.get("expiresAt"))
    args = _identity(ref)
    name = args["exportId"] if name is None else name
    if len(h.path_parts(name)) != 1:
        raise ConfigUsageError("Expected a single destination basename")
    spec = registry.resolve_layer1(from_node)
    if spec is None or spec.transport != "ssh":
        raise ConfigUsageError("Fetch requires an explicit remote SSH alias")
    if ref["expiresAt"] <= time.time():
        return {"status": "expired"}
    # Same fixed bootstrap for ping and bytes. Never inherit a multiplexed connection
    # or allow an interactive host-key decision, even with an SSH config file.
    argv = build_ssh_argv(replace(spec, ssh_multiplex=False))
    argv[1:1] = ["-o", "StrictHostKeyChecking=yes", "-o", "ControlPath=none"]
    with h.directory(dest, private=True) as folder:
        existing = _existing(dest, name, ref)
        if existing:
            return {"status": existing, "name": name}
        async with asyncio.timeout(TIMEOUT):
            ping = await _exchange(argv, dict(protoVersion=1, op="ping", args={}), _ping, spawn)
            if (not isinstance(ping, dict) or ping.get("node") != ref.get("node") or not ref.get("node")
                    or not isinstance(ping.get("capabilities"), dict)
                    or ping["capabilities"].get("handoffFetchV1") is not True):
                raise ConfigUsageError("Wrong node or missing handoffFetchV1")
            temp = ".hmux-" + secrets.token_hex(16)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
            try:
                request = dict(protoVersion=1, op=OP, stream=STREAM, args=args)
                await _exchange(argv, request, lambda reader: _receive(reader, args, fd), spawn)
                os.fsync(fd)
                if ref["expiresAt"] <= time.time():
                    return {"status": "expired"}
                h._private(folder)
                h._same(os.fstat(folder), os.stat(dest, follow_symlinks=False))
                info = os.fstat(fd)
                h._same(info, os.stat(temp, dir_fd=folder, follow_symlinks=False))
                if info.st_size != args["size"] or info.st_nlink != 1:
                    raise RuntimeFailure("Destination changed during transfer")
                try:
                    os.link(temp, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
                except FileExistsError:
                    return {"status": _existing(dest, name, ref) or "conflict", "name": name}
            finally:
                try:
                    _unlink_own(folder, temp, fd)
                finally:
                    os.close(fd)
            _sync_directory(folder)
    return {"status": "fetched", "name": name}
