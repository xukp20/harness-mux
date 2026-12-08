"""Optional user-level OS autostart manager for `hmux tunnel` (macOS launchd, Windows Task Scheduler, Linux systemd --user)."""
from __future__ import annotations

import asyncio
from contextlib import suppress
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
import tempfile
import time
from typing import Any

import psutil

from .config import default_local_node_id, validate_tunnel_ssh_options
from .state import atomic_json, private_dir, read_json
from .tunnel import (
    TunnelUsageError,
    load_profiles,
    save_profile,
    tunnel_down,
    tunnel_status,
    tunnel_up,
    tunnels_dir,
    validate_port,
    validate_ssh_target,
)

_SAFE_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
WINDOWS_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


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


def _autostart_spec_path(state_dir: Path, name: str) -> Path:
    return tunnels_dir(state_dir) / f"autostart-{name}.json"


def _autostart_log_path(state_dir: Path, name: str) -> Path:
    return tunnels_dir(state_dir) / f"autostart-{name}.log"


def _resolve_launcher_python(platform_name: str) -> str:
    """Prefer pythonw.exe on Windows so Task Scheduler logon never flashes a console window."""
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
    run_py = Path(__file__).resolve().parents[2] / "scripts" / "run.py"
    py = _resolve_launcher_python(platform_name)
    argv = [py, "-I", "-B", str(run_py), "--state-dir", str(state_dir)]
    if config_path is not None:
        argv.extend(["--config-file", str(config_path)])
    argv.extend(["_tunnel-service", "--name", name])
    return argv


# ---------------------------------------------------------------------------
# OS-native service descriptors (macOS LaunchAgent, Windows Task XML, Linux systemd --user)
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
    import winreg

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
        if not proc.is_running():
            return False
        if expected_created is not None and abs(float(proc.create_time()) - float(expected_created)) > 3.0:
            return False
        return True
    except (psutil.Error, OSError):
        return False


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


def _stop_windows_service_process(pid: int | None, expected_created: float | None) -> bool:
    if not _pid_alive_matching(pid, expected_created):
        return False
    assert pid is not None
    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for ch in children:
            with suppress(psutil.Error):
                ch.terminate()
        with suppress(psutil.Error):
            proc.terminate()
        _, alive = psutil.wait_procs([*children, proc], timeout=2.5)
        for p in alive:
            with suppress(psutil.Error):
                p.kill()
        return True
    except psutil.Error:
        return False


def linux_systemd_unit_name(name: str) -> str:
    return f"hmux-tunnel-{name}.service"


def linux_systemd_unit_path(name: str, *, home: Path | None = None) -> Path:
    base = home or Path.home()
    return base / ".config" / "systemd" / "user" / linux_systemd_unit_name(name)


