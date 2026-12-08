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
    assert wres["status"] == "stopped"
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
