"""Common adapter metadata, static binary discovery and skill links."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
from typing import Callable

from ..compat import LEGACY_INSTALL_NAME


INSTALL_NAME = "harness-mux"
ALL_SKILLS = ("agent-mailbox", "hmux-sessions", "codex-provider-external", "codex-provider-tasks")
CODEX_SKILLS = ("agent-mailbox", "hmux-sessions", "codex-provider-tasks")
EXTERNAL_SKILLS = ("agent-mailbox", "hmux-sessions", "codex-provider-external")


def home_path(variable: str | None, *parts: str) -> Path:
    configured = os.environ.get(variable) if variable else None
    return (Path(configured).expanduser() if configured else Path.home().joinpath(*parts)).absolute()


def read_metadata(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def executable_paths(name: str) -> list[Path]:
    paths = []
    for directory in os.get_exec_path():
        binary = shutil.which(name, path=directory or os.curdir)
        if binary:
            path = Path(binary).absolute()
            if path not in paths:
                paths.append(path)
    return paths


_SHIM_NODE_MODULES_RE = re.compile(
    r"""(?:%dp0%|%~dp0|\$basedir)[\\/]+([^\s"'`]*node_modules[\\/]+[^\s"'`]+)""",
    re.IGNORECASE,
)


def _version_from_parents(path: Path, names: tuple[str, ...]) -> str | None:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for parent in resolved.parents:
        metadata = read_metadata(parent / "package.json")
        if metadata.get("name") in names and isinstance(metadata.get("version"), str):
            return metadata["version"]
    return None


def package_version(binary: Path, names: tuple[str, ...]) -> str | None:
    version = _version_from_parents(binary, names)
    if version is not None:
        return version
    # Windows npm/pnpm/yarn global bins are text wrapper shims (.CMD/.ps1/sh), not symlinks.
    if binary.suffix.lower() in {".cmd", ".bat", ".ps1", ""}:
        try:
            st = binary.stat()
            if st.st_size <= 65536:
                text = binary.read_bytes()[:8192].decode("utf-8", errors="ignore")
                for match in _SHIM_NODE_MODULES_RE.finditer(text):
                    rel = match.group(1).replace("\\", "/")
                    candidate = binary.parent / Path(rel)
                    version = _version_from_parents(candidate, names)
                    if version is not None:
                        return version
        except OSError:
            pass
        for pkg in names:
            metadata = read_metadata(binary.parent.joinpath("node_modules", *pkg.split("/"), "package.json"))
            if metadata.get("name") == pkg and isinstance(metadata.get("version"), str):
                return metadata["version"]
    return None


@dataclass(frozen=True)
class Adapter:
    name: str
    binary: str
    home: Callable[[], Path]
    skills: tuple[str, ...] = EXTERNAL_SKILLS
    packages: tuple[str, ...] = ()
    native_version: Callable[[Path], str | None] | None = None
    diagnostics: Callable[[Path, Path], dict] | None = None
    alternate_binary: str | None = None
    setup_plan: Callable[[Path, Path, bool], dict] | None = None
    supports_async_install: bool = False

    def probe_binary(self) -> dict:
        # Read metadata instead of executing even --version, which can trigger host startup.
        paths = executable_paths(self.binary)
        if not paths and self.alternate_binary:
            paths = executable_paths(self.alternate_binary)
        version = None
        for path in paths:
            version = self.native_version(path) if self.native_version else None
            if version is None and self.packages:
                version = package_version(path, self.packages)
            if version is not None:
                break
        return {"path": str(paths[0]) if paths else None, "version": version,
                "versionSource": str(path.resolve()) if version else None}


def is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    return os.name == "nt" and os.path.lexists(path) and bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _strip_win32_device_prefix(raw: str) -> str:
    for prefix in ("\\\\?\\UNC\\", "\\??\\UNC\\"):
        if raw.startswith(prefix):
            return "\\\\" + raw[len(prefix):]
    for prefix in ("\\\\?\\", "\\??\\"):
        if raw.startswith(prefix):
            return raw[len(prefix):]
    return raw


def resolve_link_target(link: Path) -> Path:
    """Resolve a symlink or Windows NTFS junction without failing on WinError 448.

    Under elevated Windows OpenSSH `sshd`, traversing a non-elevated user's NTFS
    junction via `Path.resolve()` raises `OSError(winerror=448)` (`ERROR_UNTRUSTED_MOUNT_POINT`),
    whereas `os.readlink()` reads the reparse target directly without traversing it.
    """
    try:
        return link.resolve()
    except OSError as error:
        if sys.platform != "win32" or getattr(error, "winerror", None) != 448:
            raise
        raw = _strip_win32_device_prefix(os.readlink(link))
        target = Path(raw)
        if not target.is_absolute():
            target = Path(os.path.abspath(link.parent / target))
        return target.resolve()


def safe_link_target(target: Path, link_parent: Path) -> str:
    """Prefer a relative symlink target, falling back to absolute across Windows drives."""
    try:
        return os.path.relpath(target, link_parent)
    except ValueError:
        return str(target.resolve())


def create_skill_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(safe_link_target(target, link.parent), target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Junctions also work without Windows symlink privileges. Pass paths via
        # environment variables so PowerShell never misparses `&`, spaces, or quotes.
        env = {**os.environ, "HMUX_LINK_SRC": str(link), "HMUX_LINK_DST": str(target.resolve())}
        ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
        win_kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
        if ps:
            result = subprocess.run(
                [ps, "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:HMUX_LINK_SRC -Target $env:HMUX_LINK_DST | Out-Null"],
                env=env, capture_output=True, text=True, **win_kwargs,
            )
            if result.returncode == 0:
                return
        # Fallback if PowerShell is unavailable (guard against cmd.exe metacharacters).
        for raw in (str(link), str(target)):
            if any(ch in raw for ch in ('&', '|', '<', '>', '^', '%', '\n', '\r')):
                raise OSError(f"Cannot create Windows junction with cmd.exe metacharacters in path: {link}")
        result = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, **win_kwargs,
        )
        if result.returncode:
            raise OSError(f"Cannot create skill symlink or junction: {link}")


def skill_source(home: Path) -> Path:
    roots = (
        home / "tool-sources" / INSTALL_NAME,
        Path(__file__).resolve().parents[3],
        Path(sysconfig.get_path("data")) / "share" / INSTALL_NAME,
    )
    for root in roots:
        if all((root / "skills" / name / "SKILL.md").is_file() for name in ALL_SKILLS):
            return root / "skills"
    return roots[-1] / "skills"


def owned_skill_targets(home: Path, name: str, source: Path) -> set[Path]:
    return {
        (source / name).resolve(),
        (home / "tool-sources" / INSTALL_NAME / "skills" / name).resolve(),
        (home / "tool-sources" / LEGACY_INSTALL_NAME / "skills" / name).resolve(),
    }


def skill_status(adapter: Adapter, home: Path, source: Path) -> list[dict]:
    rows = []
    for name in ALL_SKILLS:
        path = home / "skills" / name
        expected = name in adapter.skills
        if is_link(path):
            try:
                target = resolve_link_target(path)
                owned = target in owned_skill_targets(home, name, source)
                old = target == (home / "tool-sources" / LEGACY_INSTALL_NAME / "skills" / name).resolve()
                skill_ok = (target / "SKILL.md").is_file()
                status = ("wrong-harness" if not expected else "legacy" if old else
                          "installed" if skill_ok else "broken") if owned else "unrelated"
            except (OSError, RuntimeError):
                target, status = None, "unrelated"
        else:
            target, status = None, "unrelated" if os.path.lexists(path) else "missing"
        rows.append({"name": name, "path": str(path), "expected": expected, "status": status,
                     "target": str(target) if target is not None else None})
    return rows