def _systemd_quote(arg: str) -> str:
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_linux_systemd_unit(*, name: str, argv: list[str], log_path: Path) -> str:
    exec_start = " ".join(_systemd_quote(a) for a in argv)
    return (
        "[Unit]\n"
        f"Description=Harness Mux loopback-only SSH reverse tunnel ({name})\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        f"StandardOutput=append:{log_path}\n"
        f"StandardError=append:{log_path}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _default_run_cmd(argv: list[str], *, timeout: float = 20.0) -> tuple[int, str, str]:
    enc = locale.getpreferredencoding(False) if os.name == "nt" else "utf-8"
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
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _compute_autostart_plan_hash(plan_core: dict[str, Any]) -> str:
    raw = json.dumps(plan_core, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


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
    argv = _service_argv(platform_name=plat, state_dir=state_dir, name=eff_name, config_path=config_path)
    log_path = _autostart_log_path(state_dir, eff_name)

    if plat == "macos":
        service_id = macos_launchagent_label(eff_name)
        artifact_path: str | None = str(macos_launchagent_path(eff_name, home=home))
        artifact_content = render_macos_launchagent_plist(name=eff_name, argv=argv, log_path=log_path)
        manager = "launchd"
    elif plat == "windows":
        service_id = windows_run_value_name(eff_name)
        artifact_path = f"HKCU\\{WINDOWS_RUN_REG_PATH}\\{service_id}"
        win_cmd = render_windows_run_command(argv=argv)
        artifact_content = render_windows_reg_preview(name=eff_name, command=win_cmd)
        manager = "hkcu-run"
    else:
        service_id = linux_systemd_unit_name(eff_name)
        artifact_path = str(linux_systemd_unit_path(eff_name, home=home))
        artifact_content = render_linux_systemd_unit(name=eff_name, argv=argv, log_path=log_path)
        manager = "systemd-user"

    spec = {
        "schemaVersion": 1,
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
        "logPath": str(log_path),
    }
    plan_core = {
        "spec": spec,
        "artifactContent": artifact_content,
    }
    return {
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
    win_spawn_fn=_spawn_windows_service_process,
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
    private_dir(tunnels_dir(state_dir))

    # Persist profile + autostart spec atomically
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
    spec_record = {**plan["spec"], "installedAt": time.time()}
    atomic_json(_autostart_spec_path(state_dir, eff_name), spec_record)

    warnings: list[str] = []
    started = False
    activated = False

    if plat == "macos":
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
            rc, out, err = run_cmd_fn(["launchctl", "bootstrap", domain, str(plist_path)])
            if rc != 0:
                rc2, _, err2 = run_cmd_fn(["launchctl", "load", "-w", str(plist_path)])
                if rc2 != 0:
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
            activated = True

    elif plat == "windows":
        win_cmd = render_windows_run_command(argv=plan["argv"])
        try:
            winreg_set_fn(service_id, win_cmd)
        except OSError as exc:
            raise TunnelUsageError(
                f"Failed to register Windows HKCU Run entry '{service_id}': {exc}",
                error_code="autostart_install_failed",
            ) from exc
        activated = True
        if start_now:
            # Stop any previously spawned Windows service PID for this name before launching fresh
            prev = read_json(_autostart_spec_path(state_dir, eff_name))
            if isinstance(prev, dict):
                _stop_windows_service_process(prev.get("servicePid"), prev.get("serviceCreated"))
            spid, screated = win_spawn_fn(plan["argv"], Path(plan["logPath"]))
            spec_record["servicePid"] = spid
            spec_record["serviceCreated"] = screated
            atomic_json(_autostart_spec_path(state_dir, eff_name), spec_record)
            started = True

    else:
        unit_path = Path(plan["artifactPath"])
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(plan["artifactContent"], encoding="utf-8")
        with suppress(OSError):
            os.chmod(unit_path, 0o644)
        rc_rel, _, err_rel = run_cmd_fn(["systemctl", "--user", "daemon-reload"])
        if rc_rel != 0:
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
            else:
                warnings.append(f"Unit written to {unit_path}, but systemctl enable failed: {err_en.strip()}")

    return {
        "status": "installed",
        "installed": True,
        "activated": activated,
        "started": started,
        "planHash": plan["planHash"],
        "name": eff_name,
        "platform": plat,
        "manager": plan["manager"],
        "serviceId": service_id,
        "artifactPath": plan["artifactPath"],
        "specPath": plan["specPath"],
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
    bridge_rpc_fn=None,
) -> dict[str, Any]:
    """Stop & completely remove a user-level OS autostart service and tear down its live tunnel."""
    eff_name = validate_autostart_name(name)
    spec_path = _autostart_spec_path(state_dir, eff_name)
    spec = read_json(spec_path)
    plat = detect_autostart_platform(
        platform_override or (spec.get("platform") if isinstance(spec, dict) else None)
    )
    removed_service = False
    warnings: list[str] = []

    if plat == "macos":
        service_id = macos_launchagent_label(eff_name)
        plist_path = macos_launchagent_path(eff_name, home=home)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        rc, _, _ = run_cmd_fn(["launchctl", "bootout", f"gui/{uid}/{service_id}"])
        if rc != 0 and plist_path.exists():
            run_cmd_fn(["launchctl", "unload", "-w", str(plist_path)])
        if plist_path.exists():
            plist_path.unlink()
            removed_service = True
    elif plat == "windows":
        service_id = windows_run_value_name(eff_name)
        if isinstance(spec, dict):
            _stop_windows_service_process(spec.get("servicePid"), spec.get("serviceCreated"))
        removed_service = bool(winreg_delete_fn(service_id))
    else:
        service_id = linux_systemd_unit_name(eff_name)
        unit_path = linux_systemd_unit_path(eff_name, home=home)
        run_cmd_fn(["systemctl", "--user", "disable", "--now", service_id])
        if unit_path.exists():
            unit_path.unlink()
            removed_service = True
        run_cmd_fn(["systemctl", "--user", "daemon-reload"])

    # Also cleanly stop any active tunnel process and deregister from bridge
    down_result: dict[str, Any] | None = None
    with suppress(Exception):
        down_result = await tunnel_down(
            state_dir=state_dir,
            name=eff_name,
            unregister=unregister,
            local_node_id=local_node_id,
            bridge_rpc_fn=bridge_rpc_fn,
        )

    removed_spec = False
    if spec_path.exists():
        spec_path.unlink()
        removed_spec = True

    log_path = _autostart_log_path(state_dir, eff_name)
    with suppress(OSError):
        if log_path.exists():
            log_path.unlink()

    already_absent = not removed_service and not removed_spec
    return {
        "status": "uninstalled",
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
    spec: dict[str, Any] | None = None,
    run_cmd_fn=_default_run_cmd,
    winreg_get_fn=_winreg_get_run_value,
) -> dict[str, Any]:
    if plat == "macos":
        exists = bool(artifact_path and Path(artifact_path).is_file())
        uid = os.getuid() if hasattr(os, "getuid") else 0
        rc, out, _ = run_cmd_fn(["launchctl", "print", f"gui/{uid}/{service_id}"])
        return {"installed": exists, "active": rc == 0 and "state = running" in out.lower()}
    if plat == "windows":
        reg_val = winreg_get_fn(service_id)
        svc_alive = _pid_alive_matching(
            (spec or {}).get("servicePid"), (spec or {}).get("serviceCreated")
        )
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
    root = tunnels_dir(state_dir)
    specs: list[dict[str, Any]] = []
    if name is not None:
        eff_name = validate_autostart_name(name)
        spec = read_json(_autostart_spec_path(state_dir, eff_name))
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
            os_state = _probe_os_service(plat, sid, art, run_cmd_fn=run_cmd_fn, winreg_get_fn=winreg_get_fn)
            return {
                "name": eff_name,
                "platform": plat,
                "serviceId": sid,
                "installed": os_state["installed"],
                "active": os_state["active"],
                "tunnel": tunnel_status(state_dir, name=eff_name),
            }
    elif root.is_dir():
        for path in sorted(root.glob("autostart-*.json")):
            data = read_json(path)
            if isinstance(data, dict) and data.get("name"):
                specs.append(data)

    rows: list[dict[str, Any]] = []
    for spec in specs:
        plat = detect_autostart_platform(platform_override or spec.get("platform"))
        sid = spec["serviceId"]
        os_state = _probe_os_service(
            plat, sid, spec.get("artifactPath"), spec=spec, run_cmd_fn=run_cmd_fn, winreg_get_fn=winreg_get_fn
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
    backoff_initial: float = 2.0,
    backoff_max: float = 30.0,
    max_cycles: int | None = None,
) -> dict[str, Any]:
    """Foreground reconnect supervisor designed to be managed directly by launchd / Task Scheduler / systemd."""
    eff_name = validate_autostart_name(name)
    spec = read_json(_autostart_spec_path(state_dir, eff_name))
    if not isinstance(spec, dict):
        raise TunnelUsageError(f"Autostart spec not found for tunnel '{eff_name}'")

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
    local_node_id = default_local_node_id()
    try:
        while not stop_event.is_set():
            if max_cycles is not None and cycles >= max_cycles:
                break
            cycles += 1
            started_at = time.monotonic()
            try:
                await tunnel_up(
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
                    local_node_id=local_node_id,
                )
            except Exception:
                # Back off and retry when bridge/network is temporarily offline (e.g. during logon/wake)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, backoff_max)
                continue

            # Monitor active tunnel until it drops or service stop is requested
            while not stop_event.is_set():
                st = tunnel_status(state_dir, name=eff_name)
                if not st.get("running"):
                    break
                if time.monotonic() - started_at >= 60.0:
                    backoff = backoff_initial
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)

            if not stop_event.is_set():
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, backoff_max)
    finally:
        with suppress(Exception):
            await tunnel_down(
                state_dir=state_dir,
                name=eff_name,
                unregister=True,
                local_node_id=local_node_id,
            )
    return {"status": "stopped", "name": eff_name, "cycles": cycles}
