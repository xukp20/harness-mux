"""Optional user-level OS autostart manager for `hmux tunnel` (macOS launchd, Windows HKCU Run, Linux systemd --user)."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import ctypes
import hashlib
import json
import locale
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
import time
from typing import Any

import psutil

from .config import default_local_node_id, validate_tunnel_ssh_options
from .state import FileLock, atomic_json, build_hmux_subprocess_argv, private_dir, read_json
from .tunnel import (
    TunnelUsageError,
    load_profiles,
    save_profile,
    tunnel_down,
    tunnel_status,
    tunnel_up,
    tunnels_dir,
    tunnels_dir_path,
    validate_port,
    validate_ssh_target,
)

_SAFE_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
WINDOWS_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_RUN_MAX_CHARS = 260


def validate_autostart_name(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not _SAFE_SERVICE_NAME_RE.match(cleaned) or ".." in cleaned:
        raise TunnelUsageError(
            f"Invalid tunnel autostart name {raw!r}; use 1-48 chars matching [A-Za-z0-9._-] starting with alphanumeric.",
            error_code="invalid_autostart_name",
        )
    return cleaned


def detect_autostart_platform(override: str | None = None) -> str:
    if override:
        low = override.strip().lower()
        if low in {"darwin", "macos"}:
            return "macos"
        if low in {"win32", "windows", "nt"}:
            return "windows"
        if low == "linux":
            return "linux"
        raise TunnelUsageError(f"Unsupported autostart platform: {override!r}")
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt" or sys.platform == "win32":
        return "windows"
    return "linux"


def _autostart_dir_path(state_dir: Path) -> Path:
    """Pure path computation for `<stateDir>/tunnels/autostart` without creating directories."""
    return tunnels_dir_path(state_dir) / "autostart"


def _autostart_dir(state_dir: Path) -> Path:
    return private_dir(_autostart_dir_path(state_dir))


def _autostart_spec_path_readonly(state_dir: Path, name: str) -> Path:
    primary = _autostart_dir_path(state_dir) / f"{name}.json"
    if primary.is_file():
        return primary
    legacy = tunnels_dir_path(state_dir) / f"autostart-{name}.json"
    if legacy.is_file():
        return legacy
    return primary


def _autostart_spec_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.json"


def _autostart_runtime_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / "runtime" / f"{name}.json"


def _autostart_legacy_runtime_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.runtime.json"


def _autostart_lock_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.lock"


def _autostart_instance_lock_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.instance.lock"


def _autostart_log_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.log"


def _autostart_windows_launcher_path(state_dir: Path, name: str) -> Path:
    return _autostart_dir_path(state_dir) / f"{name}.pyw"


def _resolve_launcher_python(platform_name: str) -> str:
    """Prefer pythonw.exe on Windows so HKCU Run logon never flashes a console window."""
    exe = Path(sys.executable)
    if platform_name == "windows" and exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def _service_argv(
    *,
    platform_name: str,
    state_dir: Path,
    name: str,
    config_path: Path | None = None,
) -> list[str]:
    py = _resolve_launcher_python(platform_name)
    return build_hmux_subprocess_argv(
        ["_tunnel-service", "--name", name],
        python_executable=py,
        state_dir=state_dir,
        config_path=config_path,
    )


def _render_windows_launcher_script(
    *,
    state_dir: Path,
    name: str,
    config_path: Path | None,
) -> str:
    """Render a minimal .pyw entrypoint so HKCU\\...\\Run stays well under the 260-char limit."""
    pkg_dir = Path(__file__).resolve().parent
    src_parent = pkg_dir.parent
    run_py = src_parent.parent / "scripts" / "run.py"
    extra_paths: list[str] = []
    if src_parent.name == "src" and run_py.is_file():
        root = src_parent.parent
        extra_paths = [str(root / "src"), str(root / "runtime-deps")]
    cli_args = ["--state-dir", str(state_dir)]
    if config_path is not None:
        cli_args.extend(["--config-file", str(config_path)])
    cli_args.extend(["_tunnel-service", "--name", name])
    lines = [
        "# Auto-generated by hmux tunnel autostart (do not edit manually)",
        "import sys",
    ]
    if extra_paths:
        lines.append(f"sys.path[:0] = {extra_paths!r}")
    lines.append("from harness_mux.cli import main")
    lines.append(f"raise SystemExit(main({cli_args!r}))")
    return "\n".join(lines) + "\n"


def _windows_short_path_if_available(path_str: str) -> str:
    if os.name != "nt":
        return path_str
    try:
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(512)
        res = ctypes.windll.kernel32.GetShortPathNameW(str(path_str), buf, len(buf))
        if res and 0 < res < len(buf):
            return buf.value
    except Exception:
        pass
    return path_str


# ---------------------------------------------------------------------------
# OS-native service descriptors (macOS LaunchAgent, Windows HKCU Run, Linux systemd --user)
# ---------------------------------------------------------------------------


def macos_launchagent_label(name: str) -> str:
    return f"io.harness-mux.tunnel.{name}"


def macos_launchagent_path(name: str, *, home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / "Library" / "LaunchAgents" / f"{macos_launchagent_label(name)}.plist"


def render_macos_launchagent_plist(
    *,
    name: str,
    argv: list[str],
    log_path: Path,
) -> str:
    payload = {
        "Label": macos_launchagent_label(name),
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def windows_run_value_name(name: str) -> str:
    return f"HarnessMuxTunnel-{name}"


def _windows_arg_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in ' \t"'):
        escaped = arg.replace('"', '\\"')
        return f'"{escaped}"'
    return arg


def render_windows_run_command(*, argv: list[str]) -> str:
    return " ".join(_windows_arg_quote(a) for a in argv)


def _build_windows_run_command_checked(py: str, launcher_path: Path) -> str:
    cmd = render_windows_run_command(argv=[py, str(launcher_path)])
    if len(cmd) <= WINDOWS_RUN_MAX_CHARS:
        return cmd
    short_py = _windows_short_path_if_available(py)
    short_launcher = _windows_short_path_if_available(str(launcher_path))
    short_cmd = render_windows_run_command(argv=[short_py, short_launcher])
    if len(short_cmd) <= WINDOWS_RUN_MAX_CHARS:
        return short_cmd
    raise TunnelUsageError(
        f"Windows HKCU\\...\\Run command exceeds {WINDOWS_RUN_MAX_CHARS} characters ({len(short_cmd)} chars).",
        remediation=(
            "Use a shorter --state-dir path (for example, C:\\hmux-state) so the pythonw launcher path fits within "
            f"Windows Run's {WINDOWS_RUN_MAX_CHARS}-character limit."
        ),
        error_code="windows_run_command_too_long",
    )


def render_windows_reg_preview(*, name: str, command: str) -> str:
    val_name = windows_run_value_name(name)
    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    return (
        "Windows Registry Editor Version 5.00\n\n"
        f"[HKEY_CURRENT_USER\\{WINDOWS_RUN_REG_PATH}]\n"
        f'"{val_name}"="{escaped_cmd}"\n'
    )


def _winreg_set_run_value(value_name: str, command: str) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_REG_PATH) as key:
        winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, command)


def _winreg_get_run_value(value_name: str) -> str | None:
    try:
        import winreg
    except ImportError:
        return None

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val) if val is not None else None
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _winreg_delete_run_value(value_name: str) -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, value_name)
            return True
    except FileNotFoundError:
        return False


def _pid_alive_matching(pid: int | None, expected_created: float | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_created is not None and abs(float(proc.create_time()) - float(expected_created)) > 3.0:
            return False
        return True
    except (psutil.Error, OSError):
        return False


def _paths_equal_safe(a: str | Path, b: str | Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return str(a).lower() == str(b).lower()


def _find_matching_service_pids(state_dir: Path, name: str) -> list[tuple[int, float]]:
    """Precise structured-argv scan for live `_tunnel-service` or `.pyw` launcher processes belonging to (state_dir, name)."""
    found: list[tuple[int, float]] = []
    me = os.getpid()
    launcher_path = _autostart_windows_launcher_path(state_dir, name)
    for proc in psutil.process_iter(["pid", "create_time", "cmdline"]):
        try:
            pid = proc.info["pid"]
            if pid == me:
                continue
            tokens = list(proc.info.get("cmdline") or [])
            if not tokens:
                continue
            # 1. Exact launcher `.pyw` script path token match
            matches_launcher = any(
                tok.lower().endswith(".pyw") and _paths_equal_safe(tok, launcher_path)
                for tok in tokens
            )
            # 2. Exact structured CLI token match: `_tunnel-service` + `--name <exact>` + `--state-dir <exact>`
            matches_cli = False
            if "_tunnel-service" in tokens:
                found_name: str | None = None
                found_state: str | None = None
                for idx, tok in enumerate(tokens):
                    if tok == "--name" and idx + 1 < len(tokens):
                        found_name = tokens[idx + 1]
                    elif tok.startswith("--name="):
                        found_name = tok.split("=", 1)[1]
                    elif tok == "--state-dir" and idx + 1 < len(tokens):
                        found_state = tokens[idx + 1]
                    elif tok.startswith("--state-dir="):
                        found_state = tok.split("=", 1)[1]
                if found_name == name and found_state is not None and _paths_equal_safe(found_state, state_dir):
                    matches_cli = True
            if matches_launcher or matches_cli:
                found.append((int(pid), float(proc.info.get("create_time") or 0.0)))
        except (psutil.Error, OSError):
            continue
    return found


def _spawn_windows_service_process(argv: list[str], log_path: Path) -> tuple[int, float]:
    private_dir(log_path.parent)
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    )
    with log_path.open("ab") as fh:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=fh,
            creationflags=flags if os.name == "nt" else 0,
        )
    created = time.time()
    with suppress(Exception):
        created = float(psutil.Process(proc.pid).create_time())
    return proc.pid, created


def _stop_windows_service_process(pid: int | None, expected_created: float | None) -> tuple[bool, bool]:
    """Terminate a tracked Windows supervisor tree. Returns (was_alive, confirmed_dead)."""
    if not _pid_alive_matching(pid, expected_created):
        return False, True
    assert pid is not None
    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for ch in children:
            with suppress(psutil.Error):
                ch.terminate()
        with suppress(psutil.Error):
            proc.terminate()
        _, alive = psutil.wait_procs([*children, proc], timeout=3.0)
        for p in alive:
            with suppress(psutil.Error):
                p.kill()
        if alive:
            _, alive = psutil.wait_procs(alive, timeout=2.0)
        return True, not alive and not _pid_alive_matching(pid, expected_created)
    except psutil.Error:
        return True, not _pid_alive_matching(pid, expected_created)


def linux_systemd_unit_name(name: str) -> str:
    return f"hmux-tunnel-{name}.service"


def linux_systemd_unit_path(name: str, *, home: Path | None = None) -> Path:
    if home is not None:
        return home / ".config" / "systemd" / "user" / linux_systemd_unit_name(name)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "systemd" / "user" / linux_systemd_unit_name(name)
    return Path.home() / ".config" / "systemd" / "user" / linux_systemd_unit_name(name)


def _systemd_escape_specifiers(text: str) -> str:
    """Escape `%` as `%%` so systemd never treats paths containing `%` as unit specifiers."""
    return text.replace("%", "%%")


def _systemd_quote(arg: str) -> str:
    escaped = _systemd_escape_specifiers(arg).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_linux_systemd_unit(*, name: str, argv: list[str], log_path: Path) -> str:
    exec_start = " ".join(_systemd_quote(a) for a in argv)
    safe_log = _systemd_escape_specifiers(str(log_path))
    return (
        "[Unit]\n"
        f"Description=Harness Mux loopback-only SSH reverse tunnel ({_systemd_escape_specifiers(name)})\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        f"StandardOutput=append:{safe_log}\n"
        f"StandardError=append:{safe_log}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _default_run_cmd(argv: list[str], *, timeout: float = 20.0) -> tuple[int, str, str]:
    enc = locale.getpreferredencoding(False) if os.name == "nt" else "utf-8"
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding=enc,
            errors="replace",
            timeout=timeout,
            creationflags=_WIN_NO_WINDOW,
        )
    except FileNotFoundError:
        return 127, "", f"command not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out: {' '.join(argv)}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _compute_autostart_plan_hash(plan_core: dict[str, Any]) -> str:
    raw = json.dumps(plan_core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_legacy_runtime_record(rec: Any, name: str) -> bool:
    """Distinguish a legacy `<name>.runtime.json` runtime record from a valid spec named `<name>.runtime`."""
    if not isinstance(rec, dict):
        return False
    # Autostart specs always contain `bridge` and `remotePort`; runtime files never do.
    if "bridge" in rec or "remotePort" in rec:
        return False
    rec_name = rec.get("name")
    if rec_name is not None and rec_name != name:
        return False
    return rec.get("recordType") == "autostart_runtime" or "servicePid" in rec


def _read_service_runtime(state_dir: Path, name: str, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    rt = read_json(_autostart_runtime_path(state_dir, name))
    if isinstance(rt, dict):
        return rt
    legacy_rt = read_json(_autostart_legacy_runtime_path(state_dir, name))
    if _is_legacy_runtime_record(legacy_rt, name):
        return legacy_rt
    if isinstance(spec, dict) and spec.get("servicePid") is not None:
        return {
            "servicePid": spec.get("servicePid"),
            "serviceCreated": spec.get("serviceCreated"),
        }
    return {}


def _os_service_lock_path(plat: str, service_id: str, *, home: Path | None = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    lock_dir = base / ".harness-mux" / "autostart-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{plat}-{service_id}")
    return lock_dir / f"{safe_key}.lock"


def _extract_windows_run_launcher_path(raw_value: str) -> str | None:
    """Extract the `.pyw` launcher path from a Windows HKCU Run command string."""
    s = (raw_value or "").strip()
    if not s:
        return None
    # Typical form: `"C:\...\pythonw.exe" "C:\...\tunnels\autostart\<name>.pyw"`
    quoted = re.findall(r'"([^"]+)"', s)
    for tok in quoted:
        if tok.lower().endswith(".pyw"):
            return tok
    for tok in s.split():
        cleaned = tok.strip('"')
        if cleaned.lower().endswith(".pyw"):
            return cleaned
    return None


def _check_cross_statedir_conflict(
    *,
    plat: str,
    service_id: str,
    artifact_path: str | None,
    state_dir: Path,
    winreg_get_fn=_winreg_get_run_value,
) -> None:
    """Prevent silently overwriting or deleting an existing OS autostart entry owned by a different --state-dir."""
    if plat == "macos" and artifact_path:
        p = Path(artifact_path)
        if p.is_file():
            try:
                parsed = plistlib.loads(p.read_bytes())
                prog = parsed.get("ProgramArguments") or []
                for idx, tok in enumerate(prog):
                    if tok == "--state-dir" and idx + 1 < len(prog):
                        if not _paths_equal_safe(prog[idx + 1], state_dir):
                            raise TunnelUsageError(
                                f"macOS LaunchAgent '{service_id}' already belongs to a different stateDir ({prog[idx + 1]}).",
                                remediation="Pass a different --name or manage the existing service from its original --state-dir.",
                                error_code="autostart_name_in_use",
                            )
            except TunnelUsageError:
                raise
            except Exception:
                pass
    elif plat == "windows":
        existing_val = winreg_get_fn(service_id)
        if existing_val:
            svc_name = service_id.removeprefix("HarnessMuxTunnel-")
            expected_launcher = _autostart_windows_launcher_path(state_dir, svc_name)
            actual_launcher = _extract_windows_run_launcher_path(existing_val)
            if actual_launcher:
                owns = _paths_equal_safe(actual_launcher, expected_launcher)
            else:
                # Non-launcher Run value: check exact --state-dir token if present
                m_sd = re.search(r'--state-dir\s+(?:"([^"]+)"|(\S+))', existing_val)
                owns = bool(m_sd and _paths_equal_safe(m_sd.group(1) or m_sd.group(2), state_dir))
            if not owns:
                raise TunnelUsageError(
                    f"Windows HKCU Run entry '{service_id}' already belongs to a different stateDir.",
                    remediation="Pass a different --name or manage the existing service from its original --state-dir.",
                    error_code="autostart_name_in_use",
                )
    elif plat == "linux" and artifact_path:
        p = Path(artifact_path)
        if p.is_file():
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
                m = re.search(r'"--state-dir"\s+"([^"]+)"', txt)
                if m:
                    other_state = m.group(1).replace("%%", "%").replace('\\"', '"').replace("\\\\", "\\")
                    if not _paths_equal_safe(other_state, state_dir):
                        raise TunnelUsageError(
                            f"systemd unit '{service_id}' already belongs to a different stateDir ({other_state}).",
                            remediation="Pass a different --name or manage the existing service from its original --state-dir.",
                            error_code="autostart_name_in_use",
                        )
            except TunnelUsageError:
                raise
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Plan, Install, Uninstall, Status, List
# ---------------------------------------------------------------------------


def build_autostart_plan(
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
    register_as: str | None = None,
    bridge_ssh_alias: str | None = None,
    remote_user: str | None = None,
    remote_os: str = "auto",
    config_path: Path | None = None,
    platform_override: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Strictly read-only plan builder (never creates directories or files on disk)."""
    profiles = load_profiles(state_dir)
    profile = profiles.get(target) if (target and target in profiles) else None
    eff_bridge = bridge or (profile["bridge"] if profile else target)
    if not eff_bridge:
        raise TunnelUsageError(
            "Specify a saved tunnel profile name or --bridge <host>.",
            remediation="Run `hmux tunnel autostart install <profile>` or pass `--bridge <host> --remote-port <PORT>`.",
        )
    eff_bridge = validate_ssh_target(eff_bridge)
    eff_name = validate_autostart_name(name or (target if profile else eff_bridge))
    eff_rport = validate_port(
        remote_port if remote_port is not None else (profile.get("remotePort") if profile else 0),
        label="remote_port",
    )
    eff_lport = validate_port(
        local_port if local_port is not None else (profile.get("localPort", 22) if profile else 22),
        label="local_port",
        allow_privileged=True,
    )
    validated_opts = validate_tunnel_ssh_options(ssh_options, allow_unsafe=unsafe_ssh_options)
    plat = detect_autostart_platform(platform_override)
    log_path = _autostart_log_path(state_dir, eff_name)
    launcher_path: Path | None = None
    launcher_script: str | None = None

    if plat == "macos":
        argv = _service_argv(platform_name=plat, state_dir=state_dir, name=eff_name, config_path=config_path)
        service_id = macos_launchagent_label(eff_name)
        artifact_path: str | None = str(macos_launchagent_path(eff_name, home=home))
        artifact_content = render_macos_launchagent_plist(name=eff_name, argv=argv, log_path=log_path)
        manager = "launchd"
    elif plat == "windows":
        py = _resolve_launcher_python(plat)
        launcher_path = _autostart_windows_launcher_path(state_dir, eff_name)
        launcher_script = _render_windows_launcher_script(
            state_dir=state_dir,
            name=eff_name,
            config_path=config_path,
        )
        win_cmd = _build_windows_run_command_checked(py, launcher_path)
        argv = [py, str(launcher_path)]
        service_id = windows_run_value_name(eff_name)
        artifact_path = f"HKCU\\{WINDOWS_RUN_REG_PATH}\\{service_id}"
        artifact_content = render_windows_reg_preview(name=eff_name, command=win_cmd)
        manager = "hkcu-run"
    else:
        argv = _service_argv(platform_name=plat, state_dir=state_dir, name=eff_name, config_path=config_path)
        service_id = linux_systemd_unit_name(eff_name)
        artifact_path = str(linux_systemd_unit_path(eff_name, home=home))
        artifact_content = render_linux_systemd_unit(name=eff_name, argv=argv, log_path=log_path)
        manager = "systemd-user"

    spec = {
        "schemaVersion": 2,
        "name": eff_name,
        "bridge": eff_bridge,
        "remotePort": eff_rport,
        "localPort": eff_lport,
        "sshOptions": validated_opts,
        "unsafeSshOptions": bool(unsafe_ssh_options),
        "isolatedSshConfig": bool(isolated_ssh_config),
        "allowNonLoopback": bool(allow_non_loopback),
        "skipBridgeChecks": bool(skip_bridge_checks),
        "registerAs": register_as,
        "bridgeSshAlias": bridge_ssh_alias,
        "remoteUser": remote_user,
        "remoteOs": remote_os,
        "platform": plat,
        "manager": manager,
        "serviceId": service_id,
        "artifactPath": artifact_path,
        "launcherPath": str(launcher_path) if launcher_path is not None else None,
        "logPath": str(log_path),
        "desired": "running",
    }
    plan_core = {
        "spec": spec,
        "artifactContent": artifact_content,
        "launcherScript": launcher_script,
    }
    out: dict[str, Any] = {
        "status": "dry_run",
        "planHash": _compute_autostart_plan_hash(plan_core),
        "platform": plat,
        "manager": manager,
        "serviceId": service_id,
        "artifactPath": artifact_path,
        "specPath": str(_autostart_spec_path(state_dir, eff_name)),
        "logPath": str(log_path),
        "argv": argv,
        "spec": spec,
        "artifactContent": artifact_content,
    }
    if launcher_path is not None:
        out["launcherPath"] = str(launcher_path)
        out["launcherScript"] = launcher_script
    return out


