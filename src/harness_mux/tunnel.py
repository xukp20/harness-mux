"""On-demand OpenSSH loopback-only reverse tunnel manager, adaptive setup, and bridge ephemeral registry."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import ctypes
from datetime import datetime, timezone
import glob
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from typing import Any
import uuid

import base64
import inspect
import psutil

from .config import (
    ConfigUsageError,
    default_local_node_id,
    validate_identifier,
    validate_node_name,
    validate_ssh_target,
    validate_tunnel_ssh_options,
)
from .state import FileLock, atomic_json, atomic_replace, build_hmux_subprocess_argv, private_dir, read_json

TUNNEL_SCHEMA_VERSION = 1
MIN_REMOTE_PORT = 1024
MAX_PORT = 65535
AUTO_PORT_BASE = 22100
AUTO_PORT_SPAN = 900  # 22100..22999
MAX_LOG_BYTES = 1_048_576

_PERMANENT_SSH_ERRORS = (
    "remote port forwarding failed",
    "permission denied",
    "host key verification failed",
    "administratively prohibited",
    "could not resolve hostname",
)


class TunnelUsageError(ConfigUsageError):
    """Invalid tunnel CLI usage, consent gate violation, or policy block (maps to exit 2)."""

    def __init__(
        self,
        message: str,
        *,
        remediation: str | None = None,
        override_flag: str | None = None,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        parts = [message]
        if remediation:
            parts.append(f"Remediation: {remediation}")
        if override_flag:
            parts.append(f"Override: pass {override_flag} to explicitly proceed.")
        super().__init__(" ".join(parts))
        self.base_message = message
        self.remediation = remediation
        self.override_flag = override_flag
        self.error_code = error_code or "tunnel_usage_error"
        self.details = details or {}


def validate_port(port: int, *, label: str = "port", allow_privileged: bool = False) -> int:
    try:
        num = int(port)
    except (TypeError, ValueError) as exc:
        raise TunnelUsageError(f"Invalid {label}: expected an integer port") from exc
    low = 1 if allow_privileged else MIN_REMOTE_PORT
    if not (low <= num <= MAX_PORT):
        raise TunnelUsageError(
            f"Invalid {label} {num}: must be between {low} and {MAX_PORT}",
            remediation=f"Choose a port in {low}..{MAX_PORT} (for example, 22201).",
        )
    return num


def deterministic_candidate_port(seed: str) -> int:
    """Return a deterministic candidate port in 22100..22999 (used as proposal during setup)."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    offset = int.from_bytes(digest[:4], "big") % AUTO_PORT_SPAN
    return AUTO_PORT_BASE + offset


def resolve_ssh_binary() -> str:
    """Prefer Windows System32 OpenSSH over Git/MSYS ssh.exe to ensure consistent config/ACL semantics."""
    if os.name == "nt":
        sys_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        sys32_ssh = sys_root / "System32" / "OpenSSH" / "ssh.exe"
        if sys32_ssh.is_file():
            return str(sys32_ssh)
    return shutil.which("ssh") or "ssh"


def resolve_ssh_keygen_binary() -> str:
    if os.name == "nt":
        sys_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        cand = sys_root / "System32" / "OpenSSH" / "ssh-keygen.exe"
        if cand.is_file():
            return str(cand)
    return shutil.which("ssh-keygen") or "ssh-keygen"


def resolve_ssh_keyscan_binary() -> str:
    if os.name == "nt":
        sys_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        cand = sys_root / "System32" / "OpenSSH" / "ssh-keyscan.exe"
        if cand.is_file():
            return str(cand)
    return shutil.which("ssh-keyscan") or "ssh-keyscan"


def tunnels_dir_path(state_dir: Path) -> Path:
    """Pure path computation for `<stateDir>/tunnels` without creating directories."""
    return state_dir / "tunnels"


def tunnels_dir(state_dir: Path) -> Path:
    return private_dir(tunnels_dir_path(state_dir))


def active_tunnels_dir_path(state_dir: Path) -> Path:
    """Pure path computation for `<stateDir>/tunnels/active` without creating directories."""
    return tunnels_dir_path(state_dir) / "active"


def active_tunnels_dir(state_dir: Path) -> Path:
    return private_dir(active_tunnels_dir_path(state_dir))


_RESERVED_LEGACY_TUNNEL_STEMS = frozenset({"profiles", "registered-nodes"})


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    return os.name == "nt" and os.path.lexists(path) and bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _snapshot_file(path: Path) -> dict[str, Any]:
    exists = os.path.lexists(path)
    resolved = None
    if exists:
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
    mode = None
    if exists and os.name != "nt":
        with suppress(OSError):
            mode = oct(path.stat().st_mode & 0o777)
    return {
        "path": str(path),
        "exists": exists,
        "isLink": _is_link(path) if exists else False,
        "resolvedPath": resolved,
        "sha256": _file_sha256(path) if exists and path.is_file() else None,
        "mode": mode,
    }


