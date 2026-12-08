"""Unit tests for opt-in user-level OS autostart (`hmux tunnel autostart`) across macOS, Windows, and Linux."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import plistlib
import xml.etree.ElementTree as ET

import pytest

from harness_mux import cli, tunnel
from harness_mux import tunnel_autostart as ta


def test_autostart_name_validation_rejects_traversal_and_injection():
    assert ta.validate_autostart_name("win-laptop_01.prod") == "win-laptop_01.prod"
    for bad in ("", "../evil", "a/b", "a\\b", "-leading", "bad name", "bad;cmd"):
        with pytest.raises(tunnel.TunnelUsageError):
            ta.validate_autostart_name(bad)


def test_autostart_dry_run_renders_valid_artifacts_for_all_three_os(tmp_path: Path):
    state_dir = tmp_path / "state"
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # 1. macOS launchd plist
    mac_plan = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="mac-studio",
        remote_port=22701,
        local_port=22,
        dry_run=True,
        platform_override="macos",
        home=fake_home,
    )
    assert mac_plan["status"] == "dry_run"
    assert mac_plan["manager"] == "launchd"
    parsed_plist = plistlib.loads(mac_plan["artifactContent"].encode("utf-8"))
    assert parsed_plist["Label"] == "io.harness-mux.tunnel.mac-studio"
    assert parsed_plist["RunAtLoad"] is True
    assert parsed_plist["KeepAlive"] is True
    assert "_tunnel-service" in parsed_plist["ProgramArguments"]

    # Deterministic planHash across repeated dry-runs
    mac_plan2 = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="mac-studio",
        remote_port=22701,
        local_port=22,
        dry_run=True,
        platform_override="macos",
        home=fake_home,
    )
    assert mac_plan["planHash"] == mac_plan2["planHash"]

    # 2. Windows Task Scheduler UTF-16 XML (user-level LeastPrivilege, Hidden=true, battery-safe)
    win_plan = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22702,
        local_port=22,
        dry_run=True,
        platform_override="windows",
        home=fake_home,
    )
    assert win_plan["manager"] == "task-scheduler"
    assert win_plan["serviceId"] == "\\HarnessMux\\Tunnel-win-pc"
    root = ET.fromstring(win_plan["artifactContent"])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:RunLevel", ns).text == "LeastPrivilege"
    assert root.find(".//t:Hidden", ns).text == "true"
    assert root.find(".//t:DisallowStartIfOnBatteries", ns).text == "false"
    assert root.find(".//t:StopIfGoingOnBatteries", ns).text == "false"
    assert "_tunnel-service" in root.find(".//t:Arguments", ns).text

    # 3. Linux systemd --user service unit
    lin_plan = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="linux-box",
        remote_port=22703,
        local_port=22,
        dry_run=True,
        platform_override="linux",
        home=fake_home,
    )
    assert lin_plan["manager"] == "systemd-user"
    assert "Restart=always" in lin_plan["artifactContent"]
    assert "_tunnel-service" in lin_plan["artifactContent"]
    assert not list(fake_home.rglob("*"))  # dry-run writes nothing!


def test_autostart_install_status_uninstall_macos_windows_linux_mocked(tmp_path: Path):
    state_dir = tmp_path / "state"
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Non-TTY without --yes MUST be rejected
    with pytest.raises(tunnel.TunnelUsageError) as exc:
        ta.install_tunnel_autostart(
            state_dir=state_dir,
            bridge="k8s-gpu",
            name="mac-auto",
            remote_port=22710,
            platform_override="macos",
            home=fake_home,
            interactive_tty=False,
        )
    assert exc.value.error_code == "consent_required"

    # Mismatched --accept-plan-hash MUST be rejected
    with pytest.raises(tunnel.TunnelUsageError) as exc_hash:
        ta.install_tunnel_autostart(
            state_dir=state_dir,
            bridge="k8s-gpu",
            name="mac-auto",
            remote_port=22710,
            yes=True,
            accept_plan_hash="0000deadbeef0000",
            platform_override="macos",
            home=fake_home,
        )
    assert exc_hash.value.error_code == "plan_hash_mismatch"

    # 1. macOS install -> status -> uninstall leaves zero residue
    mac_cmds: list[list[str]] = []

    def _mac_run(argv: list[str], **_kw):
        mac_cmds.append(argv)
        if argv[:2] == ["launchctl", "print"]:
            return (0, "state = running\n", "")
        return (0, "", "")

    plan = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="mac-auto",
        remote_port=22710,
        dry_run=True,
        platform_override="macos",
        home=fake_home,
    )
    installed = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="mac-auto",
        remote_port=22710,
        yes=True,
        accept_plan_hash=plan["planHash"],
        platform_override="macos",
        home=fake_home,
        run_cmd_fn=_mac_run,
    )
    assert installed["installed"] is True and installed["started"] is True
    plist_file = Path(installed["artifactPath"])
    assert plist_file.is_file()

    st = ta.autostart_status(state_dir, name="mac-auto", platform_override="macos", home=fake_home, run_cmd_fn=_mac_run)
    assert st["installed"] is True and st["active"] is True

    uninst = asyncio.run(
        ta.uninstall_tunnel_autostart(
            state_dir=state_dir,
            name="mac-auto",
            platform_override="macos",
            home=fake_home,
            run_cmd_fn=_mac_run,
        )
    )
    assert uninst["removedService"] is True and uninst["removedSpec"] is True
    assert not plist_file.exists()
    assert not (state_dir / "tunnels" / "autostart-mac-auto.json").exists()

    # Idempotent second uninstall reports alreadyAbsent=True
    uninst2 = asyncio.run(
        ta.uninstall_tunnel_autostart(
            state_dir=state_dir,
            name="mac-auto",
            platform_override="macos",
            home=fake_home,
            run_cmd_fn=_mac_run,
        )
    )
    assert uninst2["alreadyAbsent"] is True

    # 2. Windows install -> status -> uninstall
    win_tasks: dict[str, bool] = {}

    def _win_run(argv: list[str], **_kw):
        if argv[:2] == ["schtasks", "/Create"]:
            tn = argv[argv.index("/TN") + 1]
            win_tasks[tn] = False
            return (0, "SUCCESS", "")
        if argv[:2] == ["schtasks", "/Run"]:
            tn = argv[argv.index("/TN") + 1]
            win_tasks[tn] = True
            return (0, "SUCCESS", "")
        if argv[:2] == ["schtasks", "/Query"]:
            tn = argv[argv.index("/TN") + 1]
            if tn not in win_tasks:
                return (1, "", "ERROR: The system cannot find the file specified.")
            return (0, f"Status: {'Running' if win_tasks[tn] else 'Ready'}\n", "")
        if argv[:2] == ["schtasks", "/End"]:
            tn = argv[argv.index("/TN") + 1]
            if tn in win_tasks:
                win_tasks[tn] = False
            return (0, "", "")
        if argv[:2] == ["schtasks", "/Delete"]:
            tn = argv[argv.index("/TN") + 1]
            if tn in win_tasks:
                del win_tasks[tn]
                return (0, "SUCCESS", "")
            return (1, "", "ERROR: The system cannot find the file specified.")
        return (0, "", "")

    w_inst = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-auto",
        remote_port=22711,
        yes=True,
        platform_override="windows",
        home=fake_home,
        run_cmd_fn=_win_run,
    )
    assert w_inst["installed"] is True and w_inst["started"] is True
    assert "\\HarnessMux\\Tunnel-win-auto" in win_tasks
    # Temp XML must have been cleaned up immediately
    assert not list((state_dir / "tunnels").glob(".autostart-*.xml"))

    w_st = ta.autostart_status(state_dir, name="win-auto", platform_override="windows", home=fake_home, run_cmd_fn=_win_run)
    assert w_st["installed"] is True and w_st["active"] is True

    w_un = asyncio.run(
        ta.uninstall_tunnel_autostart(
            state_dir=state_dir,
            name="win-auto",
            platform_override="windows",
            home=fake_home,
            run_cmd_fn=_win_run,
        )
    )
    assert w_un["removedService"] is True
    assert "\\HarnessMux\\Tunnel-win-auto" not in win_tasks

    # 3. Linux container without systemd --user bus degrades gracefully with warning (never crashes)
    def _no_systemd(argv: list[str], **_kw):
        return (1, "", "Failed to connect to bus: No medium found")

    l_inst = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="lin-auto",
        remote_port=22712,
        yes=True,
        platform_override="linux",
        home=fake_home,
        run_cmd_fn=_no_systemd,
    )
    assert l_inst["installed"] is True
    assert l_inst["activated"] is False
    assert l_inst.get("warnings")
    assert Path(l_inst["artifactPath"]).is_file()
    asyncio.run(
        ta.uninstall_tunnel_autostart(
            state_dir=state_dir,
            name="lin-auto",
            platform_override="linux",
            home=fake_home,
            run_cmd_fn=_no_systemd,
        )
    )
    assert not Path(l_inst["artifactPath"]).exists()


def test_cli_tunnel_autostart_dry_run_text_and_json(tmp_path: Path, capsys):
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.json"
    rc = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "tunnel", "autostart", "install",
        "--bridge", "k8s-gpu",
        "--name", "cli-test",
        "--remote-port", "22720",
        "--dry-run",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "dry_run"
    assert out["planHash"]

    rc_text = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "tunnel", "autostart", "install",
        "--bridge", "k8s-gpu",
        "--name", "cli-test",
        "--remote-port", "22720",
        "--dry-run",
        "--format", "text",
    ])
    assert rc_text == 0
    txt = capsys.readouterr().out
    assert "Generated Service Artifact" in txt