def install_tunnel_autostart(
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
    register_as: str | None = None,
    bridge_ssh_alias: str | None = None,
    remote_user: str | None = None,
    remote_os: str = "auto",
    config_path: Path | None = None,
    dry_run: bool = False,
    yes: bool = False,
    accept_plan_hash: str | None = None,
    start_now: bool = True,
    platform_override: str | None = None,
    home: Path | None = None,
    interactive_tty: bool | None = None,
    confirm_fn=None,
    run_cmd_fn=_default_run_cmd,
    winreg_set_fn=_winreg_set_run_value,
    winreg_get_fn=_winreg_get_run_value,
    win_spawn_fn=_spawn_windows_service_process,
    win_stop_fn=_stop_windows_service_process,
) -> dict[str, Any]:
    """Preview or install a user-level OS autostart service for a reverse tunnel."""
    plan = build_autostart_plan(
        state_dir=state_dir,
        target=target,
        bridge=bridge,
        name=name,
        remote_port=remote_port,
        local_port=local_port,
        ssh_options=ssh_options,
        unsafe_ssh_options=unsafe_ssh_options,
        isolated_ssh_config=isolated_ssh_config,
        allow_non_loopback=allow_non_loopback,
        skip_bridge_checks=skip_bridge_checks,
        register_as=register_as,
        bridge_ssh_alias=bridge_ssh_alias,
        remote_user=remote_user,
        remote_os=remote_os,
        config_path=config_path,
        platform_override=platform_override,
        home=home,
    )
    if dry_run:
        return plan

    if accept_plan_hash is not None and accept_plan_hash.strip() != plan["planHash"]:
        raise TunnelUsageError(
            f"--accept-plan-hash mismatch (expected {plan['planHash']}, got {accept_plan_hash!r}).",
            remediation="Re-run with --dry-run and pass the updated --accept-plan-hash.",
            error_code="plan_hash_mismatch",
        )

    is_tty = sys.stdin.isatty() if interactive_tty is None else interactive_tty
    if not yes:
        if not is_tty:
            raise TunnelUsageError(
                "Refusing to install OS autostart service in non-interactive mode without --yes.",
                remediation=(
                    f"Preview with --dry-run first, then pass `--yes --accept-plan-hash {plan['planHash']}`."
                ),
                error_code="consent_required",
            )
        prompt_text = (
            f"Install user-level {plan['manager']} autostart service '{plan['serviceId']}' "
            f"(planHash={plan['planHash']})? [y/N]: "
        )
        answer = (confirm_fn(prompt_text) if confirm_fn else input(prompt_text)).strip().lower()
        if answer not in {"y", "yes"}:
            return {**plan, "status": "cancelled", "installed": False}

    eff_name = plan["spec"]["name"]
    plat = plan["platform"]
    service_id = plan["serviceId"]
    _autostart_dir(state_dir)
    spec_path = _autostart_spec_path(state_dir, eff_name)
    runtime_path = _autostart_runtime_path(state_dir, eff_name)

    with FileLock(_os_service_lock_path(plat, service_id, home=home), timeout=15), FileLock(_autostart_lock_path(state_dir, eff_name), timeout=15):
        _check_cross_statedir_conflict(
            plat=plat,
            service_id=service_id,
            artifact_path=plan["artifactPath"],
            state_dir=state_dir,
            winreg_get_fn=winreg_get_fn,
        )
        # Capture previous spec & runtime BEFORE overwriting anything!
        prev_spec_path = _autostart_spec_path_readonly(state_dir, eff_name)
        prev_spec = read_json(prev_spec_path)
        prev_rt = _read_service_runtime(state_dir, eff_name, prev_spec if isinstance(prev_spec, dict) else None)
        prev_generation = int(prev_spec.get("generation") or 0) if isinstance(prev_spec, dict) else 0
        generation = prev_generation + 1

        # Persist profile if absent.
        profiles = load_profiles(state_dir)
        if eff_name not in profiles:
            save_profile(
                state_dir,
                eff_name,
                {
                    "name": eff_name,
                    "bridge": plan["spec"]["bridge"],
                    "remotePort": plan["spec"]["remotePort"],
                    "localPort": plan["spec"]["localPort"],
                    "createdAt": time.time(),
                },
            )

        warnings: list[str] = []
        started = False
        activated = False
        status = "installed"

        spec_record: dict[str, Any] = {
            **plan["spec"],
            "generation": generation,
            "desired": "running",
            "installedAt": time.time(),
        }

        if plat == "macos":
            atomic_json(spec_path, spec_record)
            plist_path = Path(plan["artifactPath"])
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(plan["artifactContent"], encoding="utf-8")
            with suppress(OSError):
                os.chmod(plist_path, 0o644)
            uid = os.getuid() if hasattr(os, "getuid") else 0
            domain = f"gui/{uid}"
            # Best-effort bootout any stale copy first
            run_cmd_fn(["launchctl", "bootout", f"{domain}/{service_id}"])
            if start_now:
                rc, _, err = run_cmd_fn(["launchctl", "bootstrap", domain, str(plist_path)])
                if rc != 0:
                    rc2, _, err2 = run_cmd_fn(["launchctl", "load", "-w", str(plist_path)])
                    if rc2 != 0:
                        status = "written_not_active"
                        warnings.append(
                            f"Plist written to {plist_path}, but launchctl load failed: {(err or err2).strip()}"
                        )
                    else:
                        activated = True
                        started = True
                else:
                    activated = True
                    started = True
            else:
                status = "written_not_started"
                activated = True

        elif plat == "windows":
            # Stop any previously running Windows supervisor BEFORE replacing launcher/spec.
            old_pid = prev_rt.get("servicePid")
            old_created = prev_rt.get("serviceCreated")
            if isinstance(prev_spec, dict):
                prev_stopped = {**prev_spec, "desired": "stopped"}
                atomic_json(prev_spec_path, prev_stopped)
            old_alive_stopped = True
            if old_pid is not None:
                _, old_alive_stopped = win_stop_fn(old_pid, old_created)
                if not old_alive_stopped:
                    # Do NOT overwrite spec/generation or spawn a second supervisor while the old one is still alive!
                    return {
                        "status": "cleanup_pending",
                        "installed": False,
                        "activated": False,
                        "started": False,
                        "planHash": plan["planHash"],
                        "name": eff_name,
                        "platform": plat,
                        "manager": plan["manager"],
                        "serviceId": service_id,
                        "artifactPath": plan["artifactPath"],
                        "specPath": str(spec_path),
                        "logPath": plan["logPath"],
                        "warnings": [
                            f"Previous Windows autostart supervisor (pid={old_pid}) could not be confirmed stopped; "
                            "refusing to spawn a replacement until the old instance exits."
                        ],
                    }
            elif not start_now:
                with suppress(OSError):
                    runtime_path.unlink(missing_ok=True)
                    leg_rt_p = _autostart_legacy_runtime_path(state_dir, eff_name)
                    if leg_rt_p.exists() and _is_legacy_runtime_record(read_json(leg_rt_p), eff_name):
                        leg_rt_p.unlink(missing_ok=True)

            # Write short .pyw launcher script and register HKCU\...\Run value.
            launcher_path = Path(plan["launcherPath"])
            launcher_path.write_text(plan["launcherScript"], encoding="utf-8")
            win_cmd = _build_windows_run_command_checked(plan["argv"][0], launcher_path)
            try:
                winreg_set_fn(service_id, win_cmd)
            except OSError as exc:
                raise TunnelUsageError(
                    f"Failed to register Windows HKCU Run entry '{service_id}': {exc}",
                    error_code="autostart_install_failed",
                ) from exc

            atomic_json(spec_path, spec_record)
            activated = True

            if start_now:
                spid, screated = win_spawn_fn(plan["argv"], Path(plan["logPath"]))
                spec_record["servicePid"] = spid
                spec_record["serviceCreated"] = screated
                atomic_json(spec_path, spec_record)
                atomic_json(
                    runtime_path,
                    {
                        "recordType": "autostart_runtime",
                        "name": eff_name,
                        "generation": generation,
                        "servicePid": spid,
                        "serviceCreated": screated,
                        "updatedAt": time.time(),
                    },
                )
                started = True
            else:
                status = "written_not_started"

        else:
            atomic_json(spec_path, spec_record)
            unit_path = Path(plan["artifactPath"])
            unit_path.parent.mkdir(parents=True, exist_ok=True)
            unit_path.write_text(plan["artifactContent"], encoding="utf-8")
            with suppress(OSError):
                os.chmod(unit_path, 0o644)
            rc_rel, _, err_rel = run_cmd_fn(["systemctl", "--user", "daemon-reload"])
            if rc_rel != 0:
                status = "written_not_active"
                warnings.append(
                    f"systemd --user is not active in this session ({err_rel.strip() or f'rc={rc_rel}'}); "
                    f"unit file was written to {unit_path}. Enable manually with `systemctl --user enable --now {service_id}` "
                    "or run `hmux tunnel up <name> --reconnect`."
                )
            else:
                enable_cmd = ["systemctl", "--user", "enable"]
                if start_now:
                    enable_cmd.append("--now")
                enable_cmd.append(service_id)
                rc_en, _, err_en = run_cmd_fn(enable_cmd)
                if rc_en == 0:
                    activated = True
                    started = bool(start_now)
                    if not start_now:
                        status = "written_not_started"
                else:
                    status = "written_not_active"
                    warnings.append(f"Unit written to {unit_path}, but systemctl enable failed: {err_en.strip()}")

        # Clean up legacy root-level spec file after migrating into autostart/.
        legacy_spec = tunnels_dir_path(state_dir) / f"autostart-{eff_name}.json"
        if legacy_spec != spec_path and legacy_spec.exists():
            with suppress(OSError):
                legacy_spec.unlink()

    return {
        "status": status,
        "installed": True,
        "activated": activated,
        "started": started,
        "planHash": plan["planHash"],
        "name": eff_name,
        "platform": plat,
        "manager": plan["manager"],
        "serviceId": service_id,
        "artifactPath": plan["artifactPath"],
        "specPath": str(spec_path),
        "logPath": plan["logPath"],
        **({"warnings": warnings} if warnings else {}),
    }


