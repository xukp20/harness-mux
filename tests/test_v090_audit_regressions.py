"""Regression tests for every P0/P1/P2 finding from the official Codex Sol v0.9.0 audit."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import psutil
import pytest

from harness_mux import cli, config, gc, rpc
from harness_mux.drivers import DriverRegistry, UnsupportedCapabilityError
from harness_mux.drivers.acp_profiles import select_acp_permission_option
from harness_mux.drivers.runner import inspect_session_liveness, reconcile_session_liveness
from harness_mux.drivers.watch import (
    extract_quiet_text,
    watch_local_driver_session,
    watch_remote_driver_session,
)


def _write_adv_acp_server(path: Path) -> Path:
    path.write_text(
        """import json, os, subprocess, sys, time

flags = set(sys.argv[1:])
proto_ver = 99 if "--bad-proto" in flags else 1
load_supported = "--no-load-session" not in flags
helper_pid_file = None
perm_outcome_file = None
for idx, tok in enumerate(sys.argv[1:], start=1):
    if tok == "--helper-pid-file" and idx + 1 < len(sys.argv):
        helper_pid_file = sys.argv[idx + 1]
    if tok == "--perm-outcome-file" and idx + 1 < len(sys.argv):
        perm_outcome_file = sys.argv[idx + 1]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        if "--callback-same-id" in flags:
            # Send a server->client callback reusing id=1 before exiting without a real initialize response!
            send({"jsonrpc": "2.0", "id": rid, "method": "fs/read_text_file", "params": {"path": "/etc/hosts"}})
            reply = json.loads(sys.stdin.readline())
            assert reply.get("id") == rid and (reply.get("error") or {}).get("code") == -32601
            sys.exit(0)
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": proto_ver,
                "agentInfo": {"name": "adv-mock", "version": "1.0"},
                "agentCapabilities": {"loadSession": load_supported},
            },
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "adv-sid-1"}})
    elif method == "session/load":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": params.get("sessionId")}})
    elif method == "session/prompt":
        sid = params.get("sessionId")
        prompt = "".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        if "SPAWN_HELPER_AND_CANCEL" in prompt:
            helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            if helper_pid_file:
                with open(helper_pid_file, "w", encoding="utf-8") as fh:
                    fh.write(str(helper.pid))
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "helper-started"}}},
            })
            while True:
                ln = sys.stdin.readline()
                if not ln:
                    sys.exit(0)
                cmsg = json.loads(ln)
                if cmsg.get("method") == "session/cancel":
                    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                    # Exit leader immediately while leaving helper child alive in process group!
                    sys.exit(0)
        elif "PERM_AFTER_CANCEL" in prompt:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "waiting-cancel"}}},
            })
            while True:
                ln = sys.stdin.readline()
                if not ln:
                    sys.exit(0)
                cmsg = json.loads(ln)
                if cmsg.get("method") == "session/cancel":
                    # Send a late permission request AFTER cancel arrived
                    send({
                        "jsonrpc": "2.0",
                        "id": 777,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"toolCallId": "tc-late", "title": "Late exec", "kind": "execute"},
                            "options": [{"optionId": "opt-allow-once", "name": "Allow", "kind": "allow_once"}],
                        },
                    })
                    resp = json.loads(sys.stdin.readline())
                    if perm_outcome_file:
                        with open(perm_outcome_file, "w", encoding="utf-8") as fh:
                            json.dump(resp, fh)
                    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                    break
        elif "HUGE_FRAME_NO_NEWLINE" in prompt:
            # Exceed 2 MiB WITHOUT writing a trailing newline and keep stdout open -> MUST NOT hang!
            sys.stdout.write("X" * (2 * 1024 * 1024 + 4096))
            sys.stdout.flush()
            time.sleep(30)
        elif "HUGE_FRAME_OVERFLOW" in prompt:
            # Exceed 2 MiB frame limit to verify immediate clean protocol error (no hang!)
            huge = "X" * (2 * 1024 * 1024 + 4096)
            send({
                "jsonrpc": "2.0",
                "id": 888,
                "method": "session/request_permission",
                "params": {"sessionId": sid, "toolCall": {"title": huge, "kind": "edit"}, "options": []},
            })
            time.sleep(30)
        elif "SLOW_PROMPT" in prompt:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working"}}},
            })
            time.sleep(1.5)
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            env_val = os.environ.get("SECRET_API_TOKEN", "")
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"env_ok={bool(env_val)}"}}},
            })
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    return path


