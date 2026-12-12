"""Explicit, user-triggered upgrade command (`hmux upgrade`) with mandatory SHA-256 verification.

Strictly opt-in (never runs in the background or auto-updates silently). Uses only the
Python standard library at import time so Windows self-upgrades never map `.pyd` DLLs
from `tool-sources/harness-mux/runtime-deps` before replacing the directory.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from . import __version__
from .compat import HOME_STATE_NAME, env_get, legacy_config_path
from .harnesses.registry import ADAPTERS


DEFAULT_REPO = "xukp20/harness-mux"
DEFAULT_TIMEOUT = 60.0
INSTALL_NAME = "harness-mux"
PACKAGE_NAME = "harness-mux"
VALID_MODES = ("auto", "tool-sources", "wheel", "both")
VALID_TARGETS = ("auto", "codex", "claude", "gemini", "pi", "dsh", "both", "all")

_VERSION_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?([A-Za-z][A-Za-z0-9.-]*)|[-.]([0-9][A-Za-z0-9.-]*))?$"
)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
_PRE_TOKEN_RE = re.compile(r"[A-Za-z]+|\d+")


class UpgradeUsageError(ValueError):
    """Invalid upgrade arguments (maps to exit code 2)."""


class UpgradeError(RuntimeError):
    """Upgrade execution or verification failure (maps to exit code 1)."""


def validate_repo(repo: str) -> str:
    cleaned = (repo or "").strip()
    if not _REPO_RE.match(cleaned):
        raise UpgradeUsageError(f"Invalid GitHub repository '{repo}'; expected 'owner/repo'")
    return cleaned


def normalize_version(raw: str) -> tuple[str, str]:
    """Validate and normalize version input into (bare_version, v_tag)."""
    cleaned = (raw or "").strip()
    match = _VERSION_RE.match(cleaned)
    if not match:
        raise UpgradeUsageError(f"Invalid version '{raw}'; expected format like '0.8.1' or 'v0.8.1'")
    bare = cleaned[1:] if cleaned.startswith("v") else cleaned
    return bare, f"v{bare}"


def validate_sha256(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if not _SHA256_RE.match(cleaned):
        raise UpgradeUsageError(f"Invalid SHA-256 digest '{raw}'; expected 64 hex characters")
    return cleaned


def parse_semver(ver: str) -> tuple[int, int, int, int, tuple[tuple[int, Any], ...]]:
    bare, _ = normalize_version(ver)
    match = _VERSION_RE.match(bare)
    assert match is not None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4) or match.group(5)
    if not prerelease:
        return (major, minor, patch, 1, ())
    # Normalize both SemVer (`0.8.1-rc.1`) and PEP 440 (`0.8.1rc1`) into the same comparable tuple.
    parts: list[tuple[int, Any]] = []
    for token in _PRE_TOKEN_RE.findall(prerelease):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            low = token.lower()
            alias = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}.get(low, low)
            parts.append((1, alias))
    return (major, minor, patch, 0, tuple(parts))


def compare_versions(current: str, target: str) -> int:
    """Return -1 if target > current, 0 if equal, 1 if target < current."""
    cur_key = parse_semver(current)
    tgt_key = parse_semver(target)
    if cur_key < tgt_key:
        return -1
    if cur_key > tgt_key:
        return 1
    return 0


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard sha256sum output into {filename: lowercase_sha256}."""
    mapping: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            raise UpgradeError(f"Malformed SHA256SUMS.txt entry on line {line_no}")
        digest = match.group(1).lower()
        filename = Path(match.group(2).strip()).name
        if filename in mapping and mapping[filename] != digest:
            raise UpgradeError(f"Conflicting SHA256SUMS.txt entries for '{filename}'")
        mapping[filename] = digest
    if not mapping:
        raise UpgradeError("SHA256SUMS.txt contained no checksum entries")
    return mapping


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _github_headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "User-Agent": f"harness-mux-upgrader/{__version__}",
        "Accept": accept,
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _require_https(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise UpgradeError(f"Refusing non-HTTPS URL: {url}")
    return url


class _SafeHttpsRedirectHandler(HTTPRedirectHandler):
    """Enforce HTTPS across redirects and strip Authorization headers on cross-origin hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_p = urlparse(req.full_url)
        new_p = urlparse(new_req.full_url)
        if (old_p.scheme.lower(), old_p.netloc.lower()) != (new_p.scheme.lower(), new_p.netloc.lower()):
            new_req.remove_header("Authorization")
            for key in list(new_req.headers):
                if key.lower() == "authorization":
                    new_req.headers.pop(key, None)
            for key in list(new_req.unredirected_hdrs):
                if key.lower() == "authorization":
                    new_req.unredirected_hdrs.pop(key, None)
        return new_req


_SAFE_HTTPS_OPENER = build_opener(_SafeHttpsRedirectHandler())


def _open_https(req: Request, *, timeout: float):
    _require_https(req.full_url)
    return _SAFE_HTTPS_OPENER.open(req, timeout=timeout)


def fetch_release_metadata(
    repo: str = DEFAULT_REPO,
    *,
    version: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    repo = validate_repo(repo)
    if version is not None:
        _, tag = normalize_version(version)
        api_url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    else:
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"

    req = Request(_require_https(api_url), headers=_github_headers())
    try:
        with _open_https(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        detail = f"HTTP {error.code}"
        if error.code == 404:
            target_desc = f"release '{version}'" if version else "latest release"
            raise UpgradeError(f"GitHub {target_desc} not found for {repo} ({detail})") from error
        if error.code == 403:
            raise UpgradeError(
                f"GitHub API rate-limited or forbidden for {repo} ({detail}); "
                "set GITHUB_TOKEN/GH_TOKEN or use --from-file"
            ) from error
        raise UpgradeError(f"GitHub API request failed for {repo} ({detail})") from error
    except (URLError, IncompleteRead, HTTPException, TimeoutError, OSError) as error:
        raise UpgradeError(
            f"Unable to reach GitHub API for {repo}: {error}; use --from-file for offline upgrades"
        ) from error

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise UpgradeError("GitHub API returned invalid JSON") from error

    tag_name = str(payload.get("tag_name") or "").strip()
    if not tag_name:
        raise UpgradeError("GitHub release metadata missing tag_name")
    bare_ver, norm_tag = normalize_version(tag_name)

    assets: dict[str, dict[str, Any]] = {}
    for item in payload.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        dl_url = str(item.get("browser_download_url") or "").strip()
        if name and dl_url:
            assets[name] = {
                "name": name,
                "url": _require_https(dl_url),
                "size": int(item.get("size") or 0),
            }

    return {
        "repo": repo,
        "tag": norm_tag,
        "version": bare_ver,
        "name": payload.get("name") or norm_tag,
        "url": payload.get("html_url"),
        "publishedAt": payload.get("published_at"),
        "prerelease": bool(payload.get("prerelease", False)),
        "assets": assets,
    }


def download_bytes(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> bytes:
    req = Request(_require_https(url), headers=_github_headers(accept="application/octet-stream"))
    try:
        with _open_https(req, timeout=timeout) as resp:
            return resp.read()
    except (HTTPError, URLError, IncompleteRead, HTTPException, TimeoutError, OSError) as error:
        raise UpgradeError(f"Download failed for {url}: {error}") from error


def download_and_verify(
    url: str,
    expected_sha256: str,
    dest: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    expected = validate_sha256(expected_sha256)
    req = Request(_require_https(url), headers=_github_headers(accept="application/octet-stream"))
    hasher = hashlib.sha256()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _open_https(req, timeout=timeout) as resp, dest.open("wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                fh.write(chunk)
    except (HTTPError, URLError, IncompleteRead, HTTPException, TimeoutError, OSError) as error:
        dest.unlink(missing_ok=True)
        raise UpgradeError(f"Download failed for {url}: {error}") from error

    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        dest.unlink(missing_ok=True)
        raise UpgradeError(
            f"SHA-256 verification failed for {dest.name}: expected {expected}, got {actual}"
        )
    return actual


def _check_safe_member_path(member_name: str, dest_dir: Path) -> Path:
    if not member_name or "\x00" in member_name:
        raise UpgradeError(f"Unsafe archive member name: {member_name!r}")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or os.path.splitdrive(member_name)[0]:
        raise UpgradeError(f"Refusing absolute path in archive: {member_name}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise UpgradeError(f"Refusing path traversal in archive: {member_name}")
    target = (dest_dir / Path(*parts)).resolve() if parts else dest_dir.resolve()
    dest_resolved = dest_dir.resolve()
    if target != dest_resolved and not target.is_relative_to(dest_resolved):
        raise UpgradeError(f"Archive member escapes destination: {member_name}")
    return target


def _find_extracted_source_root(dest_dir: Path) -> Path:
    if (dest_dir / "pyproject.toml").is_file() and (dest_dir / "scripts" / "install.py").is_file():
        return dest_dir
    candidates = [
        child
        for child in sorted(dest_dir.iterdir())
        if child.is_dir()
        and (child / "pyproject.toml").is_file()
        and (child / "scripts" / "install.py").is_file()
    ]
    if len(candidates) == 1:
        return candidates[0]
    raise UpgradeError(
        "Extracted bundle does not contain a valid harness-mux source tree (missing pyproject.toml or scripts/install.py)"
    )


def safe_extract_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract a .tar.gz/.tgz or .zip bundle while blocking traversal and link entries."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    lower = archive_path.name.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        try:
            with tarfile.open(archive_path, "r:gz") as tf:
                members = tf.getmembers()
                for member in members:
                    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                        raise UpgradeError(f"Refusing link or special file in archive: {member.name}")
                    target = _check_safe_member_path(member.name, dest_dir)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        src = tf.extractfile(member)
                        if src is None:
                            raise UpgradeError(f"Unreadable file member in archive: {member.name}")
                        with src, target.open("wb") as out:
                            shutil.copyfileobj(src, out)
                        if member.mode & 0o111:
                            try:
                                os.chmod(target, 0o755)
                            except OSError:
                                pass
        except tarfile.TarError as error:
            raise UpgradeError(f"Invalid tar.gz archive '{archive_path}': {error}") from error
    elif lower.endswith(".zip"):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise UpgradeError(f"Refusing symlink in zip archive: {info.filename}")
                    target = _check_safe_member_path(info.filename, dest_dir)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src, target.open("wb") as out:
                            shutil.copyfileobj(src, out)
        except zipfile.BadZipFile as error:
            raise UpgradeError(f"Invalid zip archive '{archive_path}': {error}") from error
    else:
        raise UpgradeError(f"Unsupported archive format: {archive_path.name}")
    return _find_extracted_source_root(dest_dir)


def _read_pyproject_identity(source_dir: Path) -> tuple[str, str]:
    pyproject = source_dir / "pyproject.toml"
    if not pyproject.is_file():
        raise UpgradeError(f"Missing pyproject.toml in {source_dir}")
    return _parse_pyproject_identity(pyproject.read_bytes())


def _parse_pyproject_identity(content: bytes) -> tuple[str, str]:
    data = tomllib.loads(content.decode("utf-8"))
    project = data.get("project") or {}
    name = str(project.get("name") or "").strip()
    version = str(project.get("version") or "").strip()
    if name != PACKAGE_NAME:
        raise UpgradeError(f"Expected package '{PACKAGE_NAME}', found '{name or '(unknown)'}'")
    bare, _ = normalize_version(version)
    return name, bare


def _read_wheel_identity(wheel_path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
            if not meta_names:
                raise UpgradeError(f"Wheel '{wheel_path.name}' missing .dist-info/METADATA")
            content = zf.read(meta_names[0]).decode("utf-8", errors="replace")
    except zipfile.BadZipFile as error:
        raise UpgradeError(f"Invalid wheel file '{wheel_path}': {error}") from error
    name = None
    version = None
    for line in content.splitlines():
        if not line.strip():
            break
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Version:"):
            version = line.split(":", 1)[1].strip()
    if name != PACKAGE_NAME:
        raise UpgradeError(f"Wheel package mismatch: expected '{PACKAGE_NAME}', got '{name or '(unknown)'}'")
    if not version:
        raise UpgradeError(f"Wheel '{wheel_path.name}' missing Version metadata")
    bare, _ = normalize_version(version)
    return name, bare


def _verify_local_file_checksum(
    path: Path,
    expected_sha256: str | None,
    *,
    require_verified: bool = False,
    sums_dir: Path | None = None,
) -> dict[str, Any]:
    actual = sha256_file(path)
    if expected_sha256 is not None:
        expected = validate_sha256(expected_sha256)
        if not hmac.compare_digest(actual, expected):
            raise UpgradeError(
                f"SHA-256 verification failed for {path.name}: expected {expected}, got {actual}"
            )
        return {"verified": True, "source": "cli", "sha256": actual}

    sibling_sums = (sums_dir or path.parent) / "SHA256SUMS.txt"
    if sibling_sums.is_file():
        sums = parse_sha256sums(sibling_sums.read_text(encoding="utf-8"))
        expected = sums.get(path.name)
        if expected is None:
            raise UpgradeError(
                f"SHA256SUMS.txt at {sibling_sums} does not contain an entry for '{path.name}'"
            )
        if not hmac.compare_digest(actual, expected):
            raise UpgradeError(
                f"SHA-256 verification failed for {path.name} against {sibling_sums}: "
                f"expected {expected}, got {actual}"
            )
        return {"verified": True, "source": str(sibling_sums), "sha256": actual}
    if require_verified:
        raise UpgradeError(
            f"Refusing unverified local artifact '{path.name}': pass --sha256 or place SHA256SUMS.txt alongside it"
        )
    return {"verified": False, "source": "none", "sha256": actual}


def _bundle_version(path: Path) -> str:
    """Read only the source root's metadata, without extracting an unconfirmed bundle."""
    def project(names: list[str]) -> str:
        files = {Path(name.replace("\\", "/")): name for name in names}
        roots = [
            p for p in files if p.name == "pyproject.toml" and len(p.parts) <= 2
            and p.parent / "scripts" / "install.py" in files
        ]
        if Path("pyproject.toml") in roots:
            return files[Path("pyproject.toml")]
        if len(roots) != 1:
            raise UpgradeError("Expected one bundle source root with pyproject.toml and scripts/install.py")
        return files[roots[0]]

    try:
        if path.name.lower().endswith((".tar.gz", ".tgz")):
            with tarfile.open(path, "r:gz") as tf:
                member = tf.getmember(project([m.name for m in tf if m.isfile()]))
                with tf.extractfile(member) as src:
                    return _parse_pyproject_identity(src.read())[1]
        if path.name.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as zf:
                return _parse_pyproject_identity(zf.read(project(zf.namelist())))[1]
    except (tarfile.TarError, zipfile.BadZipFile) as error:
        raise UpgradeError(f"Invalid bundle '{path}': {error}") from error
    raise UpgradeError(f"Unsupported archive format: {path.name}")


def _sibling_wheel(bundle: Path, version: str) -> tuple[Path | None, str | None]:
    wheel = bundle.parent / f"harness_mux-{version}-py3-none-any.whl"
    if wheel.is_file() and (bundle.parent / "SHA256SUMS.txt").is_file():
        checksum = _verify_local_file_checksum(wheel, None, require_verified=True)
        _check_wheel_version(wheel, version)
        return wheel, checksum["sha256"]
    return None, None


def _check_wheel_version(path: Path, version: str) -> None:
    _, wheel_ver = _read_wheel_identity(path)
    if compare_versions(wheel_ver, version) != 0:
        raise UpgradeError(f"Sibling wheel version mismatch: bundle is {version}, wheel metadata has {wheel_ver}")


def _stage_artifact(path: Path, tmp: Path, digest: str, version: str) -> Path:
    staged = tmp / path.name
    shutil.copy2(path, staged)
    _verify_local_file_checksum(staged, digest)
    if staged.suffix.lower() == ".whl":
        _check_wheel_version(staged, version)
    return staged


def _read_tool_sources_version(dest: Path) -> str | None:
    meta_path = dest / "BUILD_META.json"
    if meta_path.is_file():
        try:
            ver = json.loads(meta_path.read_text(encoding="utf-8")).get("version")
            if isinstance(ver, str) and ver.strip():
                return normalize_version(ver)[0]
        except (OSError, ValueError, AttributeError):
            pass
    pyproject = dest / "pyproject.toml"
    if pyproject.is_file():
        try:
            ver = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {}).get("version")
            if isinstance(ver, str) and ver.strip():
                return normalize_version(ver)[0]
        except (OSError, ValueError, AttributeError):
            pass
    return None