async def uninstall_tunnel_autostart(
    *,
    state_dir: Path,
    name: str,
    unregister: bool = True,
    local_node_id: str | None = None,
    platform_override: str | None = None,
    home: Path | None = None,
    run_cmd_fn=_default_run_cmd,
    winreg_delete_fn=_winreg_delete_run_value,
    winreg_get_fn=_winreg_get_run_value,
    win_stop_fn=_stop_windows_service_process,
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    """Stop & completely remove a user-level OS autostart service and tear down its live tunnel."""
    eff_name = validate_autostart_name(name)
    _autostart_dir(state_dir)
    removed_service = False
    cleanup_pending = False
    warnings: list[str] = []

    pre_spec = read_json(_autostart_spec_path_readonly(state_dir, eff_name))
    pre_plat = detect_autostart_platform(
        platform_override or (pre_spec.get("platform") if isinstance(pre_spec, dict) else None)
    )
    pre_service_id = (
        macos_launchagent_label(eff_name)
        if pre_plat == "macos"
        else (windows_run_value_name(eff_name) if pre_plat == "windows" else linux_systemd_unit_name(eff_name))
    )

    with FileLock(_os_service_lock_path(pre_plat, pre_service_id, home=home), timeout=15), FileLock(_autostart_lock_path(state_dir, eff_name), timeout=15):
        # Always read spec and runtime INSIDE the management lock so reinstall/stop cannot race.
        spec_path = _autostart_spec_path_readonly(state_dir, eff_name)
        runtime_path = _autostart_runtime_path(state_dir, eff_name)
        legacy_runtime_path = _autostart_legacy_runtime_path(state_dir, eff_name)
        spec = read_json(spec_path)
        rt = _read_service_runtime(state_dir, eff_name, spec if isinstance(spec, dict) else None)
        plat = detect_autostart_platform(
            platform_override or (spec.get("platform") if isinstance(spec, dict) else None)
        )
        service_id = (
            macos_launchagent_label(eff_name)
            if plat == "macos"
            else (windows_run_value_name(eff_name) if plat == "windows" else linux_systemd_unit_name(eff_name))
        )
        artifact_path = (
            str(macos_launchagent_path(eff_name, home=home))
            if plat == "macos"
            else (None if plat == "windows" else str(linux_systemd_unit_path(eff_name, home=home)))
        )
        # Refuse to delete an OS autostart entry owned by a different --state-dir.
        _check_cross_statedir_conflict(
            plat=plat,
            service_id=service_id,
            artifact_path=artifact_path,
            state_dir=state_dir,
            winreg_get_fn=winreg_get_fn,
        )

        # 1. Persist stop intent & unregister policy BEFORE stopping OS manager so POSIX service `finally` honors --keep-registered.
        if isinstance(spec, dict):
            spec["desired"] = "stopped"
            spec["unregisterOnStop"] = bool(unregister)
            atomic_json(spec_path, spec)

        # 2. Deregister from OS autostart and stop supervisor process.
        if plat == "macos":
            service_id = macos_launchagent_label(eff_name)
            plist_path = macos_launchagent_path(eff_name, home=home)
            uid = os.getuid() if hasattr(os, "getuid") else 0
            rc, _, err = run_cmd_fn(["launchctl", "bootout", f"gui/{uid}/{service_id}"])
            bootout_ok = rc == 0
            err2 = ""
            if not bootout_ok and plist_path.exists():
                rc2, _, err2 = run_cmd_fn(["launchctl", "unload", "-w", str(plist_path)])
                bootout_ok = rc2 == 0
            if not bootout_ok:
                probe = _probe_os_service("macos", service_id, str(plist_path), run_cmd_fn=run_cmd_fn)
                if probe.get("active") or (plist_path.exists() and probe.get("probeError")):
                    cleanup_pending = True
                    warnings.append(
                        f"macOS LaunchAgent '{service_id}' could not be confirmed stopped after launchctl bootout/unload "
                        f"({(err or err2).strip() or 'unknown error'}); tracking spec retained for retry."
                    )
            if not cleanup_pending and plist_path.exists():
                plist_path.unlink()
                removed_service = True

        elif plat == "windows":
            service_id = windows_run_value_name(eff_name)
            removed_service = bool(winreg_delete_fn(service_id))
            targets: list[tuple[int, float | None]] = []
            if rt.get("servicePid") is not None:
                targets.append((int(rt["servicePid"]), rt.get("serviceCreated")))
            if isinstance(spec, dict) and spec.get("servicePid") is not None:
                cand = (int(spec["servicePid"]), spec.get("serviceCreated"))
                if all(t[0] != cand[0] for t in targets):
                    targets.append(cand)
            for scanned_pid, scanned_created in _find_matching_service_pids(state_dir, eff_name):
                if all(t[0] != scanned_pid for t in targets):
                    targets.append((scanned_pid, scanned_created))
            for pid, created in targets:
                _, confirmed_dead = win_stop_fn(pid, created)
                if not confirmed_dead:
                    cleanup_pending = True
                    warnings.append(
                        f"Windows autostart supervisor (pid={pid}) could not be confirmed stopped; "
                        "tracking spec retained for retry."
                    )

        else:
            service_id = linux_systemd_unit_name(eff_name)
            unit_path = linux_systemd_unit_path(eff_name, home=home)
            rc_dis, _, err_dis = run_cmd_fn(["systemctl", "--user", "disable", "--now", service_id])
            if rc_dis != 0 and rc_dis != 127:
                probe = _probe_os_service("linux", service_id, str(unit_path), run_cmd_fn=run_cmd_fn)
                if probe.get("active"):
                    cleanup_pending = True
                    warnings.append(
                        f"systemd unit '{service_id}' is still active ({err_dis.strip()}); tracking spec retained."
                    )
            if not cleanup_pending and unit_path.exists():
                unit_path.unlink()
                removed_service = True
            run_cmd_fn(["systemctl", "--user", "daemon-reload"])

        # 3. Cleanly stop active tunnel process and deregister from bridge.
        down_result: dict[str, Any] | None = None
        try:
            down_result = await tunnel_down(
                state_dir=state_dir,
                name=eff_name,
                unregister=unregister,
                local_node_id=local_node_id,
                bridge_rpc_fn=bridge_rpc_fn,
            )
        except Exception as exc:
            cleanup_pending = True
            warnings.append(f"Failed to stop underlying tunnel '{eff_name}': {exc}")

        if isinstance(down_result, dict) and down_result.get("status") in {"deregister_pending", "cleanup_pending"}:
            cleanup_pending = True
            warnings.append(
                f"Underlying tunnel '{eff_name}' reported '{down_result['status']}'; retry uninstall or `hmux tunnel down {eff_name}`."
            )

        removed_spec = False
        if not cleanup_pending:
            unlink_targets = {spec_path, _autostart_spec_path(state_dir, eff_name), runtime_path}
            if legacy_runtime_path.exists() and _is_legacy_runtime_record(read_json(legacy_runtime_path), eff_name):
                unlink_targets.add(legacy_runtime_path)
            for p in unlink_targets:
                if p.exists():
                    with suppress(OSError):
                        p.unlink()
                        if p in {spec_path, _autostart_spec_path(state_dir, eff_name)}:
                            removed_spec = True
            launcher_p = _autostart_windows_launcher_path(state_dir, eff_name)
            with suppress(OSError):
                launcher_p.unlink(missing_ok=True)
            for lp in {_autostart_log_path(state_dir, eff_name), tunnels_dir_path(state_dir) / f"autostart-{eff_name}.log"}:
                with suppress(OSError):
                    lp.unlink(missing_ok=True)

    already_absent = not removed_service and not removed_spec and not cleanup_pending
    return {
        "status": "cleanup_pending" if cleanup_pending else "uninstalled",
        "name": eff_name,
        "platform": plat,
        "serviceId": service_id,
        "removedService": removed_service,
        "removedSpec": removed_spec,
        "alreadyAbsent": already_absent,
        **({"tunnelDown": down_result} if down_result is not None else {}),
        **({"warnings": warnings} if warnings else {}),
    }


def _probe_os_service(
    plat: str,
    service_id: str,
    artifact_path: str | None,
    *,
    state_dir: Path | None = None,
    name: str | None = None,
    spec: dict[str, Any] | None = None,
    run_cmd_fn=_default_run_cmd,
    winreg_get_fn=_winreg_get_run_value,
) -> dict[str, Any]:
    if plat == "macos":
        exists = bool(artifact_path and Path(artifact_path).is_file())
        uid = os.getuid() if hasattr(os, "getuid") else 0
        rc, out, err = run_cmd_fn(["launchctl", "print", f"gui/{uid}/{service_id}"])
        low_err = (err or "").lower()
        not_loaded = rc != 0 and any(tok in low_err for tok in ("could not find service", "no such process", "not found"))
        probe_err = rc != 0 and not not_loaded and bool(low_err.strip())
        return {
            "installed": exists,
            "active": rc == 0 and "state = running" in out.lower(),
            **({"probeError": err.strip()} if probe_err else {}),
        }
    if plat == "windows":
        reg_val = winreg_get_fn(service_id)
        rt = _read_service_runtime(state_dir, name, spec) if (state_dir is not None and name is not None) else (spec or {})
        svc_alive = _pid_alive_matching(rt.get("servicePid"), rt.get("serviceCreated"))
        if not svc_alive and state_dir is not None and name is not None:
            svc_alive = bool(_find_matching_service_pids(state_dir, name))
        return {"installed": reg_val is not None, "active": svc_alive}
    exists = bool(artifact_path and Path(artifact_path).is_file())
    rc, out, _ = run_cmd_fn(["systemctl", "--user", "is-active", service_id])
    return {"installed": exists, "active": rc == 0 and out.strip() == "active"}


def autostart_status(
    state_dir: Path,
    name: str | None = None,
    *,
    platform_override: str | None = None,
    home: Path | None = None,
    run_cmd_fn=_default_run_cmd,
    winreg_get_fn=_winreg_get_run_value,
) -> dict[str, Any]:
    specs: list[dict[str, Any]] = []
    if name is not None:
        eff_name = validate_autostart_name(name)
        spec = read_json(_autostart_spec_path_readonly(state_dir, eff_name))
        if isinstance(spec, dict):
            specs.append(spec)
        else:
            plat = detect_autostart_platform(platform_override)
            sid = (
                macos_launchagent_label(eff_name)
                if plat == "macos"
                else (windows_run_value_name(eff_name) if plat == "windows" else linux_systemd_unit_name(eff_name))
            )
            art = (
                str(macos_launchagent_path(eff_name, home=home))
                if plat == "macos"
                else (f"HKCU\\{WINDOWS_RUN_REG_PATH}\\{sid}" if plat == "windows" else str(linux_systemd_unit_path(eff_name, home=home)))
            )
            os_state = _probe_os_service(
                plat, sid, art, state_dir=state_dir, name=eff_name, run_cmd_fn=run_cmd_fn, winreg_get_fn=winreg_get_fn
            )
            return {
                "name": eff_name,
                "platform": plat,
                "serviceId": sid,
                "installed": os_state["installed"],
                "active": os_state["active"],
                "tunnel": tunnel_status(state_dir, name=eff_name),
            }
    else:
        seen_names: set[str] = set()
        ad = _autostart_dir_path(state_dir)
        if ad.is_dir():
            for path in sorted(ad.glob("*.json")):
                data = read_json(path)
                if path.name.endswith(".runtime.json") and _is_legacy_runtime_record(
                    data, path.name.removesuffix(".runtime.json")
                ):
                    continue
                if isinstance(data, dict) and data.get("name") and "bridge" in data:
                    seen_names.add(str(data["name"]))
                    specs.append(data)
        # Backwards-compatible scan of legacy root autostart-*.json files.
        legacy_root = tunnels_dir_path(state_dir)
        if legacy_root.is_dir():
            for path in sorted(legacy_root.glob("autostart-*.json")):
                data = read_json(path)
                if isinstance(data, dict) and data.get("name") and str(data["name"]) not in seen_names:
                    seen_names.add(str(data["name"]))
                    specs.append(data)

    rows: list[dict[str, Any]] = []
    for spec in specs:
        plat = detect_autostart_platform(platform_override or spec.get("platform"))
        sid = spec["serviceId"]
        os_state = _probe_os_service(
            plat,
            sid,
            spec.get("artifactPath"),
            state_dir=state_dir,
            name=spec["name"],
            spec=spec,
            run_cmd_fn=run_cmd_fn,
            winreg_get_fn=winreg_get_fn,
        )
        row = {
            "name": spec["name"],
            "bridge": spec["bridge"],
            "remotePort": spec["remotePort"],
            "localPort": spec["localPort"],
            "platform": plat,
            "manager": spec.get("manager"),
            "serviceId": sid,
            "artifactPath": spec.get("artifactPath"),
            "installed": os_state["installed"],
            "active": os_state["active"],
            "tunnel": tunnel_status(state_dir, name=spec["name"]),
        }
        rows.append(row)

    if name is not None:
        return rows[0]
    return {"autostart": rows}


def format_autostart_text(data: dict[str, Any]) -> str:
    if "autostart" in data:
        rows = data["autostart"]
        if not rows:
            return "No tunnel autostart services configured."
        lines = ["Tunnel Autostart Services:"]
        for r in rows:
            t_st = (r.get("tunnel") or {}).get("status", "unknown")
            lines.append(
                f"- {r['name']} ({r['manager']}:{r['serviceId']}) | "
                f"installed={r['installed']} active={r['active']} | "
                f"{r['bridge']}:{r['remotePort']} -> 127.0.0.1:{r['localPort']} | tunnel={t_st}"
            )
        return "\n".join(lines)

    status = data.get("status", "ok")
    lines = [
        f"Tunnel Autostart [{status}] | service={data.get('serviceId')} | manager={data.get('manager', data.get('platform'))}",
    ]
    if data.get("planHash"):
        lines.append(f"Plan Hash: {data['planHash']}")
    if data.get("artifactPath"):
        lines.append(f"Service File: {data['artifactPath']}")
    if data.get("warnings"):
        for w in data["warnings"]:
            lines.append(f"WARNING: {w}")
    if data.get("status") == "dry_run" and data.get("artifactContent"):
        lines.append("\n--- Generated Service Artifact ---")
        lines.append(data["artifactContent"].rstrip())
        lines.append(
            f"\nApply with: hmux tunnel autostart install {data['spec']['name']} --yes --accept-plan-hash {data['planHash']}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Foreground supervisor (`_tunnel-service --name <name>`)
# ---------------------------------------------------------------------------


async def run_tunnel_service_foreground(
    state_dir: Path,
    name: str,
    *,
    config_path: Path | None = None,
    local_node_id: str | None = None,
    backoff_initial: float = 2.0,
    backoff_max: float = 30.0,
    max_cycles: int | None = None,
) -> dict[str, Any]:
    """Foreground reconnect supervisor managed by launchd / HKCU Run / systemd --user.

    Enforces single-instance locking, self-registers PID/create_time (so logon-started Windows
    processes are always trackable and stoppable), and halts cleanly when spec is disabled/removed.
    """
    eff_name = validate_autostart_name(name)
    _autostart_dir(state_dir)
    spec_path = _autostart_spec_path_readonly(state_dir, eff_name)
    spec = read_json(spec_path)
    if not isinstance(spec, dict):
        raise TunnelUsageError(f"Autostart spec not found for tunnel '{eff_name}'")
    if spec.get("desired") == "stopped":
        return {"status": "stopped", "name": eff_name, "cycles": 0}

    # Acquire a single-instance lock so duplicate logon/reinstall launches never double-supervise.
    instance_lock = FileLock(_autostart_instance_lock_path(state_dir, eff_name), timeout=0.2)
    try:
        instance_lock.acquire()
    except TimeoutError:
        return {"status": "already_active", "name": eff_name, "cycles": 0}

    my_pid = os.getpid()
    my_created = time.time()
    with suppress(Exception):
        my_created = float(psutil.Process(my_pid).create_time())

    runtime_path = _autostart_runtime_path(state_dir, eff_name)
    atomic_json(
        runtime_path,
        {
            "recordType": "autostart_runtime",
            "name": eff_name,
            "generation": spec.get("generation", 1),
            "servicePid": my_pid,
            "serviceCreated": my_created,
            "updatedAt": time.time(),
        },
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _on_stop(*_args):
        loop.call_soon_threadsafe(stop_event.set)

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with suppress(NotImplementedError, ValueError, OSError):
                signal.signal(sig, _on_stop)

    backoff = backoff_initial
    cycles = 0
    eff_node_id = local_node_id or default_local_node_id()
    owned_pid: int | None = None
    owned_created: float | None = None
    owned_epoch: int | None = None
    try:
        while not stop_event.is_set():
            # Re-read spec every iteration: if uninstalled or disabled, stop immediately.
            cur_spec = read_json(_autostart_spec_path_readonly(state_dir, eff_name))
            if not isinstance(cur_spec, dict) or cur_spec.get("desired") == "stopped":
                break
            spec = cur_spec

            if max_cycles is not None and cycles >= max_cycles:
                break
            cycles += 1
            started_at = time.monotonic()
            try:
                up_res = await tunnel_up(
                    state_dir=state_dir,
                    bridge=spec["bridge"],
                    name=eff_name,
                    remote_port=int(spec["remotePort"]),
                    local_port=int(spec.get("localPort", 22)),
                    ssh_options=list(spec.get("sshOptions") or []),
                    unsafe_ssh_options=bool(spec.get("unsafeSshOptions", False)),
                    isolated_ssh_config=bool(spec.get("isolatedSshConfig", False)),
                    allow_non_loopback=bool(spec.get("allowNonLoopback", False)),
                    skip_bridge_checks=bool(spec.get("skipBridgeChecks", False)),
                    reconnect=False,
                    register_as=spec.get("registerAs"),
                    bridge_ssh_alias=spec.get("bridgeSshAlias"),
                    remote_user=spec.get("remoteUser"),
                    remote_os=str(spec.get("remoteOs") or "auto"),
                    config_path=config_path,
                    local_node_id=eff_node_id,
                )
                if up_res.get("status") == "running":
                    owned_pid = up_res.get("pid")
                    owned_created = up_res.get("created")
                    owned_epoch = up_res.get("epoch")
                elif up_res.get("status") == "already_running":
                    if up_res.get("pid") != owned_pid or (
                        owned_epoch is not None and up_res.get("epoch") != owned_epoch
                    ):
                        # Another process (e.g. manual `hmux tunnel up`) replaced this tunnel; do not claim ownership.
                        owned_pid = None
                        owned_created = None
                        owned_epoch = None
            except Exception:
                # Back off and retry when bridge/network is temporarily offline (e.g. during logon/wake)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, backoff_max)
                continue

            # Monitor active tunnel until it drops or service stop/uninstall is requested
            while not stop_event.is_set():
                cur_spec = read_json(_autostart_spec_path_readonly(state_dir, eff_name))
                if not isinstance(cur_spec, dict) or cur_spec.get("desired") == "stopped":
                    stop_event.set()
                    break
                st = tunnel_status(state_dir, name=eff_name)
                if not st.get("running"):
                    owned_pid = None
                    owned_created = None
                    owned_epoch = None
                    break
                if owned_pid is not None and (
                    st.get("pid") != owned_pid or (owned_epoch is not None and st.get("epoch") != owned_epoch)
                ):
                    owned_pid = None
                    owned_created = None
                    owned_epoch = None
                if time.monotonic() - started_at >= 60.0:
                    backoff = backoff_initial
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)

            if not stop_event.is_set():
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, backoff_max)
    finally:
        if owned_pid is not None:
            final_spec = read_json(_autostart_spec_path_readonly(state_dir, eff_name))
            should_unreg = (
                bool(final_spec.get("unregisterOnStop", True))
                if isinstance(final_spec, dict)
                else True
            )
            # Atomic ownership verification inside tunnel_down's lock prevents racing with manual replacement.
            with suppress(Exception):
                await tunnel_down(
                    state_dir=state_dir,
                    name=eff_name,
                    unregister=should_unreg,
                    local_node_id=eff_node_id,
                    expected_pid=owned_pid,
                    expected_created=owned_created,
                    expected_epoch=owned_epoch,
                )
        with suppress(OSError):
            rt_cur = read_json(runtime_path)
            if isinstance(rt_cur, dict) and rt_cur.get("servicePid") == my_pid:
                runtime_path.unlink(missing_ok=True)
        instance_lock.release()
    return {"status": "stopped", "name": eff_name, "cycles": cycles}
