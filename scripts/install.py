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
from harness_mux.compat import LEGACY_INSTALL_NAME as LEGACY_NAME
from harness_mux.config import ConfigError, ConfigUsageError, load_user_config, save_state_dir, validate_state_dir
from harness_mux.harnesses.base import (
    ALL_SKILLS,
    CODEX_SKILLS,
    EXTERNAL_SKILLS,
    create_skill_link,
    resolve_link_target,
)
from harness_mux.harnesses.registry import ADAPTERS


NAME = "harness-mux"
FILES = (
    "README.md",
    "README.zh-CN.md",
    "CHANGELOG.md",
    "CHANGELOG.zh-CN.md",
    "CONTRIBUTING.md",
    "CONTRIBUTING.zh-CN.md",
    "pyproject.toml",
    "docs/usage.md",
    "docs/messaging.md",
    "docs/mail.md",
    "docs/handoff.md",
    "docs/history-search.md",
    "docs/inbox-wait.md",
    "docs/codex-queue.md",
    "docs/codex-threads.md",
    "docs/ops-and-config.md",
    "docs/acp-v1.md",
    "docs/architecture.md",
    "docs/multi-node.md",
    "docs/snapshot-ui.md",
    "docs/tunnel.md",
    "docs/drivers.md",
    "docs/windows.md",
    "docs/harnesses/README.md",
    "docs/harnesses/claude.md",
    "docs/harnesses/codex.md",
    "docs/harnesses/dsh.md",
    "docs/harnesses/gemini.md",
    "docs/harnesses/pi.md",
    "docs/zh-CN/usage.md",
    "docs/zh-CN/messaging.md",
    "docs/zh-CN/mail.md",
    "docs/zh-CN/handoff.md",
    "docs/zh-CN/history-search.md",
    "docs/zh-CN/inbox-wait.md",
    "docs/zh-CN/codex-queue.md",
    "docs/zh-CN/codex-threads.md",
    "docs/zh-CN/ops-and-config.md",
    "docs/zh-CN/acp-v1.md",
    "docs/zh-CN/architecture.md",
    "docs/zh-CN/multi-node.md",
    "docs/zh-CN/snapshot-ui.md",
    "docs/zh-CN/tunnel.md",
    "docs/zh-CN/drivers.md",
    "docs/zh-CN/windows.md",
    "docs/zh-CN/harnesses/README.md",
    "docs/zh-CN/harnesses/claude.md",
    "docs/zh-CN/harnesses/codex.md",
    "docs/zh-CN/harnesses/dsh.md",
    "docs/zh-CN/harnesses/gemini.md",
    "docs/zh-CN/harnesses/pi.md",
    "assets/diagrams/en/multi-node-topology.png",
    "assets/diagrams/en/multi-provider-isolation.png",
    "assets/diagrams/en/overview-architecture.png",
    "assets/diagrams/en/supported-harnesses.png",
    "assets/diagrams/en/wakeup-and-messaging.png",
    "assets/diagrams/zh-CN/multi-node-topology.png",
    "assets/diagrams/zh-CN/multi-provider-isolation.png",
    "assets/diagrams/zh-CN/overview-architecture.png",
    "assets/diagrams/zh-CN/supported-harnesses.png",
    "assets/diagrams/zh-CN/wakeup-and-messaging.png",
    "scripts/run.py",
    "scripts/install.py",
    "scripts/upgrade.py",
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
    path = parent / f".{LEGACY_NAME}-install.lock"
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
    for package in ("harness_mux", "codex_provider_runtime"):
        copy(source / "src" / package, destination / "src" / package)
    for name in ALL_SKILLS:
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
        "sys.path.insert(0, sys.argv[1]); import websockets, wsproto, psutil, yaml; "
        "assert all(Path(m.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()) "
        "for m in (websockets, wsproto, psutil, yaml))",
        str(target),
    ], capture_output=True, text=True)
    if checked.returncode:
        raise InstallError("Vendored dependency import verification failed")


def legacy_skill(home, name):
    return home / "tool-sources" / LEGACY_NAME / "skills" / name


def linked_to(link, target):
    resolved_target = target.resolve()
    try:
        if link.is_symlink():
            direct_target = Path(os.path.abspath(link.parent / os.readlink(link)))
            return direct_target == target and resolve_link_target(link) == resolved_target
        return exists(link) and is_link(link) and resolve_link_target(link) == resolved_target
    except OSError:
        return False


def check_skill_link(home, name, target):
    link = home / "skills" / name
    if exists(link) and not (linked_to(link, target) or linked_to(link, legacy_skill(home, name))):
        raise InstallError(f"Refusing to replace an unrelated skill: {link}")
    return link


def retire_skill_link(link):
    backup = link.with_name(".old-" + link.name + "-" + uuid.uuid4().hex)
    os.replace(link, backup)
    return backup


