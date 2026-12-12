"""Comprehensive tests for M2 Layer 1 SessionDrivers (claude, pi, agy, dsh, codex) and detached runner."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import AsyncMock, Mock

import pytest

from harness_mux import cli, config, gc, rpc
from harness_mux.drivers import (
    DriverDeliveryUnknownError,
    DriverRegistry,
    HarnessNotInstalledError,
    SessionOverlayStore,
    UnsupportedCapabilityError,
    resolve_driver_route,
)
from harness_mux.drivers.codex import CodexDriver


def _write_mock_claude(path: Path) -> Path:
    path.write_text(
        """import json, os, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
sys.stderr.write("warning: unrecognized model deepseek-chat\\n")
sys.stderr.flush()

if "SLEEP_FOREVER" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-sleep-1"}), flush=True)
    time.sleep(60)
    sys.exit(0)

if "TRIGGER_PERM" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-perm-1"}), flush=True)
    print(json.dumps({"type": "result", "session_id": "cl-perm-1", "is_error": True, "permission_denials": [{"tool": "Bash"}], "result": "Blocked by policy"}), flush=True)
    sys.exit(0)

if "TRIGGER_WAIT_INPUT" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-wait-1"}), flush=True)
    print(json.dumps({"type": "result", "session_id": "cl-wait-1", "is_error": False, "subtype": "waiting_for_input", "result": "Need user confirmation"}), flush=True)
    sys.exit(0)

resume_id = None
if "--resume" in args:
    resume_id = args[args.index("--resume") + 1]
forked = "--fork-session" in args
sid = f"{resume_id}-fork" if forked else (resume_id or "cl-native-001")
perm = args[args.index("--permission-mode") + 1] if "--permission-mode" in args else None