def test_p0_acp_env_secret_never_leaks_in_session_or_config_output(tmp_path: Path, monkeypatch, capsys):
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    secret = "sk-super-secret-token-99999"
    # Deliberately use uppercase "ACP" key to verify case-insensitive redaction on both `config show` and `config set`!
    cfg_file.write_text(
        json.dumps({
            "stateDir": str(state_dir),
            "drivers": {
                "ACP": {
                    "profiles": {
                        "sec": {
                            "command": [str(mock_acp)],
                            "env": {"SECRET_API_TOKEN": secret},
                        }
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("HMUX_NODE", raising=False)

    # 1. Both `config show` AND an unrelated `config set` redact uppercase "ACP" profile env values
    assert cli.main(["config", "show"]) == 0
    cfg_out = capsys.readouterr().out
    assert secret not in cfg_out
    assert "<redacted>" in cfg_out

    assert cli.main(["config", "set", "--driver-log-retention-days", "claude=7"]) == 0
    set_out = capsys.readouterr().out
    assert secret not in set_out
    assert "<redacted>" in set_out

    # 2. Worker receives secret via process env, but session.json / status / list / read NEVER contain it
    assert cli.main(["create", "--harness", "acp", "--agent", "sec", "--message", "check env", "--wait"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["status"] == "completed"
    assert created["lastAssistantPreview"] == "env_ok=True"
    sid = created["sessionId"]

    # 3. Simulate a legacy session.json containing `acpEnv` on disk -> MUST be stripped on read/status/list!
    meta_path = state_dir / "sessions" / "acp" / sid / "session.json"
    disk_obj = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "acpEnv" not in disk_obj
    disk_obj["acpEnv"] = {"LEGACY_SECRET": secret}
    meta_path.write_text(json.dumps(disk_obj), encoding="utf-8")

    for argv in (
        ["status", "--session", sid],
        ["list", "--harness", "acp"],
        ["read", "--session", sid],
    ):
        assert cli.main(argv) == 0
        raw_out = capsys.readouterr().out
        assert secret not in raw_out
        assert "acpEnv" not in raw_out


def test_p1_acp_promptless_and_non_wait_create_discover_single_turn_and_bad_proto(tmp_path: Path, monkeypatch, capsys):
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    cfg_file.write_text(
        json.dumps({
            "stateDir": str(state_dir),
            "drivers": {
                "acp": {
                    "profiles": {
                        "oneshot": {"command": [str(mock_acp), "--no-load-session"]},
                        "badproto": {"command": [str(mock_acp), "--bad-proto"]},
                        "overflow": {"command": [str(mock_acp)]},
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("HMUX_NODE", raising=False)

    reg = DriverRegistry(
        state_dir,
        drivers_config={
            "acp": {
                "profiles": {
                    "oneshot": {"command": [str(mock_acp), "--no-load-session"]},
                    "badproto": {"command": [str(mock_acp), "--bad-proto"]},
                    "overflow": {"command": [str(mock_acp)]},
                }
            }
        },
    )
    drv = reg.get("acp")

    # 1. Promptless create discovers singleTurnOnly upfront AND still accepts its FIRST `send`, rejecting only turn 2!
    c_empty = asyncio.run(drv.create(agent="oneshot"))
    assert c_empty["singleTurnOnly"] is True
    assert "single-turn only" in c_empty.get("warning", "")
    first_send = asyncio.run(drv.send(c_empty["sessionId"], "first turn", wait=True, timeout=15.0))
    assert first_send["status"] == "completed"
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(drv.send(c_empty["sessionId"], "second turn"))

    # 2. Interrupt on idle session returns immediately with interrupted=False (never falls through)
    idle_int = asyncio.run(drv.interrupt(c_empty["sessionId"]))
    assert idle_int["interrupted"] is False

    # 3. Non-wait prompted create also publishes singleTurnOnly + warning before returning!
    c_async = asyncio.run(drv.create(agent="oneshot", message="SLOW_PROMPT", wait=False))
    assert c_async["singleTurnOnly"] is True
    assert "single-turn only" in c_async.get("warning", "")
    asyncio.run(drv.interrupt(c_async["sessionId"]))

    # 4. Promptless bad protocolVersion returns structured CLI exit 1 (NOT uncaught RuntimeError)
    #    AND finalizes receipt so retrying the same --request-id does NOT return exit 7!
    rc1 = cli.main(["create", "--harness", "acp", "--agent", "badproto", "--request-id", "req-badproto-1"])
    assert rc1 == 1
    err1 = json.loads(capsys.readouterr().err)
    assert "Incompatible ACP protocolVersion" in err1["error"]
    rc2 = cli.main(["create", "--harness", "acp", "--agent", "badproto", "--request-id", "req-badproto-1"])
    assert rc2 == 3  # idempotent cached `status="failed"` receipt (NOT exit 7 delivery_unknown!)
    cached = json.loads(capsys.readouterr().out)
    assert cached["idempotent"] is True and cached["status"] == "failed"

    # 5. Oversized ACP frame WITHOUT newline fails cleanly without hanging!
    t0 = time.monotonic()
    ov_nl = asyncio.run(drv.create(agent="overflow", message="HUGE_FRAME_NO_NEWLINE", wait=True, timeout=15.0))
    assert ov_nl["status"] == "failed"
    assert "exceeded" in (ov_nl.get("error") or "").lower()
    assert (time.monotonic() - t0) < 6.0


def test_p1_acp_permission_cancel_and_allow_once_no_escalation(tmp_path: Path):
    # One-time policies must NEVER escalate to allow_always!
    only_always = [{"optionId": "opt-always", "name": "Always", "kind": "allow_always"}]
    for policy in ("allow-once", "auto", "accept-edits", "workspace-write"):
        outcome, decision = select_acp_permission_option(policy, {"kind": "edit"}, only_always)
        assert decision == "denied"
        assert outcome["outcome"] == "cancelled"

    # Permission callback arriving after cancel gets `cancelled` even under `bypass` policy!
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    perm_file = tmp_path / "perm_outcome.json"
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={
            "acp": {
                "profiles": {
                    "lateperm": {
                        "command": [str(mock_acp), "--perm-outcome-file", str(perm_file)],
                        "permissionPolicy": "bypass",
                    }
                }
            }
        },
    )
    drv = reg.get("acp")
    started = asyncio.run(drv.create(agent="lateperm", message="PERM_AFTER_CANCEL", wait=False))
    sid = started["sessionId"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = asyncio.run(drv.status(sid))
        if st.get("nativeSessionId") and st.get("childPid"):
            break
        time.sleep(0.05)
    inter = asyncio.run(drv.interrupt(sid))
    assert inter["status"] == "interrupted"
    assert perm_file.exists()
    resp = json.loads(perm_file.read_text(encoding="utf-8"))
    assert resp["result"]["outcome"]["outcome"] == "cancelled"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group descendant cleanup check")
def test_p1_acp_cancel_cleans_up_descendant_process_group(tmp_path: Path):
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    helper_pid_file = tmp_path / "helper.pid"
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={
            "acp": {
                "profiles": {
                    "helper": {"command": [str(mock_acp), "--helper-pid-file", str(helper_pid_file)]}
                }
            }
        },
    )
    drv = reg.get("acp")
    started = asyncio.run(drv.create(agent="helper", message="SPAWN_HELPER_AND_CANCEL", wait=False))
    sid = started["sessionId"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not helper_pid_file.exists():
        time.sleep(0.05)
    assert helper_pid_file.exists()
    helper_pid = int(helper_pid_file.read_text(encoding="utf-8").strip())
    assert psutil.pid_exists(helper_pid)

    inter = asyncio.run(drv.interrupt(sid))
    assert inter["status"] == "interrupted"
    # Give OS a brief moment to reap the killed descendant
    reap_deadline = time.monotonic() + 3.0
    while time.monotonic() < reap_deadline and psutil.pid_exists(helper_pid):
        try:
            if psutil.Process(helper_pid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.Error:
            break
        time.sleep(0.05)
    still_alive = False
    if psutil.pid_exists(helper_pid):
        try:
            still_alive = psutil.Process(helper_pid).status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            still_alive = False
    assert not still_alive, f"Descendant helper PID {helper_pid} survived ACP cancellation!"


def test_p1_watch_readonly_no_mutation_and_v08_remote_no_loop(tmp_path: Path):
    state_dir = tmp_path / "state"
    reg = DriverRegistry(state_dir)
    # Create a session stuck in `running` with a dead fake PID
    rec = reg.store.create_session("claude", session_id="dead1234", title="dead-runner")
    reg.store.update_session(
        "claude",
        "dead1234",
        {"status": "running", "activeTurnId": "turn-dead", "runnerPid": 9999999, "runnerPidCreated": 1.0},
    )
    before_meta = reg.store.meta_path("claude", "dead1234").read_text(encoding="utf-8")

    # Local watch sees it is dead and exits cleanly WITHOUT mutating session.json or events.jsonl!
    buf = io.StringIO()
    summary = asyncio.run(watch_local_driver_session(reg.store, "claude", "dead1234", fmt="json", timeout=5.0, stream=buf))
    assert summary["status"] == "failed"
    assert reg.store.meta_path("claude", "dead1234").read_text(encoding="utf-8") == before_meta
    assert not reg.store.events_path("claude", "dead1234").exists()

    # Remote watch against a v0.8.x node MUST check `ping` first and reject BEFORE calling `driver.read`!
    ops_called: list[str] = []

    class _V08Transport:
        async def call(self, op, args, **kwargs):
            ops_called.append(op)
            if op == "ping":
                return {"protoVersion": 1, "version": "0.8.2", "capabilities": {"harnesses": {}, "driverOps": []}}
            raise AssertionError("driver.read must never be called on a pre-v0.9.0 node!")

    buf_rem = io.StringIO()
    with pytest.raises(UnsupportedCapabilityError, match="readOnlyWatch"):
        asyncio.run(
            watch_remote_driver_session(
                _V08Transport(),
                harness="claude",
                session_id="s1",
                name=None,
                origin_node="local",
                fmt="text",
                timeout=5.0,
                stream=buf_rem,
            )
        )
    assert ops_called == ["ping"]

    # Failed session.json unlink during purge_session MUST abort without erasing events.jsonl!
    reg.store.create_session("claude", session_id="winlock1", ephemeral=True)
    reg.store.append_event("claude", "winlock1", {"kind": "turn_completed", "status": "completed", "turnId": "t1"})
    reg.store.update_session("claude", "winlock1", {"status": "completed", "lastTurnId": "t1"})
    mpath = reg.store.meta_path("claude", "winlock1")
    epath = reg.store.events_path("claude", "winlock1")
    orig_unlink = Path.unlink

    def _fail_meta_unlink(self, *args, **kwargs):
        if self == mpath:
            raise PermissionError("Simulated Windows sharing violation")
        return orig_unlink(self, *args, **kwargs)

    from unittest.mock import patch
    with patch.object(Path, "unlink", _fail_meta_unlink):
        purged = reg.store.purge_session("claude", "winlock1", expected_turn_id="t1")
    assert purged is False
    assert mpath.exists() and epath.exists()


def test_p1_hmux_node_all_no_recursion_gc_local_3seg_targets_and_codex_quiet(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    cfg_file.write_text(json.dumps({"stateDir": str(state_dir), "busDir": str(bus_dir)}), encoding="utf-8")
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))

    # 1. HMUX_NODE=all must NOT recurse infinitely!
    monkeypatch.setenv("HMUX_NODE", "all")
    rc = cli.main(["list", "--harness", "claude"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["nodes"]) == 1
    assert out["nodes"][0]["ok"] is True

    # 2. `gc` ignores HMUX_NODE env var and runs locally cleanly
    monkeypatch.setenv("HMUX_NODE", "nonexistent-remote-node")
    rc = cli.main(["gc", "--dry-run"])
    assert rc == 0
    capsys.readouterr()

    # 3. 3-segment `local:acp:<id>` works on ordinary commands (`status`, `read`)
    monkeypatch.delenv("HMUX_NODE", raising=False)
    reg = DriverRegistry(state_dir)
    reg.store.create_session("acp", session_id="acp-abc12345", title="t3seg", extra={"acpAgent": "mock"})
    rc = cli.main(["status", "--session", "local:acp:acp-abc12345"])
    assert rc == 0
    st = json.loads(capsys.readouterr().out)
    assert st["sessionId"] == "acp-abc12345" and st["harness"] == "acp"

    rc = cli.main(["read", "--session", "acp:acp-abc12345"])
    assert rc == 0
    rd = json.loads(capsys.readouterr().out)
    assert rd["session"]["sessionId"] == "acp-abc12345"

    # 4. Codex `create/send --wait --format quiet` extracts assistant text from `result["turn"]`
    codex_wait_result = {
        "threadId": "th-1",
        "status": "completed",
        "turn": {
            "id": "turn-1",
            "status": "completed",
            "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "hello"}]},
                {"type": "agentMessage", "text": "Codex quiet answer!"},
            ],
        },
    }
    assert extract_quiet_text(codex_wait_result) == "Codex quiet answer!"

    # 5. P2: Codex `read --cursor` and `watch --cursor` reject `--cursor` explicitly with exit 2
    rc = cli.main(["watch", "--thread", "th-1", "--cursor", "abc"])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["errorType"] == "UnsupportedCapabilityError"

    # 6. P2: GC completely purges finished ephemeral session directory (including session.lock)
    reg.store.create_session("claude", session_id="eph-gc-1", ephemeral=True)
    reg.store.update_session("claude", "eph-gc-1", {"status": "completed", "lastTurnId": "t1"})
    sdir = reg.store.session_dir("claude", "eph-gc-1")
    old_t = time.time() - 3600
    os.utime(sdir / "session.json", (old_t, old_t))
    gc_res = gc.run_gc(state_dir, tmp_path / "run", bus_dir=bus_dir, max_age_days=14.0)
    assert not sdir.exists()
    assert gc_res["sessionLogsRemoved"] >= 1


def test_r3_replay_single_turn_handshake_fail_callback_wal_and_watch_timeout(tmp_path: Path, monkeypatch, capsys):
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    cfg_file.write_text(
        json.dumps({
            "stateDir": str(state_dir),
            "drivers": {
                "acp": {
                    "profiles": {
                        "oneshot": {"command": [str(mock_acp), "--no-load-session"]},
                        "badproto": {"command": [str(mock_acp), "--bad-proto"]},
                        "cbid": {"command": [str(mock_acp), "--callback-same-id"]},
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("HMUX_NODE", raising=False)

    reg = DriverRegistry(
        state_dir,
        drivers_config={
            "acp": {
                "profiles": {
                    "oneshot": {"command": [str(mock_acp), "--no-load-session"]},
                    "badproto": {"command": [str(mock_acp), "--bad-proto"]},
                    "cbid": {"command": [str(mock_acp), "--callback-same-id"]},
                }
            }
        },
    )
    drv = reg.get("acp")

    # 1. Retrying the first single-turn `send` with the SAME request-id replays idempotently (NOT exit 2!)
    c_empty = asyncio.run(drv.create(agent="oneshot"))
    s1 = asyncio.run(drv.send(c_empty["sessionId"], "turn one", request_id="req-oneshot-1", wait=True, timeout=15.0))
    assert s1["status"] == "completed"
    s1_replay = asyncio.run(drv.send(c_empty["sessionId"], "turn one", request_id="req-oneshot-1", wait=True, timeout=15.0))
    assert s1_replay["idempotent"] is True and s1_replay["status"] == "completed"
    # New request-id on turn 2 still raises UnsupportedCapabilityError (exit 2)
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(drv.send(c_empty["sessionId"], "turn two", request_id="req-oneshot-2"))

    # 2. Prompted `create` WITHOUT `--wait` surfaces handshake failure immediately (NOT exit 0 / status starting!)
    rc = cli.main(["create", "--harness", "acp", "--agent", "badproto", "--message", "hi"])
    assert rc == 3
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["status"] == "failed"
    assert "Incompatible ACP protocolVersion" in (bad_out.get("error") or "")

    # 3. Promptless `create` does NOT mistake server->client callback reusing id=1 for initialize response
    rc_cb = cli.main(["create", "--harness", "acp", "--agent", "cbid"])
    assert rc_cb == 1
    capsys.readouterr()

    # 4. WAL crash recovery: durable `turn_completed` in events.jsonl wins over synthesized `turn_failed`!
    reg.store.create_session("claude", session_id="wal-rec-1")
    reg.store.append_event(
        "claude",
        "wal-rec-1",
        {"kind": "turn_completed", "status": "completed", "turnId": "t-wal", "text": "durable success"},
    )
    reg.store.update_session(
        "claude",
        "wal-rec-1",
        {"status": "running", "activeTurnId": "t-wal", "lastTurnId": "t-wal", "runnerPid": 9999999, "runnerPidCreated": 1.0},
    )
    reconciled = reconcile_session_liveness(reg.store, "claude", "wal-rec-1")
    assert reconciled is not None and reconciled["status"] == "completed"
    assert reconciled["lastAssistantPreview"] == "durable success"
    evs, _, _ = reg.store.read_events("claude", "wal-rec-1")
    assert [e["kind"] for e in evs] == ["turn_completed"]

    # 5. Read-only `inspect_session_liveness` defers inferring `failed` while a terminal writer holds `session.lock`!
    reg.store.create_session("claude", session_id="lock-race-1")
    reg.store.update_session(
        "claude",
        "lock-race-1",
        {"status": "running", "activeTurnId": "t-lock", "runnerPid": 9999999, "runnerPidCreated": 1.0},
    )
    with reg.store.lock_session("claude", "lock-race-1"):
        inspected = inspect_session_liveness(reg.store, "claude", "lock-race-1")
        assert inspected is not None and inspected["status"] == "running"

    # 6. Remote watch bounds preflight `ping` within `--timeout`!
    class _SlowPingTransport:
        async def call(self, op, args, **kwargs):
            await asyncio.sleep(0.35)
            return {"protoVersion": 1, "capabilities": {"readOnlyWatch": True}}

    t0 = time.monotonic()
    buf = io.StringIO()
    res = asyncio.run(
        watch_remote_driver_session(
            _SlowPingTransport(),
            harness="claude",
            session_id="s1",
            name=None,
            origin_node="local",
            fmt="json",
            timeout=0.1,
            stream=buf,
        )
    )
    assert res["status"] == "timeout"
    assert (time.monotonic() - t0) < 0.3


def test_r4_watch_wal_recovery_moved_binary_replay_and_ssh_cancel_cleanup(tmp_path: Path, monkeypatch):
    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    state_dir = tmp_path / "state"
    reg = DriverRegistry(
        state_dir,
        drivers_config={"acp": {"profiles": {"oneshot": {"command": [str(mock_acp)]}}}},
    )
    drv = reg.get("acp")

    # 1. Watch read-only liveness recovers durable `turn_completed` (NOT `failed`) without mutating disk!
    reg.store.create_session("claude", session_id="wal-watch-1")
    reg.store.append_event(
        "claude",
        "wal-watch-1",
        {"kind": "turn_completed", "status": "completed", "turnId": "t-w1", "text": "done cleanly"},
    )
    reg.store.update_session(
        "claude",
        "wal-watch-1",
        {"status": "running", "activeTurnId": "t-w1", "lastTurnId": "t-w1", "runnerPid": 9999999, "runnerPidCreated": 1.0},
    )
    before = reg.store.meta_path("claude", "wal-watch-1").read_text(encoding="utf-8")
    buf = io.StringIO()
    wres = asyncio.run(watch_local_driver_session(reg.store, "claude", "wal-watch-1", fmt="json", timeout=5.0, stream=buf))
    assert wres["status"] == "completed"
    assert reg.store.meta_path("claude", "wal-watch-1").read_text(encoding="utf-8") == before

    # 2. Replaying a completed ACP send succeeds even AFTER the adapter binary has been moved/removed!
    c = asyncio.run(drv.create(agent="oneshot"))
    s = asyncio.run(drv.send(c["sessionId"], "hello", request_id="req-move-1", wait=True, timeout=15.0))
    assert s["status"] == "completed"
    mock_acp.unlink()  # remove adapter binary completely!
    replayed = asyncio.run(drv.send(c["sessionId"], "hello", request_id="req-move-1", wait=True, timeout=15.0))
    assert replayed["idempotent"] is True and replayed["status"] == "completed"

    # 3. Cancelling `SshTransport.call()` terminates and reaps the underlying subprocess cleanly!
    from harness_mux.nodes import NodeSpec

    sleeper_pid_file = tmp_path / "ssh_fake.pid"
    fake_ssh = tmp_path / "fake_ssh.py"
    fake_ssh.write_text(
        f"import os, time\nopen({str(sleeper_pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    transport = rpc.SshTransport(NodeSpec(name="n1", target="n1"))
    monkeypatch.setattr(rpc, "build_ssh_argv", lambda spec, **kw: [sys.executable, str(fake_ssh)])

    async def _run_cancel():
        task = asyncio.create_task(transport.call("ping", {}, timeout=10.0))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not sleeper_pid_file.exists():
            await asyncio.sleep(0.05)
        assert sleeper_pid_file.exists()
        pid = int(sleeper_pid_file.read_text(encoding="utf-8").strip())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid

    killed_pid = asyncio.run(_run_cancel())
    assert not psutil.pid_exists(killed_pid) or psutil.Process(killed_pid).status() == psutil.STATUS_ZOMBIE


def test_r5_receipt_write_failure_recovery_interrupt_order_and_acp_gc_race(tmp_path: Path, monkeypatch):
    from harness_mux.drivers import runner as runner_mod
    from harness_mux.drivers.runner import interrupt_session_process, run_driver_worker, spawn_detached_turn
    from harness_mux.drivers.store import SessionOverlayStore

    mock_acp = _write_adv_acp_server(tmp_path / "adv_acp.py")
    state_dir = tmp_path / "state"
    reg = DriverRegistry(
        state_dir,
        drivers_config={"acp": {"profiles": {"oneshot": {"command": [str(mock_acp)]}}}},
    )
    store = reg.store

    # 1a. Receipt PermissionError in `run_driver_worker` (detached): session still transitions to `completed`
    #     with `activeRequestId` preserved, and recovers cleanly once receipt writes succeed again!
    store.create_session("claude", session_id="perm-det-1")
    _, _ = store.begin_receipt(
        "req-perm-det",
        harness="claude",
        op="send",
        session_id="perm-det-1",
        fingerprint_payload={"k": "v"},
    )
    store.update_receipt(
        "req-perm-det",
        state="running",
        session_id="perm-det-1",
        result={"harness": "claude", "sessionId": "perm-det-1", "turnId": "t-p1", "status": "running", "accepted": True},
    )
    store.update_session(
        "claude",
        "perm-det-1",
        {"status": "running", "activeTurnId": "t-p1", "lastTurnId": "t-p1", "activeRequestId": "req-perm-det"},
    )
    prompt_f = tmp_path / "p1.txt"
    prompt_f.write_text("hi", encoding="utf-8")
    spec_f = tmp_path / "s1.json"
    spec_f.write_text(
        json.dumps(
            {
                "stateDir": str(state_dir),
                "harness": "claude",
                "sessionId": "perm-det-1",
                "turnId": "t-p1",
                "binary": sys.executable,
                "cliArgs": ["-c", "import json; print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'ok-det'}]}}))"],
                "promptPath": str(prompt_f),
                "promptDelivery": "stdin",
                "cwd": str(tmp_path),
                "envOverrides": {},
                "requestId": "req-perm-det",
            }
        ),
        encoding="utf-8",
    )
    orig_cls_update_receipt = SessionOverlayStore.update_receipt

    def _boom_receipt(self, *args, **kwargs):
        raise PermissionError("simulated read-only receipts dir")

    monkeypatch.setattr(SessionOverlayStore, "update_receipt", _boom_receipt)
    res_det = run_driver_worker(spec_f)
    assert res_det["status"] == "completed"
    meta_det = store.read_session("claude", "perm-det-1")
    assert meta_det is not None
    assert meta_det["status"] == "completed"
    assert meta_det["activeRequestId"] is None
    assert [d["requestId"] for d in (meta_det.get("deferredReceipts") or [])] == ["req-perm-det"]
    # Deferred receipt must survive idle interrupt AND refuse ephemeral purge while unfinalized!
    interrupt_session_process(store, "claude", "perm-det-1")
    assert [d["requestId"] for d in (store.read_session("claude", "perm-det-1").get("deferredReceipts") or [])] == ["req-perm-det"]
    assert store.purge_session("claude", "perm-det-1") is False
    # Reconcile while still read-only must not crash and must preserve deferredReceipts
    rec_still_ro = reconcile_session_liveness(store, "claude", "perm-det-1")
    assert rec_still_ro is not None and rec_still_ro["status"] == "completed"
    assert [d["requestId"] for d in (rec_still_ro.get("deferredReceipts") or [])] == ["req-perm-det"]
    # Restore permissions -> next reconcile finalizes the receipt and empties deferredReceipts
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", orig_cls_update_receipt)
    rec_recovered = reconcile_session_liveness(store, "claude", "perm-det-1")
    assert rec_recovered is not None and not rec_recovered.get("deferredReceipts")
    receipt_det = json.loads(store.receipt_path("req-perm-det").read_text(encoding="utf-8"))
    assert receipt_det["state"] == "finished" and receipt_det["result"]["status"] == "completed"

    # 1b. Same PermissionError resilience in ACP worker (`transport == "acp"`)!
    store.create_session("acp", session_id="perm-acp-1", extra={"acpAgent": "oneshot"})
    _, _ = store.begin_receipt(
        "req-perm-acp",
        harness="acp",
        op="send",
        session_id="perm-acp-1",
        fingerprint_payload={"k": "v2"},
    )
    store.update_receipt(
        "req-perm-acp",
        state="running",
        session_id="perm-acp-1",
        result={"harness": "acp", "sessionId": "perm-acp-1", "turnId": "t-a1", "status": "running", "accepted": True},
    )
    store.update_session(
        "acp",
        "perm-acp-1",
        {"status": "running", "activeTurnId": "t-a1", "lastTurnId": "t-a1", "activeRequestId": "req-perm-acp"},
    )
    prompt_a = tmp_path / "pa.txt"
    prompt_a.write_text("hello acp", encoding="utf-8")
    spec_a = tmp_path / "sa.json"
    spec_a.write_text(
        json.dumps(
            {
                "stateDir": str(state_dir),
                "transport": "acp",
                "harness": "acp",
                "sessionId": "perm-acp-1",
                "turnId": "t-a1",
                "binary": str(mock_acp),
                "cliArgs": [],
                "promptPath": str(prompt_a),
                "promptDelivery": "stdin",
                "cwd": str(tmp_path),
                "envOverrides": {},
                "requestId": "req-perm-acp",
                "acpSpec": {"agent": "oneshot", "permissionPolicy": "deny", "initTimeout": 10.0},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", _boom_receipt)
    res_acp = run_driver_worker(spec_a)
    assert res_acp["status"] == "completed"
    meta_acp = store.read_session("acp", "perm-acp-1")
    assert meta_acp is not None and meta_acp["status"] == "completed"
    assert meta_acp["activeRequestId"] is None
    assert [d["requestId"] for d in (meta_acp.get("deferredReceipts") or [])] == ["req-perm-acp"]
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", orig_cls_update_receipt)
    rec_acp = reconcile_session_liveness(store, "acp", "perm-acp-1")
    assert rec_acp is not None and not rec_acp.get("deferredReceipts")
    assert json.loads(store.receipt_path("req-perm-acp").read_text(encoding="utf-8"))["state"] == "finished"

    # 2. Forced interruption AND launch failure both finalize receipt BEFORE clearing `activeRequestId`!
    order: list[str] = []
    orig_update_receipt = store.update_receipt
    orig_update_session = store.update_session

    def _trace_receipt(*args, **kwargs):
        order.append(f"receipt:{kwargs.get('state')}")
        return orig_update_receipt(*args, **kwargs)

    def _trace_session(h, sid, patch, **kwargs):
        if "activeRequestId" in patch and patch["activeRequestId"] is None:
            order.append(f"session:{patch.get('status')}")
        return orig_update_session(h, sid, patch, **kwargs)

    store.create_session("claude", session_id="ord-int-1")
    store.begin_receipt("req-int-1", harness="claude", op="send", session_id="ord-int-1", fingerprint_payload={"i": 1})
    store.update_receipt("req-int-1", state="running", session_id="ord-int-1", result={"status": "running"})
    store.update_session(
        "claude",
        "ord-int-1",
        {"status": "running", "activeTurnId": "t-int", "lastTurnId": "t-int", "activeRequestId": "req-int-1", "runnerPid": os.getpid(), "runnerPidCreated": psutil.Process(os.getpid()).create_time()},
    )
    monkeypatch.setattr(runner_mod, "_terminate_pid_tree", lambda *a, **kw: True)
    monkeypatch.setattr(store, "update_receipt", _trace_receipt)
    monkeypatch.setattr(store, "update_session", _trace_session)
    order.clear()
    interrupt_session_process(store, "claude", "ord-int-1", turn_id="t-int")
    assert order == ["receipt:interrupted", "session:interrupted"]

    store.create_session("claude", session_id="ord-launch-1")
    store.begin_receipt("req-launch-1", harness="claude", op="send", session_id="ord-launch-1", fingerprint_payload={"i": 2})
    monkeypatch.setattr(runner_mod.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(OSError("spawn boom")))
    order.clear()
    with pytest.raises(OSError, match="spawn boom"):
        spawn_detached_turn(
            store,
            harness="claude",
            session_id="ord-launch-1",
            turn_id="t-l1",
            binary=sys.executable,
            cli_args=[],
            prompt="hi",
            prompt_delivery="none",
            cwd=str(tmp_path),
            request_id="req-launch-1",
        )
    assert order == ["receipt:finished", "session:failed"]
    monkeypatch.undo()

    # 3. ACP replay racing with GC deleting an expired receipt must NOT create a stray `pending` receipt
    #    or raise exit-7 `DriverDeliveryUnknownError`; it dispatches cleanly!
    drv = reg.get("acp")
    c = asyncio.run(drv.create(agent="oneshot"))
    s1 = asyncio.run(drv.send(c["sessionId"], "first", request_id="req-gc-1", wait=True, timeout=15.0))
    assert s1["status"] == "completed"
    # Simulate GC removing the expired receipt before the retry runs
    store.receipt_path("req-gc-1").unlink()
    s2 = asyncio.run(drv.send(c["sessionId"], "first", request_id="req-gc-1", wait=True, timeout=15.0))
    assert s2["status"] == "completed" and not s2.get("idempotent")
    assert store.read_session("acp", c["sessionId"])["turnCount"] == 2

    # 4. Foreground post-spawn `running` receipt PermissionError must NOT fail `create --wait`!
    def _fail_running_only(self, request_id, *, state, **kwargs):
        if state == "running":
            raise PermissionError("transient running update error")
        return orig_cls_update_receipt(self, request_id, state=state, **kwargs)

    monkeypatch.setattr(SessionOverlayStore, "update_receipt", _fail_running_only)
    c_fg = asyncio.run(drv.create(agent="oneshot", message="fg resilience", wait=True, timeout=15.0))
    assert c_fg["status"] == "completed"
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", orig_cls_update_receipt)

    # 5. Retrying a completed `create` whose receipt stayed `pending` (with deferred recovery queued on
    #    the reserved `sessionId`) reconciles first and replays `completed` (NOT stale `starting` or exit 7)!
    c_out = asyncio.run(drv.create(agent="oneshot", message="outage create", request_id="req-create-rec-1", wait=True, timeout=15.0))
    assert c_out["status"] == "completed"
    # Simulate an outage where neither foreground `running` nor worker `finished` could write the receipt,
    # leaving the receipt `pending` (with reserved sessionId) and a deferred receipt entry on session.json.
    rpath = store.receipt_path("req-create-rec-1")
    rec_json = json.loads(rpath.read_text(encoding="utf-8"))
    assert rec_json["sessionId"] == c_out["sessionId"]
    finished_res = dict(rec_json["result"])
    rec_json["state"] = "pending"
    rec_json["result"] = None
    rpath.write_text(json.dumps(rec_json), encoding="utf-8")
    store.update_session(
        "acp",
        c_out["sessionId"],
        {
            "deferredReceipts": [
                {"requestId": "req-create-rec-1", "state": "finished", "result": finished_res, "error": None}
            ]
        },
    )
    c_retry = asyncio.run(drv.create(agent="oneshot", message="outage create", request_id="req-create-rec-1", wait=True, timeout=15.0))
    assert c_retry["idempotent"] is True and c_retry["status"] == "completed"
    assert json.loads(rpath.read_text(encoding="utf-8"))["state"] == "finished"

    # 6. Legacy terminal `activeRequestId` link (pre-deferredReceipts layout) migrates into
    #    `deferredReceipts` on failed flush (so idle interrupt / follow-up cannot lose it) and
    #    blocks purge until flushed once writes recover!
    store.create_session("claude", session_id="leg-term-1", ephemeral=True)
    store.begin_receipt("req-leg-1", harness="claude", op="send", session_id="leg-term-1", fingerprint_payload={"l": 1})
    store.update_receipt("req-leg-1", state="running", session_id="leg-term-1", result={"status": "running"})
    store.update_session(
        "claude",
        "leg-term-1",
        {"status": "completed", "activeTurnId": None, "lastTurnId": "t-leg", "activeRequestId": "req-leg-1"},
    )
    assert store.purge_session("claude", "leg-term-1", expected_turn_id="t-leg") is False
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", _boom_receipt)
    # Idle interrupt during outage migrates legacy activeRequestId -> deferredReceipts rather than dropping it
    interrupt_session_process(store, "claude", "leg-term-1")
    leg_mid = store.read_session("claude", "leg-term-1")
    assert leg_mid is not None and leg_mid["activeRequestId"] is None
    assert [d["requestId"] for d in (leg_mid.get("deferredReceipts") or [])] == ["req-leg-1"]
    assert store.purge_session("claude", "leg-term-1", expected_turn_id="t-leg") is False
    monkeypatch.setattr(SessionOverlayStore, "update_receipt", orig_cls_update_receipt)
    reconcile_session_liveness(store, "claude", "leg-term-1")
    assert json.loads(store.receipt_path("req-leg-1").read_text(encoding="utf-8"))["state"] == "finished"
    assert store.purge_session("claude", "leg-term-1", expected_turn_id="t-leg") is True

    # 7. If GC deletes a freshly reconciled receipt between receipt-lock release and reacquisition,
    #    `begin_receipt` preserves the matched replay decision instead of launching a duplicate session!
    orig_reconcile = runner_mod.reconcile_session_liveness

    def _reconcile_then_gc_delete(st, h, sid):
        rec = orig_reconcile(st, h, sid)
        st.receipt_path("req-create-gc-mid").unlink(missing_ok=True)
        return rec

    rpath_gc = store.receipt_path("req-create-gc-mid")
    store.create_session("acp", session_id="gc-mid-1", extra={"acpAgent": "oneshot"})
    store.update_session("acp", "gc-mid-1", {"status": "completed", "lastTurnId": "t-gm"})
    fp_gc = {"agent": "oneshot", "title": None, "cwd": None, "model": None, "permissionPolicy": "deny", "ephemeral": False, "message": "gc mid", "actor": None}
    store.begin_receipt("req-create-gc-mid", harness="acp", op="create", session_id="gc-mid-1", fingerprint_payload=fp_gc)
    store.update_receipt("req-create-gc-mid", state="running", session_id="gc-mid-1", result={"harness": "acp", "sessionId": "gc-mid-1", "status": "running", "accepted": True})
    monkeypatch.setattr(runner_mod, "reconcile_session_liveness", _reconcile_then_gc_delete)
    before_count = len(store.list_sessions("acp"))
    c_gc = asyncio.run(drv.create(agent="oneshot", message="gc mid", request_id="req-create-gc-mid", wait=True, timeout=15.0))
    assert c_gc["idempotent"] is True and c_gc["sessionId"] == "gc-mid-1" and c_gc["status"] == "completed"
    assert len(store.list_sessions("acp")) == before_count

    # 8. Replay after GC removal + a subsequent failed turn B must report turn A's own `completed`
    #    outcome (NEVER turn B's `failed`), and if another reservation reuses the same requestId
    #    between lock acquisitions, replay stays pinned to the original session/reservation!
    store.create_session("claude", session_id="turn-iso-1")
    store.append_event("claude", "turn-iso-1", {"kind": "turn_completed", "status": "completed", "turnId": "turn-a", "text": "ok a"})
    store.append_event("claude", "turn-iso-1", {"kind": "turn_failed", "status": "failed", "turnId": "turn-b", "error": "boom b"})
    store.update_session("claude", "turn-iso-1", {"status": "failed", "lastTurnId": "turn-b", "turnCount": 2})
    fp_a = {"sessionId": "turn-iso-1", "message": "turn a"}
    store.begin_receipt("req-turn-a", harness="claude", op="send", session_id="turn-iso-1", fingerprint_payload=fp_a)
    store.update_receipt("req-turn-a", state="running", session_id="turn-iso-1", result={"harness": "claude", "sessionId": "turn-iso-1", "turnId": "turn-a", "status": "running", "accepted": True})

    def _reconcile_gc_and_reuse(st, h, sid):
        rec = orig_reconcile(st, h, sid)
        st.receipt_path("req-turn-a").unlink(missing_ok=True)
        # Another reservation writes a brand-new receipt for a different session at the same requestId!
        st.begin_receipt("req-turn-a", harness="claude", op="send", session_id="other-session-2", fingerprint_payload=fp_a)
        st.update_receipt("req-turn-a", state="finished", session_id="other-session-2", result={"harness": "claude", "sessionId": "other-session-2", "turnId": "turn-other", "status": "failed", "accepted": True})
        return rec

    monkeypatch.setattr(runner_mod, "reconcile_session_liveness", _reconcile_gc_and_reuse)
    rep_a, _ = store.lookup_receipt("req-turn-a", harness="claude", op="send", session_id="turn-iso-1", fingerprint_payload=fp_a)
    assert rep_a is not None
    assert rep_a["sessionId"] == "turn-iso-1"
    assert rep_a["turnId"] == "turn-a"
    assert rep_a["status"] == "completed"
    assert rep_a["idempotent"] is True

    # 9. A rejected/pending `send` (no turnId) whose receipt disappeared during reconciliation MUST NOT
    #    borrow an unrelated turn's `completed` status (fails closed with DriverDeliveryUnknownError)!
    from harness_mux.drivers.base import DriverDeliveryUnknownError

    store.create_session("claude", session_id="rej-send-1")
    store.update_session("claude", "rej-send-1", {"status": "completed", "lastTurnId": "turn-other-1", "turnCount": 1})
    fp_rej = {"sessionId": "rej-send-1", "message": "rejected second send"}
    store.begin_receipt("req-rej-send", harness="claude", op="send", session_id="rej-send-1", fingerprint_payload=fp_rej)

    def _reconcile_drop_rej(st, h, sid):
        rec = orig_reconcile(st, h, sid)
        st.receipt_path("req-rej-send").unlink(missing_ok=True)
        return rec

    monkeypatch.setattr(runner_mod, "reconcile_session_liveness", _reconcile_drop_rej)
    with pytest.raises(DriverDeliveryUnknownError):
        store.begin_receipt("req-rej-send", harness="claude", op="send", session_id="rej-send-1", fingerprint_payload=fp_rej)

    # 10. Reconciling an old crashed session whose receipt was GC'd and replaced by a new reservation
    #     at the same requestId MUST NOT overwrite the replacement receipt's result!
    monkeypatch.setattr(runner_mod, "reconcile_session_liveness", orig_reconcile)
    store.create_session("claude", session_id="old-sess-1")
    store.create_session("claude", session_id="new-sess-2")
    store.begin_receipt("req-reused-id", harness="claude", op="send", session_id="old-sess-1", fingerprint_payload={"m": "old"})
    old_res_id = json.loads(store.receipt_path("req-reused-id").read_text(encoding="utf-8"))["reservationId"]
    # Simulate GC removing old receipt, then new-sess-2 reusing req-reused-id
    store.receipt_path("req-reused-id").unlink()
    store.begin_receipt("req-reused-id", harness="claude", op="send", session_id="new-sess-2", fingerprint_payload={"m": "new"})
    store.update_receipt("req-reused-id", state="running", session_id="new-sess-2", result={"harness": "claude", "sessionId": "new-sess-2", "turnId": "t-new", "status": "running", "accepted": True})
    # Old session crashes with dead PID and old activeReservationId -> reconcile must leave new-sess-2 receipt intact!
    store.update_session(
        "claude",
        "old-sess-1",
        {"status": "running", "activeTurnId": "t-old", "activeRequestId": "req-reused-id", "activeReservationId": old_res_id, "runnerPid": 9999999, "runnerPidCreated": 1.0},
    )
    reconcile_session_liveness(store, "claude", "old-sess-1")
    new_rec_after = json.loads(store.receipt_path("req-reused-id").read_text(encoding="utf-8"))
    assert new_rec_after["sessionId"] == "new-sess-2"
    assert new_rec_after["result"]["turnId"] == "t-new"
    assert new_rec_after["state"] == "running"

    # 11. Stale foreground `running` update from turn A MUST NOT overwrite turn B's replacement receipt
    #     in the SAME session (guarded by `reservation_id`)!
    store.begin_receipt("req-same-sess", harness="claude", op="send", session_id="new-sess-2", reservation_id="res-A", fingerprint_payload={"m": "same"})
    store.update_receipt("req-same-sess", state="finished", session_id="new-sess-2", reservation_id="res-A", result={"turnId": "t-A", "status": "completed"})
    store.receipt_path("req-same-sess").unlink()
    store.begin_receipt("req-same-sess", harness="claude", op="send", session_id="new-sess-2", reservation_id="res-B", fingerprint_payload={"m": "same"})
    store.update_receipt("req-same-sess", state="running", session_id="new-sess-2", reservation_id="res-B", result={"turnId": "t-B", "status": "running"})
    # Delayed foreground write from reservation res-A arrives late -> ignored!
    store.update_receipt("req-same-sess", state="running", session_id="new-sess-2", reservation_id="res-A", result={"turnId": "t-A", "status": "running"})
    rec_same = json.loads(store.receipt_path("req-same-sess").read_text(encoding="utf-8"))
    assert rec_same["reservationId"] == "res-B" and rec_same["result"]["turnId"] == "t-B"
    monkeypatch.undo()