def _windows_is_elevated() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _windows_in_administrators_group() -> bool:
    if os.name != "nt":
        return False
    if _windows_is_elevated():
        return True
    try:
        proc = subprocess.run(
            ["whoami", "/groups"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        return "S-1-5-32-544" in (proc.stdout or "")
    except Exception:
        return False


def _windows_sshd_uses_admin_authorized_keys(sshd_config_path: Path | None = None) -> bool:
    if sshd_config_path is None:
        prog_data = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
        sshd_config_path = prog_data / "ssh" / "sshd_config"
    try:
        text = sshd_config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True  # Windows OpenSSH default enables Match Group administrators.
    in_admin_match = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("match "):
            in_admin_match = "group" in low and "administrators" in low
            continue
        if in_admin_match and low.startswith("authorizedkeysfile") and "administrators_authorized_keys" in low:
            return True
    return False


def check_local_port_listening(port: int, host: str = "127.0.0.1", timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def detect_local_sshd(local_port: int = 22) -> dict[str, Any]:
    """Read-only probe of local OS sshd availability, authorized_keys destination, and hardening hints."""
    listening = check_local_port_listening(local_port)
    platform_name = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
    user = getpass.getuser()
    prog_data = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
    info: dict[str, Any] = {
        "os": platform_name,
        "user": user,
        "localPort": local_port,
        "listening": listening,
        "sshBinary": resolve_ssh_binary(),
        "authorizedKeysPath": str(Path.home() / ".ssh" / "authorized_keys"),
        "requiresElevation": False,
        "elevated": _windows_is_elevated(),
        "hints": [],
    }
    if platform_name == "windows":
        in_admin = _windows_in_administrators_group()
        admin_match = _windows_sshd_uses_admin_authorized_keys()
        info["inAdministratorsGroup"] = in_admin
        info["sshdAdminMatch"] = admin_match
        if in_admin and admin_match:
            admin_keys = prog_data / "ssh" / "administrators_authorized_keys"
            info["authorizedKeysPath"] = str(admin_keys)
            info["sharedAdminAuthorizedKeys"] = True
            info["requiresElevation"] = not info["elevated"]
            info["hints"].append(
                "Windows user is in BUILTIN\\Administrators with Match Group administrators enabled; "
                "OpenSSH reads ProgramData\\ssh\\administrators_authorized_keys instead of ~/.ssh/authorized_keys."
            )
        if not listening:
            info["hints"].append(
                "Windows sshd is not listening on 127.0.0.1:"
                f"{local_port}. Install/start OpenSSH Server in an elevated PowerShell "
                "(Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0; Start-Service sshd), "
                "or if unavailable on Windows Home, use WSL sshd or one-way SSH mode without M1."
            )
    elif platform_name == "macos":
        if not listening:
            info["hints"].append(
                f"macOS Remote Login (sshd) is not listening on 127.0.0.1:{local_port}. "
                "Enable System Settings -> General -> Sharing -> Remote Login, or run: "
                "sudo launchctl load -w /System/Library/LaunchDaemons/ssh.plist"
            )
    else:
        if not listening:
            info["hints"].append(
                f"Local sshd is not listening on 127.0.0.1:{local_port}. "
                "Check `systemctl status ssh` / `systemctl status sshd`."
            )
        info["hints"].append(
            "Recommended local sshd hardening: ListenAddress 127.0.0.1, AuthenticationMethods publickey, "
            "AllowTcpForwarding no (inbound client does not need forwarding)."
        )
    return info


# ---------------------------------------------------------------------------
# OpenSSH config scanning & Include conflict detection
# ---------------------------------------------------------------------------

def _unquote_ssh_token(token: str) -> str:
    t = token.strip()
    if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
        return t[1:-1]
    return t


def _format_ssh_path(path: Path | str) -> str:
    text = str(path)
    if any(ch.isspace() for ch in text) or any(ord(ch) > 127 for ch in text):
        return f'"{text}"'
    return text


def scan_ssh_config_conflicts(
    ssh_config_path: Path,
    target_alias: str,
    *,
    managed_include_name: str = "hmux-tunnels.conf",
) -> dict[str, Any]:
    """Statically scan ~/.ssh/config and its Include chain for Host conflicts or complex Match rules.

    Never invokes `ssh -G` on untrusted aliases (avoiding Match exec execution).
    """
    visited: set[Path] = set()
    conflicts: list[dict[str, Any]] = []
    complex_rules: list[dict[str, Any]] = []
    inherited_forwards: list[dict[str, Any]] = []
    has_managed_include = False
    ssh_dir = ssh_config_path.parent

    def _match_host_pattern(pattern: str, alias: str) -> bool:
        p = pattern.strip()
        if not p or p.startswith("!"):
            return False
        if p == alias:
            return True
        if any(ch in p for ch in "*?"):
            regex = "^" + re.escape(p).replace(r"\*", ".*").replace(r"\?", ".") + "$"
            return re.match(regex, alias) is not None
        return False

    def _walk(path: Path, depth: int = 0, parent_active: bool = True) -> None:
        nonlocal has_managed_include
        if depth > 10:
            complex_rules.append({"file": str(path), "reason": "Include depth exceeded 10"})
            return
        try:
            real = path.resolve()
        except OSError:
            real = path
        if real in visited or not path.is_file():
            return
        visited.add(real)
        is_managed = path.name == managed_include_name
        try:
            raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return
        # In OpenSSH ssh_config, directives before the first Host/Match block apply globally.
        active_matches_alias = parent_active
        for lineno, raw_line in enumerate(raw_text.splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # Split key/value supporting both whitespace and '='.
            m = re.match(r"^([A-Za-z0-9_.-]+)(?:\s*=\s*|\s+)(.*)$", stripped)
            if not m:
                continue
            key_low = m.group(1).lower()
            val = m.group(2).strip()
            if key_low == "include":
                try:
                    parts = shlex.split(val, posix=True)
                except ValueError:
                    parts = val.split()
                for pat in parts:
                    pat_clean = _unquote_ssh_token(pat)
                    if Path(pat_clean).name == managed_include_name:
                        has_managed_include = True
                    p_obj = Path(pat_clean).expanduser()
                    if not p_obj.is_absolute():
                        p_obj = ssh_dir / p_obj
                    pattern_str = str(p_obj)
                    if any(ch in pattern_str for ch in "*?["):
                        matches = sorted(Path(x) for x in glob.glob(pattern_str))
                        if not matches and "hmux-tunnels.conf" not in pattern_str:
                            continue
                        for matched in matches:
                            _walk(matched, depth + 1, parent_active=active_matches_alias)
                    else:
                        _walk(p_obj, depth + 1, parent_active=active_matches_alias)
            elif key_low == "match":
                if not is_managed:
                    complex_rules.append({"file": str(path), "line": lineno, "directive": stripped})
                active_matches_alias = False
            elif key_low == "host":
                tokens = val.split()
                has_negation = any(tok.startswith("!") for tok in tokens)
                if has_negation and not is_managed:
                    complex_rules.append({"file": str(path), "line": lineno, "directive": stripped})
                matched_exact = any(tok == target_alias for tok in tokens)
                matched_wild = any(_match_host_pattern(tok, target_alias) for tok in tokens)
                active_matches_alias = matched_exact or (matched_wild and not has_negation)
                if matched_exact and not is_managed:
                    conflicts.append({"file": str(path), "line": lineno, "host": target_alias, "directive": stripped})
            elif key_low in {"localforward", "remoteforward", "dynamicforward"} and active_matches_alias and not is_managed:
                inherited_forwards.append({"file": str(path), "line": lineno, "directive": stripped})

    _walk(ssh_config_path)
    return {
        "configPath": str(ssh_config_path),
        "hasManagedInclude": has_managed_include,
        "conflicts": conflicts,
        "complexRules": complex_rules,
        "inheritedForwards": inherited_forwards,
        "canAutoEdit": not conflicts and not complex_rules,
    }


# ---------------------------------------------------------------------------
# Bridge sshd policy & IPv4/IPv6 loopback listener verification
# ---------------------------------------------------------------------------

def parse_sshd_policy_output(text: str) -> dict[str, Any]:
    """Parse `sshd -T` or sshd_config output for forwarding directives."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        k, v = parts[0].lower(), parts[1].strip().lower()
        if k in {"gatewayports", "allowtcpforwarding", "permitlisten", "permitopen"} and k not in values:
            values[k] = v
    gw = values.get("gatewayports")
    atf = values.get("allowtcpforwarding")
    if gw == "yes":
        verdict = "confirmed_unsafe"
    elif atf in {"no", "local"}:
        verdict = "forwarding_disabled"
    elif gw in {"no", "clientspecified"}:
        verdict = "confirmed_safe"
    else:
        verdict = "unverifiable"
    return {"verdict": verdict, "directives": values}


def _is_loopback_addr(addr: str) -> bool:
    cleaned = addr.strip().strip("[]").lower()
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    return cleaned in {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


def parse_linux_ss_listeners(text: str, port: int) -> list[dict[str, Any]]:
    """Parse `ss -ltn` output for listeners on `port`."""
    listeners: list[dict[str, Any]] = []
    suffix = f":{port}"
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() not in {"LISTEN", "UNCONN"}:
            continue
        local_ep = parts[3]
        if not local_ep.endswith(suffix):
            continue
        addr = local_ep[: -len(suffix)]
        listeners.append({"address": addr, "port": port, "loopback": _is_loopback_addr(addr), "source": "ss"})
    return listeners


def parse_linux_netstat_listeners(text: str, port: int) -> list[dict[str, Any]]:
    """Parse `netstat -ltn` output for listeners on `port`."""
    listeners: list[dict[str, Any]] = []
    suffix = f":{port}"
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].lower().startswith("tcp"):
            continue
        if parts[5].upper() != "LISTEN":
            continue
        local_ep = parts[3]
        if not local_ep.endswith(suffix):
            continue
        addr = local_ep[: -len(suffix)]
        listeners.append({"address": addr, "port": port, "loopback": _is_loopback_addr(addr), "source": "netstat"})
    return listeners


def parse_proc_net_tcp(text: str, port: int, *, ipv6: bool = False) -> list[dict[str, Any]]:
    """Parse Linux `/proc/net/tcp` or `/proc/net/tcp6` for LISTEN (state 0A) entries on `port`."""
    listeners: list[dict[str, Any]] = []
    target_hex_port = f"{port:04X}"
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        local_hex, state = parts[1], parts[3].upper()
        if state != "0A" or ":" not in local_hex:
            continue
        ip_hex, port_hex = local_hex.split(":", 1)
        if port_hex.upper() != target_hex_port:
            continue
        ip_hex = ip_hex.upper()
        if not ipv6:
            # Little-endian 32-bit hex IPv4 on x86/arm64 Linux: 127.0.0.1 -> 0100007F (big-endian 7F000001).
            try:
                raw = bytes.fromhex(ip_hex)
                if len(raw) == 4:
                    addr = ".".join(str(b) for b in reversed(raw))
                else:
                    addr = ip_hex
            except ValueError:
                addr = ip_hex
        else:
            # /proc/net/tcp6: four 32-bit little-endian words.
            # ::1 is 00000000000000000000000001000000; ::ffff:127.0.0.1 is 0000000000000000FFFF00000100007F; :: is all 0.
            if ip_hex == "00000000000000000000000001000000":
                addr = "::1"
            elif ip_hex == "0000000000000000FFFF00000100007F":
                addr = "::ffff:127.0.0.1"
            elif ip_hex == "00000000000000000000000000000000":
                addr = "::"
            else:
                addr = ip_hex
        listeners.append({
            "address": addr,
            "port": port,
            "loopback": _is_loopback_addr(addr),
            "source": "/proc/net/tcp6" if ipv6 else "/proc/net/tcp",
        })
    return listeners


def parse_macos_lsof_listeners(text: str, port: int) -> list[dict[str, Any]]:
    listeners: list[dict[str, Any]] = []
    suffix = f":{port}"
    for line in text.splitlines():
        if "(LISTEN)" not in line:
            continue
        m = re.search(r"TCP\s+(\S+)\s+\(LISTEN\)", line)
        if not m:
            continue
        ep = m.group(1)
        if not ep.endswith(suffix):
            continue
        addr = ep[: -len(suffix)]
        listeners.append({"address": addr, "port": port, "loopback": _is_loopback_addr(addr), "source": "lsof"})
    return listeners


def parse_macos_netstat_listeners(text: str, port: int) -> list[dict[str, Any]]:
    listeners: list[dict[str, Any]] = []
    suffix = f".{port}"
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].lower().startswith("tcp"):
            continue
        if "LISTEN" not in parts:
            continue
        ep = parts[3]
        if not ep.endswith(suffix):
            continue
        addr = ep[: -len(suffix)]
        listeners.append({"address": addr, "port": port, "loopback": _is_loopback_addr(addr), "source": "netstat-macos"})
    return listeners


def parse_windows_powershell_tcp_listeners(text: str, port: int) -> list[dict[str, Any]]:
    """Parse JSON output of `Get-NetTCPConnection -LocalPort <port> -State Listen | Select-Object LocalAddress,LocalPort | ConvertTo-Json`."""
    cleaned = text.strip()
    if not cleaned:
        return []
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return []
    rows = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    listeners: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        addr = str(row.get("LocalAddress") or "").strip()
        try:
            rport = int(row.get("LocalPort") or 0)
        except (TypeError, ValueError):
            continue
        if addr and rport == int(port):
            listeners.append({
                "address": addr,
                "port": port,
                "loopback": _is_loopback_addr(addr),
                "source": "Get-NetTCPConnection",
            })
    return listeners


def parse_windows_netstat_listeners(text: str, port: int) -> list[dict[str, Any]]:
    """Locale-tolerant parser for `netstat -ano` TCP listeners on `port`."""
    listeners: list[dict[str, Any]] = []
    suffix = f":{port}"
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() != "TCP":
            continue
        ep = parts[1]
        if not ep.endswith(suffix):
            continue
        remote_ep = parts[2]
        state_tok = parts[3].upper()
        # Accept English LISTENING as well as localized Windows states when remote endpoint is unbound (:0).
        is_listen = state_tok == "LISTENING" or (
            remote_ep in {"0.0.0.0:0", "[::]:0", "*:0"} and not state_tok.isdigit()
        )
        if not is_listen:
            continue
        addr = ep[: -len(suffix)]
        listeners.append({"address": addr, "port": port, "loopback": _is_loopback_addr(addr), "source": "netstat-win"})
    return listeners


def _run_bridge_probe(
    bridge: str,
    remote_script: str,
    *,
    ssh_options: list[str] | None = None,
    isolated_config_path: Path | None = None,
    remote_cmd: list[str] | None = None,
    timeout: float = 12.0,
) -> tuple[int, str, str]:
    argv = [resolve_ssh_binary()]
    if isolated_config_path is not None:
        argv.extend([
            "-F", str(isolated_config_path),
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(min(max(timeout, 1.0), 15.0))}",
            "-o", "ControlMaster=no",
            "-o", "ControlPath=none",
        ])
    else:
        argv.extend([
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(min(max(timeout, 1.0), 15.0))}",
            "-o", "ControlMaster=no",
            "-o", "ControlPath=none",
        ])
        for opt in ssh_options or []:
            argv.extend(["-o", opt])
    cmd = list(remote_cmd) if remote_cmd is not None else ["sh", "-s"]
    argv.extend(["--", bridge, *cmd])
    proc = subprocess.run(
        argv,
        input=remote_script.replace("\r\n", "\n").encode("utf-8") if remote_script else b"",
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def probe_bridge_sshd_policy(
    bridge: str,
    *,
    ssh_options: list[str] | None = None,
    isolated_config_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only bridge sshd policy probe. Graceful on non-root and Windows bridges (returns verdict='unverifiable')."""
    script = (
        "echo __OS__=$(uname -s 2>/dev/null || echo unknown)\n"
        "if command -v sshd >/dev/null 2>&1; then\n"
        "  sshd -T 2>/dev/null | grep -iE '^(gatewayports|allowtcpforwarding|permitlisten|permitopen) ' || true\n"
        "fi\n"
        "if [ -r /etc/ssh/sshd_config ]; then\n"
        "  echo __CFG__\n"
        "  grep -iE '^[[:space:]]*(gatewayports|allowtcpforwarding|permitlisten|permitopen)[[:space:]]' /etc/ssh/sshd_config 2>/dev/null || true\n"
        "fi\n"
    )
    try:
        rc, out, err = _run_bridge_probe(
            bridge,
            script,
            ssh_options=ssh_options,
            isolated_config_path=isolated_config_path,
        )
    except Exception as exc:
        return {"ok": False, "verdict": "unverifiable", "error": str(exc), "bridgeOs": "unknown", "directives": {}}
    if rc != 0:
        return {"ok": False, "verdict": "unverifiable", "error": err.strip() or f"ssh rc={rc}", "bridgeOs": "unknown", "directives": {}}
    bridge_os = "unknown"
    for line in out.splitlines():
        if line.startswith("__OS__="):
            raw_os = line.split("=", 1)[1].strip().lower()
            bridge_os = "macos" if "darwin" in raw_os else ("linux" if "linux" in raw_os else raw_os)
            break
    parsed = parse_sshd_policy_output(out)
    return {"ok": True, "bridgeOs": bridge_os, **parsed}


def verify_bridge_loopback_listeners(
    bridge: str,
    remote_port: int,
    *,
    ssh_options: list[str] | None = None,
    isolated_config_path: Path | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Verify post-bind listening sockets on bridge across IPv4 and IPv6 with Linux/macOS/Windows multi-tool fallback."""
    port = validate_port(remote_port, label="remotePort")
    probe_timeout = max(1.0, float(timeout))
    probe_deadline = time.monotonic() + probe_timeout
    script = f"""
OS=$(uname -s 2>/dev/null || echo unknown)
echo "__OS__=$OS"
if [ "$OS" = "Darwin" ]; then
  echo "__LSOF__"
  lsof -nP -iTCP:{port} -sTCP:LISTEN 2>/dev/null || true
  echo "__NETSTAT_MAC__"
  netstat -anv -p tcp 2>/dev/null | grep -E "\\.{port}[[:space:]].*LISTEN" || true
else
  echo "__SS__"
  if command -v ss >/dev/null 2>&1; then ss -ltn 2>/dev/null || true; fi
  echo "__NETSTAT__"
  if command -v netstat >/dev/null 2>&1; then netstat -ltn 2>/dev/null || true; fi
  echo "__PROC_TCP__"
  cat /proc/net/tcp 2>/dev/null || true
  echo "__PROC_TCP6__"
  cat /proc/net/tcp6 2>/dev/null || true
fi
"""
    try:
        rc, out, err = _run_bridge_probe(
            bridge,
            script,
            ssh_options=ssh_options,
            isolated_config_path=isolated_config_path,
            timeout=max(1.0, probe_deadline - time.monotonic()),
        )
    except Exception as exc:
        return {"ok": False, "verified": False, "listeners": [], "nonLoopback": [], "error": str(exc)}

    # Fallback for Windows OpenSSH bridges: prefer locale-independent PowerShell Get-NetTCPConnection
    # via -EncodedCommand (avoids cmd.exe pipe/quoting breakage on default Windows OpenSSH shell),
    # then fall back to netstat -ano within the shared deadline.
    if rc != 0 or "__OS__=" not in out:
        ps_script = (
            f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
            "| Select-Object LocalAddress,LocalPort | ConvertTo-Json -Compress"
        )
        ps_encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        ps_cmd = [
            "powershell",
            "-NoProfile",
            "-EncodedCommand",
            ps_encoded,
        ]
        listeners: list[dict[str, Any]] = []
        ps_ok = False
        rem_ps = probe_deadline - time.monotonic()
        if rem_ps > 0.2:
            with suppress(Exception):
                p_rc, p_out, _ = _run_bridge_probe(
                    bridge,
                    "",
                    ssh_options=ssh_options,
                    isolated_config_path=isolated_config_path,
                    remote_cmd=ps_cmd,
                    timeout=max(1.0, rem_ps),
                )
                if p_rc == 0:
                    ps_ok = True
                    listeners = parse_windows_powershell_tcp_listeners(p_out, port)
        if not listeners:
            rem_ns = probe_deadline - time.monotonic()
            if rem_ns <= 0.1 and not ps_ok:
                return {
                    "ok": False,
                    "verified": False,
                    "listeners": [],
                    "nonLoopback": [],
                    "error": f"Bridge listener probe timed out after {probe_timeout:.1f}s",
                }
            if rem_ns > 0.1:
                try:
                    w_rc, w_out, w_err = _run_bridge_probe(
                        bridge,
                        "",
                        ssh_options=ssh_options,
                        isolated_config_path=isolated_config_path,
                        remote_cmd=["netstat", "-ano"],
                        timeout=max(1.0, rem_ns),
                    )
                except Exception as exc:
                    if ps_ok:
                        return {"ok": True, "bridgeOs": "windows", "verified": False, "listeners": [], "nonLoopback": []}
                    return {
                        "ok": False,
                        "verified": False,
                        "listeners": [],
                        "nonLoopback": [],
                        "error": f"POSIX probe failed ({err.strip() or f'rc={rc}'}); Windows fallback failed ({exc})",
                    }
                if w_rc != 0 and not ps_ok:
                    return {
                        "ok": False,
                        "verified": False,
                        "listeners": [],
                        "nonLoopback": [],
                        "error": w_err.strip() or err.strip() or f"ssh rc={rc}",
                    }
                if w_rc == 0:
                    listeners = parse_windows_netstat_listeners(w_out, port)
        non_loopback = [item for item in listeners if not item.get("loopback")]
        return {
            "ok": True,
            "bridgeOs": "windows",
            "verified": bool(listeners) and not non_loopback,
            "listeners": listeners,
            "nonLoopback": non_loopback,
        }

    sections: dict[str, list[str]] = {}
    current = "_head"
    bridge_os = "linux"
    for line in out.splitlines():
        if line.startswith("__OS__="):
            raw_os = line.split("=", 1)[1].strip().lower()
            bridge_os = "macos" if "darwin" in raw_os else "linux"
            continue
        if line.startswith("__") and line.endswith("__"):
            current = line
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)

    listeners = []
    if bridge_os == "macos":
        # Merge lsof + netstat so both IPv4 and IPv6 bindings are always visible.
        listeners = parse_macos_lsof_listeners("\n".join(sections.get("__LSOF__", [])), port)
        seen_mac = {(x["address"], x["port"]) for x in listeners}
        for item in parse_macos_netstat_listeners("\n".join(sections.get("__NETSTAT_MAC__", [])), port):
            if (item["address"], item["port"]) not in seen_mac:
                seen_mac.add((item["address"], item["port"]))
                listeners.append(item)
    else:
        listeners = parse_linux_ss_listeners("\n".join(sections.get("__SS__", [])), port)
        if not listeners:
            listeners = parse_linux_netstat_listeners("\n".join(sections.get("__NETSTAT__", [])), port)
        if not listeners:
            listeners = (
                parse_proc_net_tcp("\n".join(sections.get("__PROC_TCP__", [])), port, ipv6=False)
                + parse_proc_net_tcp("\n".join(sections.get("__PROC_TCP6__", [])), port, ipv6=True)
            )
        else:
            # Also fold in /proc/net/tcp6 if available so IPv6 wildcard binds never hide behind IPv4 output.
            tcp6 = parse_proc_net_tcp("\n".join(sections.get("__PROC_TCP6__", [])), port, ipv6=True)
            seen = {(x["address"], x["port"]) for x in listeners}
            for item in tcp6:
                if (item["address"], item["port"]) not in seen:
                    listeners.append(item)

    non_loopback = [item for item in listeners if not item.get("loopback")]
    return {
        "ok": True,
        "bridgeOs": bridge_os,
        "verified": bool(listeners) and not non_loopback,
        "listeners": listeners,
        "nonLoopback": non_loopback,
    }


# ---------------------------------------------------------------------------
# authorized_keys safe dedup + conflict detection
# ---------------------------------------------------------------------------

def _parse_authorized_key_line(line: str) -> tuple[str, str, str] | None:
    """Return (options_prefix, key_type_and_blob, comment) or None for blank/comment lines."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    m = re.search(r"\b(ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-[^\s]+)\s+([A-Za-z0-9+/=]+)(?:\s+(.*))?$", stripped)
    if not m:
        return None
    prefix = stripped[: m.start()].strip()
    key_blob = f"{m.group(1)} {m.group(2)}"
    comment = (m.group(3) or "").strip()
    return prefix, key_blob, comment


def plan_authorized_keys_append(
    existing_text: str,
    pubkey_line: str,
    *,
    options_prefix: str = 'restrict,pty,from="127.0.0.1,::1,::ffff:127.0.0.1"',
) -> dict[str, Any]:
    """Deduplicate by key blob; detect option conflicts instead of silently rewriting."""
    parsed_new = _parse_authorized_key_line(pubkey_line)
    if parsed_new is None:
        raise TunnelUsageError("Invalid SSH public key line; expected '<type> <base64> [comment]'")
    _, new_blob, new_comment = parsed_new
    desired_line = f"{options_prefix} {new_blob}" + (f" {new_comment}" if new_comment else "")

    for lineno, line in enumerate(existing_text.splitlines(), 1):
        parsed = _parse_authorized_key_line(line)
        if parsed is None:
            continue
        old_prefix, old_blob, _ = parsed
        if old_blob == new_blob:
            if old_prefix == options_prefix:
                return {"action": "unchanged", "line": desired_line, "matchedLine": lineno}
            return {
                "action": "conflict",
                "line": desired_line,
                "matchedLine": lineno,
                "existingOptions": old_prefix,
                "desiredOptions": options_prefix,
            }
    return {"action": "append", "line": desired_line}


def _windows_admin_keys_ps_snippet(target_path: str, entry_line: str) -> str:
    escaped_line = entry_line.replace("'", "''")
    escaped_path = target_path.replace("'", "''")
    return "\n".join([
        "# Run in an elevated (Administrator) PowerShell:",
        f"$p = '{escaped_path}'",
        "New-Item -ItemType Directory -Force -Path (Split-Path $p) | Out-Null",
        f"$line = '{escaped_line}'",
        "if (-not (Test-Path $p) -or -not (Select-String -Path $p -SimpleMatch $line -Quiet)) { Add-Content -Path $p -Value $line -Encoding utf8 }",
        "icacls $p /inheritance:r /grant '*S-1-5-18:(F)' /grant '*S-1-5-32-544:(F)'",
    ])


# ---------------------------------------------------------------------------
# Profiles & Runtime State Store
# ---------------------------------------------------------------------------

def load_profiles(state_dir: Path) -> dict[str, dict[str, Any]]:
    path = tunnels_dir_path(state_dir) / "profiles.json"
    raw = read_json(path)
    if isinstance(raw, dict) and isinstance(raw.get("profiles"), dict):
        return dict(raw["profiles"])
    return {}


def save_profile(state_dir: Path, name: str, profile: dict[str, Any]) -> Path:
    validate_identifier(name, label="tunnel profile name")
    root = tunnels_dir(state_dir)
    path = root / "profiles.json"
    with FileLock(root / "profiles.lock", timeout=15):
        raw = read_json(path)
        profiles = dict(raw.get("profiles") or {}) if isinstance(raw, dict) else {}
        profiles[name] = {**profile, "name": name}
        atomic_json(path, {"schemaVersion": TUNNEL_SCHEMA_VERSION, "profiles": profiles})
    return path


def _tunnel_state_path(state_dir: Path, name: str) -> Path:
    safe_name = validate_identifier(name, label="tunnel name")
    return active_tunnels_dir(state_dir) / f"{safe_name}.json"


def _tunnel_state_path_readonly(state_dir: Path, name: str) -> Path:
    safe_name = validate_identifier(name, label="tunnel name")
    primary = active_tunnels_dir_path(state_dir) / f"{safe_name}.json"
    if primary.is_file():
        return primary
    if safe_name not in _RESERVED_LEGACY_TUNNEL_STEMS and not safe_name.startswith("autostart-"):
        legacy = tunnels_dir_path(state_dir) / f"{safe_name}.json"
        if legacy.is_file():
            return legacy
    return primary


def _tunnel_log_path(state_dir: Path, name: str) -> Path:
    safe_name = validate_identifier(name, label="tunnel name")
    return active_tunnels_dir(state_dir) / f"{safe_name}.log"


def _tunnel_lock_path(state_dir: Path, name: str) -> Path:
    safe_name = validate_identifier(name, label="tunnel name")
    return active_tunnels_dir(state_dir) / f"{safe_name}.lock"


def _tunnel_iso_config_path(state_dir: Path, name: str) -> Path:
    safe_name = validate_identifier(name, label="tunnel name")
    return active_tunnels_dir(state_dir) / f"{safe_name}.ssh_config"


def _process_matches_tunnel(pid: int | None, created: float | None, *, remote_port: int, local_port: int, is_supervisor: bool = False) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if created is not None and abs(proc.create_time() - float(created)) > 2.5:
            return False
        cmdline = " ".join(proc.cmdline()).lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return False
    if is_supervisor:
        return "_tunnel-watch" in cmdline
    forward_spec = f"127.0.0.1:{remote_port}:127.0.0.1:{local_port}".lower()
    return ("ssh" in cmdline) and (forward_spec in cmdline)


def _terminate_pid_tree(pid: int | None, created: float | None, *, remote_port: int, local_port: int, is_supervisor: bool = False) -> bool:
    if not _process_matches_tunnel(pid, created, remote_port=remote_port, local_port=local_port, is_supervisor=is_supervisor):
        return False
    assert pid is not None
    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        proc.terminate()
        for ch in children:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                ch.terminate()
        _, alive = psutil.wait_procs([proc, *children], timeout=5.0)
        for p in alive:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                p.kill()
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _tail_log(path: Path, max_bytes: int = 2048) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _rotate_log_if_large(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            old = path.with_suffix(path.suffix + ".1")
            atomic_replace(path, old)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Adaptive Setup: Plan, PlanHash, Consent Gate, Apply
# ---------------------------------------------------------------------------

def compute_plan_hash(plan_core: dict[str, Any]) -> str:
    """Deterministic SHA-256 over stable canonical plan fields (no live timestamps or ungenerated keys)."""
    canonical = json.dumps(plan_core, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_tunnel_setup_plan(
    *,
    bridge: str,
    name: str | None = None,
    remote_port: int | None = None,
    local_port: int = 22,
    peers: list[str] | None = None,
    ssh_dir: Path | None = None,
    bridge_pubkey: str | None = None,
    local_host_keys: list[str] | None = None,
    probe_bridge: bool = True,
) -> dict[str, Any]:
    """Build a strictly read-only adaptive setup plan with deterministic planHash and snapshot preconditions."""
    bridge_clean = validate_ssh_target(bridge)
    alias = validate_identifier(name or default_local_node_id(), label="tunnel alias")
    lport = validate_port(local_port, label="localPort", allow_privileged=True)
    rport = validate_port(remote_port, label="remotePort") if remote_port is not None else deterministic_candidate_port(f"{bridge_clean}:{alias}")
    ssh_root = (ssh_dir or (Path.home() / ".ssh")).expanduser()
    ssh_config = ssh_root / "config"
    managed_conf = ssh_root / "hmux-tunnels.conf"
    known_hosts = ssh_root / "hmux_known_hosts"

    local_sshd = detect_local_sshd(lport)
    conflict_scan = scan_ssh_config_conflicts(ssh_config, alias)
    bridge_policy = probe_bridge_sshd_policy(bridge_clean) if probe_bridge else {
        "ok": True,
        "verdict": "skipped",
        "bridgeOs": "unknown",
        "directives": {},
    }

    local_user = local_sshd["user"]
    peer_specs: list[tuple[str, int, bool]] = []
    for raw_peer in peers or []:
        raw_text = str(raw_peer).strip()
        if ":" in raw_text:
            p_alias_raw, p_port_raw = raw_text.rsplit(":", 1)
            p_alias = validate_identifier(p_alias_raw, label="peer alias")
            p_port = validate_port(int(p_port_raw), label=f"peer port for {p_alias}")
            peer_specs.append((p_alias, p_port, True))
        else:
            p_alias = validate_identifier(raw_text, label="peer alias")
            p_port = deterministic_candidate_port(f"{bridge_clean}:{p_alias}")
            peer_specs.append((p_alias, p_port, False))
    peer_list = [p_alias for p_alias, _, _ in peer_specs]

    # Build managed ssh config blocks (strict host-key pinning, no TOFU).
    managed_lines: list[str] = [
        f"# Managed by hmux tunnel setup (alias={alias}, bridge={bridge_clean})",
    ]
    for peer, peer_port, explicit_port in peer_specs:
        port_comment = "" if explicit_port else " # deterministic candidate; pass --peer <alias>:<port> to override"
        managed_lines.extend([
            f"Host {peer}",
            "    HostName 127.0.0.1",
            f"    Port {peer_port}{port_comment}",
            f"    ProxyJump {bridge_clean}",
            f"    HostKeyAlias {peer}",
            "    CheckHostIP no",
            "    IdentitiesOnly yes",
            "    UpdateHostKeys no",
            "    StrictHostKeyChecking yes",
            f"    UserKnownHostsFile {_format_ssh_path(known_hosts)}",
            "",
        ])

    # Snippets for both key directions (never mixing Direction 1 and Direction 2!).
    bridge_host_block = "\n".join([
        f"Host {alias}",
        "    HostName 127.0.0.1",
        f"    Port {rport}",
        f"    User {local_user}",
        f"    HostKeyAlias {alias}",
        "    CheckHostIP no",
        "    IdentitiesOnly yes",
        "    UpdateHostKeys no",
        "    StrictHostKeyChecking yes",
        "    IdentityFile ~/.ssh/id_ed25519_hmux_bridge",
        "    UserKnownHostsFile ~/.ssh/hmux_known_hosts",
    ])
    direction1_bridge_auth_snippet = (
        f'# Direction 1 (local -> bridge tunnel key on {bridge_clean}:~/.ssh/authorized_keys):\n'
        f'# MUST allow port forwarding and MUST NOT use bare `restrict` or `from="127.0.0.1"`.\n'
        f'# Optional hardening on OpenSSH >= 7.8: permitlisten="127.0.0.1:{rport}" <LOCAL_PUBLIC_KEY>'
    )
    direction2_options = 'restrict,pty,from="127.0.0.1,::1,::ffff:127.0.0.1"'

    # Preconditions & planned file mutations (stable fields only for planHash).
    preconditions: list[dict[str, Any]] = [
        _snapshot_file(ssh_config),
        _snapshot_file(managed_conf),
        _snapshot_file(Path(local_sshd["authorizedKeysPath"])),
    ]
    local_actions: list[dict[str, Any]] = []
    remote_actions: list[dict[str, Any]] = []
    manual_steps: list[dict[str, Any]] = []
    warnings: list[str] = list(local_sshd.get("hints") or [])

    if bridge_policy.get("verdict") == "confirmed_unsafe":
        warnings.append(
            f"Bridge '{bridge_clean}' has GatewayPorts yes in sshd_config; reverse forwards may bind publicly. "
            "Remediation: set `GatewayPorts no` in bridge /etc/ssh/sshd_config and reload sshd."
        )
    elif bridge_policy.get("verdict") == "forwarding_disabled":
        warnings.append(
            f"Bridge '{bridge_clean}' has AllowTcpForwarding disabled; reverse tunnels will be rejected. "
            "Remediation: set `AllowTcpForwarding yes` (or `remote`) in bridge /etc/ssh/sshd_config."
        )

    if peer_list:
        if conflict_scan["canAutoEdit"]:
            if not conflict_scan["hasManagedInclude"]:
                local_actions.append({
                    "kind": "prepend_include",
                    "host": "local",
                    "path": str(ssh_config),
                    "includeLine": f"Include {_format_ssh_path(managed_conf)}",
                    "backupPolicy": "timestamped_bak",
                })
            local_actions.append({
                "kind": "write_managed_ssh_config",
                "host": "local",
                "path": str(managed_conf),
                "content": "\n".join(managed_lines).rstrip() + "\n",
                "backupPolicy": "timestamped_bak",
            })
        else:
            warnings.append(
                f"Existing ~/.ssh/config has conflicting Host or complex Match/Include rules; "
                f"refusing automatic edit. Merge the printed snippet manually."
            )
            manual_steps.append({
                "kind": "manual_ssh_config_merge",
                "host": "local",
                "path": str(ssh_config),
                "reason": "conflicting_host_or_complex_match",
                "snippet": "\n".join(managed_lines).rstrip(),
            })

    if bridge_pubkey:
        auth_path = Path(local_sshd["authorizedKeysPath"])
        auth_unreadable = False
        try:
            existing_auth = auth_path.read_text(encoding="utf-8", errors="replace") if auth_path.is_file() else ""
        except PermissionError:
            existing_auth = ""
            auth_unreadable = True
        auth_plan = plan_authorized_keys_append(existing_auth, bridge_pubkey, options_prefix=direction2_options)
        if auth_plan["action"] == "conflict":
            warnings.append(
                f"Key blob already exists in {auth_path} (line {auth_plan['matchedLine']}) with different options "
                f"({auth_plan['existingOptions']!r} vs {auth_plan['desiredOptions']!r}); refusing silent overwrite."
            )
            manual_steps.append({
                "kind": "authorized_keys_conflict",
                "host": "local",
                "path": str(auth_path),
                "line": auth_plan["line"],
                "existingOptions": auth_plan["existingOptions"],
            })
        elif auth_plan["action"] == "append":
            if local_sshd.get("requiresElevation") or auth_unreadable:
                manual_steps.append({
                    "kind": "windows_admin_authorized_keys",
                    "host": "local",
                    "path": str(auth_path),
                    "requiresElevation": True,
                    "snippet": _windows_admin_keys_ps_snippet(str(auth_path), auth_plan["line"]),
                })
            else:
                local_actions.append({
                    "kind": "append_authorized_keys",
                    "host": "local",
                    "path": str(auth_path),
                    "line": auth_plan["line"],
                    "sharedAdminAuthorizedKeys": bool(local_sshd.get("sharedAdminAuthorizedKeys")),
                    "backupPolicy": "timestamped_bak",
                })

    remote_actions.append({
        "kind": "bridge_host_block",
        "host": bridge_clean,
        "alias": alias,
        "path": "~/.ssh/hmux-tunnels.conf",
        "content": bridge_host_block + "\n",
        "backupPolicy": "timestamped_bak",
    })
    if local_host_keys:
        pinned_lines = []
        _key_type_re = re.compile(r"^(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-[^\s]+)$")
        _b64_re = re.compile(r"^[A-Za-z0-9+/=]{16,}$")
        for hk in sorted(set(x.strip() for x in local_host_keys if x.strip())):
            if hk.startswith("#"):
                continue
            parts = hk.split()
            if len(parts) >= 2 and _key_type_re.match(parts[0]) and _b64_re.match(parts[1]):
                # Standard ssh_host_*_key.pub format: `<type> <base64> [comment]`
                pinned_lines.append(f"{alias} {parts[0]} {parts[1]}")
            elif len(parts) >= 3 and _key_type_re.match(parts[1]) and _b64_re.match(parts[2]):
                # ssh-keyscan / known_hosts format: `<host> <type> <base64>`
                pinned_lines.append(f"{alias} {parts[1]} {parts[2]}")
            else:
                raise TunnelUsageError(
                    f"Invalid SSH host public key line: {hk[:80]!r}; expected '<type> <base64> [comment]' or '<host> <type> <base64>'.",
                    error_code="invalid_host_key",
                )
        if pinned_lines:
            remote_actions.append({
                "kind": "pin_bridge_known_hosts",
                "host": bridge_clean,
                "path": "~/.ssh/hmux_known_hosts",
                "alias": alias,
                "lines": pinned_lines,
                "backupPolicy": "timestamped_bak",
            })

    # Stable canonical core for deterministic planHash (no timestamps!).
    plan_core = {
        "schemaVersion": TUNNEL_SCHEMA_VERSION,
        "bridge": bridge_clean,
        "alias": alias,
        "remotePort": rport,
        "localPort": lport,
        "localUser": local_user,
        "peers": peer_list,
        "localActions": local_actions,
        "remoteActions": remote_actions,
        "manualSteps": manual_steps,
        "preconditions": [
            {"path": p["path"], "exists": p["exists"], "resolvedPath": p["resolvedPath"], "sha256": p["sha256"]}
            for p in preconditions
        ],
    }
    plan_hash = compute_plan_hash(plan_core)

    return {
        "schemaVersion": TUNNEL_SCHEMA_VERSION,
        "bridge": bridge_clean,
        "alias": alias,
        "remotePort": rport,
        "localPort": lport,
        "localUser": local_user,
        "peers": peer_list,
        "planHash": plan_hash,
        "localSshd": local_sshd,
        "bridgePolicy": bridge_policy,
        "sshConfigScan": conflict_scan,
        "preconditions": preconditions,
        "localActions": local_actions,
        "remoteActions": remote_actions,
        "manualSteps": manual_steps,
        "warnings": warnings,
        "snippets": {
            "direction1BridgeAuthorizedKeys": direction1_bridge_auth_snippet,
            "direction2LocalAuthorizedKeysOptions": direction2_options,
            "bridgeSshConfig": bridge_host_block,
            "localManagedSshConfig": "\n".join(managed_lines).rstrip(),
        },
        "requiresElevation": any(step.get("requiresElevation") for step in manual_steps),
    }


def _backup_file_if_exists(path: Path) -> str | None:
    if not path.is_file():
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = path.with_name(f"{path.name}.bak-{ts}")
    shutil.copy2(path, bak)
    return str(bak)


def _detect_newline_and_bom(raw_bytes: bytes) -> tuple[bytes, str]:
    bom = b"\xef\xbb\xbf" if raw_bytes.startswith(b"\xef\xbb\xbf") else b""
    body = raw_bytes[len(bom):]
    nl = "\r\n" if b"\r\n" in body else "\n"
    return bom, nl


def _verify_preconditions(preconditions: list[dict[str, Any]]) -> None:
    for pre in preconditions:
        cur = _snapshot_file(Path(pre["path"]))
        if (
            cur["exists"] != pre["exists"]
            or cur["resolvedPath"] != pre["resolvedPath"]
            or cur["sha256"] != pre["sha256"]
        ):
            raise TunnelUsageError(
                f"Precondition mismatch for {pre['path']}: file changed since dry-run.",
                remediation="Re-run `hmux tunnel setup --dry-run`, review the updated plan, and pass the new --accept-plan-hash.",
                error_code="plan_mismatch",
            )


def _apply_local_setup_action(action: dict[str, Any]) -> dict[str, Any]:
    path = Path(action["path"])
    kind = action["kind"]
    target = path.resolve() if path.exists() and _is_link(path) else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(target.parent, 0o700)
    backup_path = _backup_file_if_exists(target)

    if kind == "prepend_include":
        raw = target.read_bytes() if target.is_file() else b""
        bom, nl = _detect_newline_and_bom(raw)
        existing = raw[len(bom):].decode("utf-8", errors="replace")
        include_line = action["includeLine"]
        if include_line not in existing.splitlines():
            new_text = include_line + nl + (existing if existing else "")
            tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_bytes(bom + new_text.encode("utf-8"))
            if os.name != "nt":
                with suppress(OSError):
                    os.chmod(tmp, 0o600)
            atomic_replace(tmp, target)
            return {"kind": kind, "path": str(target), "changed": True, "backupPath": backup_path}
        return {"kind": kind, "path": str(target), "changed": False, "backupPath": backup_path}

    if kind == "write_managed_ssh_config":
        content = action["content"]
        existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        if existing == content:
            return {"kind": kind, "path": str(target), "changed": False, "backupPath": backup_path}
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(content, encoding="utf-8")
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        atomic_replace(tmp, target)
        return {"kind": kind, "path": str(target), "changed": True, "backupPath": backup_path}

    if kind == "append_authorized_keys":
        raw = target.read_bytes() if target.is_file() else b""
        bom, nl = _detect_newline_and_bom(raw)
        existing = raw[len(bom):].decode("utf-8", errors="replace")
        line = action["line"]
        if line in existing.splitlines():
            return {"kind": kind, "path": str(target), "changed": False, "backupPath": backup_path}
        prefix = existing
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += nl
        new_bytes = bom + (prefix + line + nl).encode("utf-8")
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(new_bytes)
        if os.name != "nt":
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        atomic_replace(tmp, target)
        return {"kind": kind, "path": str(target), "changed": True, "backupPath": backup_path}

    raise TunnelUsageError(f"Unsupported local setup action: {kind}")


def verify_known_hosts_entry(known_hosts_path: Path, alias: str) -> bool:
    """Verify `ssh-keygen -F <alias> -f <known_hosts>` hits a pinned entry."""
    if not known_hosts_path.is_file():
        return False
    try:
        proc = subprocess.run(
            [resolve_ssh_keygen_binary(), "-F", alias, "-f", str(known_hosts_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    except Exception:
        return False


def run_tunnel_setup(
    *,
    state_dir: Path,
    bridge: str,
    name: str | None = None,
    remote_port: int | None = None,
    local_port: int = 22,
    peers: list[str] | None = None,
    dry_run: bool = False,
    yes: bool = False,
    accept_plan_hash: str | None = None,
    allow_remote_mutations: bool = False,
    print_ssh_config: bool = False,
    ssh_dir: Path | None = None,
    bridge_pubkey: str | None = None,
    local_host_keys: list[str] | None = None,
    probe_bridge: bool = True,
    interactive_tty: bool | None = None,
    confirm_fn=None,
) -> dict[str, Any]:
    """Run adaptive tunnel setup with strict dry-run, deterministic planHash consent gate, and safe apply."""
    plan = build_tunnel_setup_plan(
        bridge=bridge,
        name=name,
        remote_port=remote_port,
        local_port=local_port,
        peers=peers,
        ssh_dir=ssh_dir,
        bridge_pubkey=bridge_pubkey,
        local_host_keys=local_host_keys,
        probe_bridge=probe_bridge,
    )

    if dry_run or print_ssh_config and not yes and not (sys.stdin.isatty() if interactive_tty is None else interactive_tty):
        return {
            "status": "dry_run",
            "applied": False,
            **plan,
        }

    is_tty = sys.stdin.isatty() if interactive_tty is None else bool(interactive_tty)
    if not is_tty:
        if not yes or not accept_plan_hash:
            raise TunnelUsageError(
                "Non-interactive `hmux tunnel setup` requires explicit consent with both --yes and --accept-plan-hash.",
                remediation=(
                    f"1) Run `hmux tunnel setup {plan['bridge']} --dry-run`, "
                    f"2) explain every planned change to the user and get explicit approval, "
                    f"3) run with `--yes --accept-plan-hash {plan['planHash']}`."
                ),
                error_code="consent_required",
                details={"planHash": plan["planHash"]},
            )
        if not hmac.compare_digest(accept_plan_hash.strip(), plan["planHash"]):
            raise TunnelUsageError(
                f"Plan hash mismatch: expected {plan['planHash']}, got {accept_plan_hash.strip()}.",
                remediation=f"Re-run --dry-run to inspect changes, then pass --accept-plan-hash {plan['planHash']}.",
                error_code="plan_mismatch",
                details={"expectedPlanHash": plan["planHash"]},
            )
    else:
        if yes and accept_plan_hash and not hmac.compare_digest(accept_plan_hash.strip(), plan["planHash"]):
            raise TunnelUsageError(
                f"Plan hash mismatch: expected {plan['planHash']}, got {accept_plan_hash.strip()}.",
                remediation=f"Re-run --dry-run and pass --accept-plan-hash {plan['planHash']}.",
                error_code="plan_mismatch",
            )
        if not yes:
            answer = confirm_fn(plan) if confirm_fn is not None else input(
                f"Apply tunnel setup plan (planHash={plan['planHash']})? [y/N]: "
            )
            if str(answer or "").strip().lower() not in {"y", "yes"}:
                return {"status": "aborted", "applied": False, **plan}

    # Acquire lock and re-verify preconditions before mutating any local file.
    lock_file = tunnels_dir(state_dir) / "setup.lock"
    applied_local: list[dict[str, Any]] = []
    applied_remote: list[dict[str, Any]] = []
    backup_paths: list[str] = []
    with FileLock(lock_file, timeout=15):
        _verify_preconditions(plan["preconditions"])
        for action in plan["localActions"]:
            res = _apply_local_setup_action(action)
            applied_local.append(res)
            if res.get("backupPath"):
                backup_paths.append(res["backupPath"])

        # Save named tunnel profile so daily usage is simply `hmux tunnel up <alias>`.
        save_profile(
            state_dir,
            plan["alias"],
            {
                "bridge": plan["bridge"],
                "remotePort": plan["remotePort"],
                "localPort": plan["localPort"],
                "remoteUser": plan["localUser"],
                "remoteOs": "windows" if os.name == "nt" else "posix",
            },
        )

    pending_remote_manual = False
    if plan["remoteActions"]:
        if not allow_remote_mutations:
            pending_remote_manual = True
        else:
            # Apply remote bridge changes via fixed stdin-fed python3 helper (falls back to manual snippets if no python3).
            remote_res = _apply_bridge_setup_actions(plan["bridge"], plan["remoteActions"], plan["planHash"])
            applied_remote = remote_res["actions"]
            if not remote_res["ok"]:
                pending_remote_manual = True
                plan["warnings"].append(remote_res.get("error") or "Remote apply failed; apply bridge snippet manually.")

    status = "incomplete" if plan["requiresElevation"] else ("changed" if any(a.get("changed") for a in applied_local) or applied_remote else "unchanged")
    return {
        "status": status,
        "applied": True,
        "backupPaths": backup_paths,
        "appliedLocal": applied_local,
        "appliedRemote": applied_remote,
        "pendingRemoteManual": pending_remote_manual,
        **plan,
    }


def _upsert_ssh_host_block(cur: str, alias: str, block: str) -> str:
    """Replace an existing `Host <alias>` block line-by-line without touching subsequent Host/Match blocks (even indented)."""
    norm_block = block.rstrip() + "\n"
    if not alias:
        return cur if norm_block in cur else ((cur.rstrip() + "\n\n" if cur.strip() else "") + norm_block)
    lines = cur.splitlines(keepends=True)
    out_lines: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        m = re.match(r"^\s*[Hh][Oo][Ss][Tt](?:\s*=\s*|\s+)(.+?)\s*$", lines[i].rstrip("\r\n"))
        if m and m.group(1).strip() == alias:
            if not replaced:
                out_lines.append(norm_block)
                replaced = True
            i += 1
            while i < len(lines) and not re.match(r"^\s*(?:[Hh][Oo][Ss][Tt]|[Mm][Aa][Tt][Cc][Hh])(?:\s*=|\s+)", lines[i]):
                i += 1
            if i < len(lines) and out_lines and not out_lines[-1].endswith("\n\n"):
                out_lines.append("\n")
            continue
        out_lines.append(lines[i])
        i += 1
    if not replaced:
        if out_lines and not out_lines[-1].endswith("\n"):
            out_lines[-1] += "\n"
        if out_lines and out_lines[-1].strip():
            out_lines.append("\n")
        out_lines.append(norm_block)
    return "".join(out_lines)


def _apply_bridge_setup_actions(bridge: str, actions: list[dict[str, Any]], plan_hash: str) -> dict[str, Any]:
    """Fixed stdin-fed helper for --allow-remote-mutations on POSIX bridges."""
    payload_json = json.dumps({"planHash": plan_hash, "actions": actions}, ensure_ascii=True)
    helper = (
        "import json, os, pathlib, re, shutil, sys, time\n"
        "data = json.loads(sys.stdin.read())\n"
        "ssh_dir = pathlib.Path.home() / '.ssh'\n"
        "ssh_dir.mkdir(parents=True, exist_ok=True, mode=0o700)\n"
        "def upsert_host_block(cur, alias, block):\n"
        "    norm_block = block.rstrip() + '\\n'\n"
        "    if not alias:\n"
        "        return cur if norm_block in cur else ((cur.rstrip() + '\\n\\n' if cur.strip() else '') + norm_block)\n"
        "    lines = cur.splitlines(keepends=True)\n"
        "    out_lines = []\n"
        "    i = 0\n"
        "    replaced = False\n"
        "    while i < len(lines):\n"
        "        m = re.match(r'^\\s*[Hh][Oo][Ss][Tt](?:\\s*=\\s*|\\s+)(.+?)\\s*$', lines[i].rstrip('\\r\\n'))\n"
        "        if m and m.group(1).strip() == alias:\n"
        "            if not replaced:\n"
        "                out_lines.append(norm_block)\n"
        "                replaced = True\n"
        "            i += 1\n"
        "            while i < len(lines) and not re.match(r'^\\s*(?:[Hh][Oo][Ss][Tt]|[Mm][Aa][Tt][Cc][Hh])(?:\\s*=|\\s+)', lines[i]):\n"
        "                i += 1\n"
        "            if i < len(lines) and out_lines and not out_lines[-1].endswith('\\n\\n'):\n"
        "                out_lines.append('\\n')\n"
        "            continue\n"
        "        out_lines.append(lines[i])\n"
        "        i += 1\n"
        "    if not replaced:\n"
        "        if out_lines and not out_lines[-1].endswith('\\n'):\n"
        "            out_lines[-1] += '\\n'\n"
        "        if out_lines and out_lines[-1].strip():\n"
        "            out_lines.append('\\n')\n"
        "        out_lines.append(norm_block)\n"
        "    return ''.join(out_lines)\n"
        "results = []\n"
        "for act in data['actions']:\n"
        "    p = pathlib.Path(act['path']).expanduser()\n"
        "    bak = None\n"
        "    if p.is_file():\n"
        "        bak = str(p) + '.bak-' + str(int(time.time()))\n"
        "        shutil.copy2(p, bak)\n"
        "    if act['kind'] == 'bridge_host_block':\n"
        "        cur = p.read_text(encoding='utf-8', errors='replace') if p.is_file() else ''\n"
        "        alias = act.get('alias') or ''\n"
        "        updated = upsert_host_block(cur, alias, act['content'])\n"
        "        changed = updated != cur\n"
        "        if changed:\n"
        "            p.write_text(updated, encoding='utf-8')\n"
        "            os.chmod(p, 0o600)\n"
        "        results.append({'kind': act['kind'], 'path': str(p), 'changed': changed, 'backupPath': bak})\n"
        "        cfg = ssh_dir / 'config'\n"
        "        cfg_cur = cfg.read_text(encoding='utf-8', errors='replace') if cfg.is_file() else ''\n"
        "        inc = 'Include ~/.ssh/hmux-tunnels.conf'\n"
        "        if inc not in cfg_cur.splitlines():\n"
        "            if cfg.is_file():\n"
        "                shutil.copy2(cfg, str(cfg) + '.bak-' + str(int(time.time())))\n"
        "            cfg.write_text(inc + '\\n' + cfg_cur, encoding='utf-8')\n"
        "            os.chmod(cfg, 0o600)\n"
        "    elif act['kind'] == 'pin_bridge_known_hosts':\n"
        "        cur_lines = p.read_text(encoding='utf-8', errors='replace').splitlines() if p.is_file() else []\n"
        "        added = [ln for ln in act['lines'] if ln not in cur_lines]\n"
        "        if added:\n"
        "            p.write_text('\\n'.join(cur_lines + added) + '\\n', encoding='utf-8')\n"
        "            os.chmod(p, 0o600)\n"
        "        results.append({'kind': act['kind'], 'path': str(p), 'changed': bool(added), 'backupPath': bak})\n"
        "print(json.dumps({'ok': True, 'actions': results}))\n"
    )
    helper_b64 = base64.b64encode(helper.encode("utf-8")).decode("ascii")
    remote_bootstrap = f"import base64;exec(base64.b64decode({helper_b64!r}).decode('utf-8'))"
    argv = [
        resolve_ssh_binary(),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "--", bridge,
        "python3", "-c", shlex.quote(remote_bootstrap),
    ]
    try:
        proc = subprocess.run(
            argv,
            input=payload_json.encode("utf-8"),
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except Exception as exc:
        return {"ok": False, "actions": [], "error": f"Bridge remote apply failed: {exc}"}
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return {"ok": False, "actions": [], "error": f"Bridge remote apply failed (rc={proc.returncode}): {err}"}
    try:
        return json.loads(proc.stdout.decode("utf-8", errors="replace").strip().splitlines()[-1])
    except Exception as exc:
        return {"ok": False, "actions": [], "error": f"Invalid bridge helper output: {exc}"}


# ---------------------------------------------------------------------------
# Bridge-side Independent Ephemeral Tunnel Registry (tunnel.register / deregister)
# ---------------------------------------------------------------------------

def _registry_path(state_dir: Path) -> Path:
    return tunnels_dir(state_dir) / "registered-nodes.json"


def _registry_lock(state_dir: Path) -> Path:
    return tunnels_dir(state_dir) / "registered-nodes.lock"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _spec_fingerprint(spec: dict[str, Any]) -> str:
    core = {
        "target": spec.get("target"),
        "remoteOs": spec.get("remoteOs"),
        "sshOptions": list(spec.get("sshOptions") or []),
        "tunnelPort": spec.get("tunnelPort"),
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def register_ephemeral_tunnel(
    *,
    state_dir: Path,
    configured_nodes: dict[str, dict[str, Any]],
    allow_tunnel_registration: bool,
    authorized_slots: dict[str, dict[str, Any]],
    name: str,
    remote_port: int,
    remote_user: str,
    remote_os: str = "auto",
    bridge_ssh_alias: str | None = None,
    request_id: str | None = None,
    epoch: int = 1,
    origin_node: str | None = None,
    registration_token: str | None = None,
    recovery_secret: str | None = None,
    ssh_config_path: Path | None = None,
) -> dict[str, Any]:
    """Bridge-side handler for narrow `tunnel.register` RPC.

    Never mutates user config.json; writes only to `<stateDir>/tunnels/registered-nodes.json`.
    """
    node_name = validate_node_name(name)
    port = validate_port(remote_port, label="remotePort")
    user_clean = (remote_user or "").strip()
    if not user_clean or any(ch.isspace() or ord(ch) < 32 for ch in user_clean):
        raise TunnelUsageError("Invalid remoteUser for tunnel registration")
    ros = (remote_os or "auto").strip().lower()
    if ros not in {"auto", "posix", "windows"}:
        raise TunnelUsageError("remoteOs must be auto, posix, or windows")

    if not allow_tunnel_registration:
        raise TunnelUsageError(
            "Bridge node has allowTunnelRegistration disabled.",
            remediation="Enable on bridge with `hmux config set --allow-tunnel-registration true`, or register manually with `hmux node add`.",
            error_code="tunnel_registration_disabled",
        )
    if node_name in configured_nodes:
        raise TunnelUsageError(
            f"Node '{node_name}' is already hand-configured in bridge config.json; refusing to overwrite.",
            remediation="Choose a different --register-as name or use the existing configured node directly.",
            error_code="node_conflict",
        )

    slot = authorized_slots.get(node_name)
    if authorized_slots and slot is None:
        raise TunnelUsageError(
            f"Node '{node_name}' is not in bridge tunnelAuthorizedSlots.",
            remediation="Add an authorized slot for this node in bridge config.json or clear tunnelAuthorizedSlots.",
            error_code="slot_unauthorized",
        )
    if slot:
        if slot.get("remotePort") is not None and int(slot["remotePort"]) != port:
            raise TunnelUsageError(f"Port {port} does not match authorized slot port {slot['remotePort']} for '{node_name}'")
        if slot.get("remoteUser") is not None and slot["remoteUser"] != user_clean:
            raise TunnelUsageError(f"User '{user_clean}' does not match authorized slot user '{slot['remoteUser']}' for '{node_name}'")

    effective_alias = (slot or {}).get("bridgeSshAlias") or bridge_ssh_alias
    if effective_alias:
        effective_alias = validate_ssh_target(effective_alias)
        # Verify the alias actually exists on bridge ~/.ssh/config (prevent arbitrary target redirection).
        cfg_p = ssh_config_path or (Path.home() / ".ssh" / "config")
        scan = scan_ssh_config_conflicts(cfg_p, effective_alias, managed_include_name="__none__")
        if not scan["conflicts"] and not (slot and slot.get("bridgeSshAlias") == effective_alias):
            raise TunnelUsageError(
                f"Bridge SSH alias '{effective_alias}' was not found in bridge SSH config.",
                remediation=f"Configure `Host {effective_alias}` on the bridge first (e.g. via `hmux tunnel setup`), or omit --bridge-ssh-alias.",
                error_code="alias_not_found",
            )
        node_spec: dict[str, Any] = {
            "transport": "ssh",
            "target": effective_alias,
            "remoteOs": (slot or {}).get("remoteOs") or ros,
            "ephemeralTunnel": True,
            "tunnelPort": port,
            "sshMultiplex": False,
        }
    else:
        known_hosts = (slot or {}).get("knownHostsFile") or str(Path.home() / ".ssh" / "hmux_known_hosts")
        host_key_alias = (slot or {}).get("hostKeyAlias") or node_name
        node_spec = {
            "transport": "ssh",
            "target": "127.0.0.1",
            "remoteOs": (slot or {}).get("remoteOs") or ros,
            "ephemeralTunnel": True,
            "tunnelPort": port,
            "sshMultiplex": False,
            "sshOptions": [
                f"Port={port}",
                f"User={user_clean}",
                f"HostKeyAlias={host_key_alias}",
                "CheckHostIP=no",
                f"UserKnownHostsFile={known_hosts}",
                "StrictHostKeyChecking=yes",
                "IdentitiesOnly=yes",
                "UpdateHostKeys=no",
            ],
        }

    fingerprint = _spec_fingerprint(node_spec)
    caller_origin = (origin_node or "").strip() or None
    provided_token = (registration_token or "").strip() or None
    provided_recovery = (recovery_secret or "").strip() or None
    reg_path = _registry_path(state_dir)
    with FileLock(_registry_lock(state_dir), timeout=15):
        raw = read_json(reg_path)
        data = dict(raw) if isinstance(raw, dict) else {"schemaVersion": TUNNEL_SCHEMA_VERSION, "nodes": {}, "meta": {}}
        nodes = dict(data.get("nodes") or {})
        meta = dict(data.get("meta") or {})

        existing_meta = meta.get(node_name)
        if isinstance(existing_meta, dict):
            existing_origin = existing_meta.get("originNode")
            existing_rec_hash = existing_meta.get("recoverySecretHash")
            token_matches = bool(
                provided_token
                and existing_meta.get("tokenHash")
                and hmac.compare_digest(existing_meta["tokenHash"], _hash_token(provided_token))
            )
            recovery_secret_ok = (
                bool(provided_recovery and hmac.compare_digest(existing_rec_hash, _hash_token(provided_recovery)))
                if existing_rec_hash
                else True
            )
            # Case 1: Idempotent lost-response recovery strictly bound to random recoverySecret (when issued)
            # + (requestId, epoch, fingerprint, originNode).
            if (
                not token_matches
                and recovery_secret_ok
                and request_id
                and existing_meta.get("requestId") == request_id
                and existing_meta.get("epoch") == int(epoch)
                and existing_meta.get("fingerprint") == fingerprint
                and (existing_origin is None or caller_origin == existing_origin)
            ):
                new_token = f"htok-{uuid.uuid4().hex}"
                existing_meta["tokenHash"] = _hash_token(new_token)
                if caller_origin and existing_origin is None:
                    existing_meta["originNode"] = caller_origin
                meta[node_name] = existing_meta
                atomic_json(reg_path, {"schemaVersion": TUNNEL_SCHEMA_VERSION, "nodes": nodes, "meta": meta})
                return {
                    "registered": True,
                    "recovered": True,
                    "node": node_name,
                    "registrationToken": new_token,
                    "fingerprint": existing_meta["fingerprint"],
                    "spec": nodes[node_name],
                }
            # Case 2: Existing registration without valid ownership proof.
            if not token_matches:
                if existing_meta.get("fingerprint") != fingerprint:
                    raise TunnelUsageError(
                        f"Ephemeral tunnel node '{node_name}' is already registered with a different spec.",
                        remediation="Run `hmux tunnel down` on the owning host or deregister the stale tunnel first.",
                        error_code="tunnel_spec_conflict",
                    )
                raise TunnelUsageError(
                    f"Ephemeral tunnel node '{node_name}' is already registered; ownership proof (registrationToken) is required to replace it.",
                    remediation="Run `hmux tunnel down` on the owning host first, or pass the existing registrationToken when renewing.",
                    error_code="tunnel_already_registered",
                )

        token = f"htok-{uuid.uuid4().hex}"
        nodes[node_name] = node_spec
        meta[node_name] = {
            "tokenHash": _hash_token(token),
            "recoverySecretHash": _hash_token(provided_recovery) if provided_recovery else None,
            "fingerprint": fingerprint,
            "requestId": request_id,
            "epoch": int(epoch),
            "originNode": caller_origin,
            "registeredAt": time.time(),
        }
        atomic_json(reg_path, {"schemaVersion": TUNNEL_SCHEMA_VERSION, "nodes": nodes, "meta": meta})

    return {
        "registered": True,
        "recovered": False,
        "node": node_name,
        "registrationToken": token,
        "fingerprint": fingerprint,
        "spec": node_spec,
    }


def deregister_ephemeral_tunnel(
    *,
    state_dir: Path,
    name: str,
    registration_token: str = "",
    fingerprint: str | None = None,
    request_id: str | None = None,
    epoch: int | None = None,
    recovery_secret: str | None = None,
    origin_node: str | None = None,
) -> dict[str, Any]:
    """Bridge-side handler for narrow `tunnel.deregister` RPC.

    Accepts either a valid `registrationToken` OR pending-registration recovery proof
    `(recoverySecret + requestId + epoch + originNode)` so `tunnel down` can cleanly
    remove an already-committed registration without ever creating a new one.
    """
    node_name = validate_node_name(name)
    token = (registration_token or "").strip()
    rec_secret = (recovery_secret or "").strip()
    caller_origin = (origin_node or "").strip() or None
    if not token and not (rec_secret and request_id):
        raise TunnelUsageError(
            "tunnel.deregister requires registrationToken or recovery credentials",
            error_code="invalid_token",
        )
    reg_path = _registry_path(state_dir)
    with FileLock(_registry_lock(state_dir), timeout=15):
        raw = read_json(reg_path)
        if not isinstance(raw, dict):
            return {"deregistered": False, "node": node_name, "reason": "not_found"}
        nodes = dict(raw.get("nodes") or {})
        meta = dict(raw.get("meta") or {})
        entry = meta.get(node_name)
        if not isinstance(entry, dict):
            return {"deregistered": False, "node": node_name, "reason": "not_found"}
        token_ok = bool(token) and hmac.compare_digest(entry.get("tokenHash") or "", _hash_token(token))
        existing_origin = entry.get("originNode")
        recovery_ok = (
            not token_ok
            and bool(rec_secret)
            and bool(entry.get("recoverySecretHash"))
            and hmac.compare_digest(str(entry["recoverySecretHash"]), _hash_token(rec_secret))
            and bool(request_id)
            and entry.get("requestId") == request_id
            and (epoch is None or entry.get("epoch") == int(epoch))
            and (existing_origin is None or caller_origin == existing_origin)
        )
        if not token_ok and not recovery_ok:
            raise TunnelUsageError(
                f"Invalid registrationToken for tunnel node '{node_name}'",
                error_code="invalid_token",
            )
        if fingerprint and entry.get("fingerprint") != fingerprint:
            raise TunnelUsageError(
                f"Spec fingerprint mismatch for tunnel node '{node_name}'",
                error_code="fingerprint_mismatch",
            )
        nodes.pop(node_name, None)
        meta.pop(node_name, None)
        atomic_json(reg_path, {"schemaVersion": TUNNEL_SCHEMA_VERSION, "nodes": nodes, "meta": meta})
    return {"deregistered": True, "node": node_name}


# ---------------------------------------------------------------------------
# Tunnel Lifecycle: up / down / status / list / _tunnel-watch
# ---------------------------------------------------------------------------

def _call_with_optional_kwargs(fn, *args, **kwargs):
    """Invoke `fn(*args, **filtered_kwargs)` dropping keyword args not accepted by custom test hooks."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _write_isolated_ssh_config(
    state_dir: Path,
    name: str,
    bridge: str,
    ssh_options: list[str],
    *,
    connect_timeout: float | None = None,
    target_path: Path | None = None,
) -> Path:
    cfg_path = target_path if target_path is not None else _tunnel_iso_config_path(state_dir, name)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"Host {bridge}",
        "    BatchMode yes",
        "    ExitOnForwardFailure yes",
        "    ServerAliveInterval 15",
        "    ServerAliveCountMax 3",
        "    ControlMaster no",
        "    ControlPath none",
        "    LogLevel DEBUG1",
    ]
    if connect_timeout is not None:
        lines.append(f"    ConnectTimeout {max(1, int(round(connect_timeout)))}")
    for opt in ssh_options:
        k, v = opt.split("=", 1)
        lines.append(f"    {k} {v}")
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name != "nt":
        with suppress(OSError):
            os.chmod(cfg_path, 0o600)
    return cfg_path


def build_tunnel_ssh_argv(
    *,
    bridge: str,
    remote_port: int,
    local_port: int,
    ssh_options: list[str] | None = None,
    isolated_config_path: Path | None = None,
    connect_timeout: float | None = None,
) -> list[str]:
    argv = [
        resolve_ssh_binary(),
        "-N",
        "-T",
    ]
    if isolated_config_path is not None:
        argv.extend(["-F", str(isolated_config_path)])
        if connect_timeout is not None:
            argv.extend(["-o", f"ConnectTimeout={max(1, int(round(connect_timeout)))}"])
    else:
        argv.extend([
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=no",
            "-o", "ControlPath=none",
            "-o", "LogLevel=DEBUG1",
        ])
        if connect_timeout is not None:
            argv.extend(["-o", f"ConnectTimeout={max(1, int(round(connect_timeout)))}"])
        for opt in ssh_options or []:
            argv.extend(["-o", opt])
    argv.extend([
        "-R", f"127.0.0.1:{remote_port}:127.0.0.1:{local_port}",
        "--", bridge,
    ])
    return argv


def _spawn_detached(argv: list[str], log_path: Path) -> tuple[int, float]:
    _rotate_log_if_large(log_path)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # Never combine DETACHED_PROCESS with CREATE_NO_WINDOW on Windows; CREATE_NO_WINDOW
        # suppresses console window popups cleanly while CREATE_NEW_PROCESS_GROUP detaches signals.
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab") as err_fh:
        proc = subprocess.Popen(argv, stderr=err_fh, **kwargs)
    created = time.time()
    with suppress(Exception):
        created = psutil.Process(proc.pid).create_time()
    return proc.pid, created


def _spawn_tunnel_process(
    *,
    state_dir: Path,
    name: str,
    bridge: str,
    remote_port: int,
    local_port: int,
    ssh_options: list[str],
    isolated_ssh_config: bool,
    isolated_config_path: Path | None = None,
    connect_timeout: float | None = None,
) -> tuple[int, float, list[str]]:
    iso_path = isolated_config_path
    if iso_path is None and isolated_ssh_config:
        iso_path = _write_isolated_ssh_config(
            state_dir,
            name,
            bridge,
            ssh_options,
            connect_timeout=connect_timeout,
        )
    argv = build_tunnel_ssh_argv(
        bridge=bridge,
        remote_port=remote_port,
        local_port=local_port,
        ssh_options=ssh_options,
        isolated_config_path=iso_path,
        connect_timeout=connect_timeout,
    )
    pid, created = _spawn_detached(argv, _tunnel_log_path(state_dir, name))
    return pid, created, argv


def _build_watcher_argv(state_dir: Path, name: str, config_path: Path | None) -> list[str]:
    return build_hmux_subprocess_argv(
        ["_tunnel-watch", "--name", name],
        state_dir=state_dir,
        config_path=config_path,
    )


def _pid_still_running(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return False


def _read_log_since(path: Path, offset: int, max_bytes: int = 262144) -> str:
    try:
        size = path.stat().st_size
        # If the log rotated since `offset` was captured, read from the start of the new file.
        start = 0 if offset > size else max(0, offset)
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _read_log_incremental(path: Path, offset: int, max_bytes: int = 65536) -> tuple[str, int]:
    try:
        size = path.stat().st_size
        start = 0 if offset > size else max(0, offset)
        if start == size:
            return ("", size)
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read(max_bytes)
            new_offset = fh.tell()
        return (data.decode("utf-8", errors="replace"), new_offset)
    except OSError:
        return ("", offset)


async def _wait_and_verify_tunnel_ready(
    *,
    pid: int,
    created: float,
    bridge: str,
    remote_port: int,
    local_port: int,
    ssh_options: list[str],
    isolated_config_path: Path | None,
    log_path: Path,
    log_offset: int = 0,
    connect_timeout: float,
    skip_bridge_checks: bool,
    allow_non_loopback: bool,
    verify_loopback_fn,
) -> dict[str, Any] | None:
    """Confirm SSH process stays alive, check DEBUG1 port-specific forwarding confirmation when present, and verify loopback listener."""
    eff_timeout = max(float(connect_timeout), 0.5)
    deadline = time.monotonic() + eff_timeout
    last_bind_check: dict[str, Any] | None = None

    if skip_bridge_checks:
        settle_until = time.monotonic() + min(eff_timeout, 0.8)
        while time.monotonic() < settle_until:
            if not _pid_still_running(pid):
                tail = _tail_log(log_path)
                raise TunnelUsageError(
                    f"SSH reverse tunnel exited immediately (bridge={bridge}, port={remote_port}): {tail or 'no stderr'}",
                    remediation="Verify `ssh -o BatchMode=yes <bridge> true` works and remote port is free.",
                    error_code="tunnel_start_failed",
                )
            await asyncio.sleep(0.15)
        if not _pid_still_running(pid):
            tail = _tail_log(log_path)
            raise TunnelUsageError(
                f"SSH reverse tunnel exited during startup (bridge={bridge}, port={remote_port}): {tail or 'no stderr'}",
                error_code="tunnel_start_failed",
            )
        return None

    # Give OpenSSH a brief moment on the very first iteration to flush its initial `debug1:` banner
    # before trusting any pre-existing listener on the bridge port.
    banner_wait_until = min(deadline, time.monotonic() + 0.25)
    scan_offset = max(0, int(log_offset))
    pending_fragment = ""
    saw_any_log = False
    has_verbose_handshake = False
    forward_confirmed = False
    recent_tail = ""
    # Match `remote forward success` and parse the exact `listen` endpoint port on the SAME line
    # (never accidentally matching the `connect` target port or a different line).
    same_line_listen_re = re.compile(r"remote forward success[^\n]*\blisten\s+(?:[^\s,:]*:)?(\d+)\b")

    while True:
        if not _pid_still_running(pid):
            tail = _tail_log(log_path)
            raise TunnelUsageError(
                f"SSH reverse tunnel exited immediately (bridge={bridge}, port={remote_port}): {tail or 'no stderr'}",
                remediation="Verify `ssh -o BatchMode=yes <bridge> true` works and remote port is free.",
                error_code="tunnel_start_failed",
            )

        # Drain all newly appended log bytes incrementally (handles >8 KiB DEBUG1 logs and log rotation).
        while True:
            chunk, next_off = _read_log_incremental(log_path, scan_offset)
            if not chunk and next_off == scan_offset:
                break
            scan_offset = next_off
            if not chunk:
                break
            saw_any_log = True
            low_chunk = chunk.lower()
            recent_tail = (recent_tail + low_chunk)[-2048:]
            combined = pending_fragment + low_chunk
            if "\n" in combined:
                head, pending_fragment = combined.rsplit("\n", 1)
                lines_to_check = head.splitlines()
            else:
                lines_to_check = []
                pending_fragment = combined[-4096:]
            # Also inspect trailing incomplete line for handshake/confirmation markers that may lack trailing \n in tests.
            check_pool = lines_to_check + ([pending_fragment] if pending_fragment else [])
            for ln in check_pool:
                if "debug1:" in ln or "openssh_" in ln:
                    has_verbose_handshake = True
                if "remote forward success" in ln:
                    m_listen = same_line_listen_re.search(ln)
                    if m_listen is not None and int(m_listen.group(1)) == remote_port:
                        forward_confirmed = True

        if any(marker in recent_tail for marker in _PERMANENT_SSH_ERRORS):
            _terminate_pid_tree(pid, created, remote_port=remote_port, local_port=local_port)
            raise TunnelUsageError(
                f"SSH reverse tunnel reported forwarding/auth error (bridge={bridge}, port={remote_port}): {recent_tail[-400:].strip()}",
                remediation="Verify `ssh -o BatchMode=yes <bridge> true` works and remote port is free.",
                error_code="tunnel_start_failed",
            )

        if not saw_any_log and time.monotonic() < banner_wait_until:
            await asyncio.sleep(0.05)
            continue

        # If OpenSSH debug1 handshake has started (`debug1:` or `openssh_` present) but hasn't logged
        # `remote forward success` for this remote_port on the same line yet, keep waiting inside connect_timeout
        # so a pre-existing listener from another process cannot spoof readiness while our SSH is still handshaking.
        if has_verbose_handshake and not forward_confirmed:
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.25, max(0.05, deadline - time.monotonic())))
            continue

        remaining = max(1.0, deadline - time.monotonic())
        last_bind_check = _call_with_optional_kwargs(
            verify_loopback_fn,
            bridge,
            remote_port,
            ssh_options=ssh_options,
            isolated_config_path=isolated_config_path,
            timeout=remaining,
        )
        if last_bind_check.get("nonLoopback") and not allow_non_loopback:
            _terminate_pid_tree(pid, created, remote_port=remote_port, local_port=local_port)
            addrs = ", ".join(x["address"] for x in last_bind_check["nonLoopback"])
            raise TunnelUsageError(
                f"Tunnel port {remote_port} bound outside loopback on bridge '{bridge}' ({addrs}); torn down for safety.",
                remediation="Set `GatewayPorts no` in bridge /etc/ssh/sshd_config and reload sshd.",
                override_flag="--allow-non-loopback",
                error_code="non_loopback_bind",
            )
        listener_ready = bool(last_bind_check.get("verified")) or (
            allow_non_loopback and bool(last_bind_check.get("listeners"))
        )
        if listener_ready:
            if not _pid_still_running(pid):
                tail = _tail_log(log_path)
                raise TunnelUsageError(
                    f"SSH reverse tunnel exited while verifying port {remote_port} on '{bridge}': {tail or 'no stderr'}",
                    remediation="Ensure remote port is free (another process may already hold it).",
                    error_code="tunnel_start_failed",
                )
            return last_bind_check

        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(min(0.35, max(0.05, deadline - time.monotonic())))

    _terminate_pid_tree(pid, created, remote_port=remote_port, local_port=local_port)
    err_detail = (last_bind_check or {}).get("error") or "forward confirmation or loopback listener not observed before timeout"
    raise TunnelUsageError(
        f"Could not verify loopback forwarding on bridge '{bridge}' port {remote_port} within {eff_timeout:.1f}s ({err_detail}); tunnel torn down.",
        remediation="Verify SSH connectivity, bridge forwarding permissions, and listener tools (`ss`/`netstat`/`lsof`/`Get-NetTCPConnection`).",
        override_flag="--skip-bridge-checks",
        error_code="loopback_unverified",
    )


async def tunnel_up(
    *,
    state_dir: Path,
    target: str | None = None,
    bridge: str | None = None,
    name: str | None = None,
    remote_port: int | None = None,
    local_port: int | None = None,
    ssh_options: list[str] | None = None,
    unsafe_ssh_options: bool = False,
    isolated_ssh_config: bool = False,
    allow_non_loopback: bool = False,
    skip_bridge_checks: bool = False,
    reconnect: bool = False,
    register_as: str | None = None,
    bridge_ssh_alias: str | None = None,
    require_register: bool = False,
    remote_user: str | None = None,
    remote_os: str = "auto",
    connect_timeout: float = 8.0,
    config_path: Path | None = None,
    local_node_id: str | None = None,
    # Injectable hooks for testing
    check_local_port_fn=check_local_port_listening,
    probe_bridge_fn=probe_bridge_sshd_policy,
    verify_loopback_fn=verify_bridge_loopback_listeners,
    spawn_fn=_spawn_tunnel_process,
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    """Start an on-demand loopback-only OpenSSH -R reverse tunnel."""
    profiles = load_profiles(state_dir)
    profile = profiles.get(target) if (target and target in profiles) else None
    eff_bridge = bridge or (profile["bridge"] if profile else target)
    if not eff_bridge:
        raise TunnelUsageError(
            "Specify a saved tunnel profile name or a bridge SSH host.",
            remediation="Run `hmux tunnel up <bridge> --remote-port <PORT>` or save a profile via `hmux tunnel setup <bridge>`.",
        )
    eff_bridge = validate_ssh_target(eff_bridge)
    eff_name = validate_identifier(
        name or (profile["name"] if profile else (target if profile else eff_bridge)),
        label="tunnel name",
    )
    eff_rport = remote_port if remote_port is not None else (profile.get("remotePort") if profile else None)
    if eff_rport is None:
        raise TunnelUsageError(
            f"No --remote-port specified and no saved profile port found for '{eff_name}'.",
            remediation=(
                f"Pass `--remote-port <PORT>` (for example, {deterministic_candidate_port(eff_bridge + ':' + eff_name)}), "
                f"or run `hmux tunnel setup {eff_bridge}` to save a profile."
            ),
        )
    eff_rport = validate_port(eff_rport, label="remotePort")
    eff_lport = validate_port(
        local_port if local_port is not None else int((profile or {}).get("localPort", 22)),
        label="localPort",
        allow_privileged=True,
    )
    validated_opts = validate_tunnel_ssh_options(
        list(ssh_options or (profile or {}).get("sshOptions") or []),
        allow_unsafe=unsafe_ssh_options,
    )
    eff_user = remote_user or (profile or {}).get("remoteUser") or getpass.getuser()
    eff_os = remote_os if remote_os != "auto" else (profile or {}).get("remoteOs") or ("windows" if os.name == "nt" else "posix")

    warnings: list[str] = []

    # Check if user ~/.ssh/config has inherited forwards on this bridge (warn, don't brick).
    if not isolated_ssh_config:
        scan = scan_ssh_config_conflicts(Path.home() / ".ssh" / "config", eff_bridge)
        if scan["inheritedForwards"]:
            warnings.append(
                f"~/.ssh/config Host '{eff_bridge}' has {len(scan['inheritedForwards'])} inherited Forward directive(s); "
                "remove them from ~/.ssh/config or pass --isolated-ssh-config for strict isolation."
            )

    # 1. Local sshd listening preflight.
    if not check_local_port_fn(eff_lport):
        local_info = detect_local_sshd(eff_lport)
        hint = " ".join(local_info.get("hints") or [])
        raise TunnelUsageError(
            f"Local sshd is not listening on 127.0.0.1:{eff_lport}.",
            remediation=hint or f"Start local sshd on port {eff_lport} before opening a reverse tunnel.",
            error_code="local_sshd_not_listening",
        )

    state_path = _tunnel_state_path(state_dir, eff_name)
    log_path = _tunnel_log_path(state_dir, eff_name)

    with FileLock(_tunnel_lock_path(state_dir, eff_name), timeout=15):
        existing = read_json(_tunnel_state_path_readonly(state_dir, eff_name))
        if isinstance(existing, dict) and _process_matches_tunnel(
            existing.get("pid"),
            existing.get("created"),
            remote_port=int(existing.get("remotePort") or eff_rport),
            local_port=int(existing.get("localPort") or eff_lport),
        ):
            same_spec = (
                existing.get("bridge") == eff_bridge
                and int(existing.get("remotePort") or 0) == eff_rport
                and int(existing.get("localPort") or 0) == eff_lport
            )
            if not same_spec:
                raise TunnelUsageError(
                    f"Active tunnel '{eff_name}' is already running with a different spec "
                    f"({existing.get('bridge')}:{existing.get('remotePort')} -> {existing.get('localPort')}).",
                    remediation=f"Stop it first with `hmux tunnel down {eff_name}` or choose a different --name.",
                    error_code="tunnel_name_conflict",
                )
            if register_as:
                existing_reg = existing.get("registeredAs")
                if existing_reg and existing_reg != register_as:
                    raise TunnelUsageError(
                        f"Active tunnel '{eff_name}' is already registered as '{existing_reg}', not '{register_as}'.",
                        remediation=f"Stop it first with `hmux tunnel down {eff_name}` or pass --register-as {existing_reg}.",
                        error_code="tunnel_name_conflict",
                    )
                if not existing_reg:
                    iso_str = existing.get("isolatedSshConfigPath")
                    iso_existing = Path(iso_str) if iso_str and Path(iso_str).is_file() else None
                    try:
                        reg_res, pending_reg_clear = await _register_with_pending_recovery(
                            state_dir=state_dir,
                            tunnel_name=eff_name,
                            bridge=eff_bridge,
                            ssh_options=list(existing.get("sshOptions") or validated_opts),
                            isolated_ssh_config=bool(existing.get("isolatedSshConfig")),
                            isolated_config_path=iso_existing,
                            register_as=register_as,
                            remote_port=eff_rport,
                            remote_user=eff_user,
                            remote_os=eff_os,
                            bridge_ssh_alias=bridge_ssh_alias,
                            epoch=int(existing.get("epoch") or 1),
                            origin_node=local_node_id or default_local_node_id(),
                            prev_token=None,
                            bridge_rpc_fn=bridge_rpc_fn,
                        )
                        existing["registeredAs"] = register_as
                        existing["registrationToken"] = reg_res.get("registrationToken")
                        existing["registrationFingerprint"] = reg_res.get("fingerprint")
                        atomic_json(state_path, existing)
                        _remove_pending_entry(*pending_reg_clear)
                    except Exception as exc:
                        if require_register:
                            raise TunnelUsageError(
                                f"Active tunnel '{eff_name}' is running but bridge registration failed (--require-register): {exc}",
                                remediation="Upgrade bridge to v0.8.0+ and set `hmux config set --allow-tunnel-registration true`, or omit --require-register.",
                                error_code="register_failed",
                            ) from exc
                        warnings.append(f"Bridge registration skipped/failed ({exc}); tunnel remains running unregistered.")
            pub = _public_tunnel_record(existing, warnings=warnings)
            pub["status"] = "already_running"
            return pub

        iso_path = (
            _write_isolated_ssh_config(
                state_dir,
                eff_name,
                eff_bridge,
                validated_opts,
                connect_timeout=connect_timeout,
            )
            if isolated_ssh_config
            else None
        )

        # 2. Pre-flight bridge sshd policy check using the exact same isolated config (if enabled).
        if not skip_bridge_checks:
            policy = _call_with_optional_kwargs(
                probe_bridge_fn,
                eff_bridge,
                ssh_options=validated_opts,
                isolated_config_path=iso_path,
            )
            verdict = policy.get("verdict")
            if verdict == "confirmed_unsafe" and not allow_non_loopback:
                if iso_path is not None:
                    with suppress(OSError):
                        iso_path.unlink(missing_ok=True)
                raise TunnelUsageError(
                    f"Bridge '{eff_bridge}' has `GatewayPorts yes`, which may expose port {eff_rport} beyond loopback.",
                    remediation="Set `GatewayPorts no` in bridge /etc/ssh/sshd_config and reload sshd.",
                    override_flag="--allow-non-loopback (or --skip-bridge-checks)",
                    error_code="bridge_gateway_ports_unsafe",
                )
            if verdict == "forwarding_disabled":
                if iso_path is not None:
                    with suppress(OSError):
                        iso_path.unlink(missing_ok=True)
                raise TunnelUsageError(
                    f"Bridge '{eff_bridge}' has AllowTcpForwarding disabled.",
                    remediation="Set `AllowTcpForwarding yes` (or `remote`) in bridge /etc/ssh/sshd_config.",
                    override_flag="--skip-bridge-checks",
                    error_code="bridge_forwarding_disabled",
                )
            if verdict == "unverifiable":
                warnings.append(
                    f"Could not read bridge sshd policy on '{eff_bridge}' (normal for non-root/Windows bridge accounts); "
                    "verifying actual bound address post-bind."
                )

        epoch = int((existing or {}).get("epoch") or 0) + 1
        pid: int | None = None
        created: float | None = None
        sup_pid: int | None = None
        sup_created: float | None = None
        argv: list[str] = []
        committed = False
        _rotate_log_if_large(log_path)
        log_offset = log_path.stat().st_size if log_path.is_file() else 0
        pending_reg_to_clear: Path | None = None
        try:
            pid, created, argv = _call_with_optional_kwargs(
                spawn_fn,
                state_dir=state_dir,
                name=eff_name,
                bridge=eff_bridge,
                remote_port=eff_rport,
                local_port=eff_lport,
                ssh_options=validated_opts,
                isolated_ssh_config=isolated_ssh_config,
                isolated_config_path=iso_path,
                connect_timeout=connect_timeout,
            )

            # 3. Handshake & post-bind IPv4/IPv6 loopback verification within connect_timeout.
            bind_check = await _wait_and_verify_tunnel_ready(
                pid=pid,
                created=created,
                bridge=eff_bridge,
                remote_port=eff_rport,
                local_port=eff_lport,
                ssh_options=validated_opts,
                isolated_config_path=iso_path,
                log_path=log_path,
                log_offset=log_offset,
                connect_timeout=connect_timeout,
                skip_bridge_checks=skip_bridge_checks,
                allow_non_loopback=allow_non_loopback,
                verify_loopback_fn=verify_loopback_fn,
            )

            record: dict[str, Any] = {
                "schemaVersion": TUNNEL_SCHEMA_VERSION,
                "name": eff_name,
                "bridge": eff_bridge,
                "remotePort": eff_rport,
                "localPort": eff_lport,
                "pid": pid,
                "created": created,
                "supervisorPid": None,
                "supervisorCreated": None,
                "epoch": epoch,
                "desired": "running",
                "sshOptions": validated_opts,
                "isolatedSshConfig": isolated_ssh_config,
                "isolatedSshConfigPath": str(iso_path) if iso_path is not None else None,
                "allowNonLoopback": allow_non_loopback,
                "skipBridgeChecks": skip_bridge_checks,
                "connectTimeout": float(connect_timeout),
                "remoteUser": eff_user,
                "remoteOs": eff_os,
                "bridgeSshAlias": bridge_ssh_alias,
                "registeredAs": None,
                "registrationToken": None,
                "registrationFingerprint": None,
                "logPath": str(log_path),
                "startedAt": time.time(),
                "status": "running",
                "lastError": None,
                "argv": argv,
            }

            # 4. Optional bridge registration via narrow `tunnel.register` RPC with persisted
            # pending-registration recovery so a lost response can be safely recovered on retry.
            if register_as:
                # Reuse prior token ONLY when targeting the exact same bridge, registeredAs, and remotePort.
                prev_tok = (
                    existing.get("registrationToken")
                    if (
                        isinstance(existing, dict)
                        and existing.get("bridge") == eff_bridge
                        and existing.get("registeredAs") == register_as
                        and int(existing.get("remotePort") or 0) == eff_rport
                    )
                    else None
                )
                try:
                    reg_res, pending_reg_to_clear = await _register_with_pending_recovery(
                        state_dir=state_dir,
                        tunnel_name=eff_name,
                        bridge=eff_bridge,
                        ssh_options=validated_opts,
                        isolated_ssh_config=isolated_ssh_config,
                        isolated_config_path=iso_path,
                        register_as=register_as,
                        remote_port=eff_rport,
                        remote_user=eff_user,
                        remote_os=eff_os,
                        bridge_ssh_alias=bridge_ssh_alias,
                        epoch=epoch,
                        origin_node=local_node_id or default_local_node_id(),
                        prev_token=prev_tok,
                        bridge_rpc_fn=bridge_rpc_fn,
                    )
                    record["registeredAs"] = register_as
                    record["registrationToken"] = reg_res.get("registrationToken")
                    record["registrationFingerprint"] = reg_res.get("fingerprint")
                except Exception as exc:
                    if require_register:
                        raise TunnelUsageError(
                            f"Tunnel started but bridge registration failed (--require-register): {exc}",
                            remediation="Upgrade bridge to v0.8.0+ and set `hmux config set --allow-tunnel-registration true`, or omit --require-register.",
                            error_code="register_failed",
                        ) from exc
                    warnings.append(f"Bridge registration skipped/failed ({exc}); tunnel remains running unregistered.")

            atomic_json(state_path, record)
            # Only remove this pending-register entry AFTER active state durably persisted the token!
            # Any earlier unresolved entries for different bridges/routes remain intact for `tunnel down`.
            if pending_reg_to_clear is not None:
                _remove_pending_entry(*pending_reg_to_clear)

            if reconnect:
                watch_argv = _build_watcher_argv(state_dir, eff_name, config_path)
                sup_pid, sup_created = _spawn_detached(watch_argv, log_path)
                record["supervisorPid"] = sup_pid
                record["supervisorCreated"] = sup_created
                atomic_json(state_path, record)
            committed = True
        except BaseException as exc:
            if not committed:
                if sup_pid is not None:
                    _terminate_pid_tree(sup_pid, sup_created, remote_port=eff_rport, local_port=eff_lport, is_supervisor=True)
                if pid is not None:
                    _terminate_pid_tree(pid, created, remote_port=eff_rport, local_port=eff_lport)
                ssh_still = pid is not None and _process_matches_tunnel(pid, created, remote_port=eff_rport, local_port=eff_lport)
                sup_still = sup_pid is not None and _process_matches_tunnel(sup_pid, sup_created, remote_port=eff_rport, local_port=eff_lport, is_supervisor=True)
                if ssh_still or sup_still:
                    with suppress(OSError):
                        atomic_json(
                            state_path,
                            {
                                "schemaVersion": TUNNEL_SCHEMA_VERSION,
                                "name": eff_name,
                                "bridge": eff_bridge,
                                "remotePort": eff_rport,
                                "localPort": eff_lport,
                                "pid": pid if ssh_still else None,
                                "created": created if ssh_still else None,
                                "supervisorPid": sup_pid if sup_still else None,
                                "supervisorCreated": sup_created if sup_still else None,
                                "epoch": epoch,
                                "desired": "stopped",
                                "sshOptions": validated_opts,
                                "isolatedSshConfig": isolated_ssh_config,
                                "isolatedSshConfigPath": str(iso_path) if iso_path is not None else None,
                                "status": "cleanup_pending",
                                "lastError": str(exc),
                                "logPath": str(log_path),
                            },
                        )
                elif iso_path is not None:
                    # Keep the isolated SSH config if a pending-register recovery file remains so
                    # subsequent `tunnel down` deregisters over the exact same isolated SSH route.
                    if not (tunnels_dir_path(state_dir) / "pending-register" / f"{eff_name}.json").is_file():
                        with suppress(OSError):
                            iso_path.unlink(missing_ok=True)
            raise

    return _public_tunnel_record(record, warnings=warnings, bind_check=bind_check)


def _pending_register_path(state_dir: Path, tunnel_name: str) -> Path:
    d = tunnels_dir(state_dir) / "pending-register"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{tunnel_name}.json"


def _pending_iso_config_path(state_dir: Path, tunnel_name: str) -> Path:
    d = tunnels_dir(state_dir) / "pending-register"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{tunnel_name}.ssh_config"


_PRE_COMMIT_REGISTER_ERRORS = {
    "tunnel_registration_disabled",
    "node_conflict",
    "slot_unauthorized",
    "alias_not_found",
}


def _read_pending_entries(pending_path: Path) -> list[dict[str, Any]]:
    raw = read_json(pending_path)
    if not isinstance(raw, dict):
        return []
    if isinstance(raw.get("entries"), list):
        return [e for e in raw["entries"] if isinstance(e, dict)]
    if isinstance(raw.get("binding"), dict):
        return [raw]
    return []


def _write_pending_entries(pending_path: Path, entries: list[dict[str, Any]]) -> None:
    if not entries:
        with suppress(OSError):
            pending_path.unlink(missing_ok=True)
        return
    atomic_json(pending_path, {"entries": entries})


def _remove_pending_entry(pending_path: Path, request_id: str) -> None:
    entries = [e for e in _read_pending_entries(pending_path) if e.get("requestId") != request_id]
    _write_pending_entries(pending_path, entries)


async def _register_with_pending_recovery(
    *,
    state_dir: Path,
    tunnel_name: str,
    bridge: str,
    ssh_options: list[str],
    isolated_ssh_config: bool,
    isolated_config_path: Path | None,
    register_as: str,
    remote_port: int,
    remote_user: str,
    remote_os: str,
    bridge_ssh_alias: str | None,
    epoch: int,
    origin_node: str,
    prev_token: str | None,
    bridge_rpc_fn=None,
) -> tuple[dict[str, Any], tuple[Path, str]]:
    """Persist pending registration identity before RPC so a lost response can be recovered on retry.

    Preserves any unresolved pending entries for other bridges/routes under the same tunnel name so
    switching bridges never overwrites an earlier pending recovery record.
    """
    pending_path = _pending_register_path(state_dir, tunnel_name)
    binding = {
        "bridge": bridge,
        "registeredAs": register_as,
        "remotePort": int(remote_port),
        "remoteUser": remote_user,
        "remoteOs": remote_os,
        "bridgeSshAlias": bridge_ssh_alias,
        "sshOptions": list(ssh_options),
        "isolatedSshConfig": bool(isolated_ssh_config),
        "originNode": origin_node,
    }
    entries = _read_pending_entries(pending_path)
    matched_entry = next(
        (
            e
            for e in entries
            if e.get("binding") == binding
            and isinstance(e.get("requestId"), str)
            and isinstance(e.get("recoverySecret"), str)
            and e.get("epoch") is not None
        ),
        None,
    )
    reused_pending = matched_entry is not None
    if matched_entry is not None:
        reg_req_id = matched_entry["requestId"]
        recovery_secret = matched_entry["recoverySecret"]
        reg_epoch = int(matched_entry["epoch"])
    else:
        reg_req_id = f"treg-{tunnel_name}-{epoch}-{uuid.uuid4().hex[:8]}"
        recovery_secret = f"hrec-{uuid.uuid4().hex}"
        reg_epoch = int(epoch)
        entries.append({
            "binding": binding,
            "requestId": reg_req_id,
            "recoverySecret": recovery_secret,
            "epoch": reg_epoch,
            "isolatedSshConfigPath": str(isolated_config_path) if isolated_config_path is not None else None,
            "createdAt": time.time(),
        })
        _write_pending_entries(pending_path, entries)
    try:
        res = await _call_bridge_register(
            bridge=bridge,
            ssh_options=ssh_options,
            isolated_config_path=isolated_config_path,
            name=register_as,
            remote_port=remote_port,
            remote_user=remote_user,
            remote_os=remote_os,
            bridge_ssh_alias=bridge_ssh_alias,
            request_id=reg_req_id,
            epoch=reg_epoch,
            origin_node=origin_node,
            registration_token=prev_token,
            recovery_secret=recovery_secret,
            bridge_rpc_fn=bridge_rpc_fn,
        )
    except Exception as exc:
        # Only clear a brand-new entry on pre-commit rejection; a reused entry came from an earlier
        # ambiguous attempt that may already be committed on the bridge even if policy later changed.
        if not reused_pending and getattr(exc, "error_code", None) in _PRE_COMMIT_REGISTER_ERRORS:
            _remove_pending_entry(pending_path, reg_req_id)
        raise
    # Caller removes `(pending_path, reg_req_id)` ONLY after durably persisting registrationToken to active state.
    return res, (pending_path, reg_req_id)


async def _call_bridge_register(
    *,
    bridge: str,
    ssh_options: list[str],
    name: str,
    remote_port: int,
    remote_user: str,
    remote_os: str,
    bridge_ssh_alias: str | None,
    request_id: str,
    epoch: int,
    origin_node: str,
    registration_token: str | None = None,
    recovery_secret: str | None = None,
    isolated_config_path: Path | None = None,
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "remotePort": remote_port,
        "remoteUser": remote_user,
        "remoteOs": remote_os,
        "bridgeSshAlias": bridge_ssh_alias,
        "epoch": epoch,
    }
    if registration_token:
        payload["registrationToken"] = registration_token
    if recovery_secret:
        payload["recoverySecret"] = recovery_secret

    if bridge_rpc_fn is not None:
        ping = await bridge_rpc_fn("ping", {})
        caps = (ping.get("capabilities") or {}).get("tunnelOps") or []
        if "tunnel.register" not in caps:
            raise TunnelUsageError(
                f"Bridge '{bridge}' (version {ping.get('version', 'unknown')}) does not support tunnel.register.",
                remediation="Upgrade bridge to v0.8.0+ or register manually with `hmux node add`.",
            )
        return await bridge_rpc_fn(
            "tunnel.register",
            payload,
            request_id=request_id,
        )

    from .nodes import NodeSpec
    from .rpc import SshTransport

    spec = NodeSpec(
        name=bridge,
        transport="ssh",
        target=bridge,
        ssh_options=tuple(ssh_options),
        ssh_multiplex=False,
        ssh_config_file=str(isolated_config_path) if isolated_config_path is not None else None,
    )
    transport = SshTransport(spec)
    ping = await transport.call("ping", {}, origin_node=origin_node, timeout=15.0)
    caps = (ping.get("capabilities") or {}).get("tunnelOps") or []
    if "tunnel.register" not in caps:
        raise TunnelUsageError(
            f"Bridge '{bridge}' (version {ping.get('version', 'unknown')}) does not support tunnel.register.",
            remediation="Upgrade bridge to v0.8.0+ or register manually with `hmux node add`.",
        )
    return await transport.call(
        "tunnel.register",
        payload,
        request_id=request_id,
        origin_node=origin_node,
        mutating=True,
        timeout=20.0,
    )


async def _call_bridge_deregister(
    *,
    bridge: str,
    ssh_options: list[str],
    name: str,
    registration_token: str = "",
    fingerprint: str | None = None,
    origin_node: str,
    recovery_request_id: str | None = None,
    epoch: int | None = None,
    recovery_secret: str | None = None,
    isolated_config_path: Path | None = None,
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "registrationToken": registration_token,
        "fingerprint": fingerprint,
    }
    if recovery_request_id:
        payload["recoveryRequestId"] = recovery_request_id
    if epoch is not None:
        payload["epoch"] = int(epoch)
    if recovery_secret:
        payload["recoverySecret"] = recovery_secret
    if bridge_rpc_fn is not None:
        return await bridge_rpc_fn("tunnel.deregister", payload)
    from .nodes import NodeSpec
    from .rpc import SshTransport

    spec = NodeSpec(
        name=bridge,
        transport="ssh",
        target=bridge,
        ssh_options=tuple(ssh_options),
        ssh_multiplex=False,
        ssh_config_file=str(isolated_config_path) if isolated_config_path is not None else None,
    )
    return await SshTransport(spec).call(
        "tunnel.deregister",
        payload,
        origin_node=origin_node,
        mutating=True,
        timeout=15.0,
    )


def _public_tunnel_record(
    record: dict[str, Any],
    *,
    warnings: list[str] | None = None,
    bind_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Never expose registrationToken in stdout/status/list output."""
    out = {k: v for k, v in record.items() if k not in {"registrationToken", "argv"}}
    if warnings:
        out["warnings"] = warnings
    if bind_check is not None:
        out["loopbackVerification"] = bind_check
    return out


def tunnel_status(state_dir: Path, name: str | None = None) -> dict[str, Any]:
    """Read-only status check across one or all locally tracked tunnels."""
    if name is not None:
        rec = read_json(_tunnel_state_path_readonly(state_dir, name))
        if not isinstance(rec, dict):
            return {"name": name, "status": "stopped", "running": False}
        return _inspect_tunnel_record(rec)
    return tunnel_list(state_dir)


def _inspect_tunnel_record(rec: dict[str, Any]) -> dict[str, Any]:
    rport = int(rec.get("remotePort") or 0)
    lport = int(rec.get("localPort") or 22)
    ssh_alive = _process_matches_tunnel(rec.get("pid"), rec.get("created"), remote_port=rport, local_port=lport)
    sup_alive = _process_matches_tunnel(
        rec.get("supervisorPid"), rec.get("supervisorCreated"), remote_port=rport, local_port=lport, is_supervisor=True
    )
    status = rec.get("status") or "stopped"
    if status in {"deregister_pending", "cleanup_pending"}:
        eff_status = status
    elif ssh_alive:
        eff_status = "running"
    elif status == "failed" and rec.get("desired") == "stopped":
        eff_status = "failed"
    elif sup_alive:
        eff_status = "reconnecting"
    else:
        eff_status = "stale" if rec.get("desired") == "running" else "stopped"
    pub = _public_tunnel_record(rec)
    pub["status"] = eff_status
    pub["running"] = ssh_alive
    pub["supervisorRunning"] = sup_alive
    if rec.get("logPath"):
        tail = _tail_log(Path(rec["logPath"]), 512)
        if tail:
            pub["logTail"] = tail
    return pub


def tunnel_list(state_dir: Path) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    active_root = active_tunnels_dir_path(state_dir)
    if active_root.is_dir():
        for path in sorted(active_root.glob("*.json")):
            try:
                rec = read_json(path)
            except Exception:
                continue
            if isinstance(rec, dict) and rec.get("name"):
                seen_names.add(str(rec["name"]))
                items.append(_inspect_tunnel_record(rec))
    # Backwards-compatible read of legacy v0.8-pre records stored directly in tunnels/.
    legacy_root = tunnels_dir_path(state_dir)
    if legacy_root.is_dir():
        for path in sorted(legacy_root.glob("*.json")):
            if path.stem in _RESERVED_LEGACY_TUNNEL_STEMS or path.stem.startswith("autostart-"):
                continue
            try:
                rec = read_json(path)
            except Exception:
                continue
            if isinstance(rec, dict) and rec.get("name") and str(rec["name"]) not in seen_names:
                seen_names.add(str(rec["name"]))
                items.append(_inspect_tunnel_record(rec))
    return {"tunnels": items, "profiles": list(load_profiles(state_dir).keys())}


async def tunnel_down(
    *,
    state_dir: Path,
    name: str | None = None,
    all_tunnels: bool = False,
    unregister: bool = True,
    local_node_id: str | None = None,
    expected_pid: int | None = None,
    expected_created: float | None = None,
    expected_epoch: int | None = None,
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    if not all_tunnels and not name:
        raise TunnelUsageError("Specify a tunnel name or pass --all")
    if all_tunnels:
        seen_names: set[str] = set()
        names: list[str] = []
        for item in tunnel_list(state_dir)["tunnels"]:
            nm = item["name"]
            if nm not in seen_names:
                seen_names.add(nm)
                names.append(nm)
        if unregister:
            pending_dir = tunnels_dir_path(state_dir) / "pending-register"
            if pending_dir.is_dir():
                for pfile in sorted(pending_dir.glob("*.json")):
                    nm = pfile.stem
                    if nm and nm not in seen_names:
                        seen_names.add(nm)
                        names.append(nm)
    else:
        names = [validate_identifier(str(name), label="tunnel name")]
    results: list[dict[str, Any]] = []
    any_pending = False

    def _resolve_isolated_config(tname_arg: str, *, use_isolated: bool, stored_path: str | None, bridge_host: str, ssh_opts: list[str]) -> Path | None:
        if not use_isolated:
            return None
        for cand in [
            Path(stored_path) if stored_path else None,
            _tunnel_iso_config_path(state_dir, tname_arg),
            tunnels_dir_path(state_dir) / f"{tname_arg}.ssh_config",
        ]:
            if cand is not None and cand.is_file():
                return cand
        # Recreate the isolated SSH config from the saved binding so deregistration always uses `-F`.
        return _write_isolated_ssh_config(state_dir, tname_arg, bridge_host, ssh_opts)

    async def _cleanup_pending_registration(
        tname_arg: str,
        pending_path: Path,
    ) -> tuple[bool, bool, str | None]:
        """Deregister every unresolved pending registration using its own saved binding and dedicated isolated SSH config.

        Never reuses the active tunnel's `<name>.ssh_config` (which may have been overwritten if the
        tunnel name was restarted with a different SSH port, bridge, or isolation mode).
        Returns `(all_ok, any_deregistered, error)`.
        """
        entries = _read_pending_entries(pending_path)
        if not entries:
            with suppress(OSError):
                pending_path.unlink(missing_ok=True)
            return (True, False, None)
        remaining: list[dict[str, Any]] = []
        any_deregistered = False
        errors: list[str] = []
        pending_iso_file = _pending_iso_config_path(state_dir, tname_arg)
        for preg in entries:
            binding = preg.get("binding") if isinstance(preg, dict) else None
            if not (
                isinstance(binding, dict)
                and binding.get("bridge")
                and binding.get("registeredAs")
                and preg.get("requestId")
                and preg.get("recoverySecret")
            ):
                continue
            pending_iso_path: Path | None = None
            if bool(binding.get("isolatedSshConfig")):
                # Always rebuild a dedicated isolated config strictly from `binding` so no active tunnel
                # restart can redirect pending deregistration to a different host, port, or SSH config.
                pending_iso_path = _write_isolated_ssh_config(
                    state_dir,
                    tname_arg,
                    str(binding["bridge"]),
                    list(binding.get("sshOptions") or []),
                    target_path=pending_iso_file,
                )
            try:
                dres = await _call_bridge_deregister(
                    bridge=binding["bridge"],
                    ssh_options=list(binding.get("sshOptions") or []),
                    isolated_config_path=pending_iso_path,
                    name=binding["registeredAs"],
                    registration_token="",
                    fingerprint=None,
                    origin_node=str(binding.get("originNode") or local_node_id or default_local_node_id()),
                    recovery_request_id=str(preg["requestId"]),
                    epoch=int(preg.get("epoch") or 1),
                    recovery_secret=str(preg["recoverySecret"]),
                    bridge_rpc_fn=bridge_rpc_fn,
                )
                any_deregistered = any_deregistered or bool(dres.get("deregistered"))
            except Exception as exc:
                if getattr(exc, "error_code", None) in _PRE_COMMIT_REGISTER_ERRORS:
                    continue
                remaining.append(preg)
                errors.append(str(exc))
            finally:
                if pending_iso_path is not None:
                    with suppress(OSError):
                        pending_iso_path.unlink(missing_ok=True)
        _write_pending_entries(pending_path, remaining)
        return (len(remaining) == 0, any_deregistered, "; ".join(errors) if errors else None)

    for tname in names:
        state_path = _tunnel_state_path(state_dir, tname)
        read_path = _tunnel_state_path_readonly(state_dir, tname)
        pending_reg_path = tunnels_dir_path(state_dir) / "pending-register" / f"{tname}.json"
        with FileLock(_tunnel_lock_path(state_dir, tname), timeout=15):
            rec = read_json(read_path)
            if not isinstance(rec, dict):
                # Even without an active tunnel state file (e.g. `--require-register` rolled back after
                # bridge committed while response was lost), clean up any pending bridge registration.
                if unregister and pending_reg_path.is_file() and expected_pid is None and expected_epoch is None:
                    pok, pdereg, perr = await _cleanup_pending_registration(tname, pending_reg_path)
                    if pok:
                        for iso in {_tunnel_iso_config_path(state_dir, tname), tunnels_dir_path(state_dir) / f"{tname}.ssh_config"}:
                            with suppress(OSError):
                                iso.unlink(missing_ok=True)
                        results.append({
                            "name": tname,
                            "stopped": True,
                            "sshKilled": False,
                            "supervisorKilled": False,
                            "deregistered": pdereg,
                            "status": "stopped",
                        })
                    else:
                        any_pending = True
                        results.append({
                            "name": tname,
                            "stopped": True,
                            "deregistered": False,
                            "status": "deregister_pending",
                            "error": perr,
                        })
                    continue
                results.append({"name": tname, "stopped": False, "status": "not_found"})
                continue
            # Atomic ownership check under the tunnel lock (prevents autostart stop from racing with manual replacement).
            if expected_pid is not None and rec.get("pid") != expected_pid:
                results.append({"name": tname, "stopped": False, "status": "ownership_mismatch"})
                continue
            if expected_epoch is not None and rec.get("epoch") != expected_epoch:
                results.append({"name": tname, "stopped": False, "status": "ownership_mismatch"})
                continue
            if (
                expected_created is not None
                and rec.get("created") is not None
                and abs(float(rec["created"]) - float(expected_created)) > 1.0
            ):
                results.append({"name": tname, "stopped": False, "status": "ownership_mismatch"})
                continue
            rport = int(rec.get("remotePort") or 0)
            lport = int(rec.get("localPort") or 22)
            # Write desired=stopped + bump epoch BEFORE killing so reconnect watcher cannot race.
            rec["desired"] = "stopped"
            rec["epoch"] = int(rec.get("epoch") or 0) + 1
            atomic_json(read_path, rec)

            sup_killed = _terminate_pid_tree(
                rec.get("supervisorPid"), rec.get("supervisorCreated"), remote_port=rport, local_port=lport, is_supervisor=True
            )
            ssh_killed = _terminate_pid_tree(
                rec.get("pid"), rec.get("created"), remote_port=rport, local_port=lport, is_supervisor=False
            )
            still_alive = _process_matches_tunnel(rec.get("pid"), rec.get("created"), remote_port=rport, local_port=lport)

            iso_cfg_path = _resolve_isolated_config(
                tname,
                use_isolated=bool(rec.get("isolatedSshConfig")),
                stored_path=rec.get("isolatedSshConfigPath"),
                bridge_host=str(rec["bridge"]),
                ssh_opts=list(rec.get("sshOptions") or []),
            )

            dereg_ok = True
            dereg_err: str | None = None
            rec_dereg_succeeded = False
            pending_deregistered = False
            if unregister and rec.get("registeredAs") and rec.get("registrationToken"):
                try:
                    await _call_bridge_deregister(
                        bridge=rec["bridge"],
                        ssh_options=list(rec.get("sshOptions") or []),
                        isolated_config_path=iso_cfg_path,
                        name=rec["registeredAs"],
                        registration_token=rec["registrationToken"],
                        fingerprint=rec.get("registrationFingerprint"),
                        origin_node=local_node_id or default_local_node_id(),
                        bridge_rpc_fn=bridge_rpc_fn,
                    )
                    rec_dereg_succeeded = True
                except Exception as exc:
                    dereg_ok = False
                    dereg_err = str(exc)

            # Always independently clean up every unresolved pending registration record under the
            # same tunnel lock using each entry's own saved binding (bridge, sshOptions, isolation mode).
            if unregister and pending_reg_path.is_file():
                pok, pdereg, perr = await _cleanup_pending_registration(tname, pending_reg_path)
                if pok:
                    pending_deregistered = pdereg
                else:
                    dereg_ok = False
                    dereg_err = perr if not dereg_err else f"{dereg_err}; {perr}"

            if dereg_ok and not still_alive:
                for p in {state_path, read_path}:
                    with suppress(OSError):
                        p.unlink(missing_ok=True)
                if not pending_reg_path.is_file():
                    for iso in {_tunnel_iso_config_path(state_dir, tname), tunnels_dir_path(state_dir) / f"{tname}.ssh_config"}:
                        with suppress(OSError):
                            iso.unlink(missing_ok=True)
                results.append({
                    "name": tname,
                    "stopped": True,
                    "sshKilled": ssh_killed,
                    "supervisorKilled": sup_killed,
                    "deregistered": bool(unregister and (rec_dereg_succeeded or pending_deregistered)),
                    "status": "stopped",
                })
            else:
                # Preserve tombstone so cleanup can be retried; never silently lose registration/process cleanup.
                any_pending = True
                pending_status = "cleanup_pending" if still_alive else "deregister_pending"
                rec["status"] = pending_status
                if not still_alive:
                    rec["pid"] = None
                rec["supervisorPid"] = None
                rec["lastError"] = dereg_err or ("SSH process failed to exit cleanly" if still_alive else None)
                atomic_json(read_path, rec)
                results.append({
                    "name": tname,
                    "stopped": not still_alive,
                    "sshKilled": ssh_killed,
                    "supervisorKilled": sup_killed,
                    "deregistered": dereg_ok and bool(unregister and rec.get("registeredAs")),
                    "status": pending_status,
                    "error": rec["lastError"],
                })

    if not all_tunnels and len(results) == 1:
        return results[0]
    return {
        "status": "deregister_pending" if any_pending else "stopped",
        "results": results,
    }


async def run_tunnel_watcher(
    state_dir: Path,
    name: str,
    *,
    backoff_initial: float = 2.0,
    backoff_max: float = 30.0,
    max_cycles: int | None = None,
    check_local_port_fn=check_local_port_listening,
    probe_bridge_fn=probe_bridge_sshd_policy,
    verify_loopback_fn=verify_bridge_loopback_listeners,
    spawn_fn=_spawn_tunnel_process,
) -> dict[str, Any]:
    """Epoch- and ownership-guarded reconnect supervisor reusing startup safety & loopback checks."""
    state_path = _tunnel_state_path(state_dir, name)
    lock_path = _tunnel_lock_path(state_dir, name)
    backoff = backoff_initial
    my_pid = os.getpid()
    cycles = 0

    while True:
        if max_cycles is not None and cycles >= max_cycles:
            return {"name": name, "status": "stopped", "cycles": cycles}
        rec = read_json(_tunnel_state_path_readonly(state_dir, name))
        if not isinstance(rec, dict) or rec.get("desired") != "running":
            return {"name": name, "status": "stopped"}
        my_epoch = int(rec.get("epoch") or 0)
        rport = int(rec.get("remotePort") or 0)
        lport = int(rec.get("localPort") or 22)
        sup_pid = rec.get("supervisorPid")
        if sup_pid is not None and sup_pid != my_pid and _process_matches_tunnel(
            sup_pid, rec.get("supervisorCreated"), remote_port=rport, local_port=lport, is_supervisor=True
        ):
            return {"name": name, "status": "superseded"}
        if _process_matches_tunnel(rec.get("pid"), rec.get("created"), remote_port=rport, local_port=lport):
            backoff = backoff_initial
            await asyncio.sleep(1.5)
            continue

        # Check permanent errors in stderr log before restarting.
        log_path = Path(rec.get("logPath") or _tunnel_log_path(state_dir, name))
        tail = _tail_log(log_path).lower()
        if any(marker in tail for marker in _PERMANENT_SSH_ERRORS):
            with FileLock(lock_path, timeout=10):
                cur = read_json(_tunnel_state_path_readonly(state_dir, name))
                if isinstance(cur, dict) and int(cur.get("epoch") or 0) == my_epoch:
                    cur["status"] = "failed"
                    cur["desired"] = "stopped"
                    cur["lastError"] = tail[-400:]
                    atomic_json(state_path, cur)
            return {"name": name, "status": "failed", "error": tail[-400:]}

        cycles += 1
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2.0, backoff_max)

        with FileLock(lock_path, timeout=10):
            cur = read_json(_tunnel_state_path_readonly(state_dir, name))
            if not isinstance(cur, dict) or cur.get("desired") != "running" or int(cur.get("epoch") or 0) != my_epoch:
                return {"name": name, "status": "stopped"}
            cur_sup_pid = cur.get("supervisorPid")
            if cur_sup_pid is not None and cur_sup_pid != my_pid and _process_matches_tunnel(
                cur_sup_pid, cur.get("supervisorCreated"), remote_port=rport, local_port=lport, is_supervisor=True
            ):
                return {"name": name, "status": "superseded"}
            # Another process may have already revived the tunnel while we waited.
            if _process_matches_tunnel(cur.get("pid"), cur.get("created"), remote_port=rport, local_port=lport):
                backoff = backoff_initial
                continue

            if not check_local_port_fn(lport):
                cur["status"] = "reconnecting"
                cur["lastError"] = f"Local sshd not listening on 127.0.0.1:{lport}"
                atomic_json(state_path, cur)
                continue

            ssh_opts = list(cur.get("sshOptions") or [])
            iso_enabled = bool(cur.get("isolatedSshConfig"))
            skip_checks = bool(cur.get("skipBridgeChecks"))
            allow_non_loopback = bool(cur.get("allowNonLoopback"))
            connect_timeout = float(cur.get("connectTimeout") or 8.0)
            iso_path = (
                _write_isolated_ssh_config(state_dir, name, cur["bridge"], ssh_opts, connect_timeout=connect_timeout)
                if iso_enabled
                else None
            )

            if not skip_checks:
                policy = _call_with_optional_kwargs(
                    probe_bridge_fn,
                    cur["bridge"],
                    ssh_options=ssh_opts,
                    isolated_config_path=iso_path,
                )
                verdict = policy.get("verdict")
                if (verdict == "confirmed_unsafe" and not allow_non_loopback) or verdict == "forwarding_disabled":
                    cur["status"] = "failed"
                    cur["desired"] = "stopped"
                    cur["lastError"] = f"Bridge safety policy blocked reconnect ({verdict})"
                    atomic_json(state_path, cur)
                    return {"name": name, "status": "failed", "error": cur["lastError"]}

            pid: int | None = None
            created: float | None = None
            reconnected_ok = False
            cannot_confirm_exit = False
            fatal_result: dict[str, Any] | None = None
            _rotate_log_if_large(log_path)
            log_offset = log_path.stat().st_size if log_path.is_file() else 0
            try:
                pid, created, argv = _call_with_optional_kwargs(
                    spawn_fn,
                    state_dir=state_dir,
                    name=name,
                    bridge=cur["bridge"],
                    remote_port=rport,
                    local_port=lport,
                    ssh_options=ssh_opts,
                    isolated_ssh_config=iso_enabled,
                    isolated_config_path=iso_path,
                    connect_timeout=connect_timeout,
                )
                await _wait_and_verify_tunnel_ready(
                    pid=pid,
                    created=created,
                    bridge=cur["bridge"],
                    remote_port=rport,
                    local_port=lport,
                    ssh_options=ssh_opts,
                    isolated_config_path=iso_path,
                    log_path=log_path,
                    log_offset=log_offset,
                    connect_timeout=connect_timeout,
                    skip_bridge_checks=skip_checks,
                    allow_non_loopback=allow_non_loopback,
                    verify_loopback_fn=verify_loopback_fn,
                )
                cur["pid"] = pid
                cur["created"] = created
                cur["argv"] = argv
                cur["isolatedSshConfigPath"] = str(iso_path) if iso_path is not None else None
                cur["status"] = "running"
                cur["lastError"] = None
                atomic_json(state_path, cur)
                reconnected_ok = True
                backoff = backoff_initial
            except TunnelUsageError as exc:
                cur["lastError"] = str(exc)
                if exc.error_code == "non_loopback_bind":
                    cur["status"] = "failed"
                    cur["desired"] = "stopped"
                    with suppress(OSError):
                        atomic_json(state_path, cur)
                    fatal_result = {"name": name, "status": "failed", "error": str(exc)}
                else:
                    cur["status"] = "reconnecting"
                    with suppress(OSError):
                        atomic_json(state_path, cur)
            except Exception as exc:
                cur["status"] = "reconnecting"
                cur["lastError"] = str(exc)
                with suppress(OSError):
                    atomic_json(state_path, cur)
            finally:
                if not reconnected_ok and pid is not None:
                    _terminate_pid_tree(pid, created, remote_port=rport, local_port=lport)
                    if _process_matches_tunnel(pid, created, remote_port=rport, local_port=lport):
                        cannot_confirm_exit = True
                        cur["pid"] = pid
                        cur["created"] = created
                        cur["status"] = "cleanup_pending"
                        cur["desired"] = "stopped"
                        with suppress(OSError):
                            atomic_json(state_path, cur)
            if cannot_confirm_exit:
                return {
                    "name": name,
                    "status": "cleanup_pending",
                    "pid": pid,
                    "error": cur.get("lastError") or "Spawned SSH process could not be confirmed terminated",
                }
            if fatal_result is not None:
                return fatal_result


# ---------------------------------------------------------------------------
# Text Formatters
# ---------------------------------------------------------------------------

def format_tunnel_setup_text(data: dict[str, Any]) -> str:
    lines = [
        f"Tunnel Setup [{data.get('status')}] | alias={data.get('alias')} | bridge={data.get('bridge')} | port=127.0.0.1:{data.get('remotePort')} -> 127.0.0.1:{data.get('localPort')}",
        f"planHash: {data.get('planHash')}",
    ]
    local_sshd = data.get("localSshd") or {}
    lines.append(
        f"Local sshd ({local_sshd.get('os')}): listening={local_sshd.get('listening')} | "
        f"authorized_keys={local_sshd.get('authorizedKeysPath')}"
    )
    if data.get("localActions"):
        lines.append("Local actions:")
        for act in data["localActions"]:
            lines.append(f"  - {act['kind']}: {act['path']}")
    if data.get("remoteActions"):
        lines.append("Bridge actions (applied only with --allow-remote-mutations):")
        for act in data["remoteActions"]:
            lines.append(f"  - {act['kind']}: {act['host']}:{act['path']}")
    if data.get("manualSteps"):
        lines.append("Manual steps required:")
        for step in data["manualSteps"]:
            lines.append(f"  - {step['kind']} ({step.get('path', '')})")
            if step.get("snippet"):
                lines.append(step["snippet"])
    if data.get("warnings"):
        lines.append("Warnings:")
        for w in data["warnings"]:
            lines.append(f"  ! {w}")
    snippets = data.get("snippets") or {}
    if snippets.get("bridgeSshConfig"):
        lines.append("\n--- Bridge ~/.ssh/hmux-tunnels.conf snippet ---")
        lines.append(snippets["bridgeSshConfig"])
    if snippets.get("direction1BridgeAuthorizedKeys"):
        lines.append("\n--- Key Direction 1 (local -> bridge) ---")
        lines.append(snippets["direction1BridgeAuthorizedKeys"])
    return "\n".join(lines)


def format_tunnel_up_text(data: dict[str, Any]) -> str:
    reg = f" | registeredAs={data['registeredAs']}" if data.get("registeredAs") else ""
    lines = [
        f"Tunnel [{data.get('status')}] {data.get('name')} | {data.get('bridge')} "
        f"127.0.0.1:{data.get('remotePort')} -> 127.0.0.1:{data.get('localPort')} "
        f"(pid={data.get('pid')}, sup={data.get('supervisorPid')}){reg}"
    ]
    for w in data.get("warnings") or []:
        lines.append(f"  ! {w}")
    return "\n".join(lines)


def format_tunnel_status_text(data: dict[str, Any]) -> str:
    if "tunnels" in data:
        return format_tunnel_list_text(data)
    reg = f" | registeredAs={data['registeredAs']}" if data.get("registeredAs") else ""
    lines = [
        f"Tunnel [{data.get('status')}] {data.get('name')} | desired={data.get('desired', 'stopped')} "
        f"| running={data.get('running')} "
        f"| {data.get('bridge', '-')} 127.0.0.1:{data.get('remotePort', '-')} -> 127.0.0.1:{data.get('localPort', '-')}"
        f" (pid={data.get('pid')}, sup={data.get('supervisorPid')}){reg}"
    ]
    if data.get("lastError"):
        lines.append(f"  lastError: {data['lastError']}")
    return "\n".join(lines)


def format_tunnel_down_text(data: dict[str, Any]) -> str:
    if "results" in data:
        lines = [f"Tunnel Down [{data.get('status')}] ({len(data['results'])} tunnel(s))"]
        for r in data["results"]:
            err = f" | error={r['error']}" if r.get("error") else ""
            lines.append(
                f"  - {r.get('name')} [{r.get('status')}] stopped={r.get('stopped')} "
                f"deregistered={r.get('deregistered', False)}{err}"
            )
        return "\n".join(lines)
    err = f" | error={data['error']}" if data.get("error") else ""
    return (
        f"Tunnel Down [{data.get('status')}] {data.get('name')} | stopped={data.get('stopped')} "
        f"deregistered={data.get('deregistered', False)}{err}"
    )


def format_tunnel_list_text(data: dict[str, Any]) -> str:
    tunnels = data.get("tunnels") or []
    profiles = data.get("profiles") or []
    lines = [f"Tunnels ({len(tunnels)} tracked) | Saved profiles: {', '.join(profiles) if profiles else '(none)'}"]
    if not tunnels:
        lines.append("(no active tunnels; start one with `hmux tunnel up <profile_or_bridge> --remote-port <PORT>`)")
        return "\n".join(lines)
    for item in tunnels:
        reg = f" | registeredAs={item['registeredAs']}" if item.get("registeredAs") else ""
        lines.append(
            f"- {item['name']} [{item['status']}] desired={item.get('desired', 'stopped')} {item.get('bridge', '-')} "
            f"127.0.0.1:{item.get('remotePort', '-')} -> 127.0.0.1:{item.get('localPort', '-')} "
            f"(pid={item.get('pid')}, sup={item.get('supervisorPid')}){reg}"
        )
        if item.get("lastError"):
            lines.append(f"  lastError: {item['lastError']}")
    return "\n".join(lines)
