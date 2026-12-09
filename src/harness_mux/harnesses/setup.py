"""Preview setup changes and apply or restore a home-local backup transaction."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

from .base import (
    INSTALL_NAME,
    create_skill_link,
    is_link,
    read_metadata,
    resolve_link_target,
    safe_link_target,
    skill_source,
    skill_status,
)
from ..config import ConfigUsageError
from ..state import FileLock, atomic_json, private_dir


BACKUP_DIR = ".hmux-backups"


def _setup_plan(adapter, home: Path, bus: Path, with_async: bool) -> dict:
    if adapter.name == "codex":
        installed = home / "tool-sources" / INSTALL_NAME
        source = installed / "skills"
        required = [(source / name / "SKILL.md") for name in adapter.skills]
        try:
            self_contained = installed.resolve() == installed and all(
                path.is_file() and path.resolve().is_relative_to(installed) for path in required
            )
        except (OSError, RuntimeError):
            self_contained = False
        if not self_contained:
            return {"changes": [], "conflicts": [str(installed)],
                    "installHint": "Install the self-contained source first with scripts/install.py --target codex."}
    else:
        source = skill_source(home)
    changes = []
    conflicts = []
    for row in skill_status(adapter, home, source):
        name, status = row["name"], row["status"]
        if row["expected"] and status != "installed":
            target = source / name
            if status == "unrelated" or not (target / "SKILL.md").is_file():
                conflicts.append(row["path"] if status == "unrelated" else str(target / "SKILL.md"))
            else:
                changes.append({"action": "link", "path": row["path"],
                                "target": safe_link_target(target, Path(row["path"]).parent)})
        elif not row["expected"] and status == "wrong-harness":
            changes.append({"action": "remove", "path": row["path"]})

    host_plan = adapter.setup_plan(home, bus, with_async) if adapter.setup_plan else {}
    changes.extend(host_plan.pop("changes", []))
    conflicts.extend(host_plan.pop("conflicts", []))
    return {**host_plan, "changes": changes, "conflicts": conflicts}


def _latest_backup(root: Path, name: str) -> tuple[Path, dict] | None:
    reverted = set()
    for directory in sorted(root.glob(f"{name}-*"), reverse=True):
        if not directory.is_dir() or is_link(directory):
            continue
        record = read_metadata(directory / "manifest.json")
        if record.get("status") != "applied":
            continue
        if record.get("reverts"):
            reverted.add(record["reverts"])
        elif directory.name not in reverted:
            return directory, record
    return None


def _validate_path(home: Path, path: Path) -> None:
    if not path.is_relative_to(home) or ".." in path.parts or path.parent.resolve() != path.parent:
        raise ConfigUsageError(f"Setup requires a physical path inside the selected harness home: {path}")


def _copy_entry(source: Path, target: Path) -> None:
    if is_link(source):
        if source.is_symlink():
            target.symlink_to(os.readlink(source), target_is_directory=True)
        else:
            create_skill_link(target, resolve_link_target(source))
    elif source.is_dir():
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target)


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif is_link(path):
        path.rmdir()
    elif path.exists():
        shutil.rmtree(path)


def _snapshot(home: Path, root: Path, name: str, paths: list[Path]) -> tuple[Path, dict]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    directory = private_dir(root / f"{name}-{stamp}-{uuid.uuid4().hex[:8]}")
    entries = []
    for index, path in enumerate(paths):
        _validate_path(home, path)
        entry = str(index) if os.path.lexists(path) else None
        if entry is not None:
            _copy_entry(path, directory / entry)
        entries.append({"path": str(path.relative_to(home)), "copy": entry})
    record = {"status": "ready", "entries": entries}
    atomic_json(directory / "manifest.json", record)
    return directory, record


def _restore(home: Path, backup: Path, record: dict) -> None:
    for entry in reversed(record["entries"]):
        path = home / entry["path"]
        _validate_path(home, path)
        copy = entry["copy"]
        if copy is None:
            _remove_entry(path)
            continue
        if not isinstance(copy, str) or not copy.isdecimal() or not os.path.lexists(backup / copy):
            raise OSError(f"Incomplete setup backup: {backup}")
        private_dir(path.parent)
        with tempfile.TemporaryDirectory(prefix=".hmux-restore-", dir=path.parent) as temporary:
            staged = Path(temporary) / "entry"
            _copy_entry(backup / copy, staged)
            if path.is_dir() and not path.is_symlink():
                _remove_entry(path)
            os.replace(staged, path)


def _apply_changes(changes: list[dict]) -> None:
    for change in changes:
        path = Path(change["path"])
        action = change["action"]
        if action == "remove":
            _remove_entry(path)
            continue
        private_dir(path.parent)
        temporary = path.with_name(".hmux-new-" + uuid.uuid4().hex)
        try:
            if action == "link":
                create_skill_link(temporary, path.parent / change["target"])
            else:
                with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(change["content"])
            if is_link(path) and not path.is_symlink():
                _remove_entry(path)
            os.replace(temporary, path)
        finally:
            _remove_entry(temporary)


def _install_extension(command: dict, backup: Path) -> None:
    env = {**os.environ, **command["env"], "npm_config_cache": str(backup / command["cacheInBackup"])}
    result = subprocess.run(command["argv"], cwd=backup, env=env, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise OSError(f"Pi extension installation failed (exit {result.returncode})")


def setup(adapter, home: Path, bus: Path, *, apply: bool, yes: bool, revert: bool, with_async: bool) -> dict:
    if with_async and (not adapter.supports_async_install or revert):
        raise ConfigUsageError("--with-async-ext requires Pi setup without --revert")
    root = home / BACKUP_DIR

    def make_plan():
        if revert:
            selected = _latest_backup(root, adapter.name)
            if selected is None:
                raise ConfigUsageError(f"No applied setup backup found for {adapter.name} in {root}")
            backup, record = selected
            return {"restoreFrom": str(backup), "changes": [
                {"action": "restore" if entry["copy"] is not None else "remove",
                 "path": str(home / entry["path"]),
                 "source": str(backup / entry["copy"]) if entry["copy"] is not None else None}
                for entry in record["entries"]
            ]}
        return _setup_plan(adapter, home, bus, with_async)

    result = {"name": adapter.name, "home": str(home), "dryRun": not apply, "revert": revert,
              "backupDirectory": str(root),
              "backupStrategy": "Snapshot replaced files, links and package data, and record absent paths before making changes."}
    plan = make_plan()
    if not apply:
        return {**result, **plan}
    if plan.get("conflicts"):
        detail = "Setup paths require review: " + ", ".join(plan["conflicts"])
        if "installHint" in plan:
            detail += ". " + plan["installHint"]
        raise ConfigUsageError(detail)
    if not plan["changes"] and "command" not in plan:
        return {**result, **plan, "applied": False}
    if not yes:
        if not sys.stdin.isatty():
            raise ConfigUsageError("Non-interactive setup requires --apply --yes")
        print(format_text({**result, **plan, "dryRun": True}), file=sys.stderr)
        print("Apply these changes? [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            return {**result, **plan, "applied": False}
    _validate_path(home, root / "setup.lock")
    if is_link(root / "setup.lock"):
        raise ConfigUsageError("Setup lock must not be a link")
    with FileLock(root / "setup.lock"):
        if make_plan() != plan:
            raise ConfigUsageError("Setup plan changed during confirmation; preview it again")
        command = plan.get("command")
        paths = [Path(change["path"]) for change in plan["changes"]]
        if command:
            paths.extend(Path(path) for path in command["paths"])
        backup, record = _snapshot(home, root, adapter.name, paths)
        try:
            if revert:
                source = Path(plan["restoreFrom"])
                _restore(home, source, read_metadata(source / "manifest.json"))
                record["reverts"] = source.name
            else:
                _apply_changes(plan["changes"])
                if command:
                    _install_extension(command, backup)
            record["status"] = "applied"
            atomic_json(backup / "manifest.json", record)
        except BaseException:
            _restore(home, backup, record)
            raise
    return {**result, **plan, "applied": True, "backup": str(backup)}


def format_text(result: dict) -> str:
    lines = [f"{result['name']} setup in {result['home']}"]
    lines.append("Preview" if result["dryRun"] else "Applied" if result.get("applied") else "No changes applied")
    lines.extend(f"{change['action']} {change['path']}" +
                 (f" -> {change['target']}" if "target" in change else "") +
                 ("\n" + change["content"].rstrip() if "content" in change else "")
                 for change in result["changes"])
    for key in ("headlessCommand", "patchCommand"):
        if key in result:
            lines.append(f"{key}  " + shlex.join(result[key]))
    if "launchEnv" in result:
        lines.append("Launch environment  " + json.dumps(result["launchEnv"]))
    if "command" in result:
        command = result["command"]
        lines.extend((shlex.join(command["argv"]), "Environment  " + json.dumps(command["env"]),
                      f"Package cache  {command['cacheInBackup']} inside the timestamped backup",
                      "Back up  " + ", ".join(command["paths"])))
    for path in result.get("patchConflicts", []):
        lines.append(f"Existing DSH policy needs review before adding an overlay  {path}")
    for path in result.get("conflicts", []):
        lines.append(f"Review existing path  {path}")
    for key in ("installHint", "patchHint"):
        if key in result:
            lines.append(result[key])
    if "restoreFrom" in result:
        lines.append(f"Restore from  {result['restoreFrom']}")
    lines.append(f"Backup  {result.get('backup', result['backupDirectory'])}")
    lines.append(result["backupStrategy"])
    return "\n".join(lines)
