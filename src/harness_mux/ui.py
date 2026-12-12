"""Snapshot CLI and standard-library terminal client. Both own their stdout."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, contextmanager, suppress
import json
import math
import os
import shutil
import sys
import unicodedata

from . import observe, snapshot
from .compat import env_get
from .config import ConfigUsageError
from .nodes import NodeRegistry
from .snapshot_events import EventStream
from .snapshot_watch import clean
from .state import key


def add_parser(commands):
    for name, help_text in (("snapshot", "Read existing sessions and bus metadata"),
                            ("ui", "Browse sessions without consuming them")):
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument("--harness", default="all")
        parser.add_argument("--provider")
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--timeout", type=float, default=4)
        if name == "snapshot":
            parser.add_argument("--format", choices=("json", "text", "jsonl"), default="json")
            parser.add_argument("--events", action="store_true")
        else:
            target = parser.add_mutually_exclusive_group()
            target.add_argument("--session", help="Initial visible ID, prefix, qualified address or last")
            target.add_argument("--name", help="Initial exact visible title")


def fit(text, width):
    result = []
    for char in clean(text):
        cells = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if width < cells:
            break
        result.append(char)
        width -= cells
    return "".join(result)


def _rows(frames):
    return {f"{frame['routeNode']}:{row['harness']}:{row['sessionId']}": row
            for frame in frames for row in frame.get("sessions", [])}


def _select(rows, session, name):
    if name:
        matches = [addr for addr, row in rows.items() if row.get("nameKey") == key(name)]
    elif session == "last":
        matches = [addr for addr, row in rows.items() if row.get("updatedAt") is not None]
        if matches:
            latest = max(rows[addr]["updatedAt"] for addr in matches)
            matches = [addr for addr in matches if rows[addr]["updatedAt"] == latest]
    else:
        matches = [addr for addr, row in rows.items() if row["sessionId"].startswith(session)]
        matches = [addr for addr in matches if rows[addr]["sessionId"] == session] or matches
    if len(matches) != 1:
        raise ConfigUsageError("Initial selection requires exactly one match in the visible snapshot")
    return matches[0]


def _wrap(value, width):
    text = clean(value)
    while text:
        line = fit(text[:width], width)
        if not line:
            break
        yield line
        text = text[len(line):]


def render(frames, *, width=100, height=None, selected=None, details=()):
    lines = []
    focus = 0
    for frame in frames:
        route = frame["routeNode"]
        health = frame["health"]
        if frame.get("ageSeconds") is not None:
            health += f" {frame['ageSeconds']:.0f}s"
        if frame.get("clockOffsetMs") is not None:
            health += f" skew {frame['clockOffsetMs']:+.0f}±{frame['clockErrorMs']:.0f}ms"
        lines.append(f"[{route}] {health} {' '.join(frame.get('warnings', []))}".rstrip())
        for addr, row in _rows([frame]).items():
            if addr == selected:
                focus = len(lines)
            state = row.get("attention") or row.get("turnStatus") or row.get("nativeStatus") or "unknown"
            if row["harness"] in frame.get("failedSources", []):
                state += " (stale)"
            lines.append(f"{'>' if addr == selected else ' '} {state:<14} {addr}  {row.get('provider') or '-'}")
        for field in snapshot.BUS_FIELDS:
            items = frame.get(field, [])
            if items:
                labels = [v if isinstance(v, str) else f"{v.get('agent')}({v.get('status')})" for v in items]
                lines.append(f"  {field}  {', '.join(labels)}")
    if height:
        footer = ["↑↓ move  Enter expand  Esc close  c copy  o locate  q quit"]
        extra = [line for value in details for line in _wrap(value, width)][-max(1, height // 3):]
        count = max(1, height - len(extra) - 1)
        start = max(0, min(focus - count // 2, len(lines) - count))
        lines = (lines[start:start + count] + extra + footer)[:height]
    return "\n".join(fit(line, width) for line in lines)


async def _copy(address):
    commands = (["clip.exe"],) if os.name == "nt" else (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"])
    for argv in commands:
        if not shutil.which(argv[0]):
            continue
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(1):
                await proc.communicate(address.encode("utf-16-le" if os.name == "nt" else "utf-8"))
            return proc.returncode == 0
        except (TimeoutError, OSError):
            return False
        finally:
            if proc and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
    return False


class Panel:
    def __init__(self, fetch):
        self.fetch = fetch
        self.selected = None
        self.generation = 0
        self.task = None
        self.text = {}
        self.note = ""

    async def collapse(self):
        self.generation += 1
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        self.text.clear()
        self.note = ""

    async def select(self, address):
        if self.selected != address:
            await self.collapse()
            self.selected = address

    async def expand(self, row):
        if self.task or not self.selected:
            return
        self.task = asyncio.create_task(self._follow(self.generation, self.selected, row))

    async def _follow(self, generation, address, row):
        route, harness, sid = address.split(":", 2)
        args = {"harness": harness, "sessionId": sid, "provider": row.get("provider"),
                "limit": 10, "waitSeconds": 0}
        while generation == self.generation:
            try:
                result = await self.fetch(route, "snapshot.tail", dict(args))
                if generation != self.generation:
                    return
                self.note = "poll · gap" if result["gaps"] else "poll"
                if result.get("attention") in ("approval", "needs_input"):
                    self.note += " · check original client"
                for event in result["events"]:
                    if event.get("kind") not in ("agentMessage", "assistant_delta", "assistant_message"):
                        continue
                    identity = event.get("turnId"), event.get("itemId")
                    before = self.text.get(identity, "") if event.get("update") == "append" else ""
                    self.text[identity] = (before + clean(event.get("text")))[-4096:]
                    if len(self.text) > 12:
                        self.text.pop(next(iter(self.text)))
                args["position"] = result["nextPosition"]
            except observe.Unsupported as error:
                reason = str(error) if str(error) in ("doubleLoaded", "incompleteCoverage") else "tail unsupported"
                self.note = f"{reason} · check original client"
                return
            except Exception:
                self.note = "disconnected · retrying"
            await asyncio.sleep(1)


@contextmanager
def _terminal():
    if os.name != "nt":
        import termios
        import tty
        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    try:
        print("\033[?1049h\033[?25l", end="", flush=True)
        yield
    finally:
        if os.name != "nt":
            termios.tcsetattr(fd, termios.TCSADRAIN, original)
        print("\033[?25h\033[?1049l", end="", flush=True)


def _key():
    if os.name == "nt":
        import msvcrt
        if not msvcrt.kbhit():
            return ""
        char = msvcrt.getwch()
        if char in ("\0", "\xe0"):
            return {"H": "up", "P": "down"}.get(msvcrt.getwch(), "")
        return char
    import select
    fd = sys.stdin.fileno()
    if not select.select([fd], [], [], 0)[0]:
        return ""
    value = os.read(fd, 1)
    if value == b"\x1b" and select.select([fd], [], [], .015)[0]:
        return {b"[A": "up", b"[B": "down"}.get(os.read(fd, 2), "")
    return value.decode("ascii", "ignore") if value else "q"


async def _interactive(cache, registry, fetch, *, initial=None, routes=()):
    panel = Panel(fetch)
    last = None
    with _terminal():
        try:
            while True:
                frames = snapshot.deduplicate_bus([cache.view(k) for k in cache.frames], registry)
                rows = _rows(frames)
                if initial and len(frames) == len(routes) and all(f["health"] != "pending" for f in frames):
                    await panel.select(_select(rows, *initial))
                    initial = None
                if not initial and panel.selected not in rows:
                    await panel.select(next(iter(rows), None))
                char = _key()
                if char in ("q", "\x03"):
                    return 130 if char == "\x03" else 0
                if char == "\x1b":
                    await panel.collapse()
                if panel.selected:
                    addr = panel.selected
                    if char in ("up", "down"):
                        keys = list(rows)
                        await panel.select(keys[(keys.index(addr) + (1 if char == "down" else -1)) % len(keys)])
                    elif char in ("\r", "\n"):
                        await panel.expand(rows[addr])
                    elif char == "c":
                        panel.note = "copied" if await _copy(addr) else addr
                    elif char == "o":
                        node, session = addr.split(":", 1)
                        native = rows[addr].get("nativeSessionId") or "-"
                        panel.note = f"Native {native} · ordinary read: hmux --node {node} read --session {session}"
                width, height = shutil.get_terminal_size()
                details = [*list(panel.text.values())[-3:], panel.note]
                screen = render(frames, width=width - 1, height=height, selected=panel.selected, details=details)
                if screen != last:
                    print("\033[H\033[2J" + screen, end="", flush=True)
                    last = screen
                await asyncio.sleep(.08)
        finally:
            await panel.collapse()


def _emit(value):
    print(json.dumps(value, ensure_ascii=True, allow_nan=False), flush=True)


async def _events(stream):
    while True:
        await observe.on_disk(_emit, await stream.get())


async def _live(produce, consume):
    tasks = [asyncio.create_task(produce), asyncio.create_task(consume)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return next(iter(done)).result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run(args, *, node_arg=None):
    """Print exactly once or stream; return the integer CLI exit code."""
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ConfigUsageError("--timeout must be positive and finite")
    ui = args.command == "ui"
    events = getattr(args, "events", False)
    fmt = getattr(args, "format", "text")
    if events and fmt != "jsonl":
        raise ConfigUsageError("--events requires --format jsonl")
    query = snapshot.validate("snapshot.get", {"harness": args.harness, "provider": args.provider,
                                               "limit": args.limit})
    local = {k: getattr(args, attr, None) for k, attr in (
        ("home", "home"), ("configFile", "config_file"), ("stateDir", "state_dir"),
        ("busDir", "bus_dir"), ("appSocket", "app_socket"))}
    registry = await observe.on_disk(lambda: NodeRegistry.load(**snapshot.paths(local)))
    target = node_arg or getattr(args, "node", None) or env_get("HMUX_NODE") or ("all" if ui else "local")
    session, name = getattr(args, "session", None), getattr(args, "name", None)
    if any(value is not None and not value.strip() for value in (session, name)):
        raise ConfigUsageError("Empty initial selection")
    if session:
        route, bare = registry.parse_qualified_ref(session)
        if bare != session:
            route = route or "local"
            if target != "all" and target != route and not (route == "local" and registry.is_local_name(target)):
                raise ConfigUsageError("Conflicting node and session")
            target = route
        _, harness, session = registry.parse_qualified_target(session)
        if harness:
            if query["harness"] not in ("all", harness):
                raise ConfigUsageError("Conflicting harness and session")
            query["harness"] = harness
    initial = (session, name) if session or name else None
    if target == "all":
        routes = ["local", *sorted(registry.nodes)]
    else:
        spec = registry.resolve_layer1(target)
        routes = [spec.name if spec else "local"]
    tty = (ui and sys.stdin.isatty() and sys.stdout.isatty() and os.getenv("TERM") != "dumb"
           and (os.name != "nt" or os.getenv("WT_SESSION") or os.getenv("TERM")))
    cache = snapshot.SnapshotCache()
    stream = EventStream() if events else None

    async def fetch(route, op, params):
        async with asyncio.timeout(args.timeout):
            if route == "local":
                return await snapshot.handle_rpc(op, {**params, **local})
            return await observe.remote(registry.get(route), op, params, origin_node=registry.local_node_id,
                                        external=getattr(args, "external", False))

    async def produce():
        async def get(route):
            previous = [row["sessionId"] for row in cache.frames.get(route, {}).get("sessions", [])
                        if row["harness"] == "codex" and row["nativeStatus"] == "active"]
            params = {**query, "previousActive": previous} if previous else query
            return await fetch(route, "snapshot.get", params)

        samples = observe.iter_node_results(routes, get,
                                            repeat=bool(tty or events), timeout=args.timeout)
        async with aclosing(samples):
            async for sample in samples:
                frame = cache.update(sample)
                if frame is None:
                    continue
                if stream:
                    stream.feed(frame)
                elif fmt == "jsonl":
                    _emit(frame)

    try:
        if stream:
            return await _live(produce(), _events(stream))
        if tty:
            return await _live(produce(), _interactive(cache, registry, fetch, initial=initial, routes=routes))
        await produce()
        frames = snapshot.deduplicate_bus([cache.view(k) for k in routes], registry)
        if fmt == "json":
            _emit({"schemaVersion": 1, "nodes": frames, "partial": any(f.get("partial") for f in frames)})
        elif fmt == "text":
            selected = _select(_rows(frames), *initial) if initial else None
            width = shutil.get_terminal_size().columns if sys.stdout.isatty() else 1024
            print(render(frames, width=width, selected=selected), flush=True)
        available = [f for f in frames if f["health"] == "ok" and query["harness"] not in f["failedSources"]]
        return 0 if available else 2 if all(f["health"] == "unsupported" for f in frames) else 1
    except BrokenPipeError:
        return 0