print(json.dumps({"type": "system", "subtype": "init", "session_id": sid, "cwd": os.getcwd()}), flush=True)
reply = json.dumps({"echo": prompt, "cwd": os.getcwd(), "resume": resume_id, "forked": forked, "perm": perm}, ensure_ascii=False)
print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": reply}]}}), flush=True)
print(json.dumps({"type": "result", "session_id": sid, "is_error": False, "result": reply}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def _write_mock_pi(path: Path) -> Path:
    path.write_text(
        """import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
fork_src = args[args.index("--fork") + 1] if "--fork" in args else None
if "--session" in args:
    sid = args[args.index("--session") + 1]
elif fork_src:
    sid = f"{fork_src}-fork"
else:
    sid = "pi-native-001"
provider = args[args.index("--provider") + 1] if "--provider" in args else None
model = args[args.index("--model") + 1] if "--model" in args else None
thinking = args[args.index("--thinking") + 1] if "--thinking" in args else None
print(json.dumps({"type": "session", "id": sid}), flush=True)
payload = json.dumps({"echo": prompt, "provider": provider, "model": model, "thinking": thinking, "fork": fork_src}, ensure_ascii=False)
print(json.dumps({"type": "message_end", "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": payload}]}}), flush=True)
print(json.dumps({"type": "agent_end", "sessionId": sid, "messages": [{"role": "assistant", "content": payload}]}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def _write_mock_agy(path: Path) -> Path:
    path.write_text(
        """import json, sys
args = sys.argv[1:]
# Verify `--output-format stream-json` strictly precedes `-p`!
of_idx = args.index("--output-format")
p_idx = args.index("-p")
assert of_idx < p_idx, f"--output-format must precede -p, got {args}"
prompt = args[p_idx + 1]
resume_id = args[args.index("--resume") + 1] if "--resume" in args else None
mode = args[args.index("--mode") + 1] if "--mode" in args else None
sid = resume_id or "agy-native-99"
out = json.dumps({"echo": prompt, "resume": resume_id, "mode": mode}, ensure_ascii=False)
# Emit real Agy 1.5.26+ {"event": ...} nested stream-json frames!
print(json.dumps({"event": "init", "conversation_id": sid, "init": {"permission_mode": mode}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": sid, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": out}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": sid, "status": "SUCCESS", "response": out}}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def _write_mock_dsh(path: Path) -> Path:
    path.write_text(
        """import json, sys
args = sys.argv[1:]
assert "--profile" in args and "headless" in args and "--json" in args and args[-1] == "-"
sys.stderr.write("SOCKS all_proxy=socks5h://127.0.0.1:1080 diagnostic\\n")
sys.stderr.flush()
prompt = sys.stdin.read()
perm = args[args.index("--permission-mode") + 1] if "--permission-mode" in args else None
assert perm in (None, "read-only", "workspace-write", "full-access"), f"Unexpected DSH preset: {perm}"
if "--session-id" in args:
    sid = args[args.index("--session-id") + 1]
    assert sid == "session-dsh-real-01", f"First turn must not pass unknown --session-id, got {sid}"
else:
    sid = "session-dsh-real-01"
out = json.dumps({"echo": prompt, "sid": sid, "perm": perm}, ensure_ascii=False)
# Emit real DSH 0.2.2-rc.5 frames (`session` + `final`)!
print(json.dumps({"type": "session", "sessionId": sid}), flush=True)
print(json.dumps({"type": "final", "sessionId": sid, "reason": {"kind": "completed"}, "text": out}), flush=True)
""",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. Routing table & Codex SSOT enforcement
# ---------------------------------------------------------------------------


def test_unified_routing_table_and_codex_ssot(tmp_path: Path):
    assert resolve_driver_route("create", None) == ("create", True, "codex")
    assert resolve_driver_route("send", "codex") == ("send", True, "codex")
    assert resolve_driver_route("create", "claude") == ("driver.create", False, "claude")
    assert resolve_driver_route("send", "gemini") == ("driver.send", False, "agy")
    assert resolve_driver_route("list", "all") == ("driver.list", False, "all")
    assert resolve_driver_route("wait", "pi") == ("driver.wait_peek", False, "pi")

    with pytest.raises(UnsupportedCapabilityError):
        resolve_driver_route("server", "claude")
    with pytest.raises(UnsupportedCapabilityError):
        resolve_driver_route("resume", "agy")
    for cmd in ("models", "archive", "unarchive", "compact"):
        assert resolve_driver_route(cmd, None) == (cmd, True, "codex")
        with pytest.raises(UnsupportedCapabilityError):
            resolve_driver_route(cmd, "pi")

    # Codex must NEVER create a mirrored overlay directory in SessionOverlayStore
    store = SessionOverlayStore(tmp_path / "state")
    with pytest.raises(config.ConfigUsageError):
        store.harness_dir("codex")


@pytest.mark.parametrize("permission", ["plan", "", False])
@pytest.mark.parametrize("command", ["create", "send", "fork"])
async def test_codex_permission_mode_fails_before_runtime(monkeypatch, command, permission):
    driver = CodexDriver()
    monkeypatch.setattr(driver, "_ensure_tasks", lambda: pytest.fail("opened Runtime"))
    with pytest.raises(UnsupportedCapabilityError, match="permission_mode"):
        await getattr(driver, command)(*(() if command == "create" else ("t",)),
                                       message="hi", permission_mode=permission, service_tier="fast")


@pytest.mark.parametrize("thread_status,turn_status", [
    ({"type": "idle"}, "completed"), ({"type": "active"}, "completed"),
    ({"type": "active", "activeFlags": ["waitingOnApproval"]}, "inProgress"),
    ({"type": "notLoaded"}, None), ({"type": "systemError"}, "completed"),
    ("active", None), (None, None),
])
async def test_codex_driver_status_preserves_thread_and_turn(thread_status, turn_status):
    row = {"id": "t", "modelProvider": "p", "sessionId": "shared-tree"}
    thread = dict(row, turns=[])
    if turn_status:
        thread["turns"] = [{"id": "old", "status": "completed"}, {"id": "new", "status": turn_status}]
        thread["status"] = thread_status
        row["status"] = "stale"
    elif thread_status:
        row["status"] = thread_status
    tasks = AsyncMock()
    tasks.resolve.return_value = row
    tasks.read.return_value = thread
    status = await CodexDriver(tasks=tasks).status("t")
    assert status["sessionId"] == status["threadId"] == status["nativeSessionId"] == "t"
    assert status["status"] == (turn_status or "idle")
    assert status["threadStatus"] == thread_status
    assert status["turnStatus"] == turn_status
    assert status["turnCount"] == len(thread["turns"])
    assert status["latestTurnId"] == status["lastTurnId"] == ("new" if turn_status else None)
    assert status["activeTurnId"] == ("new" if turn_status == "inProgress" else None)
    tasks.read.assert_awaited_once_with(row)


@pytest.mark.parametrize("harness", ["codex", "all"])
async def test_registry_pushes_codex_limit_and_archived_domain(tmp_path, harness):
    row = {"id": "t", "modelProvider": "p", "name": "Test", "status": {"type": "idle"}, "updatedAt": 1}
    tasks = AsyncMock()
    tasks.list.return_value = [row]
    tasks.resolve.return_value = row
    tasks.read.return_value = {**row, "turns": []}
    registry = DriverRegistry(tmp_path, codex_tasks=tasks)
    driver = registry.get("codex")
    driver.probe = lambda: {"installed": True}
    result = await registry.list_all_sessions(harness=harness, name="te", provider="p", archived=True, limit=1)
    tasks.list.assert_awaited_once_with("p", True, name="te", limit=1)
    assert result["sessions"][0]["archived"] is True and "archived" not in row
    assert result["sessions"][0]["status"] == row["status"]
    await driver.read("t", limit=0)
    tasks.read.assert_awaited_once_with(row, limit=0)
    if harness == "all":
        registry.store.create_session("pi", session_id="new")
        merged = await registry.list_all_sessions(limit=1)
        assert [item["sessionId"] for item in merged["sessions"]] == ["new"]
        tasks.list.assert_awaited_with(None, False, name=None, limit=1)


@pytest.mark.parametrize("harness", ["claude", "pi", "acp", "agy", "dsh"])
async def test_select_last_turn_keeps_high_water_and_gaps(tmp_path, harness):
    from harness_mux.drivers.detached import select_last_turn

    registry = DriverRegistry(tmp_path)
    driver = registry.get(harness)
    registry.store.create_session(harness, session_id="s", extra={"lastTurnId": "old", "lastAssistantPreview": "old"})
    registry.store.append_event(harness, "s", {"turnId": "old", "kind": "turn_completed", "text": "old"})
    before = await driver.read("s")
    for tid in ("new", "new", None):
        registry.store.append_event(harness, "s", {"turnId": tid, "kind": "assistant_delta", "text": "delta"})
    result = await driver.read("s", limit=0)
    events = result["events"]
    assert result["lastSeq"] == len(events) == 4
    assert (await driver.read("s", limit=1))["events"] == events[-1:]
    assert (await driver.read("s", cursor=before["nextCursor"], limit=1))["events"] == events[1:2]
    registry.store.update_session(harness, "s", {"lastTurnId": "new", "status": "completed"})
    cli_result = await cli.run(cli.parser().parse_args([
        "--node", "local", "--state-dir", str(tmp_path), "read", "--session", "s", "--last",
    ]))
    rpc_result = await rpc.dispatch_rpc_request({
        "protoVersion": 1, "op": "driver.read",
        "args": {"stateDir": str(tmp_path), "harness": harness, "sessionId": "s", "last": True},
    })
    for selected in (cli_result, rpc_result):
        assert selected["events"] == events[1:3] and selected["nextCursor"] == result["nextCursor"]
    session = result["session"]
    session["activeTurnId"] = "new"
    assert select_last_turn(result) == {**result, "events": events[1:3]}
    assert (await driver.read("s", cursor=select_last_turn(result)["nextCursor"]))["events"] == []
    session.pop("activeTurnId")
    assert select_last_turn(result)["events"] == events[:1]
    session["lastTurnId"] = "missing"
    result["gaps"] = [{"from": 0}]
    assert select_last_turn(result) == {**result, "events": []}
    session.pop("lastTurnId")
    assert select_last_turn(result)["events"] == events[1:3]
    assert result["events"] == events


# ---------------------------------------------------------------------------
# 2. End-to-end detached execution for Claude, Pi, Agy, Dsh
# ---------------------------------------------------------------------------


def test_claude_driver_lifecycle_cwd_pinning_fork_and_permissions(tmp_path: Path):
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "proj-a"
    work_dir.mkdir()
    mock_bin = _write_mock_claude(tmp_path / "mock_claude.py")

    reg = DriverRegistry(state_dir, drivers_config={"claude": {"binary": str(mock_bin)}})
    drv = reg.get("claude")

    # --provider rejected cleanly on Claude
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(drv.create(provider="deepseek", message="hi"))

    tricky_prompt = "Line1 & | \"quotes\" 'single' <tag>\r\n中文测试 🚀"
    created = asyncio.run(
        drv.create(
            title="claude-task",
            cwd=str(work_dir),
            permission_mode="accept-edits",
            message=tricky_prompt,
            wait=True,
            timeout=20.0,
        )
    )
    assert created["status"] == "completed"
    assert created["nativeSessionId"] == "cl-native-001"
    sid = created["sessionId"]

    # Check temp prompt file was immediately unlinked!
    sdir = reg.store.session_dir("claude", sid)
    assert not list(sdir.glob(".prompt-*.tmp"))

    # Verify strict stderr isolation (stderr warning went to stderr.log, did NOT corrupt events.jsonl)
    read_res = asyncio.run(drv.read(sid))
    assert "unrecognized model" in read_res.get("stderrTail", "")
    parsed_reply = json.loads(read_res["session"]["lastAssistantPreview"])
    assert parsed_reply["echo"] == "Line1 & | \"quotes\" 'single' <tag>\n中文测试 🚀"
    assert Path(parsed_reply["cwd"]).resolve() == work_dir.resolve()
    assert parsed_reply["perm"] == "acceptEdits"

    # Second turn resumes nativeSessionId with pinned cwd!
    sent = asyncio.run(drv.send(sid, "second turn", wait=True, timeout=20.0))
    assert sent["status"] == "completed"
    parsed_turn2 = json.loads(sent["lastAssistantPreview"])
    assert parsed_turn2["resume"] == "cl-native-001"
    assert Path(parsed_turn2["cwd"]).resolve() == work_dir.resolve()

    # Fork creates a new session with --fork-session
    forked = asyncio.run(drv.fork(sid, title="claude-fork", message="branch work", wait=True, timeout=20.0))
    assert forked["status"] == "completed"
    assert forked["parentSessionId"] == sid
    assert forked["nativeSessionId"] == "cl-native-001-fork"
    assert forked["firstTurnRequested"] is True and forked["implicitPrompt"] is False
    assert "forkWarning" not in forked

    # permission_denied vs waitingForInput distinction
    perm_res = asyncio.run(drv.create(message="TRIGGER_PERM", wait=True, timeout=20.0))
    assert perm_res["status"] == "permission_denied"
    assert cli.status_code(perm_res) == 3

    wait_res = asyncio.run(drv.create(message="TRIGGER_WAIT_INPUT", wait=True, timeout=20.0))
    assert wait_res["status"] == "waitingForInput"
    assert cli.status_code(wait_res) == 6


@pytest.mark.parametrize("harness,make_binary", [("claude", _write_mock_claude), ("pi", _write_mock_pi)])
async def test_detached_implicit_fork_replay(tmp_path, monkeypatch, harness, make_binary):
    from harness_mux.drivers import detached

    binary = make_binary(tmp_path / "mock.py")
    reg = DriverRegistry(tmp_path / "state", drivers_config={harness: {"binary": str(binary)}})
    driver = reg.get(harness)
    source = reg.store.create_session(harness, native_session_id="native", cwd=str(tmp_path))
    spawn = Mock(wraps=detached.spawn_detached_turn)
    monkeypatch.setattr(detached, "spawn_detached_turn", spawn)
    first = await driver.fork(source["sessionId"], request_id="r", wait=True, timeout=20.0)
    replay = await driver.fork(source["sessionId"], request_id="r")
    assert first["status"] == "completed" and replay["idempotent"]
    for result in (first, replay):
        assert result["firstTurnRequested"] is True and result["implicitPrompt"] is True
        assert "Continue from forked context." in result["forkWarning"]
    assert spawn.call_count == 1 and spawn.call_args.kwargs["prompt"] == "Continue from forked context."


def test_fork_result_requires_acceptance_evidence():
    from harness_mux.drivers.base import decorate_fork_result

    old = {"sessionId": "s", "idempotent": True, "status": "completed"}
    unclear = decorate_fork_result(old, "pi", None)
    assert unclear["firstTurnRequested"] is None and unclear["forkWarning"]
    assert "firstTurnRequested" not in old
    explicit = decorate_fork_result({"accepted": True}, "pi", "")
    assert explicit["firstTurnRequested"] is True and explicit["implicitPrompt"] is False
    assert "forkWarning" not in explicit
    pure = decorate_fork_result({"created": True}, "codex", None)
    assert pure["firstTurnRequested"] is False and pure["implicitPrompt"] is False
    sent = decorate_fork_result({"accepted": True}, "codex", "hello")
    assert sent["firstTurnRequested"] is True and sent["implicitPrompt"] is False


def test_pi_agy_dsh_drivers_and_capability_guards(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    pi_bin = _write_mock_pi(tmp_path / "mock_pi.py")
    agy_bin = _write_mock_agy(tmp_path / "mock_agy.py")
    dsh_bin = _write_mock_dsh(tmp_path / "mock_dsh.py")

    reg = DriverRegistry(
        state_dir,
        drivers_config={
            "pi": {"binary": str(pi_bin)},
            "agy": {"binary": str(agy_bin)},
            "dsh": {"binary": str(dsh_bin)},
        },
    )

    # 1. Pi: supports --provider, --model, --effort (--thinking), --fork
    pi_res = asyncio.run(
        reg.get("pi").create(
            title="pi-multi",
            provider="openai",
            model="gpt-5",
            effort="high",
            message="hello pi",
            wait=True,
            timeout=20.0,
        )
    )
    assert pi_res["status"] == "completed"
    pi_payload = json.loads(pi_res["lastAssistantPreview"])
    assert pi_payload["provider"] == "openai"
    assert pi_payload["model"] == "gpt-5"
    assert pi_payload["thinking"] == "high"
    pi_fork = asyncio.run(reg.get("pi").fork(pi_res["sessionId"], message="forked pi", wait=True, timeout=20.0))
    assert pi_fork["status"] == "completed"
    assert pi_fork["firstTurnRequested"] is True and pi_fork["implicitPrompt"] is False
    assert json.loads(pi_fork["lastAssistantPreview"])["fork"] == pi_res["nativeSessionId"]

    # 2. Agy: --output-format precedes -p; rejects fork and --provider
    agy_res = asyncio.run(
        reg.get("agy").create(
            title="agy-job",
            permission_mode="plan",
            message="hello agy & | 中文",
            wait=True,
            timeout=20.0,
        )
    )
    assert agy_res["status"] == "completed"
    agy_payload = json.loads(agy_res["lastAssistantPreview"])
    assert agy_payload["echo"] == "hello agy & | 中文"
    assert agy_payload["mode"] == "plan"
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("agy").fork(agy_res["sessionId"]))
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("agy").create(provider="openai", message="nope"))

    # 3. Dsh: first turn omits --session-id & captures sessionId, default permission omits preset, 2nd turn resumes!
    dsh_res = asyncio.run(
        reg.get("dsh").create(
            title="dsh-job",
            permission_mode="default",
            message="hello dsh\r\nline2",
            wait=True,
            timeout=20.0,
        )
    )
    assert dsh_res["status"] == "completed"
    assert dsh_res["nativeSessionId"] == "session-dsh-real-01"
    dsh_p1 = json.loads(dsh_res["lastAssistantPreview"])
    assert dsh_p1["echo"] == "hello dsh\nline2"
    assert dsh_p1["perm"] is None
    dsh_turn2 = asyncio.run(
        reg.get("dsh").send(dsh_res["sessionId"], "second dsh", permission_mode="accept-edits", wait=True, timeout=20.0)
    )
    assert dsh_turn2["status"] == "completed"
    dsh_p2 = json.loads(dsh_turn2["lastAssistantPreview"])
    assert dsh_p2["sid"] == "session-dsh-real-01"
    assert dsh_p2["perm"] == "workspace-write"
    dsh_read = asyncio.run(reg.get("dsh").read(dsh_res["sessionId"]))
    assert "SOCKS all_proxy" in dsh_read.get("stderrTail", "")
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("dsh").fork(dsh_res["sessionId"]))

    # 4. Agy probe must remain strictly independent from Google `gemini` CLI
    fake_bin_dir = tmp_path / "only-gemini-bin"
    fake_bin_dir.mkdir()
    (fake_bin_dir / ("gemini.exe" if os.name == "nt" else "gemini")).write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(fake_bin_dir))
    monkeypatch.delenv("HMUX_AGY_BINARY", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-localappdata"))
    isolated_reg = DriverRegistry(state_dir)
    assert isolated_reg.get("agy").probe()["installed"] is False


# ---------------------------------------------------------------------------
# 3. Zero-Codex CLI execution, missing-harness exit 2, dual-PID interrupt
# ---------------------------------------------------------------------------


def test_cli_works_without_codex_binary_and_reports_missing_harness(tmp_path: Path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.json"
    claude_bin = _write_mock_claude(tmp_path / "mock_claude.py")

    # Completely strip PATH and mock codex binary discovery so `codex` and `dsh` do NOT exist!
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HMUX_CLAUDE_BINARY", str(claude_bin))
    monkeypatch.delenv("HMUX_DSH_BINARY", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    monkeypatch.setattr("harness_mux.drivers.codex.discover_binary", lambda *a, **kw: None)

    # 1. Explicit missing harness -> exit code 2 (HarnessNotInstalledError)
    rc_missing = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "create", "--harness", "dsh", "--message", "hi",
    ])
    assert rc_missing == 2
    err = json.loads(capsys.readouterr().err)
    assert err["errorType"] == "HarnessNotInstalledError"

    # 2. Claude create + wait + status + read + list --harness all WITHOUT codex binary!
    rc_create = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "create", "--harness", "claude", "--title", "no-codex-test", "--message", "ping", "--wait", "--timeout", "20",
    ])
    assert rc_create == 0
    created = json.loads(capsys.readouterr().out)
    sid = created["sessionId"]

    rc_status = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "status", "--session", sid,
    ])
    assert rc_status == 0
    st = json.loads(capsys.readouterr().out)
    assert st["sessionId"] == sid
    assert st["status"] == "completed"

    rc_list = cli.main([
        "--config-file", str(cfg_path),
        "--state-dir", str(state_dir),
        "list", "--harness", "all",
    ])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(s["sessionId"] == sid for s in listed["sessions"])
    assert "codex" in (listed.get("harnessWarnings") or {})


