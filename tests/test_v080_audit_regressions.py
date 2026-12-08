"""Targeted regression tests locking every Blocker and Major fixed during the v0.8.0 pre-release audit."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from harness_mux import cli, config, gc, nodes, rpc, state, tunnel
from harness_mux import tunnel_autostart as ta
from harness_mux.drivers import (
    DriverRegistry,
    SessionOverlayStore,
    UnsupportedCapabilityError,
)
from harness_mux.drivers import runner as drv_runner
from harness_mux.drivers import wait as drv_wait
from harness_mux.inbox import CursorStore


def test_blocker1_tunnel_up_fails_closed_when_loopback_unverified_and_supports_win_fallback(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    terminated: list[int] = []
    # Spawn a real short-lived harmless python sleeper process so psutil sees it alive
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(15)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    try:
        def _fake_spawn(**kw):
            return sleeper.pid, time.time(), ["ssh", "-R", "127.0.0.1:22901:127.0.0.1:22", "--", "bridge"]

        def _fake_term(pid, created, **kw):
            terminated.append(pid)
            sleeper.terminate()
            sleeper.wait(timeout=5)
            return True

        monkeypatch.setattr(tunnel, "_terminate_pid_tree", _fake_term)
        with pytest.raises(tunnel.TunnelUsageError) as exc:
            asyncio.run(
                tunnel.tunnel_up(
                    state_dir=state_dir,
                    bridge="bridge-host",
                    name="unverified-test",
                    remote_port=22901,
                    connect_timeout=0.5,
                    check_local_port_fn=lambda _p: True,
                    probe_bridge_fn=lambda _b, **kw: {"ok": True, "verdict": "unverifiable"},
                    verify_loopback_fn=lambda _b, _p, **kw: {"ok": False, "verified": False, "listeners": [], "nonLoopback": [], "error": "probe failed"},
                    spawn_fn=_fake_spawn,
                )
            )
        assert exc.value.error_code == "loopback_unverified"
        assert "--skip-bridge-checks" in str(exc.value)
        assert sleeper.pid in terminated
    finally:
        if sleeper.poll() is None:
            sleeper.kill()

    # Verify Windows PowerShell probe is tried first, then netstat -ano fallback activates
    calls: list[list[str] | None] = []

    def _fake_probe(bridge, script, *, remote_cmd=None, **kw):
        calls.append(remote_cmd)
        if remote_cmd is None:
            return (1, "", "'sh' is not recognized")
        if remote_cmd and remote_cmd[0] == "powershell":
            return (1, "", "powershell unavailable")
        return (0, "  TCP    127.0.0.1:22901        0.0.0.0:0              LISTENING       1234\n", "")

    monkeypatch.setattr(tunnel, "_run_bridge_probe", _fake_probe)
    v = tunnel.verify_bridge_loopback_listeners("win-bridge", 22901)
    assert v["ok"] is True and v["verified"] is True and v["bridgeOs"] == "windows"
    assert calls[0] is None and calls[1][0] == "powershell" and calls[2] == ["netstat", "-ano"]

    # Verify --connect-timeout flows into SSH argv
    argv = tunnel.build_tunnel_ssh_argv(bridge="b", remote_port=22901, local_port=22, connect_timeout=12.0)
    assert "ConnectTimeout=12" in argv


def test_blocker2_cli_tunnel_watch_awaits_watcher_and_reconnect_enforces_safety(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    awaited = False

    async def _fake_watcher(sdir, name):
        nonlocal awaited
        awaited = True
        return {"name": name, "status": "stopped"}

    monkeypatch.setattr(cli, "run_tunnel_watcher", _fake_watcher)
    args = cli.parser().parse_args(["--state-dir", str(state_dir), "_tunnel-watch", "--name", "t1"])
    res = asyncio.run(cli.run(args))
    assert awaited is True
    assert res == {"name": "t1", "status": "stopped"}

    # Watcher reconnect must refuse confirmed_unsafe bridge and mark failed
    tpath = tunnel._tunnel_state_path(state_dir, "t-unsafe")
    state.atomic_json(
        tpath,
        {
            "name": "t-unsafe",
            "bridge": "b-unsafe",
            "remotePort": 22902,
            "localPort": 22,
            "pid": 9999999,
            "created": 1.0,
            "epoch": 1,
            "desired": "running",
            "sshOptions": [],
            "isolatedSshConfig": False,
            "allowNonLoopback": False,
            "skipBridgeChecks": False,
            "status": "running",
            "logPath": str(tunnel._tunnel_log_path(state_dir, "t-unsafe")),
        },
    )
    spawn_called = False

    def _never_spawn(**kw):
        nonlocal spawn_called
        spawn_called = True
        raise AssertionError("Should not spawn on confirmed_unsafe bridge")

    wres = asyncio.run(
        tunnel.run_tunnel_watcher(
            state_dir,
            "t-unsafe",
            backoff_initial=0.01,
            backoff_max=0.02,
            check_local_port_fn=lambda _p: True,
            probe_bridge_fn=lambda _b, **kw: {"ok": True, "verdict": "confirmed_unsafe"},
            spawn_fn=_never_spawn,
        )
    )
    assert wres["status"] == "failed"
    assert spawn_called is False
    saved = state.read_json(tpath)
    assert saved["status"] == "failed" and saved["desired"] == "stopped"


def test_blocker3_duplicate_tunnel_up_redacts_token_and_register_requires_ownership(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    # 1. Ownership check on register_ephemeral_tunnel
    r1 = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="win-pc",
        remote_port=22903,
        remote_user="alice",
        request_id="req-1",
        epoch=1,
        origin_node="host-a",
    )
    tok1 = r1["registrationToken"]
    # Another caller with same spec but no token & different request_id MUST be rejected
    with pytest.raises(tunnel.TunnelUsageError) as exc:
        tunnel.register_ephemeral_tunnel(
            state_dir=state_dir,
            configured_nodes={},
            allow_tunnel_registration=True,
            authorized_slots={},
            name="win-pc",
            remote_port=22903,
            remote_user="alice",
            request_id="req-hijack",
            epoch=2,
            origin_node="host-b",
        )
    assert exc.value.error_code == "tunnel_already_registered"
    # Wrong origin_node even with same requestId/epoch MUST be rejected
    with pytest.raises(tunnel.TunnelUsageError):
        tunnel.register_ephemeral_tunnel(
            state_dir=state_dir,
            configured_nodes={},
            allow_tunnel_registration=True,
            authorized_slots={},
            name="win-pc",
            remote_port=22903,
            remote_user="alice",
            request_id="req-1",
            epoch=1,
            origin_node="host-evil",
        )
    # Valid recovery by same origin_node + request_id + epoch succeeds
    rec = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="win-pc",
        remote_port=22903,
        remote_user="alice",
        request_id="req-1",
        epoch=1,
        origin_node="host-a",
    )
    assert rec["recovered"] is True
    # Valid renewal with current token succeeds
    ren = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="win-pc",
        remote_port=22903,
        remote_user="alice",
        request_id="req-2",
        epoch=2,
        origin_node="host-a",
        registration_token=rec["registrationToken"],
    )
    assert ren["registered"] is True and ren["recovered"] is False

    # 2. Duplicate tunnel_up redacts registrationToken & argv
    tpath = tunnel._tunnel_state_path(state_dir, "dup-test")
    state.atomic_json(
        tpath,
        {
            "name": "dup-test",
            "bridge": "b1",
            "remotePort": 22904,
            "localPort": 22,
            "pid": 12345,
            "created": 100.0,
            "registrationToken": "htok-super-secret",
            "argv": ["ssh", "secret"],
            "status": "running",
        },
    )
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: True)
    dup = asyncio.run(
        tunnel.tunnel_up(
            state_dir=state_dir,
            bridge="b1",
            name="dup-test",
            remote_port=22904,
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
        )
    )
    assert dup["status"] == "already_running"
    assert "registrationToken" not in dup
    assert "argv" not in dup


def test_blocker4_windows_batch_wrapper_refuses_cmd_exe_fallback(tmp_path: Path):
    if os.name != "nt":
        pytest.skip("Windows-specific batch wrapper safety check")
    unknown_bat = tmp_path / "arbitrary.cmd"
    unknown_bat.write_text("@echo off\necho %*\n", encoding="utf-8")
    with pytest.raises(config.ConfigUsageError, match="cmd.exe"):
        drv_runner.resolve_executable_argv(str(unknown_bat), ["--model", "x & calc.exe"])


def test_blocker5_portable_install_and_wheel_launcher_smoke(tmp_path: Path):
    # Verify build_hmux_subprocess_argv uses scripts/run.py in source/portable layout
    argv = state.build_hmux_subprocess_argv(["_driver-run", "spec.json"])
    assert any(part.endswith("run.py") for part in argv)

    # Portable install smoke test: install into isolated dir (skip-deps) and execute a detached mock Claude turn
    repo_root = Path(__file__).resolve().parents[1]
    portable_dir = tmp_path / "portable-hmux"
    state_dir = tmp_path / "p-state"
    bus_dir = tmp_path / "p-bus"
    cfg_path = tmp_path / "p-cfg.json"
    mock_claude = tmp_path / "mock_claude.py"
    mock_claude.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'port-sess-1'}), flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'port-sess-1','result':'PORTABLE_OK'}), flush=True)\n",
        encoding="utf-8",
    )
    # Copy portable tree via install.py helper
    import importlib.util

    spec = importlib.util.spec_from_file_location("install_mod", repo_root / "scripts" / "install.py")
    assert spec and spec.loader
    install_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(install_mod)
    install_mod.copy_source(repo_root, portable_dir)

    # Verify portable docs include all linked harnesses & diagrams and ZERO broken relative links (Major 12)
    assert (portable_dir / "CHANGELOG.md").is_file()
    assert (portable_dir / "docs" / "harnesses" / "claude.md").is_file()
    assert (portable_dir / "docs" / "zh-CN" / "harnesses" / "claude.md").is_file()
    assert (portable_dir / "assets" / "diagrams" / "en" / "overview-architecture.png").is_file()
    import re
    for md in portable_dir.rglob("*.md"):
        text = md.read_text(encoding="utf-8")
        for m in re.finditer(r'(?:\]\(|src=")([^")]+)[")"]', text):
            href = m.group(1).strip()
            if href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel = href.split("#", 1)[0]
            if not rel:
                continue
            assert (md.parent / rel).exists(), f"Broken link {href!r} in portable {md.relative_to(portable_dir)}"

    # Run `scripts/run.py` with clean PYTHONPATH to verify `_driver-run` child resolves portable src/
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HMUX_CLAUDE_BINARY"] = str(mock_claude)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(portable_dir / "scripts" / "run.py"),
            "--config-file", str(cfg_path),
            "--state-dir", str(state_dir),
            "--bus-dir", str(bus_dir),
            "create",
            "--harness", "claude",
            "--cwd", str(tmp_path),
            "--message", "hello portable",
            "--wait",
            "--timeout", "20",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["status"] == "completed"
    assert data["lastAssistantPreview"] == "PORTABLE_OK"


def test_blocker6_windows_autostart_stops_old_pid_on_reinstall_and_checks_260_limit(tmp_path: Path):
    state_dir = tmp_path / "state"
    stopped_pids: list[int] = []
    spawn_counter = [1000]
    reg_store: dict[str, str] = {}

    def _set_reg(k, v):
        reg_store[k] = v

    def _spawn(_argv, _log):
        spawn_counter[0] += 1
        return spawn_counter[0], 100.0 + spawn_counter[0]

    def _stop(pid, created):
        stopped_pids.append(pid)
        return True, True

    # First install starts pid 1001
    r1 = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-re",
        remote_port=22910,
        yes=True,
        platform_override="windows",
        winreg_set_fn=_set_reg,
        winreg_get_fn=reg_store.get,
        win_spawn_fn=_spawn,
        win_stop_fn=_stop,
    )
    assert r1["started"] is True
    assert len(reg_store["HarnessMuxTunnel-win-re"]) <= ta.WINDOWS_RUN_MAX_CHARS

    # Reinstall with --no-start MUST stop old pid 1001 BEFORE overwriting spec!
    r2 = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="win-re",
        remote_port=22910,
        yes=True,
        start_now=False,
        platform_override="windows",
        winreg_set_fn=_set_reg,
        winreg_get_fn=reg_store.get,
        win_spawn_fn=_spawn,
        win_stop_fn=_stop,
    )
    assert r2["status"] == "written_not_started"
    assert 1001 in stopped_pids

    # Excessively long state_dir exceeding 260 chars must raise explicit error
    very_long = tmp_path / ("a" * 120) / ("b" * 120) / ("c" * 40)
    with pytest.raises(tunnel.TunnelUsageError) as exc_len:
        ta.build_autostart_plan(
            state_dir=very_long,
            bridge="k8s-gpu",
            name="win-long",
            remote_port=22911,
            platform_override="windows",
        )
    assert exc_len.value.error_code == "windows_run_command_too_long"


def test_blocker7_concurrent_starting_dispatch_blocked_and_monotonic_receipts(tmp_path: Path):
    store = SessionOverlayStore(tmp_path / "state")
    sess = store.create_session("claude", title="conc", cwd=str(tmp_path))
    sid = sess["sessionId"]
    # Simulate turn-1 reserved `starting` with runnerPid still None
    store.update_session("claude", sid, {"status": "starting", "activeTurnId": "turn-1", "runnerPid": None})
    dummy_py = tmp_path / "dummy.py"
    dummy_py.write_text("print('ok')\n", encoding="utf-8")
    with pytest.raises(config.ConfigUsageError, match="already has an active turn"):
        drv_runner.spawn_detached_turn(
            store,
            harness="claude",
            session_id=sid,
            turn_id="turn-2",
            binary=str(dummy_py),
            cli_args=[],
            prompt="hi",
            prompt_delivery="stdin",
            cwd=str(tmp_path),
        )

    # Interrupt with mismatched turn_id does NOT kill active turn
    intr = drv_runner.interrupt_session_process(store, "claude", sid, turn_id="wrong-turn")
    assert intr["interrupted"] is False and intr["reason"] == "turn_mismatch"

    # Receipt monotonicity: finished cannot regress to running
    store.begin_receipt("req-mono", harness="claude", op="send", fingerprint_payload={"x": 1}, session_id=sid)
    store.update_receipt("req-mono", state="finished", session_id=sid, result={"status": "completed"})
    store.update_receipt("req-mono", state="running", session_id=sid, result={"status": "running"})
    rec = state.read_json(store.receipt_path("req-mono"))
    assert rec["state"] == "finished"
    assert rec["result"]["status"] == "completed"


def test_blocker8_rotated_event_log_reads_across_segments_and_reports_gc_gap(tmp_path: Path):
    # Tiny rotation threshold forces rotation after every event
    store = SessionOverlayStore(tmp_path / "state", max_events_bytes=80)
    sess = store.create_session("claude", title="rot", cwd=str(tmp_path))
    sid = sess["sessionId"]

    e1 = store.append_event("claude", sid, {"kind": "assistant_delta", "turnId": "t1", "text": "READY_MARKER_1\n"})
    e2 = store.append_event("claude", sid, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "done"})
    assert e2["logGeneration"] > e1["logGeneration"]

    # Waiter starting from seq=0 MUST observe marker in rotated segment 1!
    working: dict = {}
    emitted, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid}],
        node_id="local",
        working_sessions=working,
        markers=["READY_MARKER_1"],
        marker_mode="line",
    )
    kinds = [ev["kind"] for ev in emitted]
    assert "session_marker" in kinds
    # Normal turn_completed suppressed when marker configured (Major 9)
    assert "session_turn_completed" not in kinds

    # Now simulate GC deleting rotated segment 1 and check cursor gap detection
    seg1 = store.session_dir("claude", sid) / "events.jsonl.1"
    if seg1.exists():
        seg1.unlink()
    e3 = store.append_event("claude", sid, {"kind": "turn_completed", "turnId": "t2", "status": "completed", "text": "t2"})
    # Remove segment 2 as well so after_seq=1 has a gap before e3
    seg2 = store.session_dir("claude", sid) / "events.jsonl.2"
    if seg2.exists():
        seg2.unlink()
    working_gap = {"local:claude:" + sid: {"node": "local", "harness": "claude", "sessionId": sid, "lastSeq": 1, "logGeneration": 1}}
    emitted_gap, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid}],
        node_id="local",
        working_sessions=working_gap,
    )
    assert any(ev["kind"] == "session_cursor_gap" for ev in emitted_gap)


def test_blocker9_separate_state_and_bus_dirs_share_unified_cursor_and_commit_token(tmp_path: Path):
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    cfg_path = tmp_path / "cfg.json"
    store = SessionOverlayStore(state_dir)
    sess = store.create_session("claude", title="split", cwd=str(tmp_path))
    sid = sess["sessionId"]
    store.append_event("claude", sid, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "ok"})

    # 1. Standalone wait --session --peek
    args_wait = cli.parser().parse_args([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "--bus-dir", str(bus_dir),
        "wait",
        "--session", f"claude:{sid}",
        "--consumer", "orch",
        "--peek",
        "--timeout", "5",
    ])
    res_wait = asyncio.run(cli.run(args_wait))
    assert res_wait["status"] == "events"
    assert res_wait["cursor"]["advanced"] is False
    assert res_wait["cursor"]["peek"] is True
    token = res_wait["commitToken"]

    # 2. Standard `hmux commit` commits the staged token using the SAME CursorStore root (bus_dir)!
    args_commit = cli.parser().parse_args([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "--bus-dir", str(bus_dir),
        "commit",
        "--token", token,
    ])
    res_commit = asyncio.run(cli.run(args_commit))
    assert res_commit["committed"] is True

    # 3. Cursor lives under bus_dir and second wait does NOT replay already-acked event
    cursors_bus = CursorStore(bus_dir, tmp_path / "bell", shared_fs=False)
    loaded = cursors_bus.load("orch")
    assert loaded["sessions"], "Session cursor must be stored under busDir"
    res_wait2 = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "--bus-dir", str(bus_dir),
        "wait",
        "--session", f"claude:{sid}",
        "--consumer", "orch",
        "--timeout", "0.15",
    ])))
    assert res_wait2["status"] == "timeout"


def test_blocker10_v071_local_codex_receipt_fingerprint_preserved():
    """Local Codex create/fork/resume/interrupt description omits new v0.8.0 default fields."""
    p = cli.parser()
    for argv in (
        ["create", "--title", "t1", "--cwd", "/tmp"],
        ["fork", "--thread", "thr-1"],
        ["resume", "--thread", "thr-1"],
        ["interrupt", "--thread", "thr-1"],
    ):
        args = p.parse_args(argv)
        desc = {
            k: v
            for k, v in vars(args).items()
            if k not in {"request_id", "wait", "reply_to", "timeout", "consumer", "format", "config_file"}
        }
        if desc.get("session") and not desc.get("thread"):
            desc["thread"] = desc["session"]
        desc.pop("session", None)
        if desc.get("harness") in (None, "codex"):
            desc.pop("harness", None)
        if desc.get("permission_mode") is None:
            desc.pop("permission_mode", None)
        assert "harness" not in desc
        assert "session" not in desc
        assert "permission_mode" not in desc

    # `--thread thr-1` and `--session thr-1 --harness codex` produce identical fingerprints
    def _fp(argv: list[str]) -> str:
        args = p.parse_args(argv)
        desc = {
            k: v
            for k, v in vars(args).items()
            if k not in {"request_id", "wait", "reply_to", "timeout", "consumer", "format", "config_file"}
        }
        if desc.get("session") and not desc.get("thread"):
            desc["thread"] = desc["session"]
        desc.pop("session", None)
        if desc.get("harness") in (None, "codex"):
            desc.pop("harness", None)
        if desc.get("permission_mode") is None:
            desc.pop("permission_mode", None)
        return hashlib.sha256(json.dumps(desc, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    assert _fp(["interrupt", "--thread", "thr-1"]) == _fp(["interrupt", "--session", "thr-1", "--harness", "codex"])


def test_majors_ssh_global_forwards_peer_port_fallback_dsh_gc_and_rpc_guard(tmp_path: Path):
    # Major 1: tunnel setup peer port (`alias:port`)
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    plan = tunnel.build_tunnel_setup_plan(
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22920,
        peers=["mac-local:22921"],
        ssh_dir=ssh_dir,
        probe_bridge=False,
    )
    assert "Port 22921" in plan["snippets"]["localManagedSshConfig"]

    # Major 2: scan_ssh_config_conflicts catches global forwards BEFORE first Host block
    cfg = ssh_dir / "config"
    cfg.write_text("LocalForward 8080 127.0.0.1:80\n\nHost other\n    HostName 10.0.0.1\n", encoding="utf-8")
    scan = tunnel.scan_ssh_config_conflicts(cfg, "k8s-gpu")
    assert len(scan["inheritedForwards"]) == 1

    # Major 3: tunnel named "profiles" does not collide with profiles.json
    state_dir = tmp_path / "st"
    tunnel.save_profile(state_dir, "demo", {"bridge": "b1", "remotePort": 22922})
    assert tunnel._tunnel_state_path(state_dir, "profiles") != tunnel.tunnels_dir_path(state_dir) / "profiles.json"

    # Major 4: Linux systemd % escaping & missing systemctl FileNotFoundError fallback
    unit = ta.render_linux_systemd_unit(name="u1", argv=["/tmp/100%dir/python", "x"], log_path=Path("/tmp/100%dir/a.log"))
    assert "100%%dir" in unit
    rc, _, err = ta._default_run_cmd(["__nonexistent_hmux_binary_xyz__"])
    assert rc == 127 and "command not found" in err

    # Major 5: fallback excludes nested user/tool_call objects
    fid, ftxt, is_json = drv_runner._extract_generic_json_fallback(
        json.dumps({"role": "user", "nested": {"text": "USER_SECRET", "sessionId": "bad-id-1234"}})
    )
    assert is_json is True and fid is None and ftxt is None

    # Major 7: Windows reserved device names & trailing dot rejected; append_event crash recovery
    store = SessionOverlayStore(state_dir)
    for bad in ("CON", "NUL.txt", "C:abc", "trailing."):
        with pytest.raises(config.ConfigUsageError):
            store.create_session("claude", session_id=bad)
    s = store.create_session("claude", cwd=str(tmp_path))
    ev_p = store.events_path("claude", s["sessionId"])
    ev_p.write_bytes(b'{"seq":5,"kind":"assistant_delta","text":"a"}\n{"partial_crash')
    rec = store.append_event("claude", s["sessionId"], {"kind": "turn_completed", "status": "completed"})
    assert rec["seq"] == 6

    # Major 8: DshDriver rejects --model instead of silently dropping it
    dsh_bin = tmp_path / "mock_dsh.py"
    dsh_bin.write_text("print('ok')\n", encoding="utf-8")
    reg = DriverRegistry(state_dir, drivers_config={"dsh": {"binary": str(dsh_bin)}})
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("dsh").create(model="some-model", message="hi"))

    # Major 9: cross-frame split marker matched without duplication
    s2 = store.create_session("claude", cwd=str(tmp_path))
    store.append_event("claude", s2["sessionId"], {"kind": "assistant_delta", "turnId": "t1", "text": "HEL"})
    store.append_event("claude", s2["sessionId"], {"kind": "assistant_delta", "turnId": "t1", "text": "LO_SPLIT_DONE\n"})
    store.append_event("claude", s2["sessionId"], {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "HELLO_SPLIT_DONE"})
    w_state: dict = {}
    evs, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": s2["sessionId"]}],
        node_id="local",
        working_sessions=w_state,
        markers=["HELLO_SPLIT_DONE"],
        marker_mode="line",
    )
    marker_evs = [e for e in evs if e["kind"] == "session_marker"]
    assert len(marker_evs) == 1

    # Major 10: receiving `hmux --node other rpc` rejected
    with pytest.raises(cli.UsageFailure, match="--node"):
        asyncio.run(cli.run(cli.parser().parse_args(["--node", "gpu1", "rpc"])))

    # Major 11: per-harness logRetentionDays respected in GC and NaN rejected in config
    with pytest.raises(config.ConfigUsageError):
        config.validate_drivers_config({"claude": {"logRetentionDays": float("nan")}})
    old_log = store.stderr_path("claude", s["sessionId"])
    old_log.write_text("err", encoding="utf-8")
    three_days_ago = time.time() - 3 * 86400
    os.utime(old_log, (three_days_ago, three_days_ago))
    # Global max_age_days=14 keeps it, per-harness claude=1 removes it
    g_keep = gc.run_gc(state_dir, tmp_path / "run", max_age_days=14.0, driver_log_retention_days={"claude": 10.0}, dry_run=True)
    assert g_keep["sessionLogsRemoved"] == 0
    g_prune = gc.run_gc(state_dir, tmp_path / "run", max_age_days=14.0, driver_log_retention_days={"claude": 1.0}, dry_run=False)
    assert g_prune["sessionLogsRemoved"] >= 1


def test_round2_b1_win_ps_locale_macos_merge_and_verbose_handshake(tmp_path: Path, monkeypatch):
    # 1. Locale-independent Windows PowerShell JSON parsing (single dict & list, IPv4 & IPv6)
    single = tunnel.parse_windows_powershell_tcp_listeners('{"LocalAddress":"127.0.0.1","LocalPort":22901}', 22901)
    assert len(single) == 1 and single[0]["address"] == "127.0.0.1" and single[0]["loopback"] is True
    multi = tunnel.parse_windows_powershell_tcp_listeners(
        '[{"LocalAddress":"::1","LocalPort":22901},{"LocalAddress":"0.0.0.0","LocalPort":22901}]',
        22901,
    )
    addrs = {(item["address"], item["loopback"]) for item in multi}
    assert ("::1", True) in addrs and ("0.0.0.0", False) in addrs

    # 2. Localized Windows netstat output (non-English state token like German ABHÖREN / Chinese 正在侦听)
    localized = (
        "  TCP    127.0.0.1:22901        0.0.0.0:0              正在侦听       4242\n"
        "  TCP    [::1]:22901            [::]:0                 ABHÖREN        4242\n"
        "  TCP    127.0.0.1:22901        127.0.0.1:54321        ESTABLISHED    4242\n"
    )
    parsed_loc = tunnel.parse_windows_netstat_listeners(localized, 22901)
    loc_addrs = {item["address"].strip("[]") for item in parsed_loc}
    assert "127.0.0.1" in loc_addrs
    assert "::1" in loc_addrs
    assert all(item["loopback"] is True for item in parsed_loc)
    assert len(parsed_loc) == 2

    # 3. macOS merges lsof + netstat so wildcard listener caught by netstat is not hidden
    def _fake_macos_probe(bridge, script, *, remote_cmd=None, **kw):
        out = (
            "__OS__=Darwin\n"
            "__LSOF__\n"
            "sshd 100 alice 4u IPv4 0x1 0t0 TCP 127.0.0.1:22901 (LISTEN)\n"
            "__NETSTAT_MAC__\n"
            "tcp4       0      0  *.22901                *.*                    LISTEN\n"
        )
        return (0, out, "")

    monkeypatch.setattr(tunnel, "_run_bridge_probe", _fake_macos_probe)
    mv = tunnel.verify_bridge_loopback_listeners("mac-bridge", 22901)
    assert mv["ok"] is True and mv["verified"] is False
    assert mv["nonLoopback"], "Wildcard listener from netstat must be caught even when lsof showed 127.0.0.1"

    # 4. Verbose handshake check prevents pre-existing listener from spoofing readiness
    log_path = tmp_path / "t.log"
    log_path.write_text("debug1: Connecting to bridge...\ndebug1: pledge: network\n", encoding="utf-8")
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _pid: True)
    terminated_b1: list[int] = []
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda pid, created, **kw: (terminated_b1.append(pid) or True))
    with pytest.raises(tunnel.TunnelUsageError) as exc:
        asyncio.run(
            tunnel._wait_and_verify_tunnel_ready(
                pid=99999991,
                created=1.0,
                bridge="b1",
                remote_port=22901,
                local_port=22,
                ssh_options=[],
                isolated_config_path=None,
                log_path=log_path,
                log_offset=0,
                connect_timeout=0.5,
                skip_bridge_checks=False,
                allow_non_loopback=False,
                verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22901"], "nonLoopback": []},
            )
        )
    assert exc.value.error_code == "loopback_unverified"
    assert 99999991 in terminated_b1

    # Once `remote forward success` appears in log, readiness succeeds immediately
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write("debug1: remote forward success for: listen 127.0.0.1:22901, connect 127.0.0.1:22\n")
    ok_verify = asyncio.run(
        tunnel._wait_and_verify_tunnel_ready(
            pid=99999991,
            created=1.0,
            bridge="b1",
            remote_port=22901,
            local_port=22,
            ssh_options=[],
            isolated_config_path=None,
            log_path=log_path,
            log_offset=0,
            connect_timeout=1.0,
            skip_bridge_checks=False,
            allow_non_loopback=False,
            verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22901"], "nonLoopback": []},
        )
    )
    assert ok_verify is not None and ok_verify["verified"] is True


def test_round2_b2_watcher_kills_spawned_ssh_or_marks_cleanup_pending_on_persist_failure(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    tpath = tunnel._tunnel_state_path(state_dir, "w-fail")
    state.atomic_json(
        tpath,
        {
            "name": "w-fail",
            "bridge": "b1",
            "remotePort": 22905,
            "localPort": 22,
            "pid": 9999999,
            "created": 1.0,
            "epoch": 1,
            "desired": "running",
            "sshOptions": [],
            "isolatedSshConfig": False,
            "allowNonLoopback": False,
            "skipBridgeChecks": True,
            "status": "running",
            "logPath": str(tunnel._tunnel_log_path(state_dir, "w-fail")),
        },
    )
    terminated: list[int] = []

    def _fake_spawn(**kw):
        return 424242, 123.0, ["ssh", "-R", "127.0.0.1:22905:127.0.0.1:22", "--", "b1"]

    orig_atomic = state.atomic_json
    fail_once = {"done": False}

    def _flaky_atomic(path, payload):
        # Fail the first write that tries to persist spawned pid=424242
        if not fail_once["done"] and isinstance(payload, dict) and payload.get("pid") == 424242 and payload.get("status") == "running":
            fail_once["done"] = True
            raise OSError("simulated disk full")
        return orig_atomic(path, payload)

    monkeypatch.setattr(state, "atomic_json", _flaky_atomic)
    monkeypatch.setattr(tunnel, "atomic_json", _flaky_atomic)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda pid, created, **kw: (terminated.append(pid) or False))
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda pid, created, **kw: pid == 424242)

    wres = asyncio.run(
        tunnel.run_tunnel_watcher(
            state_dir,
            "w-fail",
            backoff_initial=0.01,
            backoff_max=0.02,
            check_local_port_fn=lambda _p: True,
            spawn_fn=_fake_spawn,
        )
    )
    assert wres["status"] == "cleanup_pending"
    assert 424242 in terminated
    saved = state.read_json(tpath)
    assert saved["status"] == "cleanup_pending"
    assert saved["pid"] == 424242


def test_round2_b3_recovery_secret_and_m3_duplicate_spec_conflict(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    # 1. recoverySecret required for lost-response recovery
    r1 = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="sec-pc",
        remote_port=22906,
        remote_user="alice",
        request_id="req-sec-1",
        epoch=1,
        origin_node="host-a",
        recovery_secret="super-entropy-secret-1",
    )
    assert r1["registered"] is True
    # Wrong recoverySecret MUST fail even with matching origin_node + request_id + epoch
    with pytest.raises(tunnel.TunnelUsageError) as exc_bad:
        tunnel.register_ephemeral_tunnel(
            state_dir=state_dir,
            configured_nodes={},
            allow_tunnel_registration=True,
            authorized_slots={},
            name="sec-pc",
            remote_port=22906,
            remote_user="alice",
            request_id="req-sec-1",
            epoch=1,
            origin_node="host-a",
            recovery_secret="wrong-secret",
        )
    assert exc_bad.value.error_code == "tunnel_already_registered"
    # Matching recoverySecret succeeds
    r2 = tunnel.register_ephemeral_tunnel(
        state_dir=state_dir,
        configured_nodes={},
        allow_tunnel_registration=True,
        authorized_slots={},
        name="sec-pc",
        remote_port=22906,
        remote_user="alice",
        request_id="req-sec-1",
        epoch=1,
        origin_node="host-a",
        recovery_secret="super-entropy-secret-1",
    )
    assert r2["recovered"] is True

    # 2. Duplicate active tunnel_up with different remotePort raises tunnel_name_conflict
    tpath = tunnel._tunnel_state_path(state_dir, "same-name")
    state.atomic_json(
        tpath,
        {
            "name": "same-name",
            "bridge": "b1",
            "remotePort": 22907,
            "localPort": 22,
            "pid": 12345,
            "created": 100.0,
            "status": "running",
        },
    )
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: True)
    with pytest.raises(tunnel.TunnelUsageError) as exc_conf:
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=state_dir,
                bridge="b1",
                name="same-name",
                remote_port=22999,
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
            )
        )
    assert exc_conf.value.error_code == "tunnel_name_conflict"


def test_round2_b6_autostart_runtime_isolation_argv_match_cleanup_pending_and_cross_statedir(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state-a"
    other_state_dir = tmp_path / "state-b"

    # 1. Runtime file isolation: `audit.runtime` does not collide with `audit`
    assert ta._autostart_runtime_path(state_dir, "audit") != ta._autostart_spec_path(state_dir, "audit.runtime")
    assert ta._autostart_runtime_path(state_dir, "audit").parent.name == "runtime"

    # 2. Structured argv matching: `audit` MUST NOT match `audit-other` or another state_dir
    class _FakeProc:
        def __init__(self, pid: int, cmdline: list[str]):
            self.info = {"pid": pid, "create_time": 100.0 + pid, "cmdline": cmdline}

    fake_procs = [
        _FakeProc(101, ["python", "-m", "harness_mux.cli", "--state-dir", str(state_dir), "_tunnel-service", "--name", "audit-other"]),
        _FakeProc(102, ["python", "-m", "harness_mux.cli", "--state-dir", str(other_state_dir), "_tunnel-service", "--name", "audit"]),
        _FakeProc(103, ["python", "-m", "harness_mux.cli", "--state-dir", str(state_dir), "_tunnel-service", "--name", "audit"]),
    ]
    monkeypatch.setattr(ta.psutil, "process_iter", lambda *a, **kw: iter(fake_procs))
    matched = ta._find_matching_service_pids(state_dir, "audit")
    assert [pid for pid, _ in matched] == [103]

    # 3. Windows reinstall when old PID refuses to die returns cleanup_pending and does NOT spawn a duplicate
    reg_store: dict[str, str] = {}
    spawn_calls = [0]

    def _spawn(_argv, _log):
        spawn_calls[0] += 1
        return 5000 + spawn_calls[0], 200.0

    r1 = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="stuck",
        remote_port=22915,
        yes=True,
        platform_override="windows",
        winreg_set_fn=lambda k, v: reg_store.__setitem__(k, v),
        winreg_get_fn=lambda k: reg_store.get(k),
        win_spawn_fn=_spawn,
        win_stop_fn=lambda pid, created: (True, True),
    )
    assert r1["installed"] is True and spawn_calls[0] == 1

    r2 = ta.install_tunnel_autostart(
        state_dir=state_dir,
        bridge="k8s-gpu",
        name="stuck",
        remote_port=22916,
        yes=True,
        platform_override="windows",
        winreg_set_fn=lambda k, v: reg_store.__setitem__(k, v),
        winreg_get_fn=lambda k: reg_store.get(k),
        win_spawn_fn=_spawn,
        win_stop_fn=lambda pid, created: (True, False),  # still alive!
    )
    assert r2["status"] == "cleanup_pending" and r2["installed"] is False
    assert spawn_calls[0] == 1  # did NOT spawn duplicate
    assert state.read_json(ta._autostart_spec_path(state_dir, "stuck"))["remotePort"] == 22915  # old spec preserved

    # 4. Cross-stateDir conflict guard prevents overwriting another state-dir's OS service
    with pytest.raises(tunnel.TunnelUsageError) as exc_cross:
        ta.install_tunnel_autostart(
            state_dir=other_state_dir,
            bridge="k8s-gpu",
            name="stuck",
            remote_port=22917,
            yes=True,
            platform_override="windows",
            winreg_set_fn=lambda k, v: reg_store.__setitem__(k, v),
            winreg_get_fn=lambda k: reg_store.get(k),
            win_spawn_fn=_spawn,
            win_stop_fn=lambda pid, created: (True, True),
        )
    assert exc_cross.value.error_code == "autostart_name_in_use"


def test_round2_b7_starting_interrupt_converges_receipt_and_turn_id_wait(tmp_path: Path):
    store = SessionOverlayStore(tmp_path / "state")
    sess = store.create_session("claude", title="b7", cwd=str(tmp_path))
    sid = sess["sessionId"]

    # 1. Interrupt during `starting` converges activeRequestId receipt to `interrupted`
    store.begin_receipt("req-b7-start", harness="claude", op="send", fingerprint_payload={"m": 1}, session_id=sid)
    store.update_session(
        "claude",
        sid,
        {"status": "starting", "activeTurnId": "turn-s1", "activeRequestId": "req-b7-start", "runnerPid": None},
    )
    res = drv_runner.interrupt_session_process(store, "claude", sid, turn_id="turn-s1")
    assert res["interrupted"] is True
    rec = state.read_json(store.receipt_path("req-b7-start"))
    assert rec["state"] == "interrupted"

    # 2. wait_for_turn_completion(turn-1) returns turn-1's completed result even after turn-2 failed
    store.append_event("claude", sid, {"kind": "turn_completed", "turnId": "turn-1", "status": "completed", "text": "T1_OK"})
    store.append_event("claude", sid, {"kind": "turn_failed", "turnId": "turn-2", "status": "failed", "error": "boom"})
    store.update_session("claude", sid, {"status": "failed", "activeTurnId": None, "lastError": "boom"})
    t1_done = asyncio.run(drv_runner.wait_for_turn_completion(store, "claude", sid, "turn-1", timeout=2.0))
    assert t1_done["status"] == "completed"
    assert t1_done["lastAssistantPreview"] == "T1_OK"


def test_round2_b8_large_event_crash_recovery_and_interior_prefix_gaps(tmp_path: Path):
    store = SessionOverlayStore(tmp_path / "state", max_events_bytes=10 * 1024 * 1024)
    sess = store.create_session("claude", title="b8", cwd=str(tmp_path))
    sid = sess["sessionId"]

    # 1. >70 KiB event followed by truncated partial line still recovers exact seq (no duplicate seq)
    big_text = "X" * 75_000
    ev_path = store.events_path("claude", sid)
    ev_path.write_text(
        json.dumps({"seq": 42, "kind": "assistant_delta", "turnId": "t1", "text": big_text}) + "\n"
        + '{"seq": 43, "truncated',
        encoding="utf-8",
    )
    next_ev = store.append_event("claude", sid, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "ok"})
    assert next_ev["seq"] == 43

    # 2. Both prefix gap from after_seq=0 (earliest seq=5) and interior gap (5 -> 8, missing 6..7) detected
    s2 = store.create_session("claude", title="b8-gaps", cwd=str(tmp_path))
    sid2 = s2["sessionId"]
    p2 = store.events_path("claude", sid2)
    p2.write_text(
        json.dumps({"seq": 5, "kind": "assistant_delta", "turnId": "t1", "text": "a"}) + "\n"
        + json.dumps({"seq": 8, "kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "b"}) + "\n",
        encoding="utf-8",
    )
    working: dict = {}
    emitted, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid2}],
        node_id="local",
        working_sessions=working,
    )
    gaps = [ev for ev in emitted if ev["kind"] == "session_cursor_gap"]
    assert len(gaps) == 2
    assert (gaps[0]["fromSeq"], gaps[0]["toSeq"]) == (1, 4)
    assert (gaps[1]["fromSeq"], gaps[1]["toSeq"]) == (6, 7)
    # Second poll does NOT re-emit already acked gaps
    emitted2, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid2}],
        node_id="local",
        working_sessions=working,
    )
    assert not any(ev["kind"] == "session_cursor_gap" for ev in emitted2)


def test_round2_m1_m8_m9_m10_host_keys_consumer_anchor_split_marker_shared_bus_and_tunnel_node(tmp_path: Path):
    # M1: Standard 2-field .pub (`<type> <base64> [comment]`) generates valid host-key pin
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    sample_key = "AAAAC3NzaC1lZDI1NTE5AAAAIMockValidBase64KeyPayload1234567890"
    plan = tunnel.build_tunnel_setup_plan(
        bridge="k8s-gpu",
        name="win-pc",
        remote_port=22925,
        ssh_dir=ssh_dir,
        probe_bridge=False,
        local_host_keys=[f"ssh-ed25519 {sample_key} root@win-pc"],
    )
    pin_actions = [a for a in plan["remoteActions"] if a["kind"] == "pin_bridge_known_hosts"]
    assert len(pin_actions) == 1
    assert f"win-pc ssh-ed25519 {sample_key}" in pin_actions[0]["lines"]

    # M9b: Cross-commit split marker (`READY\nNE` committed -> `XT\n` wakes on `NEXT`)
    store = SessionOverlayStore(tmp_path / "state")
    sess = store.create_session("claude", title="split-m9b", cwd=str(tmp_path))
    sid = sess["sessionId"]
    store.append_event("claude", sid, {"kind": "assistant_delta", "turnId": "t1", "text": "READY\nNE"})
    working: dict = {}
    em1, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid}],
        node_id="local",
        working_sessions=working,
        markers=["READY", "NEXT"],
        marker_mode="line",
    )
    assert [e["marker"] for e in em1 if e["kind"] == "session_marker"] == ["READY"]
    assert working[f"local:claude:{sid}"].get("pendingMarkerLine") == "NE"
    # Second delta arrives in a later poll after cursor advanced
    store.append_event("claude", sid, {"kind": "assistant_delta", "turnId": "t1", "text": "XT\n"})
    em2, _ = drv_wait.evaluate_driver_sessions(
        store,
        [{"harness": "claude", "sessionId": sid}],
        node_id="local",
        working_sessions=working,
        markers=["READY", "NEXT"],
        marker_mode="line",
    )
    assert [e["marker"] for e in em2 if e["kind"] == "session_marker"] == ["NEXT"]

    # M9a: Shared-bus CursorStore.lease with same (epoch, fanout_group) allows sibling branches
    cs = CursorStore(tmp_path / "bus", tmp_path / "bell", shared_fs=False)

    async def _check_shared_lease():
        async with cs.lease("orch", epoch=1, fanout_group="fg-shared") as l1:
            async with cs.lease("orch", epoch=1, fanout_group="fg-shared") as l2:
                assert l1 == l2
                # Different fanout_group at same epoch is still fenced
                with pytest.raises(Exception):
                    async with cs.lease("orch", epoch=1, fanout_group="fg-other"):
                        pass
            # After inner sibling exits, outer sibling still owns the active lease
            meta = state.read_json(cs.lease_meta_path("orch"))
            assert meta and meta.get("active") is True and meta.get("leaseId") == l1

    asyncio.run(_check_shared_lease())

    # M8: Non-Codex send --mode steer rejected
    with pytest.raises(UnsupportedCapabilityError, match="steer"):
        asyncio.run(
            cli.run(
                cli.parser().parse_args([
                    "--config-file", str(tmp_path / "cfg.json"),
                    "--state-dir", str(tmp_path / "state"),
                    "send",
                    "--session", sid,
                    "--message", "hi",
                    "--mode", "steer",
                ])
            )
        )

    # M8: create --wait --consumer anchors at 0 so consumer still wakes on turn 1
    mock_claude = tmp_path / "mock_claude.py"
    mock_claude.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'c-anchor-1'}), flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'c-anchor-1','result':'ANCHOR_OK'}), flush=True)\n",
        encoding="utf-8",
    )
    st_c = tmp_path / "st-c"
    bus_c = tmp_path / "bus-c"
    cfg_c = tmp_path / "cfg-c.json"
    cfg_c.write_text(json.dumps({"drivers": {"claude": {"binary": str(mock_claude)}}}), encoding="utf-8")
    created = asyncio.run(
        cli.run(
            cli.parser().parse_args([
                "--config-file", str(cfg_c),
                "--state-dir", str(st_c),
                "--bus-dir", str(bus_c),
                "create",
                "--harness", "claude",
                "--cwd", str(tmp_path),
                "--message", "hello",
                "--consumer", "orch-a",
                "--wait",
                "--timeout", "15",
            ])
        )
    )
    assert created["status"] == "completed"
    waited = asyncio.run(
        cli.run(
            cli.parser().parse_args([
                "--config-file", str(cfg_c),
                "--state-dir", str(st_c),
                "--bus-dir", str(bus_c),
                "wait",
                "--session", f"claude:{created['sessionId']}",
                "--consumer", "orch-a",
                "--timeout", "3",
            ])
        )
    )
    assert waited["status"] == "events"
    assert any(ev["kind"] == "session_turn_completed" for ev in waited["events"])

    # M10: `hmux --node gpu1 tunnel status` rejected
    with pytest.raises(cli.UsageFailure, match="--node"):
        asyncio.run(cli.run(cli.parser().parse_args(["--node", "gpu1", "tunnel", "status"])))


def test_round3_b1_b2_b3_m1_m3_tunnel_hardening(tmp_path: Path, monkeypatch):
    import base64

    # B1a: Standard SSH argv uses LogLevel=DEBUG1 (required for OpenSSH `remote forward success`)
    argv = tunnel.build_tunnel_ssh_argv(bridge="b1", remote_port=22931, local_port=22)
    assert "LogLevel=DEBUG1" in argv

    # B1b: Windows PowerShell fallback uses -EncodedCommand (safe under Windows OpenSSH default cmd.exe shell)
    ps_cmds: list[list[str] | None] = []

    def _fake_win_ps_probe(bridge, script, *, remote_cmd=None, **kw):
        ps_cmds.append(remote_cmd)
        if remote_cmd is None:
            return (1, "", "'sh' is not recognized")
        if remote_cmd and remote_cmd[0] == "powershell":
            return (0, '{"LocalAddress":"127.0.0.1","LocalPort":22931}', "")
        return (1, "", "unexpected")

    monkeypatch.setattr(tunnel, "_run_bridge_probe", _fake_win_ps_probe)
    vp = tunnel.verify_bridge_loopback_listeners("win-b", 22931)
    assert vp["ok"] is True and vp["verified"] is True
    assert ps_cmds[1][:3] == ["powershell", "-NoProfile", "-EncodedCommand"]
    decoded = base64.b64decode(ps_cmds[1][3]).decode("utf-16le")
    assert "Get-NetTCPConnection -LocalPort 22931" in decoded and "|" in decoded

    # B1c: `_wait_and_verify_tunnel_ready` requires port-matching `remote forward success`
    log_p = tmp_path / "b1_port.log"
    log_p.write_text(
        "debug1: OpenSSH_9.6\n"
        "debug1: remote forward success for: listen 127.0.0.1:22999, connect 127.0.0.1:22\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)
    with pytest.raises(tunnel.TunnelUsageError) as exc_port:
        asyncio.run(
            tunnel._wait_and_verify_tunnel_ready(
                pid=99991,
                created=1.0,
                bridge="b1",
                remote_port=22931,
                local_port=22,
                ssh_options=[],
                isolated_config_path=None,
                log_path=log_p,
                log_offset=0,
                connect_timeout=0.5,
                skip_bridge_checks=False,
                allow_non_loopback=False,
                verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22931"], "nonLoopback": []},
            )
        )
    assert exc_port.value.error_code == "loopback_unverified"

    # B2: When BOTH atomic_json fails AND spawned SSH refuses to exit, watcher stops immediately (spawns only ONCE!)
    st_b2 = tmp_path / "st-b2"
    tp_b2 = tunnel._tunnel_state_path(st_b2, "b2-once")
    state.atomic_json(
        tp_b2,
        {
            "name": "b2-once",
            "bridge": "b1",
            "remotePort": 22932,
            "localPort": 22,
            "pid": 888888,
            "created": 1.0,
            "epoch": 1,
            "desired": "running",
            "sshOptions": [],
            "isolatedSshConfig": False,
            "allowNonLoopback": False,
            "skipBridgeChecks": True,
            "status": "running",
            "logPath": str(tunnel._tunnel_log_path(st_b2, "b2-once")),
        },
    )
    spawn_count = [0]

    def _spawn_b2(**kw):
        spawn_count[0] += 1
        return 777000 + spawn_count[0], 50.0, ["ssh", "-R", "127.0.0.1:22932:127.0.0.1:22", "--", "b1"]

    def _always_fail_atomic(path, payload):
        raise OSError("disk read-only")

    monkeypatch.setattr(tunnel, "atomic_json", _always_fail_atomic)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: False)
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda pid, created, **kw: bool(pid and 777000 <= pid < 778000))
    wres_b2 = asyncio.run(
        tunnel.run_tunnel_watcher(
            st_b2,
            "b2-once",
            backoff_initial=0.01,
            backoff_max=0.02,
            max_cycles=5,
            check_local_port_fn=lambda _p: True,
            spawn_fn=_spawn_b2,
        )
    )
    assert wres_b2["status"] == "cleanup_pending"
    assert spawn_count[0] == 1  # NEVER spawned a 2nd or 3rd SSH!
    monkeypatch.setattr(tunnel, "atomic_json", state.atomic_json)

    # B3: Lost-response recovery on `tunnel_up --register-as --require-register` succeeds on retry via persisted pending record
    st_client = tmp_path / "st-client"
    st_bridge = tmp_path / "st-bridge"
    drop_first_reply = {"dropped": False}

    async def _bridge_rpc_lost_first(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            res = tunnel.register_ephemeral_tunnel(
                state_dir=st_bridge,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="client-host-1",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            if not drop_first_reply["dropped"]:
                drop_first_reply["dropped"] = True
                raise RuntimeError("simulated network drop after bridge commit")
            return res
        return {}

    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    with pytest.raises(tunnel.TunnelUsageError) as exc_b3:
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_client,
                bridge="b1",
                name="rec-test",
                remote_port=22933,
                register_as="win-rec",
                require_register=True,
                local_node_id="client-host-1",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (33301, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_rpc_lost_first,
            )
        )
    assert exc_b3.value.error_code == "register_failed"
    # Second `tunnel_up` reuses saved (requestId, epoch, recoverySecret) and recovers cleanly!
    up_ok = asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_client,
            bridge="b1",
            name="rec-test",
            remote_port=22933,
            register_as="win-rec",
            require_register=True,
            local_node_id="client-host-1",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (33302, 20.0, ["ssh"]),
            bridge_rpc_fn=_bridge_rpc_lost_first,
        )
    )
    assert up_ok["status"] == "running" and up_ok["registeredAs"] == "win-rec"

    # M1: `_upsert_ssh_host_block` updates first Host block WITHOUT deleting subsequent Host blocks
    existing_cfg = (
        "Host win-a\n"
        "    HostName 127.0.0.1\n"
        "    Port 22901\n\n"
        "Host mac-b\n"
        "    HostName 127.0.0.1\n"
        "    Port 22902\n"
    )
    updated_cfg = tunnel._upsert_ssh_host_block(
        existing_cfg,
        "win-a",
        "Host win-a\n    HostName 127.0.0.1\n    Port 22999\n",
    )
    assert "Port 22999" in updated_cfg
    assert "Port 22901" not in updated_cfg
    assert "Host mac-b" in updated_cfg and "Port 22902" in updated_cfg

    # M3: Duplicate active `tunnel_up` with `--register-as --require-register` cannot bypass registration
    st_m3 = tmp_path / "st-m3"
    tp_m3 = tunnel._tunnel_state_path(st_m3, "unreg-dup")
    state.atomic_json(
        tp_m3,
        {
            "name": "unreg-dup",
            "bridge": "b1",
            "remotePort": 22934,
            "localPort": 22,
            "pid": 44401,
            "created": 10.0,
            "epoch": 1,
            "registeredAs": None,
            "status": "running",
        },
    )
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda pid, *a, **kw: pid == 44401)
    with pytest.raises(tunnel.TunnelUsageError) as exc_m3:
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_m3,
                bridge="b1",
                name="unreg-dup",
                remote_port=22934,
                register_as="win-m3",
                require_register=True,
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                bridge_rpc_fn=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bridge down")),
            )
        )
    assert exc_m3.value.error_code == "register_failed"


def test_round3_b6_m4_autostart_uninstall_isolation_and_ownership(tmp_path: Path, monkeypatch):
    state_a = tmp_path / "state-a"
    state_b = tmp_path / "state-b"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    reg_store: dict[str, str] = {}

    # B6a: Install `svc` under state_a, then attempt uninstall from state_b -> MUST fail & keep state_a's Run key!
    r_inst = ta.install_tunnel_autostart(
        state_dir=state_a,
        bridge="k8s-gpu",
        name="svc",
        remote_port=22940,
        yes=True,
        platform_override="windows",
        home=fake_home,
        winreg_set_fn=lambda k, v: reg_store.__setitem__(k, v),
        winreg_get_fn=lambda k: reg_store.get(k),
        win_spawn_fn=lambda _argv, _log: (6001, 100.0),
        win_stop_fn=lambda pid, created: (True, True),
    )
    assert r_inst["installed"] is True
    assert "HarnessMuxTunnel-svc" in reg_store

    with pytest.raises(tunnel.TunnelUsageError) as exc_un:
        asyncio.run(
            ta.uninstall_tunnel_autostart(
                state_dir=state_b,
                name="svc",
                platform_override="windows",
                home=fake_home,
                winreg_get_fn=lambda k: reg_store.get(k),
                winreg_delete_fn=lambda k: reg_store.pop(k, None) is not None,
                win_stop_fn=lambda pid, created: (True, True),
            )
        )
    assert exc_un.value.error_code == "autostart_name_in_use"
    assert "HarnessMuxTunnel-svc" in reg_store  # NOT deleted!

    # B6b: Installing a valid service named `svc.runtime` MUST NOT be touched when uninstalling `svc`!
    r_rt_name = ta.install_tunnel_autostart(
        state_dir=state_a,
        bridge="k8s-gpu",
        name="svc.runtime",
        remote_port=22941,
        yes=True,
        start_now=False,
        platform_override="windows",
        home=fake_home,
        winreg_set_fn=lambda k, v: reg_store.__setitem__(k, v),
        winreg_get_fn=lambda k: reg_store.get(k),
        win_spawn_fn=lambda _argv, _log: (6002, 100.0),
        win_stop_fn=lambda pid, created: (True, True),
    )
    assert r_rt_name["installed"] is True
    rt_spec_path = ta._autostart_spec_path(state_a, "svc.runtime")
    assert rt_spec_path.is_file()
    # Uninstall `svc` (from state_a, which owns it)
    un_ok = asyncio.run(
        ta.uninstall_tunnel_autostart(
            state_dir=state_a,
            name="svc",
            platform_override="windows",
            home=fake_home,
            winreg_get_fn=lambda k: reg_store.get(k),
            winreg_delete_fn=lambda k: reg_store.pop(k, None) is not None,
            win_stop_fn=lambda pid, created: (True, True),
        )
    )
    assert un_ok["status"] == "uninstalled"
    assert rt_spec_path.is_file(), "Uninstalling `svc` must NEVER delete `svc.runtime` spec!"

    # M4: `run_tunnel_service_foreground` does NOT kill a manual replacement tunnel on stop
    state_m4 = tmp_path / "state-m4"
    spec_m4 = ta._autostart_spec_path(state_m4, "m4-svc")
    state.atomic_json(
        spec_m4,
        {
            "name": "m4-svc",
            "bridge": "b1",
            "remotePort": 22942,
            "localPort": 22,
            "desired": "running",
            "generation": 1,
        },
    )
    down_calls: list[str] = []
    up_cycle = [0]

    async def _fake_up(**kw):
        up_cycle[0] += 1
        if up_cycle[0] == 1:
            return {"status": "running", "pid": 1001, "epoch": 1}
        return {"status": "already_running", "pid": 2002, "epoch": 2}

    status_cycle = [0]

    def _fake_status(sdir, *, name):
        status_cycle[0] += 1
        if status_cycle[0] == 1:
            # First monitor tick: service's tunnel dropped
            return {"running": False, "pid": None, "epoch": 1}
        # Manual replacement is now running!
        return {"running": True, "pid": 2002, "epoch": 2}

    async def _fake_down(**kw):
        down_calls.append(kw["name"])
        return {"status": "stopped"}

    monkeypatch.setattr(ta, "tunnel_up", _fake_up)
    monkeypatch.setattr(ta, "tunnel_status", _fake_status)
    monkeypatch.setattr(ta, "tunnel_down", _fake_down)
    # Mark spec stopped after 2 cycles via status side-effect
    orig_fake_status = _fake_status

    def _fake_status_stop_on_2(sdir, *, name):
        res = orig_fake_status(sdir, name=name)
        if status_cycle[0] >= 2:
            s = state.read_json(spec_m4)
            s["desired"] = "stopped"
            state.atomic_json(spec_m4, s)
        return res

    monkeypatch.setattr(ta, "tunnel_status", _fake_status_stop_on_2)
    asyncio.run(ta.run_tunnel_service_foreground(state_m4, "m4-svc", backoff_initial=0.01, backoff_max=0.01, max_cycles=3))
    assert down_calls == [], f"Autostart service must NOT tear down manually replaced tunnel! got {down_calls}"


def test_round3_b7_b8_m5_m6_m8_m9_drivers_and_cursors(tmp_path: Path, monkeypatch):
    # B7: Starting interrupt followed by late Popen error MUST preserve `interrupted` receipt!
    store = SessionOverlayStore(tmp_path / "state")
    sess = store.create_session("claude", title="b7-r3", cwd=str(tmp_path))
    sid = sess["sessionId"]
    store.begin_receipt("req-b7-r3", harness="claude", op="send", fingerprint_payload={"a": 1}, session_id=sid)
    dummy = tmp_path / "dummy_b7.py"
    dummy.write_text("print('hi')\n", encoding="utf-8")

    def _interrupt_then_fail_popen(*a, **kw):
        # Simulate concurrent interrupt arriving while session is in `starting` before Popen fails
        drv_runner.interrupt_session_process(store, "claude", sid)
        raise OSError("spawn failed")

    monkeypatch.setattr(drv_runner.subprocess, "Popen", _interrupt_then_fail_popen)
    with pytest.raises(OSError, match="spawn failed"):
        drv_runner.spawn_detached_turn(
            store,
            harness="claude",
            session_id=sid,
            turn_id="turn-r3-1",
            binary=str(dummy),
            cli_args=[],
            prompt="hello",
            prompt_delivery="stdin",
            cwd=str(tmp_path),
            request_id="req-b7-r3",
        )
    rec_b7 = state.read_json(store.receipt_path("req-b7-r3"))
    assert rec_b7["state"] == "interrupted"
    monkeypatch.undo()

    # B8: Empty active `events.jsonl` after rotation + stale `meta.lastSeq=1` still assigns `seq=3` (not duplicate 2!)
    s_b8 = store.create_session("claude", title="b8-empty-active", cwd=str(tmp_path))
    sid_b8 = s_b8["sessionId"]
    sdir_b8 = store.session_dir("claude", sid_b8)
    (sdir_b8 / "events.jsonl.1").write_text(
        json.dumps({"seq": 1, "kind": "assistant_delta", "text": "a"}) + "\n"
        + json.dumps({"seq": 2, "kind": "assistant_delta", "text": "b"}) + "\n",
        encoding="utf-8",
    )
    (sdir_b8 / "events.jsonl").write_text("", encoding="utf-8")  # 0-byte active file
    store.update_session("claude", sid_b8, {"lastSeq": 1, "logGeneration": 1})
    ev_new = store.append_event("claude", sid_b8, {"kind": "turn_completed", "status": "completed"})
    assert ev_new["seq"] == 3 and ev_new["logGeneration"] >= 2

    # B8 tail gap: retained log ends at seq=3 while durable metadata says lastSeq=5 -> reports gap 4..5
    store.update_session("claude", sid_b8, {"lastSeq": 5})
    _, _, _, gaps_tail = store.read_events_with_gaps("claude", sid_b8, after_seq=0)
    assert any((g["fromSeq"], g["toSeq"]) == (4, 5) for g in gaps_tail)

    # M5: Turn 2 native header supersedes Turn 1 fallback ID
    mock_m5 = tmp_path / "mock_m5.py"
    mock_m5.write_text(
        "import json, sys\n"
        "p = sys.stdin.read()\n"
        "if 'TURN1' in p:\n"
        "    print(json.dumps({'weird_event': 'hello', 'conversation_id': 'fb-guess-1234', 'reply': 'T1'}), flush=True)\n"
        "else:\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'native-real-9999'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': 'native-real-9999', 'result': 'T2'}), flush=True)\n",
        encoding="utf-8",
    )
    reg_m5 = DriverRegistry(tmp_path / "st-m5", drivers_config={"claude": {"binary": str(mock_m5)}})
    c_drv = reg_m5.get("claude")
    r_t1 = asyncio.run(c_drv.create(cwd=str(tmp_path), message="TURN1", wait=True, timeout=15))
    assert r_t1["nativeSessionId"] == "fb-guess-1234"
    assert reg_m5.store.read_session("claude", r_t1["sessionId"])["nativeSessionIdSource"] == "fallback"
    r_t2 = asyncio.run(c_drv.send(r_t1["sessionId"], "TURN2", wait=True, timeout=15))
    assert r_t2["nativeSessionId"] == "native-real-9999"
    assert reg_m5.store.read_session("claude", r_t1["sessionId"])["nativeSessionIdSource"] == "native"

    # M6: Incremental bounded reads (`max_events=2`) + O(1) idle fast-path
    s_m6 = store.create_session("claude", title="m6-inc", cwd=str(tmp_path))
    sid_m6 = s_m6["sessionId"]
    for idx in range(5):
        store.append_event("claude", sid_m6, {"kind": "assistant_delta", "turnId": "t1", "text": f"line{idx}\n"})
    evs1, _, _, _, seg1, off1, gen1 = store.read_events_incremental("claude", sid_m6, after_seq=0, max_events=2)
    assert [e["seq"] for e in evs1] == [1, 2]
    evs2, _, _, _, seg2, off2, gen2 = store.read_events_incremental(
        "claude", sid_m6, after_seq=2, start_segment=seg1, start_offset=off1, start_generation=gen1, max_events=2
    )
    assert [e["seq"] for e in evs2] == [3, 4]
    evs3, _, _, _, seg3, off3, gen3 = store.read_events_incremental(
        "claude", sid_m6, after_seq=4, start_segment=seg2, start_offset=off2, start_generation=gen2, max_events=2
    )
    assert [e["seq"] for e in evs3] == [5]
    # Idle poll at EOF returns empty immediately
    evs_idle, _, _, gaps_idle, _, _, _ = store.read_events_incremental(
        "claude", sid_m6, after_seq=5, start_segment=seg3, start_offset=off3, start_generation=gen3, max_events=2
    )
    assert evs_idle == [] and gaps_idle == []

    # M8: Idempotent `create --request-id --consumer` replay does NOT reset consumed progress back to 0
    mock_m8 = tmp_path / "mock_m8.py"
    mock_m8.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'m8-s1'}), flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'m8-s1','result':'M8_OK'}), flush=True)\n",
        encoding="utf-8",
    )
    st_m8, bus_m8, cfg_m8 = tmp_path / "st-m8", tmp_path / "bus-m8", tmp_path / "cfg-m8.json"
    cfg_m8.write_text(json.dumps({"drivers": {"claude": {"binary": str(mock_m8)}}}), encoding="utf-8")
    create_argv = [
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "create", "--harness", "claude", "--cwd", str(tmp_path), "--message", "hi",
        "--request-id", "req-m8-idem", "--consumer", "orch-m8", "--wait", "--timeout", "15",
    ]
    c1 = asyncio.run(cli.run(cli.parser().parse_args(create_argv)))
    w1 = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "wait", "--session", f"claude:{c1['sessionId']}", "--consumer", "orch-m8", "--timeout", "3",
    ])))
    assert w1["status"] == "events"
    # Replay the EXACT same create request-id -> MUST NOT reset consumer cursor back to 0!
    c2 = asyncio.run(cli.run(cli.parser().parse_args(create_argv)))
    assert c2["sessionId"] == c1["sessionId"]
    w2 = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "wait", "--session", f"claude:{c1['sessionId']}", "--consumer", "orch-m8", "--timeout", "0.15",
    ])))
    assert w2["status"] == "timeout"

    # M9a: Late-arriving sibling branch of same (epoch, fanout_group) can re-enter after first sibling exited
    cs = CursorStore(tmp_path / "bus-m9a", tmp_path / "bell-m9a", shared_fs=False)

    async def _check_late_sibling():
        async with cs.lease("orch", epoch=10, fanout_group="fg-late") as l1:
            pass
        # First sibling exited & released; late sibling of SAME (10, fg-late) MUST succeed!
        async with cs.lease("orch", epoch=10, fanout_group="fg-late") as l2:
            assert l2 == l1
        # Different fanout_group at epoch 10 is STILL rejected!
        with pytest.raises(Exception):
            async with cs.lease("orch", epoch=10, fanout_group="fg-other"):
                pass
        # Newer epoch 11 supersedes fg-late; old fg-late is now fenced!
        async with cs.lease("orch", epoch=11, fanout_group="fg-new"):
            pass
        with pytest.raises(Exception):
            async with cs.lease("orch", epoch=10, fanout_group="fg-late"):
                pass

    asyncio.run(_check_late_sibling())

    # M9b: Markdown code fence split across 3 separate streaming deltas suppresses fenced READY, wakes on real READY
    s_m9b = store.create_session("claude", title="m9b-fence", cwd=str(tmp_path))
    sid_m9b = s_m9b["sessionId"]
    w_m9b: dict = {}
    store.append_event("claude", sid_m9b, {"kind": "assistant_delta", "turnId": "t1", "text": "```python\n"})
    e_f1, _ = drv_wait.evaluate_driver_sessions(
        store, [{"harness": "claude", "sessionId": sid_m9b}], node_id="local", working_sessions=w_m9b, markers=["READY"]
    )
    assert e_f1 == [] and w_m9b[f"local:claude:{sid_m9b}"].get("pendingMarkerFence") == "```"
    store.append_event("claude", sid_m9b, {"kind": "assistant_delta", "turnId": "t1", "text": "READY\n"})
    e_f2, _ = drv_wait.evaluate_driver_sessions(
        store, [{"harness": "claude", "sessionId": sid_m9b}], node_id="local", working_sessions=w_m9b, markers=["READY"]
    )
    assert e_f2 == [], "READY inside multi-delta code fence MUST NOT wake!"
    store.append_event("claude", sid_m9b, {"kind": "assistant_delta", "turnId": "t1", "text": "```\n"})
    e_f3, _ = drv_wait.evaluate_driver_sessions(
        store, [{"harness": "claude", "sessionId": sid_m9b}], node_id="local", working_sessions=w_m9b, markers=["READY"]
    )
    assert e_f3 == [] and "pendingMarkerFence" not in w_m9b[f"local:claude:{sid_m9b}"]
    store.append_event("claude", sid_m9b, {"kind": "assistant_delta", "turnId": "t1", "text": "READY\n"})
    e_f4, _ = drv_wait.evaluate_driver_sessions(
        store, [{"harness": "claude", "sessionId": sid_m9b}], node_id="local", working_sessions=w_m9b, markers=["READY"]
    )
    assert [e["marker"] for e in e_f4 if e["kind"] == "session_marker"] == ["READY"]


def test_round4_all_8_final_fixes(tmp_path: Path, monkeypatch):
    # 1. B1: >12 KiB DEBUG1 log + rotated offset (> size) + same-line port matching
    log_p = tmp_path / "big_debug1.log"
    # Line mentions :22951 in an unrelated debug line, then `remote forward success` for a DIFFERENT port :22999
    filler = ("debug1: unrelated handshake padding 22951 " + "x" * 100 + "\n") * 120  # >16 KiB
    log_p.write_text(
        filler + "debug1: remote forward success for: listen 127.0.0.1:22999, connect 127.0.0.1:22\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)
    with pytest.raises(tunnel.TunnelUsageError) as exc_b1_bad:
        asyncio.run(
            tunnel._wait_and_verify_tunnel_ready(
                pid=99992,
                created=1.0,
                bridge="b1",
                remote_port=22951,
                local_port=22,
                ssh_options=[],
                isolated_config_path=None,
                log_path=log_p,
                log_offset=9999999,  # larger than file size -> must treat as rotated & start from 0!
                connect_timeout=0.5,
                skip_bridge_checks=False,
                allow_non_loopback=False,
                verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22951"], "nonLoopback": []},
            )
        )
    assert exc_b1_bad.value.error_code == "loopback_unverified"
    # Append matching port on the SAME line past >16 KiB -> MUST succeed!
    with log_p.open("a", encoding="utf-8") as fh:
        fh.write("debug1: remote forward success for: listen 127.0.0.1:22951, connect 127.0.0.1:22\n")
    ok_b1 = asyncio.run(
        tunnel._wait_and_verify_tunnel_ready(
            pid=99992,
            created=1.0,
            bridge="b1",
            remote_port=22951,
            local_port=22,
            ssh_options=[],
            isolated_config_path=None,
            log_path=log_p,
            log_offset=9999999,
            connect_timeout=1.0,
            skip_bridge_checks=False,
            allow_non_loopback=False,
            verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22951"], "nonLoopback": []},
        )
    )
    assert ok_b1 is not None and ok_b1["verified"] is True

    # 2. B3: Optional registration loses response -> `tunnel_down` recovers token and cleanly deregisters from bridge!
    st_cli = tmp_path / "b3-cli"
    st_br = tmp_path / "b3-br"
    drop_once = {"dropped": False}

    async def _bridge_rpc_b3(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            res = tunnel.register_ephemeral_tunnel(
                state_dir=st_br,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-1",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            if not drop_once["dropped"]:
                drop_once["dropped"] = True
                raise RuntimeError("response dropped after commit")
            return res
        if op == "tunnel.deregister":
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_br,
                name=payload["name"],
                registration_token=payload.get("registrationToken"),
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node="cli-1",
            )
        return {}

    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    up_opt = asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_cli,
            bridge="b1",
            name="opt-loss",
            remote_port=22952,
            register_as="win-opt",
            require_register=False,
            local_node_id="cli-1",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (55501, 10.0, ["ssh"]),
            bridge_rpc_fn=_bridge_rpc_b3,
        )
    )
    assert up_opt["status"] == "running" and up_opt["registeredAs"] is None
    assert "win-opt" in (state.read_json(tunnel._registry_path(st_br)) or {}).get("nodes", {})
    # Now `tunnel_down` recovers the pending registration and deregisters `win-opt` from the bridge!
    down_opt = asyncio.run(
        tunnel.tunnel_down(state_dir=st_cli, name="opt-loss", local_node_id="cli-1", bridge_rpc_fn=_bridge_rpc_b3)
    )
    assert down_opt["status"] == "stopped" and down_opt["deregistered"] is True
    assert "win-opt" not in (state.read_json(tunnel._registry_path(st_br)) or {}).get("nodes", {})

    # 3. M6: Cross-rotation incremental read delivers ALL events (2, 3, 4) with ZERO false gaps!
    rot_store = SessionOverlayStore(tmp_path / "m6-rot", max_events_bytes=120)
    rot_s = rot_store.create_session("claude", title="rot-m6", cwd=str(tmp_path))
    rot_sid = rot_s["sessionId"]
    rot_store.append_event("claude", rot_sid, {"kind": "assistant_delta", "turnId": "t1", "text": "ev1-" + "a" * 30})
    w_rot: dict = {}
    em_r1, _ = drv_wait.evaluate_driver_sessions(
        rot_store, [{"harness": "claude", "sessionId": rot_sid}], node_id="local", working_sessions=w_rot
    )
    # Cursor is now at seq=1 with cached (readSegment="events.jsonl", readOffset>0, readGeneration=1)
    assert w_rot[f"local:claude:{rot_sid}"]["lastSeq"] == 1
    # Append 3 more events, triggering real file rotation (`events.jsonl` -> `events.jsonl.1`, new `events.jsonl`)
    rot_store.append_event("claude", rot_sid, {"kind": "assistant_delta", "turnId": "t1", "text": "ev2-" + "b" * 30})
    rot_store.append_event("claude", rot_sid, {"kind": "assistant_delta", "turnId": "t1", "text": "ev3-" + "c" * 30})
    rot_store.append_event("claude", rot_sid, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "ev4"})
    st_before = w_rot[f"local:claude:{rot_sid}"]
    evs_after, _, _, gaps_after, _, _, _ = rot_store.read_events_incremental(
        "claude",
        rot_sid,
        after_seq=st_before["lastSeq"],
        start_segment=st_before.get("readSegment"),
        start_offset=int(st_before.get("readOffset") or 0),
        start_generation=st_before.get("readGeneration"),
    )
    assert [e["seq"] for e in evs_after] == [2, 3, 4], f"Rotation skipped events! got {[e['seq'] for e in evs_after]}"
    assert gaps_after == [], f"False gaps across rotation: {gaps_after}"

    # 4. M1: Indented adjacent `Host` block preserved when updating previous `Host` block
    indented_cfg = (
        "Host win-a\n"
        "    HostName 127.0.0.1\n"
        "    Port 22901\n"
        "    Host indented-b\n"
        "        HostName 127.0.0.1\n"
        "        Port 21200\n"
    )
    up_ind = tunnel._upsert_ssh_host_block(indented_cfg, "win-a", "Host win-a\n    HostName 127.0.0.1\n    Port 22988\n")
    assert "Port 22988" in up_ind and "Host indented-b" in up_ind and "Port 21200" in up_ind

    # 5. M4: Atomic `tunnel_down(..., expected_pid, expected_epoch)` refuses to stop replaced tunnel
    st_m4 = tmp_path / "m4-lock"
    tp_m4 = tunnel._tunnel_state_path(st_m4, "m4-atomic")
    state.atomic_json(
        tp_m4,
        {"name": "m4-atomic", "bridge": "b1", "remotePort": 22953, "localPort": 22, "pid": 2002, "created": 20.0, "epoch": 2, "status": "running"},
    )
    res_m4 = asyncio.run(tunnel.tunnel_down(state_dir=st_m4, name="m4-atomic", expected_pid=1001, expected_epoch=1))
    assert res_m4["status"] == "ownership_mismatch" and res_m4["stopped"] is False
    assert state.read_json(tp_m4)["pid"] == 2002

    # 6. M8: Idempotent `send --request-id --consumer` replay BEFORE first `wait` does NOT skip unconsumed turn!
    mock_m8s = tmp_path / "mock_m8s.py"
    mock_m8s.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'m8s-1'}), flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'m8s-1','result':'SEND_OK'}), flush=True)\n",
        encoding="utf-8",
    )
    st_m8s, bus_m8s, cfg_m8s = tmp_path / "st-m8s", tmp_path / "bus-m8s", tmp_path / "cfg-m8s.json"
    cfg_m8s.write_text(json.dumps({"drivers": {"claude": {"binary": str(mock_m8s)}}}), encoding="utf-8")
    cr_s = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8s), "--state-dir", str(st_m8s), "--bus-dir", str(bus_m8s),
        "create", "--harness", "claude", "--cwd", str(tmp_path),
    ])))
    send_argv = [
        "--config-file", str(cfg_m8s), "--state-dir", str(st_m8s), "--bus-dir", str(bus_m8s),
        "send", "--session", cr_s["sessionId"], "--message", "go",
        "--request-id", "req-send-idem-1", "--consumer", "orch-s", "--wait", "--timeout", "15",
    ]
    asyncio.run(cli.run(cli.parser().parse_args(send_argv)))
    # Replay BEFORE calling wait!
    asyncio.run(cli.run(cli.parser().parse_args(send_argv)))
    w_after_replay = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8s), "--state-dir", str(st_m8s), "--bus-dir", str(bus_m8s),
        "wait", "--session", f"claude:{cr_s['sessionId']}", "--consumer", "orch-s", "--timeout", "3",
    ])))
    assert w_after_replay["status"] == "events"

    # 7. M9b: Progress delta + marker appearing ONLY in `turn_completed.text` MUST wake!
    s_m9 = rot_store.create_session("claude", title="m9-final-only", cwd=str(tmp_path))
    sid_m9 = s_m9["sessionId"]
    rot_store.append_event("claude", sid_m9, {"kind": "assistant_delta", "turnId": "t1", "text": "Working...\n"})
    rot_store.append_event("claude", sid_m9, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "READY"})
    em_m9, _ = drv_wait.evaluate_driver_sessions(
        rot_store, [{"harness": "claude", "sessionId": sid_m9}], node_id="local", working_sessions={}, markers=["READY"]
    )
    assert [e["marker"] for e in em_m9 if e["kind"] == "session_marker"] == ["READY"]

    # 8. Minor B6: `audit.runtime` service appears in `autostart_status` list!
    st_list = tmp_path / "st-list"
    fake_home = tmp_path / "home-list"
    fake_home.mkdir()
    reg_list: dict[str, str] = {}
    ta.install_tunnel_autostart(
        state_dir=st_list,
        bridge="k8s-gpu",
        name="audit.runtime",
        remote_port=22954,
        yes=True,
        start_now=False,
        platform_override="windows",
        home=fake_home,
        winreg_set_fn=lambda k, v: reg_list.__setitem__(k, v),
        winreg_get_fn=lambda k: reg_list.get(k),
    )
    listed = ta.autostart_status(
        state_dir=st_list,
        platform_override="windows",
        home=fake_home,
        winreg_get_fn=lambda k: reg_list.get(k),
    )
    assert any(row["name"] == "audit.runtime" for row in listed["autostart"])


def test_round5_final_5_fixes(tmp_path: Path, monkeypatch):
    # 1. B1: `_wait_and_verify_tunnel_ready` matches ONLY the `listen` port on the same line
    # (NEVER the `connect` port and NEVER a line lacking `listen`).
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)
    log_connect_only = tmp_path / "b1_connect_only.log"
    log_connect_only.write_text(
        "debug1: OpenSSH_9.6\n"
        "debug1: remote forward success for: listen 127.0.0.1:22999, connect 127.0.0.1:22961\n",
        encoding="utf-8",
    )
    with pytest.raises(tunnel.TunnelUsageError) as exc_conn:
        asyncio.run(
            tunnel._wait_and_verify_tunnel_ready(
                pid=99992,
                created=1.0,
                bridge="b1",
                remote_port=22961,
                local_port=22961,
                ssh_options=[],
                isolated_config_path=None,
                log_path=log_connect_only,
                log_offset=0,
                connect_timeout=0.35,
                skip_bridge_checks=False,
                allow_non_loopback=False,
                verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22961"], "nonLoopback": []},
            )
        )
    assert exc_conn.value.error_code == "loopback_unverified"

    log_missing_listen = tmp_path / "b1_no_listen.log"
    log_missing_listen.write_text(
        "debug1: OpenSSH_9.6\n"
        "debug1: remote forward success for: connect 127.0.0.1:22961\n",
        encoding="utf-8",
    )
    with pytest.raises(tunnel.TunnelUsageError) as exc_nolisten:
        asyncio.run(
            tunnel._wait_and_verify_tunnel_ready(
                pid=99993,
                created=1.0,
                bridge="b1",
                remote_port=22961,
                local_port=22961,
                ssh_options=[],
                isolated_config_path=None,
                log_path=log_missing_listen,
                log_offset=0,
                connect_timeout=0.35,
                skip_bridge_checks=False,
                allow_non_loopback=False,
                verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22961"], "nonLoopback": []},
            )
        )
    assert exc_nolisten.value.error_code == "loopback_unverified"

    log_valid_listen = tmp_path / "b1_valid_listen.log"
    log_valid_listen.write_text(
        "debug1: OpenSSH_9.6\n"
        "debug1: remote forward success for: listen 127.0.0.1:22961, connect 127.0.0.1:22\n",
        encoding="utf-8",
    )
    ok_check = asyncio.run(
        tunnel._wait_and_verify_tunnel_ready(
            pid=99994,
            created=1.0,
            bridge="b1",
            remote_port=22961,
            local_port=22,
            ssh_options=[],
            isolated_config_path=None,
            log_path=log_valid_listen,
            log_offset=0,
            connect_timeout=1.0,
            skip_bridge_checks=False,
            allow_non_loopback=False,
            verify_loopback_fn=lambda *a, **kw: {"ok": True, "verified": True, "listeners": ["127.0.0.1:22961"], "nonLoopback": []},
        )
    )
    assert ok_check and ok_check["verified"] is True

    # 2. B3:
    # (a) `--require-register` rolls back local state leaving ONLY pending-register file after bridge committed:
    #     `tunnel_down` deregisters on bridge via `tunnel.deregister` recovery proof (NEVER calls `tunnel.register`!)
    # (b) When first registration never reached the bridge, `tunnel_down` gets `not_found`, removes pending file,
    #     and NEVER creates a bridge entry!
    # (c) `RemoteRpcError.error_code` survives real `run_rpc_stdio` -> `SshTransport._parse_response` so
    #     pre-commit rejections (`tunnel_registration_disabled`) unlink the pending file cleanly.
    st_cli_a, st_br_a = tmp_path / "r5-b3a-cli", tmp_path / "r5-b3a-br"
    rpc_ops_a: list[str] = []

    async def _bridge_rpc_r5a(op, payload, *, request_id=None):
        rpc_ops_a.append(op)
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            tunnel.register_ephemeral_tunnel(
                state_dir=st_br_a,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r5",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            raise RuntimeError("response lost after bridge commit")
        if op == "tunnel.deregister":
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_br_a,
                name=payload["name"],
                registration_token=payload.get("registrationToken"),
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node="cli-r5",
            )
        return {}

    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli_a,
                bridge="b1",
                name="req-drop",
                remote_port=22962,
                register_as="win-req-drop",
                require_register=True,
                local_node_id="cli-r5",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55601, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_rpc_r5a,
            )
        )
    # Local state was rolled back, pending file remains, bridge holds the committed registration.
    assert not tunnel._tunnel_state_path(st_cli_a, "req-drop").exists()
    assert tunnel._pending_register_path(st_cli_a, "req-drop").exists()
    assert "win-req-drop" in (state.read_json(tunnel._registry_path(st_br_a)) or {}).get("nodes", {})

    rpc_ops_a.clear()
    down_a = asyncio.run(
        tunnel.tunnel_down(state_dir=st_cli_a, name="req-drop", local_node_id="cli-r5", bridge_rpc_fn=_bridge_rpc_r5a)
    )
    assert down_a["status"] == "stopped" and down_a["deregistered"] is True
    assert "tunnel.register" not in rpc_ops_a
    assert "tunnel.deregister" in rpc_ops_a
    assert not tunnel._pending_register_path(st_cli_a, "req-drop").exists()
    assert "win-req-drop" not in (state.read_json(tunnel._registry_path(st_br_a)) or {}).get("nodes", {})

    # (b) First registration never reached bridge: `tunnel_down` MUST NOT create any bridge entry!
    st_cli_b, st_br_b = tmp_path / "r5-b3b-cli", tmp_path / "r5-b3b-br"
    rpc_ops_b: list[str] = []

    async def _bridge_rpc_r5b(op, payload, *, request_id=None):
        rpc_ops_b.append(op)
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            raise RuntimeError("network dropped BEFORE reaching bridge")
        if op == "tunnel.deregister":
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_br_b,
                name=payload["name"],
                registration_token=payload.get("registrationToken"),
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node="cli-r5",
            )
        return {}

    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli_b,
                bridge="b1",
                name="never-reached",
                remote_port=22963,
                register_as="win-never",
                require_register=True,
                local_node_id="cli-r5",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55602, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_rpc_r5b,
            )
        )
    rpc_ops_b.clear()
    down_b = asyncio.run(
        tunnel.tunnel_down(state_dir=st_cli_b, name="never-reached", local_node_id="cli-r5", bridge_rpc_fn=_bridge_rpc_r5b)
    )
    assert down_b["status"] == "stopped" and down_b["deregistered"] is False
    assert "tunnel.register" not in rpc_ops_b
    assert not tunnel._pending_register_path(st_cli_b, "never-reached").exists()
    assert not (state.read_json(tunnel._registry_path(st_br_b)) or {}).get("nodes", {})

    # (c) Real RPC stdio round-trip preserves `errorCode` into `RemoteRpcError.error_code` and cleans pending file!
    st_rpc_br = tmp_path / "r5-rpc-br"
    cfg_rpc_br = tmp_path / "r5-rpc-br.json"
    cfg_rpc_br.write_text(json.dumps({"allowTunnelRegistration": False}), encoding="utf-8")
    req_env = {
        "protoVersion": 1,
        "op": "tunnel.register",
        "requestId": "treg-r5-disabled",
        "originNode": "cli-r5",
        "args": {
            "stateDir": str(st_rpc_br),
            "configFile": str(cfg_rpc_br),
            "name": "win-dis",
            "remotePort": 22964,
            "remoteUser": "tester",
            "remoteOs": "windows",
            "epoch": 1,
            "recoverySecret": "hrec-disabled",
        },
    }
    proc = subprocess.run(
        [sys.executable, "-m", "harness_mux.cli", "rpc"],
        input=(json.dumps(req_env) + "\n").encode("utf-8"),
        capture_output=True,
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    spec_dummy = nodes.NodeSpec(name="b-rpc", transport="ssh", target="b-rpc")
    transport = rpc.SshTransport(spec_dummy)
    with pytest.raises(rpc.RemoteRpcError) as exc_rpc:
        transport._parse_response(proc.stdout, proc.stderr, proc.returncode, mutating=True, request_id="treg-r5-disabled")
    assert exc_rpc.value.error_code == "tunnel_registration_disabled"

    # Verify `_register_with_pending_recovery` unlinks pending file on that exact RemoteRpcError!
    st_cli_c = tmp_path / "r5-b3c-cli"

    async def _bridge_rpc_disabled(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        raise exc_rpc.value

    with pytest.raises(rpc.RemoteRpcError):
        asyncio.run(
            tunnel._register_with_pending_recovery(
                state_dir=st_cli_c,
                tunnel_name="dis-tun",
                bridge="b-rpc",
                ssh_options=[],
                isolated_ssh_config=False,
                isolated_config_path=None,
                register_as="win-dis",
                remote_port=22964,
                remote_user="tester",
                remote_os="windows",
                bridge_ssh_alias=None,
                epoch=1,
                origin_node="cli-r5",
                prev_token=None,
                bridge_rpc_fn=_bridge_rpc_disabled,
            )
        )
    assert not tunnel._pending_register_path(st_cli_c, "dis-tun").exists()

    # 3. M1: `_upsert_ssh_host_block` preserves adjacent `Host=` and `Match=` blocks!
    eq_cfg = (
        "Host=win-eq\n"
        "    HostName 127.0.0.1\n"
        "    Port 22901\n"
        "Host=eq-neighbor\n"
        "    HostName 127.0.0.1\n"
        "    Port 21200\n"
        "Match=host other\n"
        "    User bob\n"
    )
    up_eq = tunnel._upsert_ssh_host_block(eq_cfg, "win-eq", "Host win-eq\n    HostName 127.0.0.1\n    Port 22990\n")
    assert "Port 22990" in up_eq
    assert "Host=eq-neighbor" in up_eq and "Port 21200" in up_eq
    assert "Match=host other" in up_eq and "User bob" in up_eq

    # 4. M8: If first `send --request-id --consumer` succeeded but crashed before writing consumer anchor,
    #    replaying with the same `--request-id --consumer` backfills the anchor at the original `preSeq` (0)
    #    so subsequent `wait` wakes on that turn instead of skipping it!
    mock_m8r5 = tmp_path / "mock_m8r5.py"
    mock_m8r5.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'m8r5-1'}), flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'m8r5-1','result':'CRASH_ANCHOR_OK'}), flush=True)\n",
        encoding="utf-8",
    )
    st_m8, bus_m8, cfg_m8 = tmp_path / "st-m8r5", tmp_path / "bus-m8r5", tmp_path / "cfg-m8r5.json"
    cfg_m8.write_text(json.dumps({"drivers": {"claude": {"binary": str(mock_m8r5)}}}), encoding="utf-8")
    cr_m8 = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "create", "--harness", "claude", "--cwd", str(tmp_path),
    ])))
    send_m8_argv = [
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "send", "--session", cr_m8["sessionId"], "--message", "go",
        "--request-id", "req-m8-crash-1", "--consumer", "orch-m8r5", "--wait", "--timeout", "15",
    ]
    asyncio.run(cli.run(cli.parser().parse_args(send_m8_argv)))
    # Simulate process crash right before writing the consumer cursor anchor: delete all cursor files!
    for cfile in (bus_m8 / "cursors").rglob("*.json"):
        cfile.unlink()
    # Replay same idempotent send: MUST backfill anchor at original preSeq (0)!
    asyncio.run(cli.run(cli.parser().parse_args(send_m8_argv)))
    w_m8 = asyncio.run(cli.run(cli.parser().parse_args([
        "--config-file", str(cfg_m8), "--state-dir", str(st_m8), "--bus-dir", str(bus_m8),
        "wait", "--session", f"claude:{cr_m8['sessionId']}", "--consumer", "orch-m8r5", "--timeout", "3",
    ])))
    assert w_m8["status"] == "events"
    assert any(ev["kind"] == "session_turn_completed" for ev in w_m8["events"])

    # 5. M9b: In `substring` mode, streamed partial prefix (`READY, pre`) followed by `turn_completed.text`
    #    (`READY, prepared`) MUST emit ONLY ONE `session_marker` for `READY` (zero duplicate wakes)!
    st_sub = SessionOverlayStore(tmp_path / "m9b-sub")
    s_sub = st_sub.create_session("claude", title="sub-dedup", cwd=str(tmp_path))
    sid_sub = s_sub["sessionId"]
    st_sub.append_event("claude", sid_sub, {"kind": "assistant_delta", "turnId": "t1", "text": "READY, pre"})
    w_sub: dict = {}
    em_sub1, _ = drv_wait.evaluate_driver_sessions(
        st_sub,
        [{"harness": "claude", "sessionId": sid_sub}],
        node_id="local",
        working_sessions=w_sub,
        markers=["READY"],
        marker_mode="substring",
    )
    assert [e["marker"] for e in em_sub1 if e["kind"] == "session_marker"] == ["READY"]
    st_sub.append_event("claude", sid_sub, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "READY, prepared"})
    em_sub2, _ = drv_wait.evaluate_driver_sessions(
        st_sub,
        [{"harness": "claude", "sessionId": sid_sub}],
        node_id="local",
        working_sessions=w_sub,
        markers=["READY"],
        marker_mode="substring",
    )
    assert [e for e in em_sub2 if e["kind"] == "session_marker"] == [], f"Duplicate substring marker emitted: {em_sub2}"
    assert w_sub[f"local:claude:{sid_sub}"].get("ackedTurnId") == "t1"


def test_round6_final_4_fixes(tmp_path: Path, monkeypatch):
    # 1. B3a: Pending-only cleanup preserves & uses `--isolated-ssh-config` (`-F`), even across rollback or missing file
    st_iso_cli, st_iso_br = tmp_path / "r6-iso-cli", tmp_path / "r6-iso-br"
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)

    async def _bridge_drop_iso(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            tunnel.register_ephemeral_tunnel(
                state_dir=st_iso_br,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r6",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            raise RuntimeError("response lost after bridge commit")
        return {}

    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_iso_cli,
                bridge="b-iso",
                name="iso-drop",
                remote_port=22971,
                isolated_ssh_config=True,
                register_as="win-iso-drop",
                require_register=True,
                local_node_id="cli-r6",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55701, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_drop_iso,
            )
        )
    iso_path = tunnel._tunnel_iso_config_path(st_iso_cli, "iso-drop")
    assert not tunnel._tunnel_state_path(st_iso_cli, "iso-drop").exists()
    assert tunnel._pending_register_path(st_iso_cli, "iso-drop").exists()
    assert iso_path.is_file(), "Rollback must preserve isolated SSH config while pending registration remains"

    # Spy on SshTransport to verify REAL tunnel_down passes `spec.ssh_config_file` (`-F <iso_path>`)!
    seen_specs: list[nodes.NodeSpec] = []

    class _FakeIsoTransport:
        def __init__(self, spec: nodes.NodeSpec):
            self.spec = spec
            seen_specs.append(spec)

        async def call(self, op, payload, *, origin_node=None, mutating=False, timeout=15.0, **kw):
            assert op == "tunnel.deregister"
            assert self.spec.ssh_config_file and Path(self.spec.ssh_config_file).is_file()
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_iso_br,
                name=payload["name"],
                registration_token=payload.get("registrationToken") or "",
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node=origin_node,
            )

    monkeypatch.setattr(rpc, "SshTransport", _FakeIsoTransport)
    # Also verify recreating the isolated config if it was somehow deleted before `tunnel_down`!
    iso_path.unlink()
    pending_iso_expected = tunnel._pending_iso_config_path(st_iso_cli, "iso-drop")
    down_iso = asyncio.run(tunnel.tunnel_down(state_dir=st_iso_cli, name="iso-drop", local_node_id="cli-r6"))
    assert down_iso["status"] == "stopped" and down_iso["deregistered"] is True
    assert len(seen_specs) == 1 and seen_specs[0].ssh_config_file == str(pending_iso_expected)
    assert not tunnel._pending_register_path(st_iso_cli, "iso-drop").exists()
    assert not pending_iso_expected.exists()
    assert not iso_path.exists()
    assert "win-iso-drop" not in (state.read_json(tunnel._registry_path(st_iso_br)) or {}).get("nodes", {})

    # 2. B3b: `tunnel_down --all` includes pending-only registration records!
    st_all_cli, st_all_br = tmp_path / "r6-all-cli", tmp_path / "r6-all-br"

    async def _bridge_all_rpc(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            tunnel.register_ephemeral_tunnel(
                state_dir=st_all_br,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r6-all",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            raise RuntimeError("response lost")
        if op == "tunnel.deregister":
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_all_br,
                name=payload["name"],
                registration_token=payload.get("registrationToken") or "",
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node="cli-r6-all",
            )
        return {}

    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_all_cli,
                bridge="b-all",
                name="pending-only-all",
                remote_port=22972,
                register_as="win-all-drop",
                require_register=True,
                local_node_id="cli-r6-all",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55702, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_all_rpc,
            )
        )
    down_all = asyncio.run(
        tunnel.tunnel_down(state_dir=st_all_cli, all_tunnels=True, local_node_id="cli-r6-all", bridge_rpc_fn=_bridge_all_rpc)
    )
    assert down_all["status"] == "stopped"
    assert len(down_all["results"]) == 1
    assert down_all["results"][0]["name"] == "pending-only-all"
    assert down_all["results"][0]["deregistered"] is True
    assert not tunnel._pending_register_path(st_all_cli, "pending-only-all").exists()
    assert "win-all-drop" not in (state.read_json(tunnel._registry_path(st_all_br)) or {}).get("nodes", {})

    # 3. M1: `Host = alias` (spaced `=`) is replaced in place without leaving old stale port active!
    spaced_cfg = (
        "Host = win-spaced\n"
        "    HostName 127.0.0.1\n"
        "    Port 22901\n"
        "Host = neighbor-spaced\n"
        "    HostName 127.0.0.1\n"
        "    Port 21200\n"
        "Match = host other\n"
        "    User bob\n"
    )
    up_sp = tunnel._upsert_ssh_host_block(spaced_cfg, "win-spaced", "Host win-spaced\n    HostName 127.0.0.1\n    Port 22995\n")
    assert "Port 22901" not in up_sp, f"Old stale block remained: {up_sp}"
    assert "Port 22995" in up_sp
    assert "Host = neighbor-spaced" in up_sp and "Port 21200" in up_sp
    assert "Match = host other" in up_sp and "User bob" in up_sp

    # 4. M9b: Blank line before marker keeps identical line indices between stream and terminal summary,
    #    AND genuinely different terminal text on the same line still wakes!
    st_bl = SessionOverlayStore(tmp_path / "r6-m9b")
    s1 = st_bl.create_session("claude", title="blank-line-1", cwd=str(tmp_path))
    sid1 = s1["sessionId"]
    st_bl.append_event("claude", sid1, {"kind": "assistant_delta", "turnId": "t1", "text": "Working\n\nREADY, pre"})
    w1: dict = {}
    em1, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid1}], node_id="local", working_sessions=w1, markers=["READY"], marker_mode="substring"
    )
    assert [e["marker"] for e in em1 if e["kind"] == "session_marker"] == ["READY"]
    st_bl.append_event("claude", sid1, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "Working\n\nREADY, prepared"})
    em2, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid1}], node_id="local", working_sessions=w1, markers=["READY"], marker_mode="substring"
    )
    assert [e for e in em2 if e["kind"] == "session_marker"] == [], f"Blank line caused duplicate wake: {em2}"

    # Identical full text with blank line in stream & terminal
    s2 = st_bl.create_session("claude", title="blank-line-2", cwd=str(tmp_path))
    sid2 = s2["sessionId"]
    st_bl.append_event("claude", sid2, {"kind": "assistant_delta", "turnId": "t1", "text": "Working\n\nREADY, prepared"})
    w2: dict = {}
    em2a, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid2}], node_id="local", working_sessions=w2, markers=["READY"], marker_mode="substring"
    )
    assert [e["marker"] for e in em2a if e["kind"] == "session_marker"] == ["READY"]
    st_bl.append_event("claude", sid2, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "Working\n\nREADY, prepared"})
    em2b, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid2}], node_id="local", working_sessions=w2, markers=["READY"], marker_mode="substring"
    )
    assert [e for e in em2b if e["kind"] == "session_marker"] == []

    # Distinct terminal text at same line index MUST NOT be suppressed
    s3 = st_bl.create_session("claude", title="distinct-term", cwd=str(tmp_path))
    sid3 = s3["sessionId"]
    st_bl.append_event("claude", sid3, {"kind": "assistant_delta", "turnId": "t1", "text": "READY: draft"})
    w3: dict = {}
    em3a, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid3}], node_id="local", working_sessions=w3, markers=["READY"], marker_mode="substring"
    )
    assert [e["marker"] for e in em3a if e["kind"] == "session_marker"] == ["READY"]
    st_bl.append_event("claude", sid3, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "READY: final"})
    em3b, _ = drv_wait.evaluate_driver_sessions(
        st_bl, [{"harness": "claude", "sessionId": sid3}], node_id="local", working_sessions=w3, markers=["READY"], marker_mode="substring"
    )
    assert [e["marker"] for e in em3b if e["kind"] == "session_marker"] == ["READY"]


def test_round7_final_2_fixes(tmp_path: Path, monkeypatch):
    # 1. B3a: Restarting same tunnel name with different SSH Port=22152 (no register) MUST NOT redirect
    #    pending deregistration away from original Port=22151!
    st_cli, st_br_22151 = tmp_path / "r7-b3a-cli", tmp_path / "r7-b3a-br"
    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)

    async def _bridge_22151_drop(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            tunnel.register_ephemeral_tunnel(
                state_dir=st_br_22151,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r7",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            raise RuntimeError("response lost on 22151")
        return {}

    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli,
                bridge="b-port",
                name="reuse-name",
                remote_port=22981,
                ssh_options=["Port=22151"],
                isolated_ssh_config=True,
                register_as="win-port-1",
                require_register=True,
                local_node_id="cli-r7",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55801, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_22151_drop,
            )
        )
    # Restart SAME tunnel name WITHOUT registration on a DIFFERENT SSH port (22152) -> overwrites active ssh_config!
    up2 = asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_cli,
            bridge="b-port",
            name="reuse-name",
            remote_port=22982,
            ssh_options=["Port=22152"],
            isolated_ssh_config=True,
            local_node_id="cli-r7",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (55802, 20.0, ["ssh"]),
        )
    )
    assert up2["status"] == "running"
    assert "Port 22152" in tunnel._tunnel_iso_config_path(st_cli, "reuse-name").read_text(encoding="utf-8")

    # Now `tunnel_down` MUST build a dedicated pending isolated SSH config with `Port 22151` (NOT 22152)!
    observed_configs: list[tuple[str, str]] = []

    class _PortCheckingTransport:
        def __init__(self, spec: nodes.NodeSpec):
            self.spec = spec

        async def call(self, op, payload, *, origin_node=None, **kw):
            assert op == "tunnel.deregister"
            assert self.spec.ssh_config_file is not None
            cfg_txt = Path(self.spec.ssh_config_file).read_text(encoding="utf-8")
            observed_configs.append((self.spec.ssh_config_file, cfg_txt))
            if "Port 22151" not in cfg_txt:
                return {"deregistered": False, "node": payload["name"], "reason": "not_found"}
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_br_22151,
                name=payload["name"],
                registration_token=payload.get("registrationToken") or "",
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node=origin_node,
            )

    monkeypatch.setattr(rpc, "SshTransport", _PortCheckingTransport)
    down_reused = asyncio.run(tunnel.tunnel_down(state_dir=st_cli, name="reuse-name", local_node_id="cli-r7"))
    assert down_reused["status"] == "stopped" and down_reused["deregistered"] is True
    assert len(observed_configs) == 1
    assert "Port 22151" in observed_configs[0][1] and "Port 22152" not in observed_configs[0][1]
    assert "win-port-1" not in (state.read_json(tunnel._registry_path(st_br_22151)) or {}).get("nodes", {})
    assert not tunnel._pending_register_path(st_cli, "reuse-name").exists()

    # 2. B3b: Pending registration on old bridge + active tunnel of SAME name on replacement bridge ->
    #    `tunnel_down --all` stops active tunnel AND deregisters old bridge pending registration!
    st_cli2, st_br_old, st_br_new = tmp_path / "r7-b3b-cli", tmp_path / "r7-b3b-old", tmp_path / "r7-b3b-new"
    calls_by_bridge: list[str] = []

    class _TwoBridgeTransport:
        def __init__(self, spec: nodes.NodeSpec):
            self.spec = spec

        async def call(self, op, payload, *, origin_node=None, **kw):
            calls_by_bridge.append(f"{self.spec.target}:{op}")
            target_st = st_br_old if self.spec.target == "bridge-old" else st_br_new
            if op == "tunnel.deregister":
                return tunnel.deregister_ephemeral_tunnel(
                    state_dir=target_st,
                    name=payload["name"],
                    registration_token=payload.get("registrationToken") or "",
                    fingerprint=payload.get("fingerprint"),
                    request_id=payload.get("recoveryRequestId"),
                    epoch=payload.get("epoch"),
                    recovery_secret=payload.get("recoverySecret"),
                    origin_node=origin_node,
                )
            return {}

    async def _old_bridge_drop(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            tunnel.register_ephemeral_tunnel(
                state_dir=st_br_old,
                configured_nodes={},
                allow_tunnel_registration=True,
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r7b",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            raise RuntimeError("response dropped on bridge-old")
        return {}

    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli2,
                bridge="bridge-old",
                name="shared-nm",
                remote_port=22983,
                register_as="win-old",
                require_register=True,
                local_node_id="cli-r7b",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55803, 10.0, ["ssh"]),
                bridge_rpc_fn=_old_bridge_drop,
            )
        )
    # Start replacement tunnel with SAME name on `bridge-new` (unregistered)
    asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_cli2,
            bridge="bridge-new",
            name="shared-nm",
            remote_port=22984,
            local_node_id="cli-r7b",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (55804, 20.0, ["ssh"]),
        )
    )
    monkeypatch.setattr(rpc, "SshTransport", _TwoBridgeTransport)
    down_all2 = asyncio.run(tunnel.tunnel_down(state_dir=st_cli2, all_tunnels=True, local_node_id="cli-r7b"))
    assert down_all2["status"] == "stopped"
    assert "bridge-old:tunnel.deregister" in calls_by_bridge
    assert "win-old" not in (state.read_json(tunnel._registry_path(st_br_old)) or {}).get("nodes", {})
    assert not tunnel._pending_register_path(st_cli2, "shared-nm").exists()

    # 3. M9b: 200 streaming continuations on a single line containing `READY` MUST NOT evict its own dedup key!
    st_long = SessionOverlayStore(tmp_path / "r7-m9b")
    s_long = st_long.create_session("claude", title="long-stream", cwd=str(tmp_path))
    sid_long = s_long["sessionId"]
    w_long: dict = {}
    full_chunks = ["READY"] + [f" c{i}" for i in range(200)]
    total_marker_events: list[dict] = []
    for chunk in full_chunks:
        st_long.append_event("claude", sid_long, {"kind": "assistant_delta", "turnId": "t1", "text": chunk})
        em, _ = drv_wait.evaluate_driver_sessions(
            st_long,
            [{"harness": "claude", "sessionId": sid_long}],
            node_id="local",
            working_sessions=w_long,
            markers=["READY"],
            marker_mode="substring",
        )
        total_marker_events.extend(e for e in em if e["kind"] == "session_marker")
    assert len(total_marker_events) == 1, f"Expected 1 marker across 200 deltas, got {len(total_marker_events)}"
    st_long.append_event("claude", sid_long, {"kind": "turn_completed", "turnId": "t1", "status": "completed", "text": "".join(full_chunks)})
    em_final, _ = drv_wait.evaluate_driver_sessions(
        st_long,
        [{"harness": "claude", "sessionId": sid_long}],
        node_id="local",
        working_sessions=w_long,
        markers=["READY"],
        marker_mode="substring",
    )
    assert [e for e in em_final if e["kind"] == "session_marker"] == []


def test_round8_final_3_cases(tmp_path: Path, monkeypatch):
    from harness_mux.drivers.pi import PiDriver

    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)

    # 1. B3a: Registered on default SSH route, then restarted same alias with `--isolated-ssh-config` and lost reply ->
    #    `tunnel_down` deregisters BOTH default-route active registration AND isolated-route pending registration!
    st_cli_a, st_br_def, st_br_iso = tmp_path / "r8-a-cli", tmp_path / "r8-a-def", tmp_path / "r8-a-iso"

    class _IsoSplitTransport:
        def __init__(self, spec: nodes.NodeSpec):
            self.spec = spec

        async def call(self, op, payload, *, request_id=None, origin_node=None, **kw):
            is_iso = bool(self.spec.ssh_config_file)
            br_st = st_br_iso if is_iso else st_br_def
            if op == "ping":
                return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
            if op == "tunnel.register":
                res = tunnel.register_ephemeral_tunnel(
                    state_dir=br_st,
                    configured_nodes={},
                    allow_tunnel_registration=True,
                    authorized_slots={},
                    name=payload["name"],
                    remote_port=payload["remotePort"],
                    remote_user=payload["remoteUser"],
                    remote_os=payload.get("remoteOs", "auto"),
                    request_id=request_id,
                    epoch=payload["epoch"],
                    origin_node=origin_node or "cli-r8a",
                    registration_token=payload.get("registrationToken"),
                    recovery_secret=payload.get("recoverySecret"),
                )
                if is_iso:
                    raise RuntimeError("isolated route dropped reply after commit")
                return res
            if op == "tunnel.deregister":
                return tunnel.deregister_ephemeral_tunnel(
                    state_dir=br_st,
                    name=payload["name"],
                    registration_token=payload.get("registrationToken") or "",
                    fingerprint=payload.get("fingerprint"),
                    request_id=payload.get("recoveryRequestId"),
                    epoch=payload.get("epoch"),
                    recovery_secret=payload.get("recoverySecret"),
                    origin_node=origin_node or "cli-r8a",
                )
            return {}

    monkeypatch.setattr(rpc, "SshTransport", _IsoSplitTransport)
    # First: register cleanly on default SSH route
    up_def = asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_cli_a,
            bridge="b-same",
            name="iso-flip",
            remote_port=22985,
            isolated_ssh_config=False,
            register_as="win-same",
            require_register=True,
            local_node_id="cli-r8a",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (55901, 10.0, ["ssh"]),
        )
    )
    assert up_def["registeredAs"] == "win-same"
    assert "win-same" in (state.read_json(tunnel._registry_path(st_br_def)) or {}).get("nodes", {})

    # Second: restart same alias with isolated SSH config, committing on isolated bridge then losing reply!
    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli_a,
                bridge="b-same",
                name="iso-flip",
                remote_port=22985,
                isolated_ssh_config=True,
                register_as="win-same",
                require_register=True,
                local_node_id="cli-r8a",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55902, 20.0, ["ssh"]),
            )
        )
    assert "win-same" in (state.read_json(tunnel._registry_path(st_br_iso)) or {}).get("nodes", {})

    # Now `tunnel_down` MUST deregister BOTH default-route AND isolated-route registrations!
    down_a = asyncio.run(tunnel.tunnel_down(state_dir=st_cli_a, name="iso-flip", local_node_id="cli-r8a"))
    assert down_a["status"] == "stopped" and down_a["deregistered"] is True
    assert "win-same" not in (state.read_json(tunnel._registry_path(st_br_def)) or {}).get("nodes", {})
    assert "win-same" not in (state.read_json(tunnel._registry_path(st_br_iso)) or {}).get("nodes", {})
    assert not tunnel._pending_register_path(st_cli_a, "iso-flip").exists()

    # 2. B3b: Lost registration on bridge-old, then successful `up --register-as` on bridge-new under SAME tunnel name ->
    #    old pending recovery record is preserved, and `tunnel_down` cleans up BOTH bridge-new AND bridge-old!
    st_cli_b, st_old, st_new = tmp_path / "r8-b-cli", tmp_path / "r8-b-old", tmp_path / "r8-b-new"

    class _TwoBridgeRegTransport:
        def __init__(self, spec: nodes.NodeSpec):
            self.spec = spec

        async def call(self, op, payload, *, request_id=None, origin_node=None, **kw):
            br_st = st_old if self.spec.target == "br-old" else st_new
            if op == "ping":
                return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
            if op == "tunnel.register":
                res = tunnel.register_ephemeral_tunnel(
                    state_dir=br_st,
                    configured_nodes={},
                    allow_tunnel_registration=True,
                    authorized_slots={},
                    name=payload["name"],
                    remote_port=payload["remotePort"],
                    remote_user=payload["remoteUser"],
                    remote_os=payload.get("remoteOs", "auto"),
                    request_id=request_id,
                    epoch=payload["epoch"],
                    origin_node=origin_node or "cli-r8b",
                    registration_token=payload.get("registrationToken"),
                    recovery_secret=payload.get("recoverySecret"),
                )
                if self.spec.target == "br-old":
                    raise RuntimeError("br-old dropped reply after commit")
                return res
            if op == "tunnel.deregister":
                return tunnel.deregister_ephemeral_tunnel(
                    state_dir=br_st,
                    name=payload["name"],
                    registration_token=payload.get("registrationToken") or "",
                    fingerprint=payload.get("fingerprint"),
                    request_id=payload.get("recoveryRequestId"),
                    epoch=payload.get("epoch"),
                    recovery_secret=payload.get("recoverySecret"),
                    origin_node=origin_node or "cli-r8b",
                )
            return {}

    monkeypatch.setattr(rpc, "SshTransport", _TwoBridgeRegTransport)
    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli_b,
                bridge="br-old",
                name="switch-br",
                remote_port=22986,
                register_as="win-old-b",
                require_register=True,
                local_node_id="cli-r8b",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55903, 10.0, ["ssh"]),
            )
        )
    # Now successfully register on replacement bridge `br-new` using the SAME tunnel name!
    up_new = asyncio.run(
        tunnel.tunnel_up(
            state_dir=st_cli_b,
            bridge="br-new",
            name="switch-br",
            remote_port=22987,
            register_as="win-new-b",
            require_register=True,
            local_node_id="cli-r8b",
            check_local_port_fn=lambda _p: True,
            skip_bridge_checks=True,
            spawn_fn=lambda **kw: (55904, 20.0, ["ssh"]),
        )
    )
    assert up_new["registeredAs"] == "win-new-b"
    # Old pending entry must STILL be preserved alongside the new active registration!
    assert tunnel._pending_register_path(st_cli_b, "switch-br").exists()
    assert "win-old-b" in (state.read_json(tunnel._registry_path(st_old)) or {}).get("nodes", {})
    assert "win-new-b" in (state.read_json(tunnel._registry_path(st_new)) or {}).get("nodes", {})

    # `tunnel_down` removes BOTH `win-new-b` on `br-new` AND `win-old-b` on `br-old`!
    down_b = asyncio.run(tunnel.tunnel_down(state_dir=st_cli_b, name="switch-br", local_node_id="cli-r8b"))
    assert down_b["status"] == "stopped" and down_b["deregistered"] is True
    assert "win-new-b" not in (state.read_json(tunnel._registry_path(st_new)) or {}).get("nodes", {})
    assert "win-old-b" not in (state.read_json(tunnel._registry_path(st_old)) or {}).get("nodes", {})
    assert not tunnel._pending_register_path(st_cli_b, "switch-br").exists()

    # 3. M9b: Pi `message_update` + `message_end` + `turn_end` emits ONLY ONE `session_marker` wake!
    pi_frames = [
        json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Working\n\nREADY, pre"}}),
        json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "pared"}}),
        json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "Working\n\nREADY, prepared"}]}}),
        json.dumps({"type": "turn_end", "text": "Working\n\nREADY, prepared"}),
    ]
    st_pi = SessionOverlayStore(tmp_path / "r8-pi")
    s_pi = st_pi.create_session("pi", title="pi-dedup", cwd=str(tmp_path))
    sid_pi = s_pi["sessionId"]
    w_pi: dict = {}
    pi_markers: list[dict] = []
    for raw_line in pi_frames:
        parsed = PiDriver.parse_frame(raw_line)
        if parsed is None:
            continue
        parsed["turnId"] = "t1"
        st_pi.append_event("pi", sid_pi, parsed)
        em, _ = drv_wait.evaluate_driver_sessions(
            st_pi,
            [{"harness": "pi", "sessionId": sid_pi}],
            node_id="local",
            working_sessions=w_pi,
            markers=["READY"],
            marker_mode="substring",
        )
        pi_markers.extend(e for e in em if e["kind"] == "session_marker")
    assert len(pi_markers) == 1, f"Pi message_update+message_end+turn_end emitted duplicate wakes: {pi_markers}"


def test_round9_final_2_cases(tmp_path: Path, monkeypatch):
    from harness_mux.drivers.pi import PiDriver

    monkeypatch.setattr(tunnel, "_process_matches_tunnel", lambda *a, **kw: False)
    monkeypatch.setattr(tunnel, "_pid_still_running", lambda _p: True)
    monkeypatch.setattr(tunnel, "_terminate_pid_tree", lambda *a, **kw: True)

    # 1. B3: Bridge commits registration & drops reply -> policy later toggles allow_tunnel_registration=False ->
    #    retry returns `tunnel_registration_disabled`, MUST preserve reused pending recovery record so `tunnel_down`
    #    can still cleanly deregister the committed registration!
    st_cli, st_br = tmp_path / "r9-cli", tmp_path / "r9-br"
    policy_state = {"allow": True, "dropped_once": False}

    async def _bridge_toggle_rpc(op, payload, *, request_id=None):
        if op == "ping":
            return {"version": "0.8.0", "capabilities": {"tunnelOps": ["tunnel.register", "tunnel.deregister"]}}
        if op == "tunnel.register":
            res = tunnel.register_ephemeral_tunnel(
                state_dir=st_br,
                configured_nodes={},
                allow_tunnel_registration=policy_state["allow"],
                authorized_slots={},
                name=payload["name"],
                remote_port=payload["remotePort"],
                remote_user=payload["remoteUser"],
                remote_os=payload.get("remoteOs", "auto"),
                request_id=request_id,
                epoch=payload["epoch"],
                origin_node="cli-r9",
                registration_token=payload.get("registrationToken"),
                recovery_secret=payload.get("recoverySecret"),
            )
            if not policy_state["dropped_once"]:
                policy_state["dropped_once"] = True
                raise RuntimeError("response dropped after commit")
            return res
        if op == "tunnel.deregister":
            return tunnel.deregister_ephemeral_tunnel(
                state_dir=st_br,
                name=payload["name"],
                registration_token=payload.get("registrationToken") or "",
                fingerprint=payload.get("fingerprint"),
                request_id=payload.get("recoveryRequestId"),
                epoch=payload.get("epoch"),
                recovery_secret=payload.get("recoverySecret"),
                origin_node="cli-r9",
            )
        return {}

    # Attempt 1: commits on bridge, then drops response
    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli,
                bridge="b-r9",
                name="toggle-rec",
                remote_port=22991,
                register_as="win-r9",
                require_register=True,
                local_node_id="cli-r9",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55911, 10.0, ["ssh"]),
                bridge_rpc_fn=_bridge_toggle_rpc,
            )
        )
    assert "win-r9" in (state.read_json(tunnel._registry_path(st_br)) or {}).get("nodes", {})
    assert tunnel._pending_register_path(st_cli, "toggle-rec").exists()

    # Bridge disables new registrations before client retries the same binding!
    policy_state["allow"] = False
    with pytest.raises(tunnel.TunnelUsageError):
        asyncio.run(
            tunnel.tunnel_up(
                state_dir=st_cli,
                bridge="b-r9",
                name="toggle-rec",
                remote_port=22991,
                register_as="win-r9",
                require_register=True,
                local_node_id="cli-r9",
                check_local_port_fn=lambda _p: True,
                skip_bridge_checks=True,
                spawn_fn=lambda **kw: (55912, 20.0, ["ssh"]),
                bridge_rpc_fn=_bridge_toggle_rpc,
            )
        )
    # Reused pending record MUST survive the retry rejection!
    assert tunnel._pending_register_path(st_cli, "toggle-rec").exists()
    down_r9 = asyncio.run(
        tunnel.tunnel_down(state_dir=st_cli, name="toggle-rec", local_node_id="cli-r9", bridge_rpc_fn=_bridge_toggle_rpc)
    )
    assert down_r9["status"] == "stopped" and down_r9["deregistered"] is True
    assert "win-r9" not in (state.read_json(tunnel._registry_path(st_br)) or {}).get("nodes", {})
    assert not tunnel._pending_register_path(st_cli, "toggle-rec").exists()

    # 2. M9b: Two distinct Pi messages in one turn — Message 1 (`READY: draft`), Message 2 (`READY` + `: final`) ->
    #    wakes ONCE for Message 1 and ONCE for Message 2 (2 total wakes, zero dropped, zero duplicates)!
    pi_two_msgs = [
        json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "READY: draft"}}),
        json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "READY: draft"}]}}),
        json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "READY"}}),
        json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": ": final"}}),
        json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "READY: final"}]}}),
        json.dumps({"type": "turn_end", "text": "READY: final"}),
    ]
    st_pi2 = SessionOverlayStore(tmp_path / "r9-pi2")
    s_pi2 = st_pi2.create_session("pi", title="pi-two-msgs", cwd=str(tmp_path))
    sid_pi2 = s_pi2["sessionId"]
    w_pi2: dict = {}
    emitted_markers: list[dict] = []
    for raw_line in pi_two_msgs:
        parsed = PiDriver.parse_frame(raw_line)
        if parsed is None:
            continue
        parsed["turnId"] = "t1"
        st_pi2.append_event("pi", sid_pi2, parsed)
        em, _ = drv_wait.evaluate_driver_sessions(
            st_pi2,
            [{"harness": "pi", "sessionId": sid_pi2}],
            node_id="local",
            working_sessions=w_pi2,
            markers=["READY"],
            marker_mode="substring",
        )
        emitted_markers.extend(e for e in em if e["kind"] == "session_marker")
    assert len(emitted_markers) == 2, f"Expected exactly 2 wakes across 2 Pi messages, got {emitted_markers}"
    assert emitted_markers[0]["summary"] == "READY: draft"
    assert emitted_markers[1]["summary"] == "READY"
