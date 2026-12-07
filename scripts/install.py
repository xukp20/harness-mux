#!/usr/bin/env python3
"""Install real source trees and vendor dependencies without changing Codex config.

Dependencies are installed with --python into runtime-deps, outside any virtual
environment, and included in the installed source tree for backup/restore on the
same platform and Python ABI. Reinstall for another platform/Python ABI. Every
selected target is prepared before activation. Updates use same-parent renames
with rollback: replacing an existing real directory requires two renames, so it
is not a crash-atomic multi-home transaction. Old trees remain as rollback copies.
--skip-deps is for controlled tests or environments providing dependencies.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from codex_provider_runtime.state import FileLock, atomic_json


NAME = "codex-provider-runtime"
CODEX_SKILLS = ("agent-mailbox", "codex-provider-tasks", "codex-provider-external", "codex-delegation")
EXTERNAL_SKILLS = ("agent-mailbox", "codex-provider-external")
FILES = (
    "README.md",
    "README.zh-CN.md",
    "pyproject.toml",
    "docs/usage.md",
    "docs/messaging.md",
    "docs/architecture.md",
    "docs/multi-node.md",
    "scripts/run.py",
    "scripts/install.py",
)


class InstallError(RuntimeError):
    pass


def exists(path):
    return os.path.lexists(path)


def is_link(path):
    if path.is_symlink():
        return True
    # Python 3.11 has no Path.is_junction; Windows junctions are reparse points.
    return os.name == "nt" and bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def remove_link(path):
    if path.is_symlink():
        path.unlink()
    else:
        path.rmdir()  # Removes a Windows junction itself, never its target.


@contextmanager
def install_lock(parent):
    path = parent / ".codex-provider-runtime-install.lock"
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise InstallError(f"Installer lock exists: {path}; check for an active installer before removing a stale lock") from error
    try:
        os.write(descriptor, str(os.getpid()).encode())
        os.close(descriptor)
        yield
    finally:
        path.unlink(missing_ok=True)


def copy_source(source, destination):
    """Copy the public allowlist, rejecting links to untracked external content."""
    def copy(path, target):
        if path.is_symlink() or not path.resolve().is_relative_to(source):
            raise InstallError(f"Source symlinks are not installable: {path.relative_to(source)}")
        if path.is_dir():
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            for child in sorted(path.iterdir()):
                if child.name in {"__pycache__", ".git", ".venv", ".pytest_cache"} or child.suffix in {".pyc", ".pyo"}:
                    continue
                copy(child, target / child.name)
        elif path.is_file():
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(path, target)
        else:
            raise InstallError(f"Missing or unsupported source input: {path}")

    for relative in FILES:
        copy(source / relative, destination / relative)
    copy(source / "src" / "codex_provider_runtime", destination / "src" / "codex_provider_runtime")
    for name in CODEX_SKILLS:
        copy(source / "skills" / name, destination / "skills" / name)
        if not (destination / "skills" / name / "SKILL.md").is_file():
            raise InstallError(f"Missing skill: {name}")
    for name in ("LICENSE", "LICENSE.md", "LICENSE.txt"):
        if (source / name).is_file():
            copy(source / name, destination / name)


def install_dependencies(stage, python):
    metadata = tomllib.loads((stage / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = metadata.get("project", {}).get("dependencies", [])
    target = stage / "runtime-deps"
    if dependencies:
        result = subprocess.run([
            python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
            "--upgrade", "--target", str(target), *dependencies,
        ], capture_output=True, text=True)
        if result.returncode:
            # pip output can include private index credentials; do not echo it.
            raise InstallError("Dependency installation failed; existing installations were retained")
    target.mkdir(mode=0o700, exist_ok=True)
    checked = subprocess.run([
        python, "-I", "-B", "-c",
        "import sys; from pathlib import Path; assert sys.version_info >= (3, 11); "
        "sys.path.insert(0, sys.argv[1]); import websockets, wsproto, psutil; "
        "assert all(Path(m.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()) "
        "for m in (websockets, wsproto, psutil))",
        str(target),
    ], capture_output=True, text=True)
    if checked.returncode:
        raise InstallError("Vendored dependency import verification failed")


def check_skill_link(home, name, target):
    link = home / "skills" / name
    if exists(link):
        if not is_link(link) or link.resolve() != target.resolve():
            raise InstallError(f"Refusing to replace an unrelated skill: {link}")
    return link


def link_skill(home, name, target):
    link = check_skill_link(home, name, target)
    if exists(link):
        if not (link / "SKILL.md").is_file():
            raise InstallError(f"Existing skill link is incomplete: {link}")
        return None
    link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = link.with_name(".new-" + name + "-" + uuid.uuid4().hex)
    try:
        try:
            temporary.symlink_to(os.path.relpath(target, link.parent), target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            # Junctions need no symlink privilege and retain one self-contained tree.
            result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(temporary), str(target)],
                                    capture_output=True, text=True)
            if result.returncode:
                raise InstallError(f"Cannot create a skill symlink or junction: {link}")
        if temporary.resolve() != target.resolve() or not (temporary / "SKILL.md").is_file():
            raise InstallError(f"Skill link verification failed: {link}")
        os.replace(temporary, link)
        return link
    finally:
        if exists(temporary):
            remove_link(temporary)


def write_build_meta(source, stage):
    metadata = tomllib.loads((stage / "pyproject.toml").read_text(encoding="utf-8"))
    version = metadata.get("project", {}).get("version", "0.0.0")
    commit = None
    if (source / ".git").exists():
        rev = subprocess.run(["git", "-C", str(source), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
        if rev.returncode == 0:
            commit = rev.stdout.strip() or None
    meta = {
        "version": version,
        "gitCommit": commit,
        "installedAtUtc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (stage / "BUILD_META.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def default_config_path(explicit=None):
    if explicit is not None:
        raw = str(explicit).strip()
        if not raw:
            raise InstallError("--config-file must not be empty or whitespace")
        return Path(raw).expanduser().resolve()
    env_path = os.environ.get("CPR_CONFIG_FILE")
    if env_path is not None:
        if not env_path.strip():
            raise InstallError("CPR_CONFIG_FILE must not be empty or whitespace")
        return Path(env_path).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return (base / "cpr" / "config.json").expanduser().resolve()


def validate_state_dir(raw):
    text = str(raw).strip()
    if not text:
        raise InstallError("--state-dir must not be empty or whitespace")
    resolved = Path(text).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise InstallError(f"--state-dir exists and is not a directory: {resolved}")
    return resolved


def load_existing_config(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as error:
        raise InstallError(f"Invalid CPR config file {path}: {error}") from error
    if not isinstance(data, dict):
        raise InstallError(f"Invalid CPR config file {path}: expected a JSON object")
    return data


def write_state_dir_config(resolved_state_dir, path):
    with FileLock(path.with_name(path.name + ".lock")):
        data = load_existing_config(path)
        data["stateDir"] = str(resolved_state_dir)
        atomic_json(path, data)
    return path


def install(
    source,
    codex_home,
    claude_home,
    target="both",
    python=sys.executable,
    skip_deps=False,
    external_homes=None,
    state_dir=None,
    config_file=None,
):
    source = Path(source).expanduser().resolve()
    resolved_state_dir = None
    target_config_path = None
    if state_dir is not None:
        resolved_state_dir = validate_state_dir(state_dir)
        target_config_path = default_config_path(config_file)
        load_existing_config(target_config_path)
    selected = []
    for kind, home in (("codex", codex_home), ("claude", claude_home)):
        if target not in (kind, "both"):
            continue
        home = Path(home).expanduser().resolve()
        selected.append({"kind": kind, "home": home, "destination": home / "tool-sources" / NAME,
                         "skills": CODEX_SKILLS if kind == "codex" else EXTERNAL_SKILLS})
    for idx, extra in enumerate(external_homes or [], start=1):
        home = Path(extra).expanduser().resolve()
        selected.append({"kind": f"external:{home.name or idx}", "home": home, "destination": home / "tool-sources" / NAME,
                         "skills": EXTERNAL_SKILLS})
    if not selected:
        raise InstallError("No install targets selected; specify --target or --external-home")
    if len({item["home"] for item in selected}) != len(selected):
        raise InstallError("Install target homes must be distinct")
    for item in selected:
        destination = item["destination"]
        if exists(destination) and (is_link(destination) or not destination.is_dir()):
            raise InstallError(f"Runtime destination must be a real directory: {destination}")
        for name in item["skills"]:
            check_skill_link(item["home"], name, destination / "skills" / name)
    stages, activated, created_links = [], [], []
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    with ExitStack() as locks:
        try:
            for item in sorted(selected, key=lambda row: str(row["home"])):
                parent = item["destination"].parent
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                locks.enter_context(install_lock(parent))
            for item in selected:
                stage = Path(tempfile.mkdtemp(prefix=".cpr-stage-", dir=item["destination"].parent))
                item["stage"] = stage
                stages.append(stage)
                copy_source(source, stage)
                write_build_meta(source, stage)
            if not skip_deps:
                install_dependencies(selected[0]["stage"], str(python))
                for item in selected[1:]:
                    shutil.copytree(selected[0]["stage"] / "runtime-deps", item["stage"] / "runtime-deps")
            # Activate only after every selected source/dependency tree is ready.
            for item in selected:
                destination = item["destination"]
                backup = destination.with_name(NAME + ".before-" + stamp) if destination.exists() else None
                item["backup"] = backup
                if backup is not None:
                    os.replace(destination, backup)
                try:
                    os.replace(item["stage"], destination)
                except BaseException:
                    if backup is not None:
                        os.replace(backup, destination)
                    raise
                activated.append(item)
            for item in selected:
                for name in item["skills"]:
                    link = link_skill(item["home"], name, item["destination"] / "skills" / name)
                    if link is not None:
                        created_links.append(link)
            output = {
                "installed": [{"target": item["kind"], "path": str(item["destination"]),
                               "backup": str(item["backup"]) if item["backup"] else None,
                               "skills": list(item["skills"])} for item in selected],
                "dependencies": "skipped" if skip_deps else "vendored",
                "python": str(python),
            }
            if resolved_state_dir is not None and target_config_path is not None:
                written = write_state_dir_config(resolved_state_dir, target_config_path)
                output["stateDir"] = str(resolved_state_dir)
                output["configFile"] = str(written)
            return output
        except BaseException:
            for link in reversed(created_links):
                remove_link(link)
            for item in reversed(activated):
                os.replace(item["destination"], item["stage"])
                if item["backup"] is not None:
                    os.replace(item["backup"], item["destination"])
            raise
        finally:
            for stage in stages:
                if stage.exists():
                    shutil.rmtree(stage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
    parser.add_argument("--claude-home", type=Path, default=Path.home() / ".claude")
    parser.add_argument("--external-home", action="append", default=[], type=Path,
                        help="Additional external agent home (e.g. ~/.gemini/config) to receive the runtime and external skill")
    parser.add_argument("--target", choices=("codex", "claude", "both", "external"), default="both")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--skip-deps", action="store_true", help="Skip vendoring; tests or externally supplied dependency environments only")
    parser.add_argument("--state-dir", help="Persist a custom shared state directory into user CPR config (outside agent homes)")
    parser.add_argument("--config-file", type=Path, help="Override CPR config file path used with --state-dir")
    args = parser.parse_args(argv)
    try:
        result = install(
            args.source,
            args.codex_home,
            args.claude_home,
            args.target,
            args.python,
            args.skip_deps,
            args.external_home,
            state_dir=args.state_dir,
            config_file=args.config_file,
        )
        print(json.dumps(result, indent=2))
        return 0
    except (InstallError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