def test_interrupt_kills_running_driver_session_cleanly(tmp_path: Path):
    state_dir = tmp_path / "state"
    mock_bin = _write_mock_claude(tmp_path / "mock_claude.py")
    reg = DriverRegistry(state_dir, drivers_config={"claude": {"binary": str(mock_bin)}})
    drv = reg.get("claude")

    created = asyncio.run(drv.create(message="SLEEP_FOREVER", wait=False))
    sid = created["sessionId"]

    # Wait briefly until runner + child PID are recorded
    deadline = time.monotonic() + 8.0
    st = {}
    while time.monotonic() < deadline:
        st = asyncio.run(drv.status(sid))
        if st.get("childPid"):
            break
        time.sleep(0.1)
    assert st.get("childPid"), f"Expected childPid to be recorded, got {st}"

    res = asyncio.run(drv.interrupt(sid))
    assert res["interrupted"] is True
    assert res["status"] == "interrupted"
    st_after = asyncio.run(drv.status(sid))
    assert st_after["status"] == "interrupted"
    assert st_after["runnerPid"] is None
    assert st_after["childPid"] is None


# ---------------------------------------------------------------------------
# 4. 3-state receipts (idempotency, delivery_unknown) & gc.py retention
# ---------------------------------------------------------------------------


def test_three_state_receipts_and_gc_retention(tmp_path: Path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    store = SessionOverlayStore(state_dir)

    # 1. Pending receipt -> replay fails closed with DriverDeliveryUnknownError (exit 7)
    replayed, _ = store.begin_receipt("req-ambig", harness="claude", op="send", fingerprint_payload={"a": 1}, session_id="s1")
    assert replayed is None
    with pytest.raises(DriverDeliveryUnknownError):
        store.begin_receipt("req-ambig", harness="claude", op="send", fingerprint_payload={"a": 1}, session_id="s1")

    # Different payload with same requestId -> ConfigUsageError (exit 2)
    with pytest.raises(config.ConfigUsageError):
        store.begin_receipt("req-ambig", harness="claude", op="send", fingerprint_payload={"a": 2}, session_id="s1")

    # 2. Finished receipt -> idempotent replay
    store.begin_receipt("req-ok", harness="claude", op="send", fingerprint_payload={"m": "hi"}, session_id="s1")
    store.update_receipt("req-ok", state="finished", session_id="s1", result={"sessionId": "s1", "status": "completed"})
    replay, _ = store.begin_receipt("req-ok", harness="claude", op="send", fingerprint_payload={"m": "hi"}, session_id="s1")
    assert replay is not None and replay["idempotent"] is True

    # 3. delivery_unknown & running receipts
    store.begin_receipt("req-unk", harness="claude", op="send", fingerprint_payload={"m": "u"}, session_id="s1")
    store.update_receipt("req-unk", state="delivery_unknown", session_id="s1")
    store.begin_receipt("req-run", harness="claude", op="send", fingerprint_payload={"m": "r"}, session_id="s1")
    store.update_receipt("req-run", state="running", session_id="s1", result={"status": "running"})

    # Create a finished session with rotated logs
    s = store.create_session("claude", session_id="s-gc")
    sdir = store.session_dir("claude", s["sessionId"])
    (sdir / "events.jsonl.1").write_text("{}\n", encoding="utf-8")
    (sdir / "stderr.log").write_text("old warning\n", encoding="utf-8")

    # Run GC with max_age_days=0 (everything is "old" relative to future `now`)
    res = gc.run_gc(state_dir, run_dir, max_age_days=0.0, now=time.time() + 3600)
    # Finished receipt removed; pending/running/delivery_unknown receipts MUST survive!
    assert not store.receipt_path("req-ok").exists()
    assert store.receipt_path("req-ambig").exists()
    assert store.receipt_path("req-unk").exists()
    assert store.receipt_path("req-run").exists()
    # Rotated session logs & old stderr cleaned while session.json preserved!
    assert res["sessionLogsRemoved"] >= 2
    assert (sdir / "session.json").exists()


def test_schema_drift_fallback_recovers_future_json_and_plain_text(tmp_path: Path):
    """Future unknown CLI JSON schema or plain-text stdout must never silently lose ID or response."""
    state_dir = tmp_path / "state"
    future_json_bin = tmp_path / "mock_future_agy.py"
    future_json_bin.write_text(
        """import json
print(json.dumps({"future_envelope_v99": {"conversation_id": "future-conv-999", "response": "FUTURE_SCHEMA_OK"}}), flush=True)
""",
        encoding="utf-8",
    )
    plain_bin = tmp_path / "mock_plain_dsh.py"
    plain_bin.write_text(
        """import sys
_ = sys.stdin.read()
print("PLAIN_TEXT_FALLBACK_OK", flush=True)
""",
        encoding="utf-8",
    )
    reg = DriverRegistry(
        state_dir,
        drivers_config={
            "agy": {"binary": str(future_json_bin)},
            "dsh": {"binary": str(plain_bin)},
        },
    )
    r_json = asyncio.run(reg.get("agy").create(message="hi", wait=True, timeout=20.0))
    assert r_json["status"] == "completed"
    assert r_json["nativeSessionId"] == "future-conv-999"
    assert r_json["lastAssistantPreview"] == "FUTURE_SCHEMA_OK"
    assert reg.store.read_session("agy", r_json["sessionId"]).get("schemaFallback") is True

    r_plain = asyncio.run(reg.get("dsh").create(message="hi", wait=True, timeout=20.0))
    assert r_plain["status"] == "completed"
    assert r_plain["lastAssistantPreview"] == "PLAIN_TEXT_FALLBACK_OK"
    assert reg.store.read_session("dsh", r_plain["sessionId"]).get("schemaFallback") is True
