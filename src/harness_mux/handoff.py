"""Explicit handoff documents and descriptor-relative, local file verification."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import unicodedata

from .config import ConfigUsageError, normalize_harness_name, resolve_state_dir, validate_node_id
from .inbox import MAX_INBOX_EVENT_BYTES
from .mail import MAX_MAIL_BODY_BYTES, MAX_MAIL_RECORD_BYTES
from .nodes import NodeRegistry

SCHEMA = "hmux.handoff/1"
MAX_REFS = 8
BLOCK = 64 * 1024
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])", re.I)


class UnsafePath(ConfigUsageError):
    pass


class Changed(OSError):
    pass


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigUsageError("Duplicate JSON key")
        result[key] = value
    return result


def decode(raw):
    try:
        return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ConfigUsageError("Invalid UTF-8 JSON or duplicate key") from None


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def check_size(record, *, channel="body"):
    """Check the actual serialized record, including envelope overhead when supplied."""
    limit = {"body": MAX_MAIL_BODY_BYTES, "mail": MAX_MAIL_RECORD_BYTES, "inbox": MAX_INBOX_EVENT_BYTES}[channel]
    data = record if isinstance(record, str) else _json(record)
    if len(data.encode("utf-8")) > limit:
        raise ConfigUsageError(f"Shorten handoff to fit {channel} ({limit} UTF-8 bytes)")
    return data


def _fields(obj, required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= obj.keys() <= set(required).union(optional):
        raise ConfigUsageError("Missing or unknown handoff fields")


def _text(value):
    if not isinstance(value, str) or not value.strip() or any(unicodedata.category(c) in ("Cs", "Cc", "Cf")
                                                          and c not in "\n\t" for c in value):
        raise ConfigUsageError("Expected non-empty handoff text")
    return value


def _id(value):
    if _text(value) != value.strip() or not value.isprintable():
        raise ConfigUsageError("Invalid identifier")
    return value


def path_parts(path):
    if not isinstance(path, str) or not path:
        raise UnsafePath("Expected a relative file")
    parts = path.split("/")
    for part in parts:
        if (not part or part.endswith((" ", ".")) or not part.isprintable()
                or any(c in '<>:"\\|?*' for c in part)
                or _RESERVED.fullmatch(part.split(".", 1)[0].rstrip())):
            raise UnsafePath("Unsafe handoff path")
    return parts


def _paths(paths):
    if not isinstance(paths, list) or len(paths) > MAX_REFS:
        raise ConfigUsageError("At most eight references are allowed")
    seen = set()
    for path in paths:
        path_parts(path)
        key = unicodedata.normalize("NFC", path).casefold()
        if key in seen:
            raise UnsafePath("Duplicate or ambiguous reference")
        seen.add(key)


def check_digest(size, sha256):
    if (type(size) is not int or size < 0 or not isinstance(sha256, str)
            or not re.fullmatch("[0-9a-f]{64}", sha256)):
        raise ConfigUsageError("Invalid file size or SHA-256")


def check_export(export_id, expires):
    if (not isinstance(export_id, str) or not re.fullmatch("[0-9a-f]{32}", export_id)
            or type(expires) is not int or expires <= 0):
        raise ConfigUsageError("Invalid handoff export")


def _summary(summary):
    _fields(summary, ("goal",), ("done", "open", "next", "git"))
    _text(summary["goal"])
    for key in ("done", "open", "next"):
        items = summary.get(key, [])
        if not isinstance(items, list):
            raise ConfigUsageError("Expected a list of handoff notes")
        for item in items:
            _text(item)
    if "git" in summary:
        _fields(summary["git"], ("commit",), ("range",))
        for value in summary["git"].values():
            _id(value)
    return {"done": [], "open": [], "next": [], **summary}


def normalize(doc):
    _fields(doc, ("schema", "handoffId", "source", "goal", "refs"), ("git", "open", "done", "next"))
    if doc["schema"] != SCHEMA:
        raise ConfigUsageError("Unsupported handoff schema")
    _id(doc["handoffId"])
    source = doc["source"]
    _fields(source, ("node", "harness", "sessionId"), ("turnId",))
    for value in source.values():
        _id(value)
    node = validate_node_id(source["node"])
    harness = normalize_harness_name(source["harness"])
    if harness == "all":
        raise ConfigUsageError("Expected a single source harness")
    summary = _summary({k: doc[k] for k in ("goal", "open", "done", "next", "git") if k in doc})
    refs = doc["refs"]
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise ConfigUsageError("Expected at most eight references")
    for ref in refs:
        _fields(ref, ("node", "path", "size", "sha256"), ("exportId", "expiresAt"))
        if ref["node"] != node:
            raise ConfigUsageError("Reference does not belong to the source")
        check_digest(ref["size"], ref["sha256"])
        if "exportId" in ref or "expiresAt" in ref:
            check_export(ref.get("exportId"), ref.get("expiresAt"))
    _paths([ref["path"] for ref in refs])
    result = {**doc, **summary, "source": dict(source, harness=harness)}
    check_size(result)
    return result


def dumps(doc):
    return _json(normalize(doc))


def loads(raw):
    if len(raw if isinstance(raw, bytes) else raw.encode("utf-8")) > MAX_MAIL_BODY_BYTES:
        raise ConfigUsageError("Handoff input exceeds the mail body limit")
    return normalize(decode(raw))


def supported():
    return (os.name == "posix" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
            and (not sys.platform.startswith("linux") or os.path.isdir("/proc/self/fdinfo"))
            and {os.open, os.stat} <= os.supports_dir_fd and os.stat in os.supports_follow_symlinks)


def _mount(fd):
    if sys.platform.startswith("linux"):
        # st_dev alone cannot distinguish a bind mount.
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
            for line in info:
                if line.startswith("mnt_id:"):
                    return line.split()[1]
        raise UnsafePath("Cannot establish mount identity")
    return os.fstat(fd).st_dev


def _same(before, after):
    if not os.path.samestat(before, after):
        raise Changed("Path changed during verification")


def _private(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise UnsafePath("A private, user-owned directory is required")


@contextmanager
def directory(root, *, private=False):
    if not supported():
        raise UnsafePath("Secure file handles unavailable on this platform")
    if not root:
        raise UnsafePath("A trusted root is required")
    root = Path(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if private:
            _private(fd)
        yield fd
        _same(os.fstat(fd), os.stat(root, follow_symlinks=False))
    finally:
        os.close(fd)


@contextmanager
def _open_at(parent, name, *, folder=False):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not (stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise UnsafePath("Unsafe file type or link count")
    flags = os.O_DIRECTORY if folder else os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        _same(info, opened)
        if _mount(fd) != _mount(parent):
            raise UnsafePath("Mount boundary crossed")
        if not folder and (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
            raise UnsafePath("Unsafe file")
        yield fd
        try:
            _same(opened, os.stat(name, dir_fd=parent, follow_symlinks=False))
        except FileNotFoundError:
            raise Changed("Path disappeared during verification") from None
        after = os.fstat(fd)
        if not folder and (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, 1) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink):
            raise Changed("File changed during verification")
    finally:
        os.close(fd)


def inspect_file(root, path, *, sink=None, max_size=None, expected_size=None):
    parts = path_parts(path)
    with ExitStack() as stack:
        fd = stack.enter_context(directory(root))
        for part in parts[:-1]:
            fd = stack.enter_context(_open_at(fd, part, folder=True))
        fd = stack.enter_context(_open_at(fd, parts[-1]))
        size = os.fstat(fd).st_size
        if max_size is not None and size > max_size:
            raise ConfigUsageError("Export exceeds size quota")
        if expected_size is not None and size != expected_size:
            return size, None
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = os.read(fd, min(remaining, BLOCK))
            if not chunk:
                raise Changed("Short read")
            remaining -= len(chunk)
            digest.update(chunk)
            if sink is not None:
                sink(chunk)
        if os.read(fd, 1):
            raise Changed("File grew during verification")
        return size, digest.hexdigest()


def verify(doc, root, *, git_commit=None):
    doc = normalize(doc)
    results, warnings = [], []
    if git_commit and "git" in doc and doc["git"]["commit"] != git_commit:
        warnings.append("gitBaselineDiffers")
    for ref in doc["refs"]:
        try:
            actual = inspect_file(root, ref["path"], expected_size=ref["size"])
            status = "verified" if actual == (ref["size"], ref["sha256"]) else "mismatch"
        except FileNotFoundError:
            status = "missing"
        except Changed:
            status = "changed"
        except UnsafePath:
            status = "unsafe" if supported() else "unavailable"
        except OSError as exc:
            status = "unsafe" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "unavailable"
        row = {"path": ref["path"], "status": status}
        if "expiresAt" in ref and ref["expiresAt"] <= time.time():
            row["exportStatus"] = "expired"
        results.append(row)
    ok = all(row["status"] == "verified" for row in results)
    return {"handoffId": doc["handoffId"], "refs": results, "warnings": warnings,
            "status": "completed" if ok else "incomplete"}


def prepare(handoff_id, source, summary, *, root=None, files=None, stage_for_fetch=False, state_dir=None):
    files = [] if files is None else files
    _paths(files)
    doc = normalize(dict(schema=SCHEMA, handoffId=handoff_id, source=source, refs=[], **_summary(summary)))
    if files and root is None:
        raise ConfigUsageError("--file requires --root")
    if stage_for_fetch:
        from .handoff_transfer import stage
        if len(files) != 1 or not state_dir:
            raise ConfigUsageError("Staging requires one explicit file and a state directory")
        return stage(state_dir, root, files[0], doc)
    for path in files:
        size, digest = inspect_file(root, path)
        doc["refs"].append(dict(node=source["node"], path=path, size=size, sha256=digest))
    return normalize(doc)


def add_parser(commands):
    actions = commands.add_parser("handoff").add_subparsers(dest="handoff_command", required=True)
    p = actions.add_parser("prepare")
    p.add_argument("--id", required=True)
    p.add_argument("--source", required=True, metavar="HARNESS:SESSION")
    p.add_argument("--turn")
    p.add_argument("--summary-file", required=True)
    p.add_argument("--root")
    p.add_argument("--file", action="append")
    p.add_argument("--stage-for-fetch", action="store_true")
    v = actions.add_parser("verify")
    v.add_argument("--input", required=True)
    v.add_argument("--root", required=True)
    v.add_argument("--git-commit")
    f = actions.add_parser("fetch")
    f.add_argument("--input", required=True)
    f.add_argument("--ref-index", required=True, type=int)
    f.add_argument("--from-node", required=True)
    f.add_argument("--dest", required=True)
    f.add_argument("--name")


def _read(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_MAIL_BODY_BYTES + 1)
    if len(raw) > MAX_MAIL_BODY_BYTES:
        raise ConfigUsageError("Shorten the JSON document")
    return raw


async def run(args, *, node_arg=None, registry=None, state_dir=None):
    action = args.handoff_command
    writes = action == "fetch" or getattr(args, "stage_for_fetch", False)
    actors = {s.strip() for s in (getattr(args, "as_agent", None), getattr(args, "sender", None)) if s is not None}
    if "" in actors or len(actors) > 1 or (writes and getattr(args, "external", False) and not actors):
        raise ConfigUsageError("Supply one explicit --as or --sender for external writes")
    config = dict(home=getattr(args, "home", None), state_dir=state_dir or getattr(args, "state_dir", None),
                  bus_dir=getattr(args, "bus_dir", None), config_path=getattr(args, "config_file", None))
    registry = registry or NodeRegistry.load(**config)
    if not registry.is_local_name(node_arg or getattr(args, "node", None)):
        raise ConfigUsageError("Handoff is local. Select a fetch source with --from-node")
    if action == "prepare":
        harness, _, session = args.source.partition(":")
        source = dict(node=registry.local_node_id, harness=harness, sessionId=session)
        if args.turn is not None:
            source["turnId"] = args.turn
        if args.stage_for_fetch and not state_dir:
            state_dir = resolve_state_dir(**config, inspect_config=True)["effectiveStateDir"]
        return prepare(args.id, source, decode(_read(args.summary_file)), root=args.root, files=args.file,
                       stage_for_fetch=args.stage_for_fetch, state_dir=state_dir)
    doc = loads(_read(args.input))
    if action == "verify":
        return verify(doc, args.root, git_commit=args.git_commit)
    from .handoff_transfer import fetch
    if not 0 <= args.ref_index < len(doc["refs"]):
        raise ConfigUsageError("Invalid reference index")
    result = await fetch(registry, args.from_node, doc["refs"][args.ref_index], args.dest, name=args.name)
    ok = result["status"] in ("fetched", "existing")
    return {"handoffId": doc["handoffId"], "refs": [dict(result, index=args.ref_index)],
            "status": "completed" if ok else "incomplete"}
