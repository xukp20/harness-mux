"""Comprehensive code-level tests for M1 `hmux tunnel` (setup, up/down/status/list, safety & escape hatches)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from harness_mux import cli, config, nodes, rpc, tunnel


# ---------------------------------------------------------------------------
# 1. Port, identifier & SSH option validation (Safe-by-Default + Escape Hatch)
# ---------------------------------------------------------------------------


def test_validate_port_and_deterministic_candidate():
    assert tunnel.validate_port(2222) == 2222
    assert tunnel.validate_port(65535) == 65535
    assert tunnel.validate_port(22, allow_privileged=True) == 22
    for bad in (0, -1, 22, 1023, 65536, True, "not-a-port"):
        with pytest.raises(tunnel.TunnelUsageError):
            tunnel.validate_port(bad)  # type: ignore[arg-type]

    p1 = tunnel.deterministic_candidate_port("win-laptop:bridge-a")
    p2 = tunnel.deterministic_candidate_port("win-laptop:bridge-a")
    assert p1 == p2
    assert 22000 <= p1 <= 41999


def test_validate_tunnel_ssh_options_allowlist_and_escape_hatch():
    ok = config.validate_tunnel_ssh_options([
        "ServerAliveInterval=30",
        "ServerAliveCountMax=3",
        "ConnectTimeout=10",
    ])
    assert len(ok) == 3

    for dangerous in (
        ["ProxyCommand=evil"],
        ["LocalCommand=whoami"],
        ["PermitLocalCommand=yes"],
        ["RemoteForward=0.0.0.0:9999 127.0.0.1:22"],
        ["ClearAllForwardings=yes"],
        ["UnknownCustomKey=foo"],
    ):
        with pytest.raises(config.ConfigUsageError) as exc:
            config.validate_tunnel_ssh_options(dangerous, allow_unsafe=False)
        assert "--unsafe-ssh-options" in str(exc.value) or "safe allowlist" in str(exc.value).lower()

    # Escape hatch allows custom SSH options while still blocking control chars/newlines
    escaped = config.validate_tunnel_ssh_options(["ProxyJump=bastion", "SendEnv=LANG"], allow_unsafe=True)
    assert escaped == ["ProxyJump=bastion", "SendEnv=LANG"]
    with pytest.raises(config.ConfigUsageError):
        config.validate_tunnel_ssh_options(["ProxyJump=bad\nEvil=1"], allow_unsafe=True)


# ---------------------------------------------------------------------------
# 2. Cross-OS IPv4/IPv6 listener & sshd -T policy parsers
# ---------------------------------------------------------------------------


def test_parse_sshd_policy_output_modes():
    safe = tunnel.parse_sshd_policy_output("gatewayports no\nallowtcpforwarding yes\n")
    assert safe["verdict"] == "confirmed_safe"

    unsafe_gp = tunnel.parse_sshd_policy_output("gatewayports yes\nallowtcpforwarding yes\n")
    assert unsafe_gp["verdict"] == "confirmed_unsafe"
    assert unsafe_gp["directives"]["gatewayports"] == "yes"

    cs = tunnel.parse_sshd_policy_output("gatewayports clientspecified\nallowtcpforwarding remote\n")
    assert cs["verdict"] == "confirmed_safe"

    unsafe_fwd = tunnel.parse_sshd_policy_output("gatewayports no\nallowtcpforwarding no\n")
    assert unsafe_fwd["verdict"] == "forwarding_disabled"

    non_root = tunnel.parse_sshd_policy_output("")
    assert non_root["verdict"] == "unverifiable"


def test_linux_ss_netstat_and_proc_net_tcp_parsers():
    ss_out = (
        "LISTEN 0 128 127.0.0.1:22222 0.0.0.0:*\n"
        "LISTEN 0 128 [::1]:22222 [::]:*\n"
        "LISTEN 0 128 0.0.0.0:22223 0.0.0.0:*\n"
    )
    rows = tunnel.parse_linux_ss_listeners(ss_out, 22222)
    assert len(rows) == 2
    assert all(r["loopback"] for r in rows)

    exposed = tunnel.parse_linux_ss_listeners(ss_out, 22223)
    assert len(exposed) == 1
    assert exposed[0]["loopback"] is False

    ns_out = (
        "tcp        0      0 127.0.0.1:22222         0.0.0.0:*               LISTEN\n"
        "tcp6       0      0 :::22222                :::*                    LISTEN\n"
    )
    ns_rows = tunnel.parse_linux_netstat_listeners(ns_out, 22222)
    assert len(ns_rows) == 2
    assert any(not r["loopback"] for r in ns_rows)

    # /proc/net/tcp: port 22222 = 0x56CE; 127.0.0.1 = 0100007F; 0.0.0.0 = 00000000; LISTEN = 0A
    proc_v4 = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:56CE 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 12345\n"
        "   1: 00000000:56CE 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 12346\n"
    )
    p4 = tunnel.parse_proc_net_tcp(proc_v4, 22222, ipv6=False)
    assert len(p4) == 2
    assert p4[0]["loopback"] is True
    assert p4[1]["loopback"] is False

    # /proc/net/tcp6: ::1 = 00000000000000000000000001000000; :: = 32 zeros
    proc_v6 = (
        "  sl  local_address                         remote_address                        st\n"
        "   0: 00000000000000000000000001000000:56CE 00000000000000000000000000000000:0000 0A\n"
        "   1: 00000000000000000000000000000000:56CE 00000000000000000000000000000000:0000 0A\n"
    )
    p6 = tunnel.parse_proc_net_tcp(proc_v6, 22222, ipv6=True)
    assert len(p6) == 2
    assert p6[0]["loopback"] is True
    assert p6[1]["loopback"] is False


def test_macos_and_windows_listener_parsers():
    lsof_out = (
        "sshd    1234 user   10u  IPv4 0xabc 0t0  TCP 127.0.0.1:22222 (LISTEN)\n"
        "sshd    1234 user   11u  IPv6 0xdef 0t0  TCP [::1]:22222 (LISTEN)\n"
        "sshd    1234 user   12u  IPv4 0xghi 0t0  TCP *:22223 (LISTEN)\n"
    )
    assert all(r["loopback"] for r in tunnel.parse_macos_lsof_listeners(lsof_out, 22222))
    assert not tunnel.parse_macos_lsof_listeners(lsof_out, 22223)[0]["loopback"]

    mac_ns = (
        "tcp4       0      0  127.0.0.1.22222        *.*                    LISTEN\n"
        "tcp6       0      0  ::1.22222              *.*                    LISTEN\n"
        "tcp4       0      0  *.22223                *.*                    LISTEN\n"
    )
    assert len(tunnel.parse_macos_netstat_listeners(mac_ns, 22222)) == 2
    assert all(r["loopback"] for r in tunnel.parse_macos_netstat_listeners(mac_ns, 22222))
    assert not tunnel.parse_macos_netstat_listeners(mac_ns, 22223)[0]["loopback"]

    win_ns = (
        "  TCP    127.0.0.1:22222        0.0.0.0:0              LISTENING       4321\n"
        "  TCP    [::1]:22222            [::]:0                 LISTENING       4321\n"
        "  TCP    0.0.0.0:22223          0.0.0.0:0              LISTENING       4321\n"
    )
    w_ok = tunnel.parse_windows_netstat_listeners(win_ns, 22222)
    assert len(w_ok) == 2 and all(r["loopback"] for r in w_ok)
    w_bad = tunnel.parse_windows_netstat_listeners(win_ns, 22223)
    assert len(w_bad) == 1 and not w_bad[0]["loopback"]


# ---------------------------------------------------------------------------
# 3. ~/.ssh/config conflict scanning & authorized_keys Direction 2 dedup
# ---------------------------------------------------------------------------


def test_scan_ssh_config_conflicts_and_authorized_keys(tmp_path: Path):
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    inc = ssh_dir / "extra.conf"
    inc.write_text("Host win-tunnel\n  HostName 127.0.0.1\n  RemoteForward 9000 127.0.0.1:9000\n", encoding="utf-8")
    cfg = ssh_dir / "config"
    cfg.write_bytes(b"Include extra.conf\r\nMatch host *\r\n  ForwardAgent no\r\n")

    scan = tunnel.scan_ssh_config_conflicts(cfg, "win-tunnel")
    assert bool(scan["conflicts"]) is True
    assert bool(scan["complexRules"]) is True
    assert bool(scan["inheritedForwards"]) is True
    assert scan["canAutoEdit"] is False

    # authorized_keys Direction 2 blob dedup & options conflict
    pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyBlob1234567890abcdef bridge@host"
    p1 = tunnel.plan_authorized_keys_append("", pub)
    assert p1["action"] == "append"
    assert 'restrict,pty,from="127.0.0.1,::1,::ffff:127.0.0.1"' in p1["line"]

    p2 = tunnel.plan_authorized_keys_append(p1["line"] + "\n", pub)
    assert p2["action"] == "unchanged"

    # Same key blob without restrictions triggers conflict warning rather than duplicate append
    p3 = tunnel.plan_authorized_keys_append(pub + "\n", pub)
    assert p3["action"] == "conflict"


# ---------------------------------------------------------------------------
# 4. Adaptive `tunnel setup`: dry-run, deterministic planHash, consent gate
# ---------------------------------------------------------------------------


def test_tunnel_setup_dry_run_deterministic_plan_hash_and_consent_gate(tmp_path: Path):
    state_dir = tmp_path / "state"
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()

    r1 = tunnel.run_tunnel_setup(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22345,
        local_port=22,
        dry_run=True,
        ssh_dir=ssh_dir,
        bridge_pubkey="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBridgeKeyBlob bridge@k8s",
        probe_bridge=False,
    )
    time.sleep(0.02)
    r2 = tunnel.run_tunnel_setup(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22345,
        local_port=22,
        dry_run=True,
        ssh_dir=ssh_dir,
        bridge_pubkey="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBridgeKeyBlob bridge@k8s",
        probe_bridge=False,
    )
    assert r1["status"] == "dry_run"
    assert r1["planHash"] == r2["planHash"]
    assert not (state_dir / "tunnels" / "profiles.json").exists()

    # Non-TTY `--yes` WITHOUT `--accept-plan-hash` MUST be rejected!
    with pytest.raises(tunnel.TunnelUsageError) as exc:
        tunnel.run_tunnel_setup(
            state_dir=state_dir,
            bridge="k8s-gpu",
            name="win-pc",
            remote_port=22345,
            local_port=22,
            yes=True,
            ssh_dir=ssh_dir,
            bridge_pubkey="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBridgeKeyBlob bridge@k8s",
            probe_bridge=False,
            interactive_tty=False,
        )
    assert "--accept-plan-hash" in str(exc.value)

    # Non-TTY `--yes` WITH mismatched hash MUST be rejected!
    with pytest.raises(tunnel.TunnelUsageError):
        tunnel.run_tunnel_setup(
            state_dir=state_dir,
            bridge="k8s-gpu",
            name="win-pc",
            remote_port=22345,
            local_port=22,
            yes=True,
            accept_plan_hash="deadbeef",
            ssh_dir=ssh_dir,
            bridge_pubkey="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBridgeKeyBlob bridge@k8s",
            probe_bridge=False,
            interactive_tty=False,
        )

    # Non-TTY `--yes --accept-plan-hash <exact>` applies cleanly with print_ssh_config=True
    applied = tunnel.run_tunnel_setup(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22345,
        local_port=22,
        yes=True,
        accept_plan_hash=r1["planHash"],
        print_ssh_config=True,
        ssh_dir=ssh_dir,
        bridge_pubkey="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBridgeKeyBlob bridge@k8s",
        probe_bridge=False,
        interactive_tty=False,
    )
    assert applied["status"] in {"changed", "unchanged", "applied", "incomplete"}
    assert "win-pc" in tunnel.load_profiles(state_dir)
    if applied["status"] == "incomplete":
        assert cli.status_code(applied) == 4


# ---------------------------------------------------------------------------
# 5. Ephemeral bridge registration (`registered-nodes.json`) & NodeRegistry merge
# ---------------------------------------------------------------------------


def test_ephemeral_tunnel_registration_security_and_readonly_merge(tmp_path: Path):
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.json"
    config.save_node_config("manual-box", {"transport": "ssh", "target": "manual-ssh"}, config_path=cfg_path)

    # 1. Blocked by default when allowTunnelRegistration is False
    with pytest.raises(tunnel.TunnelUsageError) as exc:
        tunnel.register_ephemeral_tunnel(
            state_dir=state_dir,
            configured_nodes={"manual-box": {"transport": "ssh", "target": "manual-ssh"}},
            allow_tunnel_registration=False,
            authorized_slots={},
            name="win-ephem",
            remote_port=22444,
            remote_user="alice",
            request_id="req-1",
            epoch=100,
        )
    assert "allowTunnelRegistration" in str(exc.value) or "disabled" in str(exc.value).lower()

    # 2. Cannot overwrite a manually configured node in config.json!
    with pytest.raises(tunnel.TunnelUsageError):
        tunnel.register_ephemeral_tunnel(
            state_dir=state_dir,
            configured_nodes={"manual-box": {"transport": "ssh", "target": "manual-ssh"}},
            allow_tunnel_registration=True,
            authorized_slots={},
            name="manual-box",
            remote_port=22444,
            remote_user="alice",
            request_id="req-2",
            epoch=100,
        )

    # 3. Succeeds into registered-nodes.json with SHA-256 token hash (no plaintext token on disk!)
    reg = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={"manual-box": {"transport": "ssh", "target": "manual-ssh"}},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="win-ephem",
        remote_port=22444,
        remote_user="alice",
        remote_os="windows",
        request_id="req-3",
        epoch=100,
    )
    tok = reg["registrationToken"]
    assert tok and len(tok) >= 24
    raw_disk = (state_dir / "tunnels" / "registered-nodes.json").read_text(encoding="utf-8")
    assert tok not in raw_disk

    # 4. Lost-response recovery with exact same (requestId, epoch) returns a working token
    reg_retry = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={"manual-box": {"transport": "ssh", "target": "manual-ssh"}},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="win-ephem",
        remote_port=22444,
        remote_user="alice",
        remote_os="windows",
        request_id="req-3",
        epoch=100,
    )
    tok2 = reg_retry["registrationToken"]
    assert reg_retry.get("recovered") is True

    # 5. NodeRegistry merges registered-nodes.json read-only without touching config.json
    registry = nodes.NodeRegistry.load(state_dir=str(state_dir), config_path=str(cfg_path))
    ephem_spec = registry.get("win-ephem")
    assert ephem_spec.ephemeral_tunnel is True
    assert ephem_spec.tunnel_port == 22444
    assert ephem_spec.source == "tunnel-registry"
    assert "win-ephem" not in json.loads(cfg_path.read_text(encoding="utf-8")).get("nodes", {})

    # 6. Deregister rejects wrong token, succeeds with valid token
    with pytest.raises(tunnel.TunnelUsageError):
        tunnel.deregister_ephemeral_tunnel(state_dir=state_dir, name="win-ephem", registration_token="wrong-token")

    dereg = tunnel.deregister_ephemeral_tunnel(state_dir=state_dir, name="win-ephem", registration_token=tok2)
    assert dereg["deregistered"] is True
    registry_after = nodes.NodeRegistry.load(state_dir=str(state_dir), config_path=str(cfg_path))
    assert "win-ephem" not in [n.name for n in registry_after.list_nodes()]


# ---------------------------------------------------------------------------
# 6. `tunnel up / status / list / down` (mocked spawn & bridge checks)
# ---------------------------------------------------------------------------


def _spawn_sleeper_factory(tmp_path: Path):
    """Spawn a harmless local Python sleeper process with tunnel-like args for lifecycle tests."""
    procs: list[subprocess.Popen] = []

    def _spawn(
        *,
        state_dir: Path,
        name: str,
        bridge: str,
        remote_port: int,
        local_port: int,
        ssh_options: list[str],
        isolated_ssh_config: bool,
    ):
        # Include the expected `-R 127.0.0.1:<r>:127.0.0.1:<l>` tokens in argv so `_process_matches_tunnel` verifies it!
        argv = [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "-R",
            f"127.0.0.1:{remote_port}:127.0.0.1:{local_port}",
        ]
        if isolated_ssh_config:
            iso = tunnel.tunnels_dir(state_dir) / f"{name}.ssh_config"
            iso.parent.mkdir(parents=True, exist_ok=True)
            iso.write_text("Host *\n  ExitOnForwardFailure yes\n", encoding="utf-8")
            argv.extend(["-F", str(iso)])
        popen_kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(argv, **popen_kw)
        procs.append(proc)
        import psutil
        created = float(psutil.Process(proc.pid).create_time())
        return proc.pid, created, argv

    return _spawn, procs


def test_tunnel_up_policy_blocks_and_escape_hatch_and_down_tombstone(tmp_path: Path):
    state_dir = tmp_path / "state"
    spawn_fn, procs = _spawn_sleeper_factory(tmp_path)
    try:
        # 1. Confirmed `GatewayPorts yes` blocks by default with actionable remediation
        with pytest.raises(tunnel.TunnelUsageError) as exc:
            asyncio.run(
                tunnel.tunnel_up(
                    state_dir=state_dir,
                    bridge="k8s-gpu",
                    name="t-unsafe",
                    remote_port=22501,
                    local_port=22,
                    check_local_port_fn=lambda port: True,
                    probe_bridge_fn=lambda bridge, ssh_options=None: {
                        "verdict": "confirmed_unsafe",
                        "gatewayPorts": "yes",
                        "allowTcpForwarding": "yes",
                        "issues": ["GatewayPorts is yes"],
                    },
                    spawn_fn=spawn_fn,
                )
            )
        assert "--allow-non-loopback" in str(exc.value) or "--skip-bridge-checks" in str(exc.value)

        # 2. Escape hatch `--allow-non-loopback` allows startup cleanly and records warning
        up_escaped = asyncio.run(
            tunnel.tunnel_up(
                state_dir=state_dir,
                bridge="k8s-gpu",
                name="t-unsafe",
                remote_port=22501,
                local_port=22,
                allow_non_loopback=True,
                isolated_ssh_config=True,
                check_local_port_fn=lambda port: True,
                probe_bridge_fn=lambda bridge, ssh_options=None: {
                    "verdict": "confirmed_unsafe",
                    "gatewayPorts": "yes",
                    "allowTcpForwarding": "yes",
                    "issues": ["GatewayPorts is yes"],
                },
                verify_loopback_fn=lambda bridge, port, ssh_options=None: {
                    "verified": True,
                    "loopbackOnly": False,
                    "listeners": [{"address": "0.0.0.0", "port": port, "isLoopback": False}],
                },
                spawn_fn=spawn_fn,
            )
        )
        assert up_escaped["status"] == "running"
        assert up_escaped["isolatedSshConfig"] is True
        assert (state_dir / "tunnels" / "t-unsafe.ssh_config").is_file()
        assert "ClearAllForwardings" not in (state_dir / "tunnels" / "t-unsafe.ssh_config").read_text(encoding="utf-8")

        # Status & list show running tunnel without leaking registrationToken
        st = tunnel.tunnel_status(state_dir, name="t-unsafe")
        assert st["running"] is True
        assert "registrationToken" not in st
        lst = tunnel.tunnel_list(state_dir)
        assert any(t["name"] == "t-unsafe" for t in lst["tunnels"])

        down = asyncio.run(tunnel.tunnel_down(state_dir=state_dir, name="t-unsafe"))
        assert down["status"] == "stopped"

        # 3. Non-root `unverifiable` proceeds to post-bind check; if post-bind finds 0.0.0.0, auto-tears down!
        with pytest.raises(tunnel.TunnelUsageError) as exc_post:
            asyncio.run(
                tunnel.tunnel_up(
                    state_dir=state_dir,
                    bridge="k8s-gpu",
                    name="t-nonloop",
                    remote_port=22502,
                    local_port=22,
                    check_local_port_fn=lambda port: True,
                    probe_bridge_fn=lambda bridge, ssh_options=None: {
                        "verdict": "unverifiable",
                        "reason": "non-root sshd -T unavailable",
                    },
                    verify_loopback_fn=lambda bridge, port, ssh_options=None: {
                        "verified": True,
                        "loopbackOnly": False,
                        "listeners": [{"address": "0.0.0.0", "port": port, "loopback": False}],
                        "nonLoopback": [{"address": "0.0.0.0", "port": port, "loopback": False}],
                    },
                    spawn_fn=spawn_fn,
                )
            )
        assert exc_post.value.error_code == "non_loopback_bind"

        # 4. v0.7.x bridge (no tunnel.register capability): warns by default, fails on --require-register
        async def _old_bridge_rpc(op, args, **kwargs):
            if op == "ping":
                return {"version": "0.7.1", "capabilities": {}}
            raise RuntimeError("unexpected")

        with pytest.raises(tunnel.TunnelUsageError) as exc_req:
            asyncio.run(
                tunnel.tunnel_up(
                    state_dir=state_dir,
                    bridge="old-bridge",
                    name="t-old",
                    remote_port=22503,
                    local_port=22,
                    register_as="win-node",
                    require_register=True,
                    skip_bridge_checks=True,
                    check_local_port_fn=lambda port: True,
                    spawn_fn=spawn_fn,
                    bridge_rpc_fn=_old_bridge_rpc,
                )
            )
        assert exc_req.value.error_code == "register_failed"

        # 5. Registered tunnel whose bridge becomes unreachable during `down` writes `deregister_pending` tombstone
        async def _flaky_bridge_rpc(op, args, **kwargs):
            if op == "ping":
                return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
            if op == "tunnel.register":
                return {"registrationToken": "secret-tok-1234567890123456", "fingerprint": "fp-1"}
            if op == "tunnel.deregister":
                raise OSError("bridge offline")
            raise RuntimeError(op)

        up_reg = asyncio.run(
            tunnel.tunnel_up(
                state_dir=state_dir,
                bridge="k8s-gpu",
                name="t-reg",
                remote_port=22504,
                local_port=22,
                register_as="win-node",
                skip_bridge_checks=True,
                check_local_port_fn=lambda port: True,
                spawn_fn=spawn_fn,
                bridge_rpc_fn=_flaky_bridge_rpc,
            )
        )
        assert up_reg["registeredAs"] == "win-node"
        assert "registrationToken" not in up_reg

        down_pending = asyncio.run(
            tunnel.tunnel_down(state_dir=state_dir, name="t-reg", bridge_rpc_fn=_flaky_bridge_rpc)
        )
        assert down_pending["status"] == "deregister_pending"
        assert cli.status_code(down_pending) == 1
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()


def test_tunnel_rpc_dispatch_without_codex_binary(tmp_path: Path, monkeypatch):
    """`tunnel.register` and `tunnel.deregister` RPCs must succeed even on hosts with no codex binary."""
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.json"
    config.save_config_fields(allow_tunnel_registration=True, config_path=cfg_path)
    monkeypatch.setenv("PATH", "")

    res = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "tunnel.register",
                "requestId": "rpc-reg-1",
                "args": {
                    "stateDir": str(state_dir),
                    "configFile": str(cfg_path),
                    "name": "mac-tunnel",
                    "remotePort": 22600,
                    "remoteUser": "bob",
                    "remoteOs": "posix",
                    "epoch": 42,
                },
            }
        )
    )
    assert res["registered"] is True
    tok = res["registrationToken"]

    dereg = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "tunnel.deregister",
                "args": {
                    "stateDir": str(state_dir),
                    "configFile": str(cfg_path),
                    "name": "mac-tunnel",
                    "registrationToken": tok,
                },
            }
        )
    )
    assert dereg["deregistered"] is True


@pytest.mark.parametrize(
    "saved, desired, ssh, supervisor, actual, code",
    [
        ("failed", "stopped", False, False, "failed", 3),
        ("failed", "stopped", False, True, "failed", 3),
        ("failed", "stopped", True, False, "running", 0),
        ("failed", "running", False, True, "reconnecting", 0),
        ("running", "running", False, False, "stale", 0),
        ("stopped", "stopped", False, False, "stopped", 0),
        ("deregister_pending", "stopped", True, False, "deregister_pending", 1),
        ("cleanup_pending", "stopped", False, True, "cleanup_pending", 1),
    ],
)
def test_tunnel_failure_projection(tmp_path, monkeypatch, saved, desired, ssh, supervisor, actual, code):
    monkeypatch.setattr(tunnel, "_process_matches_tunnel",
                        lambda *a, is_supervisor=False, **kw: supervisor if is_supervisor else ssh)
    record = {
        "name": "demo", "bridge": "b", "remotePort": 22101, "localPort": 22,
        "status": saved, "desired": desired, "lastError": "Bridge safety policy blocked reconnect",
        "registrationToken": "private", "argv": ["private"],
    }
    for path in (tunnel.tunnels_dir_path(tmp_path) / "demo.json", tunnel._tunnel_state_path(tmp_path, "demo")):
        path.write_text(json.dumps(record), encoding="utf-8")
        before = path.stat().st_mtime_ns
        report = tunnel.tunnel_status(tmp_path, "demo")
        aggregate = tunnel.tunnel_list(tmp_path)
        assert aggregate["tunnels"] == [report]
        assert report["status"] == actual and report["running"] is ssh
        assert report["supervisorRunning"] is supervisor
        assert cli.status_code(report) == code and cli.status_code(aggregate) == 0
        assert "private" not in json.dumps(report)
        for display in (tunnel.format_tunnel_status_text(report), tunnel.format_tunnel_list_text(aggregate)):
            assert f"[{actual}]" in display and f"desired={desired}" in display
            assert record["lastError"] in display
        assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("cause", ["ssh", "policy", "non_loopback_bind", "superseded"])
async def test_tunnel_watcher_preserves_permanent_failure(tmp_path, monkeypatch, cause):
    path = tunnel._tunnel_state_path(tmp_path, "demo")
    log = tmp_path / "ssh.log"
    record = {
        "name": "demo", "bridge": "b", "remotePort": 22101, "localPort": 22, "epoch": 1,
        "desired": "running", "status": "reconnecting", "logPath": str(log),
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    if cause == "ssh":
        log.write_text("Permission denied", encoding="utf-8")
    if cause == "superseded":
        def rotate_epoch(*args):
            path.write_text(json.dumps({**record, "epoch": 2}), encoding="utf-8")
            return "permission denied"
        monkeypatch.setattr(tunnel, "_tail_log", rotate_epoch)

    def spawn(**kwargs):
        assert cause == "non_loopback_bind"
        raise tunnel.TunnelUsageError("Unexpected bind", error_code=cause)

    outcome = await tunnel.run_tunnel_watcher(
        tmp_path, "demo", backoff_initial=0, max_cycles=1, check_local_port_fn=lambda port: True,
        probe_bridge_fn=lambda bridge, **kwargs: {"verdict": "confirmed_unsafe" if cause == "policy" else "confirmed_safe"},
        spawn_fn=spawn,
    )
    status = tunnel.tunnel_status(tmp_path, "demo")
    if cause == "superseded":
        assert status["epoch"] == 2 and status["desired"] == "running" and status["status"] == "stale"
    else:
        assert status["status"] == outcome["status"] == "failed"
        assert status["desired"] == "stopped" and status["lastError"] == outcome["error"]