def _skill_link_has_manifest(link):
    try:
        if (link / "SKILL.md").is_file():
            return True
    except OSError as error:
        if sys.platform != "win32" or getattr(error, "winerror", None) != 448:
            raise
    if sys.platform == "win32" and is_link(link):
        return (resolve_link_target(link) / "SKILL.md").is_file()
    return False


def link_skill(home, name, target):
    link = check_skill_link(home, name, target)
    if linked_to(link, target):
        if not _skill_link_has_manifest(link):
            raise InstallError(f"Existing skill link is incomplete: {link}")
        return None
    link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = link.with_name(".new-" + name + "-" + uuid.uuid4().hex)
    try:
        create_skill_link(temporary, target)
        if resolve_link_target(temporary) != target.resolve() or not _skill_link_has_manifest(temporary):
            raise InstallError(f"Skill link verification failed: {link}")
        check_skill_link(home, name, target)
        backup = retire_skill_link(link) if exists(link) else None
        try:
            os.replace(temporary, link)
        except BaseException:
            if backup is not None:
                os.replace(backup, link)
            raise
        return link, backup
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
    pi_home=None,
    dsh_home=None,
):
    source = Path(source).expanduser().resolve()
    resolved_state_dir = None
    if state_dir is not None:
        try:
            resolved_state_dir = validate_state_dir(state_dir)
            load_user_config(config_file)
        except (ConfigError, ConfigUsageError) as error:
            raise InstallError(str(error)) from error
    selected = []
    homes = {"codex": codex_home, "claude": claude_home, "pi": pi_home, "dsh": dsh_home}
    targets = {"both": ("codex", "claude"), "all": ("codex", "claude", "gemini", "pi", "dsh")}
    for kind in targets.get(target, () if target == "external" else (target,)):
        if kind == "gemini" and any(
            Path(path).expanduser().resolve() == ADAPTERS[kind].home().resolve() for path in external_homes or []
        ):
            continue
        home = Path(homes.get(kind) or ADAPTERS[kind].home()).expanduser().resolve()
        selected.append({"kind": kind, "home": home, "destination": home / "tool-sources" / NAME,
                         "skills": ADAPTERS[kind].skills})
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
    stages, activated, changed_links = [], [], []
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    with ExitStack() as locks:
        try:
            for item in sorted(selected, key=lambda row: str(row["home"])):
                parent = item["destination"].parent
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                locks.enter_context(install_lock(parent))
            for item in selected:
                stage = Path(tempfile.mkdtemp(prefix=".hmux-stage-", dir=item["destination"].parent))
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
                    change = link_skill(item["home"], name, item["destination"] / "skills" / name)
                    if change is not None:
                        changed_links.append(change)
                if item["kind"] == "codex":
                    name = "codex-provider-external"
                    link = item["home"] / "skills" / name
                    if linked_to(link, legacy_skill(item["home"], name)):
                        changed_links.append((link, retire_skill_link(link)))
            output = {
                "installed": [{"target": item["kind"], "path": str(item["destination"]),
                               "backup": str(item["backup"]) if item["backup"] else None,
                               "skills": list(item["skills"])} for item in selected],
                "dependencies": "skipped" if skip_deps else "vendored",
                "python": str(python),
            }
            if resolved_state_dir is not None:
                written = save_state_dir(resolved_state_dir, config_path=config_file)
                output["stateDir"] = written["stateDir"]
                output["configFile"] = written["configFile"]
        except BaseException:
            for link, backup in reversed(changed_links):
                if exists(link):
                    remove_link(link)
                if backup is not None:
                    os.replace(backup, link)
            for item in reversed(activated):
                os.replace(item["destination"], item["stage"])
                if item["backup"] is not None:
                    os.replace(item["backup"], item["destination"])
            raise
        else:
            for _, backup in changed_links:
                if backup is not None:
                    remove_link(backup)
            return output
        finally:
            for stage in stages:
                if stage.exists():
                    shutil.rmtree(stage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
    parser.add_argument("--claude-home", type=Path, default=Path.home() / ".claude")
    parser.add_argument("--pi-home", type=Path, default=ADAPTERS["pi"].home())
    parser.add_argument("--dsh-home", type=Path, default=ADAPTERS["dsh"].home())
    parser.add_argument("--external-home", action="append", default=[], type=Path,
                        help="Additional external agent home (e.g. ~/.gemini/config) to receive the runtime and external skill")
    parser.add_argument("--target", choices=("codex", "claude", "pi", "dsh", "both", "external", "all"), default="both")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--skip-deps", action="store_true", help="Skip vendoring; tests or externally supplied dependency environments only")
    parser.add_argument("--state-dir", help="Persist a custom shared state directory into user Harness Mux config (outside agent homes)")
    parser.add_argument("--config-file", type=Path, help="Override Harness Mux config file path used with --state-dir")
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
            pi_home=args.pi_home,
            dsh_home=args.dsh_home,
        )
        print(json.dumps(result, indent=2))
        return 0
    except (InstallError, ConfigError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