def _probe_wheel_python(python_exe: Path) -> tuple[bool, str | None]:
    if not python_exe.is_file():
        return False, None
    try:
        proc = subprocess.run(
            [
                str(python_exe),
                "-I",
                "-B",
                "-c",
                "import json, harness_mux; from pathlib import Path, PureWindowsPath; "
                "print(json.dumps({'path': str(Path(harness_mux.__file__).resolve()), "
                "'version': getattr(harness_mux, '__version__', None)}))",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False, None
    if proc.returncode != 0:
        return False, None
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return False, None
    mod_path = str(info.get("path") or "")
    if not mod_path:
        return False, None
    parts = {p.lower() for p in Path(mod_path).parts}
    if "site-packages" not in parts and "dist-packages" not in parts:
        return False, None
    ver_raw = info.get("version")
    ver = None
    if isinstance(ver_raw, str) and ver_raw.strip():
        try:
            ver = normalize_version(ver_raw)[0]
        except UpgradeUsageError:
            ver = None
    return True, ver


def _inspect_shim_file(shim_path: Path) -> tuple[str | None, str | None, str | None]:
    """Inspect a candidate hmux launcher script/exe; return (shim, wheel_python, wheel_version)."""
    if not shim_path.is_file():
        return None, None, None
    try:
        if os.name == "nt":
            if shim_path.suffix.lower() == ".exe":
                parent = shim_path.parent
                for cand in (parent / "python.exe", parent.parent / "python.exe"):
                    ok, ver = _probe_wheel_python(cand)
                    if ok:
                        return str(shim_path), str(cand), ver
            return str(shim_path), None, None
        head = shim_path.read_bytes()[:512].decode("utf-8", errors="replace")
    except OSError:
        return str(shim_path), None, None

    lines = head.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return str(shim_path), None, None
    shebang = lines[0][2:].strip()
    if not shebang or "harness_mux.cli" not in head:
        return str(shim_path), None, None
    tokens = shlex.split(shebang)
    if not tokens:
        return str(shim_path), None, None
    py: Path | None = None
    first_name = Path(tokens[0]).name
    if first_name == "env" and len(tokens) >= 2:
        idx = 2 if tokens[1] == "-S" and len(tokens) >= 3 else 1
        resolved = shutil.which(tokens[idx])
        py = Path(resolved) if resolved else None
    elif first_name == "sh":
        # pip generates `#!/bin/sh\n'''exec' '/path with spaces/python' "$0" "$@"` for spaces in venv paths.
        for line in lines[1:5]:
            stripped = line.strip()
            if stripped.startswith("'''exec'"):
                try:
                    exec_tokens = shlex.split(stripped[len("'''exec'") :].strip())
                except ValueError:
                    exec_tokens = []
                if exec_tokens:
                    py = Path(exec_tokens[0])
                break
    else:
        py = Path(tokens[0])
    if py:
        ok, ver = _probe_wheel_python(py)
        if ok:
            return str(shim_path), str(py), ver
    return str(shim_path), None, None


def _detect_shim_wheel_python(extra_shim_paths: list[str] | None = None) -> tuple[str | None, str | None]:
    """Inspect explicit shims, `hmux` on PATH, or `~/.local/bin/hmux` to detect a venv wheel install."""
    candidates: list[Path] = []
    for raw in extra_shim_paths or []:
        if raw:
            candidates.append(Path(raw).expanduser())
    which_hmux = shutil.which("hmux")
    if which_hmux:
        candidates.append(Path(which_hmux))
    local_bin = Path.home() / ".local" / "bin"
    for name in (("hmux.exe", "hmux.cmd", "hmux") if os.name == "nt" else ("hmux",)):
        candidates.append(local_bin / name)

    seen: set[str] = set()
    first_shim: str | None = None
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        shim_str, wheel_py, _ = _inspect_shim_file(cand)
        if shim_str and first_shim is None:
            first_shim = shim_str
        if wheel_py is not None:
            return shim_str, wheel_py
    return first_shim, None


def detect_local_installation(
    *,
    home_overrides: dict[str, Path | None] | None = None,
    extra_shim_paths: list[str] | None = None,
    prefer_launcher_python: bool = False,
) -> dict[str, Any]:
    """Detect how harness-mux is currently installed on this machine."""
    overrides = home_overrides or {}
    tool_sources_targets: list[str] = []
    tool_sources_paths: dict[str, str] = {}
    tool_sources_homes: dict[str, str] = {}
    tool_sources_versions: dict[str, str | None] = {}
    for kind in ("codex", "claude", "gemini", "pi", "dsh"):
        home = Path(overrides[kind]).expanduser().resolve() if overrides.get(kind) else ADAPTERS[kind].home().resolve()
        tool_sources_homes[kind] = str(home)
        dest = home / "tool-sources" / INSTALL_NAME
        if dest.is_dir() and not dest.is_symlink():
            tool_sources_targets.append(kind)
            tool_sources_paths[kind] = str(dest)
            tool_sources_versions[kind] = _read_tool_sources_version(dest)

    module_path = Path(__file__).resolve()
    parts_lower = [p.lower() for p in module_path.parts]
    running_kind = "source"
    wheel_python: str | None = None
    wheel_version: str | None = None
    if "site-packages" in parts_lower or "dist-packages" in parts_lower:
        running_kind = "wheel"
        wheel_python = sys.executable
        wheel_version = __version__
    elif "tool-sources" in parts_lower:
        running_kind = "tool-sources"
    elif (module_path.parents[2] / ".git").exists():
        running_kind = "editable"

    if prefer_launcher_python:
        # The remote bootstrap runs under the configured Python, even when PATH points elsewhere.
        shim_path = None
        installed, wheel_version = _probe_wheel_python(Path(sys.executable))
        wheel_python = sys.executable if installed else None
    else:
        shim_path, shim_wheel_py = _detect_shim_wheel_python(extra_shim_paths=extra_shim_paths)
        if wheel_python is None and shim_wheel_py is not None:
            wheel_python = shim_wheel_py
            _, wheel_version = _probe_wheel_python(Path(shim_wheel_py))

    has_ts = bool(tool_sources_targets)
    has_wheel = wheel_python is not None
    if has_ts and has_wheel:
        recommended_mode = "both"
    elif has_ts:
        recommended_mode = "tool-sources"
    elif has_wheel:
        recommended_mode = "wheel"
    else:
        recommended_mode = "editable" if running_kind == "editable" else "tool-sources"

    return {
        "currentVersion": __version__,
        "runningFrom": running_kind,
        "modulePath": str(module_path),
        "python": sys.executable,
        "hmuxShim": shim_path,
        "toolSourcesTargets": tool_sources_targets,
        "toolSourcesPaths": tool_sources_paths,
        "toolSourcesHomes": tool_sources_homes,
        "toolSourcesVersions": tool_sources_versions,
        "wheelPython": wheel_python,
        "wheelVersion": wheel_version,
        "recommendedMode": recommended_mode,
    }


def _select_release_assets(release: dict[str, Any], *, need_bundle: bool, need_wheel: bool) -> dict[str, dict[str, Any]]:
    assets = release.get("assets") or {}
    sums_asset = assets.get("SHA256SUMS.txt")
    if sums_asset is None:
        raise UpgradeError(
            f"Release {release['tag']} is missing SHA256SUMS.txt; refusing unverified download"
        )
    selected: dict[str, dict[str, Any]] = {"checksums": sums_asset}
    tag = release["tag"]
    ver = release["version"]

    if need_bundle:
        tar_name = f"harness-mux-{tag}-bundle.tar.gz"
        zip_name = f"harness-mux-{tag}-bundle.zip"
        bundle = assets.get(tar_name) or assets.get(zip_name)
        if bundle is None:
            raise UpgradeError(
                f"Release {tag} does not publish '{tar_name}' or '{zip_name}'"
            )
        selected["bundle"] = bundle

    if need_wheel:
        wheel_name = f"harness_mux-{ver}-py3-none-any.whl"
        wheel = assets.get(wheel_name)
        if wheel is None:
            # Fallback to any matching harness_mux wheel asset
            for name, info in assets.items():
                if name.startswith("harness_mux-") and name.endswith(".whl"):
                    wheel = info
                    break
        if wheel is None:
            raise UpgradeError(f"Release {tag} does not publish a Python wheel (.whl)")
        selected["wheel"] = wheel

    return selected


def _resolve_mode_and_targets(
    requested_mode: str,
    requested_target: str,
    detected: dict[str, Any],
    *,
    artifact_kind: str | None = None,
) -> tuple[str, list[str], str | None]:
    if requested_mode not in VALID_MODES:
        raise UpgradeUsageError(f"Invalid --mode '{requested_mode}'; choose from {', '.join(VALID_MODES)}")
    if requested_target not in VALID_TARGETS:
        raise UpgradeUsageError(f"Invalid --target '{requested_target}'; choose from {', '.join(VALID_TARGETS)}")

    if artifact_kind == "wheel":
        if requested_mode in {"tool-sources", "both"}:
            raise UpgradeUsageError(
                "A .whl file can only upgrade wheel/venv installations; pass a bundle .tar.gz/.zip for tool-sources"
            )
        mode = "wheel"
    elif requested_mode == "auto":
        rec = detected["recommendedMode"]
        if rec == "editable":
            if requested_target != "auto":
                mode = "tool-sources"
            else:
                raise UpgradeUsageError(
                    "Running from a git checkout with no detected tool-sources or wheel installation; "
                    "pass --mode tool-sources --target all (or use `git pull`)"
                )
        else:
            mode = rec
    else:
        mode = requested_mode

    if requested_target == "auto":
        targets = list(detected.get("toolSourcesTargets") or ["codex", "claude"])
    elif requested_target == "all":
        targets = ["codex", "claude", "gemini", "pi", "dsh"]
    elif requested_target == "both":
        targets = ["codex", "claude"]
    else:
        targets = [requested_target]

    wheel_py = detected.get("wheelPython")
    if mode in {"wheel", "both"} and not wheel_py:
        wheel_py = sys.executable

    return mode, targets, wheel_py


def _evaluate_target_versions(
    target_ver: str,
    *,
    mode: str,
    targets: list[str],
    detected: dict[str, Any],
    force: bool,
    check_only: bool,
) -> tuple[dict[str, str | None], list[str], bool]:
    """Compare target_ver against each actual installed target rather than only the launcher version.

    Returns (selected installed versions, ts_targets_to_install, should_upgrade_wheel).
    Raises UpgradeUsageError if any selected target would be downgraded without --force.
    """
    ts_versions = detected.get("toolSourcesVersions") or {}
    wheel_ver = detected.get("wheelVersion")

    installed: dict[str, str | None] = {}
    ts_to_install: list[str] = []
    downgrades: list[str] = []
    if mode in {"tool-sources", "both"}:
        for kind in targets:
            inst_ver = ts_versions.get(kind)
            if inst_ver is not None:
                installed[f"tool-sources:{kind}"] = inst_ver
            elif kind in ts_versions:
                path = detected.get("toolSourcesPaths", {}).get(kind)
                # A placeholder directory with no files is a fresh install.
                try:
                    empty = path and next(Path(path).iterdir(), None) is None
                except OSError:
                    empty = False
                if not empty:
                    installed[f"tool-sources:{kind}"] = None
            if inst_ver is None:
                ts_to_install.append(kind)
                continue
            cmp = compare_versions(inst_ver, target_ver)
            if cmp > 0 and not force:
                downgrades.append(f"tool-sources:{kind} ({inst_ver} -> {target_ver})")
            elif cmp < 0 or force:
                ts_to_install.append(kind)

    upgrade_wheel = False
    if mode in {"wheel", "both"}:
        has_wheel = bool(wheel_ver or detected.get("wheelPython"))
        if not has_wheel and parse_semver(target_ver)[0] >= 1:
            # Explicit wheel mode may target an interpreter with no hmux shim on PATH.
            has_wheel, wheel_ver = _probe_wheel_python(Path(sys.executable))
        if has_wheel:
            installed["wheel"] = wheel_ver
        if wheel_ver is None:
            upgrade_wheel = True
        else:
            cmp_w = compare_versions(wheel_ver, target_ver)
            if cmp_w > 0 and not force:
                downgrades.append(f"wheel ({wheel_ver} -> {target_ver})")
            elif cmp_w < 0 or force:
                upgrade_wheel = True

    if downgrades and not check_only:
        raise UpgradeUsageError(
            f"Refusing to downgrade installed target(s): {', '.join(downgrades)}; pass --force to downgrade"
        )

    return installed, ts_to_install, upgrade_wheel


def _build_install_argv(
    install_script: Path,
    source_dir: Path,
    targets: list[str],
    *,
    python_exe: str,
    skip_deps: bool,
    home_overrides: dict[str, Path | None] | None = None,
) -> list[str]:
    overrides = home_overrides or {}
    target_set = set(targets)
    resolved_homes: dict[str, Path] = {
        kind: (Path(overrides[kind]).expanduser().resolve() if overrides.get(kind) else ADAPTERS[kind].home().resolve())
        for kind in ("codex", "claude", "gemini", "pi", "dsh")
    }
    argv = [
        python_exe,
        "-I",
        "-B",
        str(install_script),
        "--source",
        str(source_dir),
        "--python",
        python_exe,
    ]
    if skip_deps:
        argv.append("--skip-deps")

    # Always pass resolved homes explicitly so env-configured dirs (e.g. CLAUDE_CONFIG_DIR) match install.py.
    for kind, flag in (
        ("codex", "--codex-home"),
        ("claude", "--claude-home"),
        ("pi", "--pi-home"),
        ("dsh", "--dsh-home"),
    ):
        argv.extend([flag, str(resolved_homes[kind])])

    default_gemini = ADAPTERS["gemini"].home().resolve()
    if target_set == {"codex", "claude", "gemini", "pi", "dsh"}:
        if resolved_homes["gemini"] == default_gemini:
            argv.extend(["--target", "all"])
            return argv
        # Custom Gemini home override: avoid install.py --target all also installing default ~/.gemini/config.
        argv.extend(["--target", "both"])
        for extra in ("gemini", "pi", "dsh"):
            argv.extend(["--external-home", str(resolved_homes[extra])])
        return argv

    if target_set == {"codex", "claude"}:
        argv.extend(["--target", "both"])
        return argv

    if len(target_set) == 1:
        only = next(iter(target_set))
        if only == "gemini":
            argv.extend(["--target", "external", "--external-home", str(resolved_homes["gemini"])])
        else:
            argv.extend(["--target", only])
        return argv

    # General subset (e.g. codex + gemini, or codex + claude + gemini):
    if "codex" in target_set and "claude" in target_set:
        argv.extend(["--target", "both"])
        remaining = target_set - {"codex", "claude"}
    elif "codex" in target_set:
        argv.extend(["--target", "codex"])
        remaining = target_set - {"codex"}
    else:
        argv.extend(["--target", "external"])
        remaining = set(target_set)

    for extra in sorted(remaining):
        argv.extend(["--external-home", str(resolved_homes[extra])])
    return argv


def _run_tool_sources_install(
    source_dir: Path,
    targets: list[str],
    *,
    python_exe: str,
    skip_deps: bool,
    accept_breaking: bool = False,
    home_overrides: dict[str, Path | None] | None = None,
) -> dict[str, Any]:
    install_script = source_dir / "scripts" / "install.py"
    if not install_script.is_file():
        raise UpgradeError(f"Bundle is missing scripts/install.py: {install_script}")
    argv = _build_install_argv(
        install_script,
        source_dir,
        targets,
        python_exe=python_exe,
        skip_deps=skip_deps,
        home_overrides=home_overrides,
    )
    if accept_breaking and parse_semver(_read_pyproject_identity(source_dir)[1])[0] >= 1:
        argv.append("--accept-breaking")
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise UpgradeError(f"install.py failed (exit {proc.returncode}): {detail}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise UpgradeError(f"install.py returned invalid JSON: {proc.stdout[:300]}") from error


def _check_windows_wheel_exe_lock(wheel_python: str) -> None:
    """Fail fast on Windows before mutating anything if invoked directly via the venv's hmux.exe."""
    if sys.platform != "win32":
        return
    try:
        same_py = Path(sys.executable).resolve() == Path(wheel_python).resolve()
    except OSError:
        same_py = False
    if not same_py:
        return
    # pip's console_scripts template strips `.exe` from sys.argv[0] before calling main(),
    # so inspect both sys.orig_argv and sys.argv[0] (checking for a sibling `.exe`).
    candidates: list[str] = []
    if getattr(sys, "orig_argv", None):
        candidates.extend(str(a) for a in sys.orig_argv[:2])
    if sys.argv:
        candidates.append(str(sys.argv[0]))
    for raw in candidates:
        p = Path(raw)
        stem = p.stem.lower()
        if stem in {"hmux", "cpr"} and (
            p.suffix.lower() == ".exe" or (p.suffix == "" and p.with_suffix(".exe").is_file())
        ):
            raise UpgradeError(
                "On Windows, upgrading a wheel from the running hmux.exe locks the executable; "
                f"re-run via `\"{wheel_python}\" -m harness_mux.upgrade ...`"
            )


def _run_wheel_upgrade(
    wheel_or_source: Path,
    *,
    wheel_python: str,
    expected_version: str,
    skip_deps: bool,
    force: bool = False,
) -> dict[str, Any]:
    _check_windows_wheel_exe_lock(wheel_python)

    argv = [
        wheel_python,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "--upgrade",
    ]
    if force:
        argv.append("--force-reinstall")
    if skip_deps:
        argv.append("--no-deps")
    argv.append(str(wheel_or_source))

    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        # Never echo full pip logs in case private index credentials appear; return concise tail.
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
        hint = ""
        if sys.platform == "win32":
            hint = f" (on Windows, if hmux.exe is in use, re-run via `\"{wheel_python}\" -m harness_mux.upgrade`)"
        raise UpgradeError(f"pip wheel upgrade failed (exit {proc.returncode}){hint}: {' | '.join(tail)}")

    verify_code = (
        "import json, harness_mux; "
        "import websockets, wsproto, psutil, yaml; "
        "print(json.dumps({'version': harness_mux.__version__, 'websockets': getattr(websockets, '__version__', None)}))"
    )
    verify = subprocess.run([wheel_python, "-I", "-B", "-c", verify_code], capture_output=True, text=True)
    if verify.returncode != 0:
        raise UpgradeError(
            f"Post-upgrade wheel verification failed: {(verify.stderr or verify.stdout).strip()[-400:]}"
        )
    try:
        verified = json.loads(verify.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as error:
        raise UpgradeError("Post-upgrade wheel verification returned invalid JSON") from error

    got_ver = str(verified.get("version") or "")
    if not got_ver or compare_versions(got_ver, expected_version) != 0:
        raise UpgradeError(
            f"Wheel version mismatch after upgrade: expected {expected_version}, got {got_ver or '(none)'}"
        )
    return {
        "python": wheel_python,
        "artifact": str(wheel_or_source.name),
        "verifiedVersion": got_ver,
        "websocketsVersion": verified.get("websockets"),
        "dependencies": "skipped" if skip_deps else "enforced",
    }


def _local_findings(
    home: Path | None, config_file: str | Path | None = None, state_dir: str | Path | None = None,
) -> tuple[list[str], int]:
    from .config import _config_base, _default_state_dir, default_config_path

    findings = sorted(key for key in os.environ if key.startswith("CPR_"))
    legacy = legacy_config_path(_config_base()).expanduser()
    config = {}
    try:
        active = default_config_path(config_file)
        if config_file is None and not active.exists() and env_get("HMUX_CONFIG_FILE") is None:
            active = legacy
    except (OSError, ValueError, RuntimeError):
        findings.append("Could not locate active config.json")
        active = None
    for path in dict.fromkeys((legacy, active)):
        if path is None or not path.is_file():
            continue
        if path == legacy:
            findings.append("Legacy cpr/config.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if path == active and isinstance(data, dict):
                config = data
            for name, node in data.get("nodes", {}).items():
                if isinstance(node, dict) and "remoteCpr" in node:
                    prefix = "Legacy " if path != active else ""
                    findings.append(f"{prefix}nodes.{name}.remoteCpr")
        except (OSError, ValueError, AttributeError):
            findings.append("Could not inspect config.json")

    bins = [Path.home() / ".local" / "bin", Path.home() / "bin"]
    bins.extend(Path(d) for d in os.get_exec_path() if d)
    for directory in dict.fromkeys(bins):
        for name in (("cpr", "cpr.exe", "cpr.cmd", "cpr.bat") if os.name == "nt" else ("cpr",)):
            entry = directory / name
            if entry.is_symlink():
                findings.append(f"{name} symlink")
            elif entry.is_file():
                findings.append(f"{name} script" if entry.suffix != ".exe" else name)

    external = unknown = 0
    try:
        raw = state_dir if state_dir is not None else env_get("HMUX_STATE_DIR")
        if raw is None:
            raw = home / HOME_STATE_NAME if home else config.get("stateDir")
        state = Path(str(raw).strip()).expanduser() if raw else _default_state_dir(ADAPTERS["codex"].home())
        for path in (state / "receipts").glob("*.json"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(receipt, dict) or receipt.get("state") not in ("pending", "uncertain"):
                continue
            if receipt.get("external") is True:
                external += 1
            elif "external" not in receipt:
                # Older receipts store only the request fingerprint, without attribution.
                unknown += 1
    except (OSError, RuntimeError, TypeError, ValueError):
        findings.append("Could not inspect local receipts")
    if unknown:
        findings.append(f"{unknown} pending or uncertain receipt(s) without external attribution")
    return findings, external


def _breaking_report(
    versions: dict[str, str | None], target_ver: str, *, accepted: bool, preview: bool,
    from_file: str | Path | None, expected_sha256: str | None, repo: str, mode: str, target: str,
    python_exe: str | None, skip_deps: bool, force: bool, timeout: float,
    home: Path | None = None, node: str | None = None,
    config_file: str | Path | None = None, state_dir: str | Path | None = None,
    explicit_local_node: bool = False,
) -> dict[str, Any]:
    major = parse_semver(target_ver)[0]
    affected = {
        name: ver for name, ver in versions.items()
        if (ver is None and major >= 1) or (ver is not None and parse_semver(ver)[0] < major)
    }
    findings, count = [], None
    notes = []
    if node is None and (preview or affected):
        findings, count = _local_findings(home, config_file, state_dir)
    if affected:
        summary = ", ".join(f"{name} ({ver or 'unknown'})" for name, ver in affected.items())
        notes.append(f"Major upgrade to {target_ver} from {summary}. "
                     "1.0.0 removes the cpr alias, CPR_* variables and legacy config fallback, "
                     "and disables the message body prefix by default. Data directories stay in place.")
        if node is not None:
            notes.append(f"Check configuration and drain in-flight external tasks on node '{node}' first.")
        else:
            notes.append(f"Local findings: {', '.join(findings) or 'none'}. "
                         f"In-flight --external receipts: {count}. Drain in-flight tasks before upgrading.")
        if not accepted:
            argv = ["hmux"]
            if config_file is not None:
                argv.extend(["--config-file", str(config_file)])
            if state_dir is not None:
                argv.extend(["--state-dir", str(state_dir)])
            if node is not None or explicit_local_node:
                argv.extend(["--node", node or "local"])
            if home:
                argv.extend(["--home", str(home)])
            argv.append("upgrade")
            argv.extend(["--from-file", str(from_file)] if from_file else ["--version", target_ver])
            if expected_sha256:
                argv.extend(["--sha256", expected_sha256])
            for flag, value, default in (("--repo", repo, DEFAULT_REPO), ("--mode", mode, "auto"),
                                         ("--target", target, "auto"), ("--python", python_exe, None),
                                         ("--timeout", timeout, DEFAULT_TIMEOUT)):
                if value != default:
                    argv.extend([flag, str(value)])
            if skip_deps:
                argv.append("--skip-deps")
            if force:
                argv.append("--force")
            argv.append("--accept-breaking")
            notes.append("After review, retry: " + (subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)))
    return {
        "breaking": {"required": bool(affected), "accepted": accepted, "targets": affected,
                     "findings": findings, "inFlightExternalReceipts": count},
        "notes": notes,
    }


def run_local_upgrade(
    *,
    config_file: str | Path | None = None,
    state_dir: str | Path | None = None,
    explicit_local_node: bool = False,
    check_only: bool = False,
    version: str | None = None,
    from_file: str | Path | None = None,
    wheel_file: str | Path | None = None,
    expected_sha256: str | None = None,
    repo: str = DEFAULT_REPO,
    mode: str = "auto",
    target: str = "auto",
    python_exe: str | None = None,
    skip_deps: bool = False,
    force: bool = False,
    accept_breaking: bool = False,
    dry_run: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    home_overrides: dict[str, Path | None] | None = None,
    extra_shim_paths: list[str] | None = None,
    prefer_launcher_python: bool = False,
) -> dict[str, Any]:
    if check_only and dry_run:
        dry_run = False
    if from_file is not None and version is not None:
        raise UpgradeUsageError("Specify either --version or --from-file, not both")
    if expected_sha256 is not None and from_file is None:
        raise UpgradeUsageError("--sha256 is only valid together with --from-file")
    if timeout <= 0:
        raise UpgradeUsageError("--timeout must be positive")

    detected = detect_local_installation(
        home_overrides=home_overrides, extra_shim_paths=extra_shim_paths, prefer_launcher_python=prefer_launcher_python,
    )
    current_ver = detected["currentVersion"]
    install_python = str(python_exe or detected["python"])

    artifact_kind = None
    local_wheel = None
    wheel_sha = None
    if from_file is not None:
        local_path = Path(from_file).expanduser().resolve()
        if not local_path.exists():
            raise UpgradeError(f"Local upgrade artifact not found: {local_path}")
        if local_path.is_dir():
            if expected_sha256 is not None:
                raise UpgradeUsageError("--sha256 cannot be used with a directory path")
            artifact_kind = "directory"
            checksum_info = {"verified": False, "source": "directory", "sha256": None}
            _, target_ver = _read_pyproject_identity(local_path)
        else:
            checksum_info = _verify_local_file_checksum(local_path, expected_sha256)
            if local_path.name.lower().endswith(".whl"):
                artifact_kind = "wheel"
                _, target_ver = _read_wheel_identity(local_path)
                local_wheel, wheel_sha = local_path, checksum_info["sha256"]
            else:
                artifact_kind = "bundle"
                target_ver = _bundle_version(local_path)
                if not wheel_file:
                    local_wheel, wheel_sha = _sibling_wheel(local_path, target_ver)
        if wheel_file and artifact_kind != "wheel":
            local_wheel = Path(wheel_file).expanduser().resolve()
            wheel_sha = sha256_file(local_wheel)
            _check_wheel_version(local_wheel, target_ver)
        source = {"source": "local_file", "artifact": str(local_path),
                  "artifactKind": artifact_kind, "checksum": checksum_info}
    else:
        release = fetch_release_metadata(repo=repo, version=version, timeout=timeout)
        target_ver = release["version"]
        source = {"source": "github_release", "repo": release["repo"], "releaseUrl": release.get("url")}

    _, target_tag = normalize_version(target_ver)
    # A checkout with no detected install can still check releases without choosing a destination.
    requested = mode
    if check_only and mode == "auto" and detected["recommendedMode"] == "editable":
        requested = "tool-sources" if artifact_kind != "wheel" else "wheel"
    eff_mode, eff_targets, eff_wheel_py = _resolve_mode_and_targets(
        requested, target, detected, artifact_kind=artifact_kind
    )
    installed, ts_to_install, should_upgrade_wheel = _evaluate_target_versions(
        target_ver, mode=eff_mode, targets=eff_targets, detected=detected, force=force, check_only=check_only,
    )
    writes = bool(ts_to_install or should_upgrade_wheel)
    report = _breaking_report(
        {"launcher": current_ver, **installed} if writes else {}, target_ver,
        accepted=accept_breaking, preview=check_only or dry_run, home=(home_overrides or {}).get("codex"),
        config_file=config_file, state_dir=state_dir, explicit_local_node=explicit_local_node,
        from_file=from_file, expected_sha256=expected_sha256, repo=repo, mode=mode, target=target,
        python_exe=python_exe, skip_deps=skip_deps, force=force, timeout=timeout,
    )
    if report["breaking"]["required"] and not (accept_breaking or check_only or dry_run):
        raise UpgradeUsageError(" ".join(report["notes"]))
    plan = {**source, "currentVersion": current_ver, "targetVersion": target_ver, "tag": target_tag, **report}
    if check_only:
        comparisons = [compare_versions(v, target_ver) for v in (current_ver, *installed.values()) if v]
        status = "update_available" if -1 in comparisons else "up_to_date"
        if status == "up_to_date" and 1 in comparisons:
            status = "downgrade" if from_file is not None else "ahead"
        if from_file is None:
            plan.update(latestVersion=target_ver, publishedAt=release.get("publishedAt"), assets=sorted(release["assets"]))
        return {"status": status, **plan, "detectedInstallation": detected}

    plan["mode"] = eff_mode
    if not writes:
        return {
            "status": "up_to_date", **plan,
            "message": f"Selected targets are already at harness-mux {target_ver}; pass --force to reinstall",
        }

    if dry_run:
        plan.update(targets=ts_to_install, installPython=install_python if ts_to_install else None,
                    wheelPython=eff_wheel_py if should_upgrade_wheel else None, skipDeps=bool(skip_deps))
        if from_file is not None:
            plan["wheelArtifact"] = str(local_wheel or local_path) if should_upgrade_wheel else None
        else:
            selected = _select_release_assets(release, need_bundle=bool(ts_to_install), need_wheel=should_upgrade_wheel)
            plan["assetsToDownload"] = {k: v["name"] for k, v in selected.items()}
        return {"status": "dry_run", **plan}

    if from_file is not None:
        with tempfile.TemporaryDirectory(prefix="hmux-upgrade-") as tmp:
            tmp_dir = Path(tmp)
            extracted_root = local_path
            if artifact_kind == "bundle":
                staged = _stage_artifact(local_path, tmp_dir, checksum_info["sha256"], target_ver)
                extracted_root = safe_extract_archive(staged, tmp_dir / "extracted")
                if compare_versions(_read_pyproject_identity(extracted_root)[1], target_ver) != 0:
                    raise UpgradeError("Bundle version mismatch after extraction")
            if local_wheel is not None:
                assert wheel_sha is not None
                local_wheel = _stage_artifact(local_wheel, tmp_dir, wheel_sha, target_ver)
            if should_upgrade_wheel:
                assert eff_wheel_py is not None
                _check_windows_wheel_exe_lock(eff_wheel_py)

            ts_result = None
            wheel_result = None
            if ts_to_install:
                ts_result = _run_tool_sources_install(
                    extracted_root,
                    ts_to_install,
                    python_exe=install_python,
                    skip_deps=skip_deps,
                    accept_breaking=accept_breaking,
                    home_overrides=home_overrides,
                )
            if should_upgrade_wheel:
                assert eff_wheel_py is not None
                wheel_result = _run_wheel_upgrade(
                    local_wheel or extracted_root,
                    wheel_python=eff_wheel_py,
                    expected_version=target_ver,
                    skip_deps=skip_deps,
                    force=force,
                )
            notes = [
                "Running app-server or reverse tunnel processes were not restarted automatically.",
            ]
            if artifact_kind != "directory" and not checksum_info.get("verified"):
                notes.append(
                    "Local archive was installed without external SHA-256 verification; "
                    "pass --sha256 or place SHA256SUMS.txt alongside the archive to verify."
                )
            return {
                "status": "upgraded",
                "source": "local_file",
                "previousVersion": current_ver,
                "newVersion": target_ver,
                "tag": target_tag,
                "mode": eff_mode,
                "checksum": checksum_info,
                "toolSources": ts_result,
                "wheel": wheel_result,
                "notes": notes,
            }

    need_bundle = bool(ts_to_install)
    need_wheel = bool(should_upgrade_wheel)
    selected = _select_release_assets(release, need_bundle=need_bundle, need_wheel=need_wheel)

    sums_text = download_bytes(selected["checksums"]["url"], timeout=timeout).decode("utf-8", errors="replace")
    sums = parse_sha256sums(sums_text)

    verified_digests: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="hmux-upgrade-") as tmp:
        tmp_dir = Path(tmp)
        extracted_root = None
        wheel_path = None

        if need_bundle:
            bundle_asset = selected["bundle"]
            expected = sums.get(bundle_asset["name"])
            if not expected:
                raise UpgradeError(f"SHA256SUMS.txt does not contain checksum for '{bundle_asset['name']}'")
            bundle_dest = tmp_dir / bundle_asset["name"]
            verified_digests[bundle_asset["name"]] = download_and_verify(
                bundle_asset["url"], expected, bundle_dest, timeout=timeout
            )
            extracted_root = safe_extract_archive(bundle_dest, tmp_dir / "extracted")
            _, pkg_ver = _read_pyproject_identity(extracted_root)
            if compare_versions(pkg_ver, target_ver) != 0:
                raise UpgradeError(
                    f"Bundle version mismatch: release tag is {target_ver}, bundle pyproject.toml has {pkg_ver}"
                )

        if need_wheel:
            wheel_asset = selected["wheel"]
            expected = sums.get(wheel_asset["name"])
            if not expected:
                raise UpgradeError(f"SHA256SUMS.txt does not contain checksum for '{wheel_asset['name']}'")
            wheel_path = tmp_dir / wheel_asset["name"]
            verified_digests[wheel_asset["name"]] = download_and_verify(
                wheel_asset["url"], expected, wheel_path, timeout=timeout
            )
            _, whl_ver = _read_wheel_identity(wheel_path)
            if compare_versions(whl_ver, target_ver) != 0:
                raise UpgradeError(
                    f"Wheel version mismatch: release tag is {target_ver}, wheel metadata has {whl_ver}"
                )

        if need_wheel:
            assert eff_wheel_py is not None
            _check_windows_wheel_exe_lock(eff_wheel_py)

        ts_result = None
        wheel_result = None
        if need_bundle:
            assert extracted_root is not None
            ts_result = _run_tool_sources_install(
                extracted_root,
                ts_to_install,
                python_exe=install_python,
                skip_deps=skip_deps,
                accept_breaking=accept_breaking,
                home_overrides=home_overrides,
            )
        if need_wheel:
            assert wheel_path is not None and eff_wheel_py is not None
            wheel_result = _run_wheel_upgrade(
                wheel_path,
                wheel_python=eff_wheel_py,
                expected_version=target_ver,
                skip_deps=skip_deps,
                force=force,
            )

        return {
            "status": "upgraded",
            "source": "github_release",
            "repo": release["repo"],
            "previousVersion": current_ver,
            "newVersion": target_ver,
            "tag": target_tag,
            "releaseUrl": release.get("url"),
            "mode": eff_mode,
            "verifiedSha256": verified_digests,
            "toolSources": ts_result,
            "wheel": wheel_result,
            "notes": [
                "Running app-server or reverse tunnel processes were not restarted automatically.",
            ],
        }


# ---------------------------------------------------------------------------
# Remote Push Upgrade over SSH (`hmux --node <name> upgrade ...`)
# ---------------------------------------------------------------------------

_REMOTE_BOOTSTRAP_PY = r"""
import base64, hashlib, hmac, json, os, pathlib, sys, tempfile

payload = json.loads(sys.stdin.read())
with tempfile.TemporaryDirectory(prefix="hmux-remote-upgrade-") as tmp:
    tmp_dir = pathlib.Path(tmp)
    bundle_info = payload["bundle"]
    bundle_path = tmp_dir / bundle_info["name"]
    bundle_bytes = base64.b64decode(bundle_info["b64"])
    actual = hashlib.sha256(bundle_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual, bundle_info["sha256"]):
        raise SystemExit(json.dumps({"ok": False, "error": "Remote SHA-256 mismatch on bundle"}))
    bundle_path.write_bytes(bundle_bytes)

    wheel_path = None
    wheel_info = payload.get("wheel")
    if wheel_info:
        wheel_path = tmp_dir / wheel_info["name"]
        wheel_bytes = base64.b64decode(wheel_info["b64"])
        actual_w = hashlib.sha256(wheel_bytes).hexdigest().lower()
        if not hmac.compare_digest(actual_w, wheel_info["sha256"]):
            raise SystemExit(json.dumps({"ok": False, "error": "Remote SHA-256 mismatch on wheel"}))
        wheel_path.write_bytes(wheel_bytes)

    # Extract bundle using stdlib to import the incoming upgrade module directly.
    extract_dir = tmp_dir / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    import shutil as _shutil, tarfile, zipfile
    def _safe_target(name):
        norm = name.replace("\\", "/")
        if not name or "\x00" in name or norm.startswith("/") or os.path.splitdrive(name)[0]:
            raise SystemExit(json.dumps({"ok": False, "error": f"Unsafe path in archive: {name}"}))
        parts = [p for p in norm.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise SystemExit(json.dumps({"ok": False, "error": f"Unsafe traversal in archive: {name}"}))
        tgt = (extract_dir / pathlib.Path(*parts)).resolve() if parts else extract_dir.resolve()
        if tgt != extract_dir.resolve() and not tgt.is_relative_to(extract_dir.resolve()):
            raise SystemExit(json.dumps({"ok": False, "error": f"Archive escape: {name}"}))
        return tgt
    lower = bundle_path.name.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(bundle_path, "r:gz") as tf:
            for m in tf.getmembers():
                if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                    raise SystemExit(json.dumps({"ok": False, "error": f"Unsafe link in archive: {m.name}"}))
                tgt = _safe_target(m.name)
                if m.isdir():
                    tgt.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    tgt.parent.mkdir(parents=True, exist_ok=True)
                    with tf.extractfile(m) as src, tgt.open("wb") as out:
                        _shutil.copyfileobj(src, out)
    else:
        with zipfile.ZipFile(bundle_path, "r") as zf:
            for info in zf.infolist():
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise SystemExit(json.dumps({"ok": False, "error": f"Unsafe symlink in zip: {info.filename}"}))
                tgt = _safe_target(info.filename)
                if info.is_dir():
                    tgt.mkdir(parents=True, exist_ok=True)
                else:
                    tgt.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, tgt.open("wb") as out:
                        _shutil.copyfileobj(src, out)

    roots = [
        p for p in ([extract_dir] + sorted(extract_dir.iterdir()))
        if p.is_dir() and (p / "pyproject.toml").is_file() and (p / "scripts" / "install.py").is_file()
    ]
    if not roots:
        raise SystemExit(json.dumps({"ok": False, "error": "Invalid extracted bundle on remote node"}))
    src_root = roots[0]
    sys.path.insert(0, str(src_root / "src"))
    from harness_mux import upgrade as mod
    try:
        raw_overrides = payload.get("homeOverrides") or {}
        overrides = {k: pathlib.Path(v) for k, v in raw_overrides.items() if v}
        launcher = {}
        if payload.get("explicitPython") and payload.get("mode") != "tool-sources":
            import inspect
            if "prefer_launcher_python" in inspect.signature(mod.run_local_upgrade).parameters:
                launcher["prefer_launcher_python"] = True
            else:
                # Older bundles only accept shim hints. Verify the sibling shim before trusting it,
                # while still allowing pure tool-sources nodes in auto mode.
                shim = pathlib.Path(sys.executable).with_name("hmux.exe" if os.name == "nt" else "hmux")
                if shim.is_file() and mod._inspect_shim_file(shim)[1] == sys.executable:
                    payload["extraShimPaths"] = [str(shim)]
                elif payload.get("mode", "auto") == "auto" and not shim.is_file():
                    detected_old = mod.detect_local_installation(home_overrides=overrides or None)
                    if detected_old.get("mode") != "tool-sources":
                        raise ValueError("Cannot verify the configured Python's hmux launcher. Upgrade locally on the target node.")
                else:
                    raise ValueError("Cannot verify the configured Python's hmux launcher. Upgrade locally on the target node.")
        res = mod.run_local_upgrade(
            from_file=bundle_path,
            wheel_file=wheel_path,
            expected_sha256=bundle_info["sha256"],
            mode=payload.get("mode", "auto"),
            target=payload.get("target", "auto"),
            python_exe=payload.get("python"),
            skip_deps=bool(payload.get("skipDeps", False)),
            force=bool(payload.get("force", False)),
            dry_run=bool(payload.get("dryRun", False)),
            home_overrides=overrides or None,
            extra_shim_paths=payload.get("extraShimPaths") or None,
            **launcher,
            **({"accept_breaking": True} if payload.get("acceptBreaking") else {}),
        )
        print(json.dumps({"ok": True, "result": res}, ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc), "errorType": type(exc).__name__}, ensure_ascii=True))
        raise SystemExit(1)
""".strip()


def _parse_remote_command_tokens(spec: Any, remote_os: str) -> list[str]:
    rc = getattr(spec, "remote_command", None)
    if isinstance(rc, list):
        return [str(t) for t in rc if str(t).strip()]
    if isinstance(rc, str) and rc.strip():
        stripped = rc.strip()
        if remote_os == "windows":
            # Handle unquoted single Windows executable path containing spaces (e.g. C:\my venv\Scripts\hmux.exe).
            if stripped.lower().endswith(".exe") and not stripped.startswith(('"', "'")) and stripped.count(".exe") == 1:
                return [stripped]
            raw_tokens = shlex.split(stripped, posix=False)
            return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t for t in raw_tokens]
        return shlex.split(stripped)
    return []


def _infer_remote_python_command(spec: Any, remote_os: str) -> tuple[str, list[str]]:
    """Build a safe remote shell command for Python >= 3.11 and return (cmd, extra_shim_paths)."""
    py_code_b64 = base64.b64encode(_REMOTE_BOOTSTRAP_PY.encode("utf-8")).decode("ascii")
    one_liner = f"import base64; exec(base64.b64decode('{py_code_b64}').decode('utf-8'))"

    explicit_py: str | None = None
    launcher_path: str | None = None
    tokens = _parse_remote_command_tokens(spec, remote_os)
    if tokens:
        first = tokens[0]
        if "python" in PureWindowsPath(first).name.lower():
            explicit_py = first
        else:
            launcher_path = first

    extra_shims = [launcher_path] if launcher_path else []

    if remote_os == "windows":
        if explicit_py:
            return f'"{explicit_py}" -I -B -c "{one_liner}"', extra_shims
        if launcher_path and launcher_path.lower().endswith(".exe"):
            wp = PureWindowsPath(launcher_path)
            cand1 = str(wp.parent / "python.exe")
            cand2 = str(wp.parent.parent / "python.exe")
            return (
                f'if exist "{cand1}" ("{cand1}" -I -B -c "{one_liner}") '
                f'else if exist "{cand2}" ("{cand2}" -I -B -c "{one_liner}") '
                f'else (python -I -B -c "{one_liner}")'
            ), extra_shims
        return f'"python" -I -B -c "{one_liner}"', extra_shims

    if explicit_py:
        return f"{shlex.quote(explicit_py)} -I -B -c {shlex.quote(one_liner)}", extra_shims

    # On POSIX, inspect configured remote_command launcher first, then `command -v hmux`,
    # handling `#!/abs/python`, `#!/usr/bin/env python3`, pip's `#!/bin/sh` + `'''exec'`, and `exec <python>`.
    launcher_hint = shlex.quote(launcher_path) if launcher_path else '""'
    probe = (
        'PY=""; '
        f'HM={launcher_hint}; '
        'if [ -z "$HM" ] || [ ! -r "$HM" ]; then HM=$(command -v hmux 2>/dev/null || true); fi; '
        'if [ -n "$HM" ] && [ -r "$HM" ]; then '
        '  FIRST=$(head -n 1 "$HM" 2>/dev/null || true); '
        '  case "$FIRST" in '
        '    "#!"*) '
        '      SHEB=$(printf "%s" "${FIRST#\\#!}" | sed "s/^[[:space:]]*//"); '
        '      TOK1=$(printf "%s" "$SHEB" | awk \'{print $1}\'); '
        '      TOK2=$(printf "%s" "$SHEB" | awk \'{print $2}\'); '
        '      case "$(basename "$TOK1")" in '
        '        env) '
        '          if [ "$TOK2" = "-S" ]; then TOK2=$(printf "%s" "$SHEB" | awk \'{print $3}\'); fi; '
        '          case "$TOK2" in *python*) PY=$(command -v "$TOK2" 2>/dev/null || true) ;; esac ;; '
        '        sh) '
        '          PIP_LINE=$(sed -n "2,5p" "$HM" 2>/dev/null | grep -m1 "^\'\'\'exec\'" || true); '
        '          if [ -n "$PIP_LINE" ]; then '
        '            PY=$(printf "%s" "$PIP_LINE" | sed "s/^\'\'\'exec\'[[:space:]]*\'\\([^\']*\\)\'.*/\\1/"); '
        '          fi ;; '
        '        *python*) PY="$TOK1" ;; '
        '      esac ;; '
        '  esac; '
        '  if [ -z "$PY" ]; then '
        '    EXEC_LINE=$(grep -m1 "^exec " "$HM" 2>/dev/null || true); '
        '    if [ -n "$EXEC_LINE" ]; then '
        '      CAND=$(printf "%s" "$EXEC_LINE" | awk \'{print $2}\'); '
        '      case "$(basename "$CAND")" in *python*) PY="$CAND" ;; esac; '
        '    fi; '
        '  fi; '
        'fi; '
        'if [ -z "$PY" ] || [ ! -x "$PY" ]; then PY=$(command -v python3 || command -v python); fi; '
        f'exec "$PY" -I -B -c {shlex.quote(one_liner)}'
    )
    return f"sh -c {shlex.quote(probe)}", extra_shims


async def run_remote_push_upgrade(
    spec: Any,
    *,
    config_file: str | Path | None = None,
    state_dir: str | Path | None = None,
    check_only: bool = False,
    version: str | None = None,
    from_file: str | Path | None = None,
    expected_sha256: str | None = None,
    repo: str = DEFAULT_REPO,
    mode: str = "auto",
    target: str = "auto",
    python_exe: str | None = None,
    skip_deps: bool = False,
    force: bool = False,
    accept_breaking: bool = False,
    dry_run: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Check or push-upgrade a remote registered SSH node using locally verified artifacts."""
    from dataclasses import replace

    from .rpc import RemoteRpcError, SshTransport, build_ssh_argv

    if from_file is not None and version is not None:
        raise UpgradeUsageError("Specify either --version or --from-file, not both")
    if expected_sha256 is not None and from_file is None:
        raise UpgradeUsageError("--sha256 is only valid together with --from-file")

    wheel_path = None
    wheel_sha = None
    release_url = None
    if from_file is not None:
        source_kind = "local_file"
        local_path = Path(from_file).expanduser().resolve()
        if not local_path.is_file():
            raise UpgradeError(f"Remote push --from-file requires a bundle archive file: {local_path}")
        if local_path.name.lower().endswith(".whl"):
            raise UpgradeUsageError("Remote push upgrade requires a bundle archive (.tar.gz or .zip), not a bare .whl")
        local_checksum = _verify_local_file_checksum(local_path, expected_sha256)
        target_ver = _bundle_version(local_path)
        wheel_path, wheel_sha = _sibling_wheel(local_path, target_ver)
    else:
        source_kind = "github_release"
        release = fetch_release_metadata(repo=repo, version=version, timeout=timeout)
        target_ver = release["version"]
        release_url = release.get("url")

    _, target_tag = normalize_version(target_ver)
    major = parse_semver(target_ver)[0]
    # RPC silently retries missing hmux via cpr. Pin the launcher for 1.x pushes:
    # the staging bootstrap cannot infer a matching Python from a hidden fallback.
    pin_launcher = major >= 1 and spec.remote_command is None and not (check_only or dry_run)
    transport = SshTransport(replace(spec, remote_command="hmux") if pin_launcher else spec)
    launcher_error = (
        f"Cannot verify that the remote launcher and upgrade Python on '{spec.name}' match. "
        "Do not rely on cpr fallback. Verify the installation and upgrade locally on the target node."
    )
    try:
        ping_res = await transport.call("ping", {}, timeout=min(timeout, 30.0))
    except RemoteRpcError as error:
        if pin_launcher:
            raise UpgradeUsageError(f"{launcher_error} hmux ping failed: {error}") from error
        raise
    try:
        remote_ver = normalize_version(str(ping_res.get("version") or ""))[0]
    except UpgradeUsageError:
        remote_ver = None
    remote_os = "windows" if str(ping_res.get("os") or "").lower().startswith("win") or spec.remote_os == "windows" else "posix"
    remote_node_id = str(ping_res.get("node") or spec.name)
    cmp = compare_versions(remote_ver, target_ver) if remote_ver else -1
    report = _breaking_report(
        {"remote": remote_ver}, target_ver, accepted=accept_breaking, preview=check_only or dry_run,
        config_file=config_file, state_dir=state_dir,
        node=spec.name, from_file=from_file, expected_sha256=expected_sha256, repo=repo, mode=mode, target=target,
        python_exe=python_exe, skip_deps=skip_deps, force=force, timeout=timeout,
    )
    if report["breaking"]["required"]:
        tokens = _parse_remote_command_tokens(spec, remote_os)
        if any(PureWindowsPath(token).stem.lower() == "cpr" for token in tokens):
            if not (check_only or dry_run):
                raise UpgradeUsageError(launcher_error)
            report["notes"].append(launcher_error)
        if not (accept_breaking or check_only or dry_run):
            raise UpgradeUsageError(" ".join(report["notes"]))

    plan = {
        "node": spec.name, "remoteNodeId": remote_node_id, "remoteOs": remote_os,
        "source": source_kind, "currentVersion": remote_ver, "targetVersion": target_ver, "tag": target_tag,
        **report,
    }
    if check_only:
        status = "update_available" if cmp < 0 else ("up_to_date" if cmp == 0 else "ahead")
        return {"status": status, **plan, "latestVersion": target_ver, "releaseUrl": release_url}
    if cmp == 0 and not force:
        return {
            "status": "up_to_date", **plan,
            "message": f"Remote node '{spec.name}' is already running harness-mux {remote_ver}; pass --force to reinstall",
        }
    if cmp > 0 and not force:
        raise UpgradeUsageError(
            f"Refusing to downgrade remote node '{spec.name}' from {remote_ver} to {target_ver}; pass --force to downgrade"
        )
    if dry_run:
        return {"status": "dry_run", **plan, "mode": mode, "target": target, "skipDeps": bool(skip_deps)}

    with tempfile.TemporaryDirectory(prefix="hmux-push-upgrade-") as tmp:
        tmp_dir = Path(tmp)
        if from_file is not None:
            bundle_sha = local_checksum["sha256"]
            bundle_path = _stage_artifact(local_path, tmp_dir, bundle_sha, target_ver)
            extracted = safe_extract_archive(bundle_path, tmp_dir / "inspect")
            if compare_versions(_read_pyproject_identity(extracted)[1], target_ver) != 0:
                raise UpgradeError("Bundle version mismatch after extraction")
            if not (extracted / "src" / "harness_mux" / "upgrade.py").is_file():
                raise UpgradeError(
                    f"Remote push upgrade requires a harness-mux >= 0.8.1 bundle (got {target_ver}); "
                    "to install an older bundle on a remote node, run scripts/install.py on that node."
                )
            if wheel_path is not None:
                assert wheel_sha is not None
                wheel_path = _stage_artifact(wheel_path, tmp_dir, wheel_sha, target_ver)
        else:
            selected = _select_release_assets(release, need_bundle=True, need_wheel=False)
            # Also grab wheel if published so remote venv/wheel installations stay in sync.
            try:
                w_sel = _select_release_assets(release, need_bundle=False, need_wheel=True)
                selected["wheel"] = w_sel["wheel"]
            except UpgradeError:
                pass
            sums_text = download_bytes(selected["checksums"]["url"], timeout=timeout).decode("utf-8", errors="replace")
            sums = parse_sha256sums(sums_text)

            b_asset = selected["bundle"]
            b_exp = sums.get(b_asset["name"])
            if not b_exp:
                raise UpgradeError(f"SHA256SUMS.txt missing entry for '{b_asset['name']}'")
            bundle_path = tmp_dir / b_asset["name"]
            bundle_sha = download_and_verify(b_asset["url"], b_exp, bundle_path, timeout=timeout)
            local_checksum = {"verified": True, "source": "github_sha256sums", "sha256": bundle_sha}
            extracted = safe_extract_archive(bundle_path, tmp_dir / "verify_bundle")
            _, pkg_ver = _read_pyproject_identity(extracted)
            if compare_versions(pkg_ver, target_ver) != 0:
                raise UpgradeError(
                    f"Bundle version mismatch: release tag is {target_ver}, bundle pyproject.toml has {pkg_ver}"
                )
            if not (extracted / "src" / "harness_mux" / "upgrade.py").is_file():
                raise UpgradeError(
                    f"Remote push upgrade requires a harness-mux >= 0.8.1 bundle (got {pkg_ver}); "
                    "to install an older bundle on a remote node, run scripts/install.py on that node."
                )

            if "wheel" in selected:
                w_asset = selected["wheel"]
                w_exp = sums.get(w_asset["name"])
                if not w_exp:
                    raise UpgradeError(f"SHA256SUMS.txt missing entry for '{w_asset['name']}'")
                wheel_path = tmp_dir / w_asset["name"]
                wheel_sha = download_and_verify(w_asset["url"], w_exp, wheel_path, timeout=timeout)
                _, whl_ver = _read_wheel_identity(wheel_path)
                if compare_versions(whl_ver, target_ver) != 0:
                    raise UpgradeError(
                        f"Wheel version mismatch: release tag is {target_ver}, wheel metadata has {whl_ver}"
                    )

        assert bundle_path is not None and bundle_sha is not None
        remote_cmd, extra_shims = _infer_remote_python_command(spec, remote_os)
        home_overrides: dict[str, str] = {}
        if getattr(spec, "codex_home", None):
            home_overrides["codex"] = str(spec.codex_home)
        wire_payload: dict[str, Any] = {
            "bundle": {
                "name": bundle_path.name,
                "sha256": bundle_sha,
                "b64": base64.b64encode(bundle_path.read_bytes()).decode("ascii"),
            },
            "mode": mode,
            "target": target,
            "python": python_exe,
            "skipDeps": bool(skip_deps),
            "force": bool(force),
            "dryRun": False,
            "homeOverrides": home_overrides,
            "extraShimPaths": extra_shims,
            # An explicit Python command starts the bootstrap directly, without a launcher shim.
            "explicitPython": bool(spec.remote_command and not extra_shims),
        }
        if major >= 1 and accept_breaking:
            wire_payload["acceptBreaking"] = True
        if wheel_path is not None and wheel_sha is not None:
            wire_payload["wheel"] = {
                "name": wheel_path.name,
                "sha256": wheel_sha,
                "b64": base64.b64encode(wheel_path.read_bytes()).decode("ascii"),
            }

        ssh_argv = build_ssh_argv(spec)
        # Replace trailing remote RPC command with our safe Python staging bootstrap.
        ssh_argv[-1] = remote_cmd
        wire_bytes = json.dumps(wire_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")

        try:
            proc = subprocess.run(
                ssh_argv,
                input=wire_bytes,
                capture_output=True,
                timeout=max(timeout, 120.0),
            )
        except subprocess.TimeoutExpired as error:
            raise UpgradeError(
                f"Remote push upgrade timed out on node '{spec.name}'; remote installation outcome is unknown — "
                f"run `hmux --node {spec.name} doctor` to inspect remote version"
            ) from error
        stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        parsed = None
        for line in reversed(stdout_text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    parsed = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if proc.returncode != 0 or not isinstance(parsed, dict) or not parsed.get("ok"):
            err = (parsed or {}).get("error") if isinstance(parsed, dict) else None
            detail = err or stderr_text[-500:] or stdout_text[-500:] or f"exit code {proc.returncode}"
            raise UpgradeError(f"Remote push upgrade failed on node '{spec.name}': {detail}")

        remote_result = parsed.get("result") or {}
        reported_new = remote_result.get("newVersion") or remote_result.get("targetVersion")
        if reported_new and compare_versions(str(reported_new), target_ver) != 0:
            raise UpgradeError(
                f"Remote node '{spec.name}' reported unexpected version '{reported_new}' (expected {target_ver})"
            )
        notes: list[str] = []
        if source_kind == "local_file" and not local_checksum.get("verified"):
            notes.append(
                "Local archive was pushed without external SHA-256 verification (SSH transfer integrity was verified); "
                "pass --sha256 or place SHA256SUMS.txt alongside the archive to verify."
            )
        return {
            "status": remote_result.get("status") or "upgraded",
            "node": spec.name,
            "remoteNodeId": remote_node_id,
            "remoteOs": remote_os,
            "previousVersion": remote_ver,
            "newVersion": target_ver,
            "tag": target_tag,
            "checksum": local_checksum,
            "transferSha256": {"bundle": bundle_sha, "wheel": wheel_sha},
            "bundleSha256": bundle_sha,
            "wheelSha256": wheel_sha,
            "remote": remote_result,
            "notes": notes,
        }


def format_upgrade_text(data: dict[str, Any]) -> str:
    status = data.get("status", "unknown")
    node = data.get("node")
    prefix = f"[{node}] " if node else ""
    lines: list[str] = []
    if status == "update_available":
        lines.append(
            f"{prefix}Update available: {data.get('currentVersion')} -> {data.get('targetVersion')} ({data.get('tag')})"
        )
        if data.get("releaseUrl"):
            lines.append(f"Release: {data['releaseUrl']}")
    elif status == "up_to_date":
        lines.append(f"{prefix}Up to date: harness-mux {data.get('currentVersion')}")
    elif status == "dry_run":
        lines.append(
            f"{prefix}Dry run: {data.get('currentVersion')} -> {data.get('targetVersion')} "
            f"(mode={data.get('mode')}, source={data.get('source')})"
        )
        if data.get("targets"):
            lines.append(f"  tool-sources targets: {', '.join(data['targets'])}")
        if data.get("wheelPython"):
            lines.append(f"  wheel python: {data['wheelPython']}")
    elif status == "upgraded":
        lines.append(
            f"{prefix}Upgraded harness-mux: {data.get('previousVersion')} -> {data.get('newVersion')} ({data.get('tag')})"
        )
        ts = data.get("toolSources") or (data.get("remote") or {}).get("toolSources")
        if isinstance(ts, dict) and ts.get("installed"):
            lines.append(f"  tool-sources updated: {len(ts['installed'])} target(s)")
            for item in ts["installed"]:
                backup = f" (backup: {item['backup']})" if item.get("backup") else ""
                lines.append(f"    - {item['target']}: {item['path']}{backup}")
        whl = data.get("wheel") or (data.get("remote") or {}).get("wheel")
        if isinstance(whl, dict):
            lines.append(
                f"  wheel updated: {whl.get('python')} -> v{whl.get('verifiedVersion')} "
                f"(websockets={whl.get('websocketsVersion')})"
            )
    else:
        lines.append(f"{prefix}Status: {status} ({data.get('currentVersion')} vs {data.get('targetVersion')})")
    for note in data.get("notes") or []:
        lines.append(f"Note: {note}")
    return "\n".join(lines)


def add_upgrade_arguments(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--check", action="store_true", help="Check latest release vs local version (read-only)")
    subparser.add_argument("--version", help="Specific release version or tag (e.g. 0.8.1 or v0.8.1)")
    subparser.add_argument(
        "--from-file",
        help="Offline upgrade from a local bundle (.tar.gz/.zip), wheel (.whl), or extracted source directory",
    )
    subparser.add_argument("--sha256", help="Expected 64-hex SHA-256 checksum for --from-file")
    subparser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub owner/repo (default: {DEFAULT_REPO})")
    subparser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="auto",
        help="Upgrade mode: auto (default), tool-sources, wheel, or both",
    )
    subparser.add_argument(
        "--target",
        choices=VALID_TARGETS,
        default="auto",
        help="tool-sources targets to upgrade (default: auto-detect existing targets)",
    )
    subparser.add_argument("--python", help="Explicit Python interpreter for install.py")
    subparser.add_argument("--skip-deps", action="store_true", help="Skip pip dependency installation (offline/tests)")
    subparser.add_argument("--force", action="store_true", help="Allow reinstalling same version or downgrading")
    subparser.add_argument("--accept-breaking", action="store_true", help="Confirm a major version upgrade")
    subparser.add_argument("--dry-run", action="store_true", help="Preview upgrade plan without modifying files")
    subparser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Network/SSH timeout in seconds")
    subparser.add_argument("--format", choices=("json", "text"), default="json")


def build_standalone_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hmux upgrade",
        description="Explicitly check or upgrade harness-mux with mandatory SHA-256 verification",
    )
    add_upgrade_arguments(p)
    return p


def main(
    argv: list[str] | None = None,
    *,
    home_override: str | None = None,
    config_file: str | None = None,
    state_dir: str | None = None,
    explicit_local_node: bool = False,
) -> int:
    args = build_standalone_parser().parse_args(argv)
    home_overrides = {"codex": Path(home_override)} if home_override else None
    try:
        result = run_local_upgrade(
            config_file=config_file,
            state_dir=state_dir,
            explicit_local_node=explicit_local_node,
            check_only=args.check,
            version=args.version,
            from_file=args.from_file,
            expected_sha256=args.sha256,
            repo=args.repo,
            mode=args.mode,
            target=args.target,
            python_exe=args.python,
            skip_deps=args.skip_deps,
            force=args.force,
            accept_breaking=args.accept_breaking,
            dry_run=args.dry_run,
            timeout=args.timeout,
            home_overrides=home_overrides,
        )
        if args.format == "text":
            print(format_upgrade_text(result), flush=True)
        else:
            print(json.dumps(result, ensure_ascii=True, indent=2), flush=True)
        return 0
    except UpgradeUsageError as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 2
    except (UpgradeError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error), "errorType": type(error).__name__}, ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
