"""Comprehensive tests for Universal AcpDriver (`--harness acp --agent <profile>`) and all 5 ACP invariants."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

import pytest

from harness_mux import cli, config
from harness_mux.drivers import (
    DriverRegistry,
    HarnessNotInstalledError,
    UnsupportedCapabilityError,
    resolve_driver_route,
)
from harness_mux.drivers.wait import wait_driver_sessions
from harness_mux.inbox import CursorStore
from harness_mux.nodes import NodeRegistry, NodeSpec


def _write_mock_acp_server(path: Path) -> Path:
    path.write_text(
        """import json, os, sys, time

mode_flags = set(sys.argv[1:])
load_supported = "--no-load-session" not in mode_flags
hang_init = "--hang-init" in mode_flags
ignore_cancel = "--ignore-cancel" in mode_flags
cancel_log_path = None
for idx, tok in enumerate(sys.argv[1:], start=1):
    if tok == "--cancel-log" and idx + 1 < len(sys.argv):
        cancel_log_path = sys.argv[idx + 1]

sys.stderr.write("mock-acp: diagnostic line on stderr\\n")
sys.stderr.flush()

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\\n")
    sys.stdout.flush()

sessions = {}
next_srv_id = 100
current_model = None

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        if hang_init:
            time.sleep(30)
            sys.exit(0)
        # Verify Invariant #5: client must not advertise fs or terminal capabilities
        caps = params.get("clientCapabilities") or {}
        assert not caps.get("fs") and not caps.get("terminal"), f"Unexpected client caps: {caps}"
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "mock-acp-agent", "version": "0.1.0"},
                "agentCapabilities": {"loadSession": load_supported},
            },
        })
    elif method == "session/new":
        sid = "acp-native-001"
        sessions[sid] = {"cwd": params.get("cwd")}
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "models": {"currentModelId": "default-model", "availableModels": [{"modelId": "default-model"}, {"modelId": "fast-model"}]},
            },
        })
    elif method == "session/load":
        sid = params.get("sessionId")
        # Invariant #2: replay old history notifications BEFORE responding to session/load!
        for i in range(3):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"REPLAYED_OLD_HISTORY_{i}\\nREADY_MARKER\\n"},
                    },
                },
            })
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/set_model":
        current_model = params.get("modelId")
        if current_model == "bad-model":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown model bad-model"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        sid = params.get("sessionId")
        blocks = params.get("prompt") or []
        prompt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))

        if "TEST_UNSUPPORTED_FS" in prompt:
            next_srv_id += 1
            fs_rid = next_srv_id
            send({
                "jsonrpc": "2.0",
                "id": fs_rid,
                "method": "fs/read_text_file",
                "params": {"path": "/etc/passwd"},
            })
            resp_line = sys.stdin.readline()
            resp = json.loads(resp_line)
            assert resp.get("id") == fs_rid and "error" in resp and resp["error"]["code"] == -32601
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "fs-rejected-ok"}},
                },
            })
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue

        if "ASK_PERM_EDIT" in prompt or "ASK_PERM_EXEC" in prompt:
            tkind = "edit" if "ASK_PERM_EDIT" in prompt else "execute"
            next_srv_id += 1
            perm_rid = next_srv_id
            send({
                "jsonrpc": "2.0",
                "id": perm_rid,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc-1", "title": f"Run {tkind}", "kind": tkind},
                    "options": [
                        {"optionId": "opt-allow-once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "opt-allow-always", "name": "Allow always", "kind": "allow_always"},
                        {"optionId": "opt-reject-once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            })
            resp_line = sys.stdin.readline()
            resp = json.loads(resp_line)
            outcome = (resp.get("result") or {}).get("outcome") or {}
            chosen = outcome.get("optionId")
            if chosen == "opt-reject-once" or outcome.get("outcome") == "cancelled":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"denied:{tkind}:{chosen}"}},
                    },
                })
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "refusal"}})
            else:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"allowed:{tkind}:{chosen}"}},
                    },
                })
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue

        if "SLOW_CANCEL" in prompt:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working..."}},
                },
            })
            # Wait for session/cancel notification on stdin
            while True:
                cancel_line = sys.stdin.readline()
                if not cancel_line:
                    sys.exit(0)
                cmsg = json.loads(cancel_line)
                if cmsg.get("method") == "session/cancel":
                    if cancel_log_path:
                        with open(cancel_log_path, "w", encoding="utf-8") as fh:
                            fh.write(json.dumps(cmsg))
                    if ignore_cancel:
                        time.sleep(30)
                        sys.exit(0)
                    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                    break
            continue

        # Normal streaming response with tool event + chunks
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call", "toolCallId": "tc-read", "title": "Read file", "kind": "read", "status": "completed"},
            },
        })
        payload = json.dumps({"echo": prompt, "cwd": os.getcwd(), "model": current_model, "sid": sid}, ensure_ascii=False)
        mid = len(payload) // 2
        for part in (payload[:mid], payload[mid:]):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}},
                },
            })
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    return path


def test_acp_routing_namespace_and_zero_spawn_probe(tmp_path: Path):
    assert resolve_driver_route("create", "acp") == ("driver.create", False, "acp")
    assert resolve_driver_route("send", "acp") == ("driver.send", False, "acp")
    assert resolve_driver_route("wait", "acp") == ("driver.wait_peek", False, "acp")

    # 3-segment <node>:acp:<sessionId> preserved cleanly in NodeRegistry
    nreg = NodeRegistry(
        local_node_id="linux-gpu",
        local_bus=None,
        shared_bus=False,
        nodes={"mac-local": NodeSpec(name="mac-local", target="mac-ssh")},
    )
    assert nreg.parse_qualified_target("mac-local:acp:acp-123456") == ("mac-local", "acp", "acp-123456")
    assert nreg.parse_qualified_target("acp:acp-123456") == (None, "acp", "acp-123456")

    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={
            "acp": {
                "profiles": {
                    "custom-mock": {"command": [str(mock_acp)], "permissionPolicy": "deny"},
                    "missing-tool": {"command": [str(tmp_path / "nonexistent-acp-bin")]},
                }
            }
        },
    )
    probes = reg.probe_all(include_version=False)
    acp_probe = probes["acp"]
    assert acp_probe["harness"] == "acp"
    assert acp_probe["installed"] is True
    assert "custom-mock" in acp_probe["installedProfiles"]
    by_name = {p["name"]: p for p in acp_probe["profiles"]}
    assert by_name["custom-mock"]["installed"] is True
    assert by_name["custom-mock"]["source"] == "config"
    assert by_name["missing-tool"]["installed"] is False
    for builtin in ("cursor", "opencode", "copilot", "gemini-cli", "qwen", "droid"):
        assert builtin in by_name

    # Missing agent binary -> HarnessNotInstalledError (exit 2)
    with pytest.raises(HarnessNotInstalledError):
        asyncio.run(reg.get("acp").create(agent="missing-tool", message="hi"))

    # Missing --agent -> ConfigUsageError (exit 2)
    with pytest.raises(config.ConfigUsageError):
        asyncio.run(reg.get("acp").create(message="hi"))

    # Fork / provider / effort rejected cleanly
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("acp").create(agent="custom-mock", provider="openai", message="hi"))
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("acp").create(agent="custom-mock", effort="high", message="hi"))


def test_acp_multiturn_replay_suppression_and_model_override(tmp_path: Path):
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")

    reg = DriverRegistry(
        state_dir,
        drivers_config={"acp": {"profiles": {"mock": {"command": [str(mock_acp)]}}}},
    )
    drv = reg.get("acp")

    # Turn 1: create + model override + streaming deltas + stderr isolation
    created = asyncio.run(
        drv.create(
            agent="mock",
            title="acp-review",
            cwd=str(work_dir),
            model="fast-model",
            message="Turn one prompt",
            wait=True,
            timeout=20.0,
        )
    )
    assert created["status"] == "completed"
    assert created["sessionId"].startswith("acp-")
    assert created["nativeSessionId"] == "acp-native-001"
    assert created["singleTurnOnly"] is False
    assert "warning" not in created
    sid = created["sessionId"]

    reply1 = json.loads(created["lastAssistantPreview"])
    assert reply1["echo"] == "Turn one prompt"
    assert reply1["model"] == "fast-model"
    assert Path(reply1["cwd"]).resolve() == work_dir.resolve()

    read1 = asyncio.run(drv.read(sid))
    assert "mock-acp: diagnostic line on stderr" in read1.get("stderrTail", "")
    assert any(e["kind"] == "tool_event" for e in read1["events"])
    assert read1.get("nextCursor")

    # Anchor a wait consumer BEFORE Turn 2 so we verify Invariant #2 (no false wake from session/load replay!)
    cursors = CursorStore(state_dir, tmp_path / "doorbell")
    skey = f"local:acp:{sid}"
    asyncio.run(
        cursors.anchor_session(
            "watcher-1",
            skey,
            node="local",
            harness="acp",
            session_id=sid,
            last_seq=read1["lastSeq"],
            log_generation=read1["logGeneration"],
        )
    )

    # Turn 2: session/load replays 3 old notifications containing READY_MARKER -> MUST be suppressed!
    sent = asyncio.run(drv.send(sid, "Turn two prompt", wait=True, timeout=20.0))
    assert sent["status"] == "completed"
    reply2 = json.loads(sent["lastAssistantPreview"])
    assert reply2["echo"] == "Turn two prompt"

    read2 = asyncio.run(drv.read(sid, cursor=read1["nextCursor"]))
    assert read2["session"]["acpSuppressedReplays"] == 3
    all_texts = "\n".join(str(e.get("text") or "") for e in read2["events"])
    assert "REPLAYED_OLD_HISTORY" not in all_texts
    assert "READY_MARKER" not in all_texts

    # Verify wait --wake-on-marker READY_MARKER times out instead of false-waking on replayed history!
    wait_res = asyncio.run(
        wait_driver_sessions(
            reg.store,
            cursors,
            [{"harness": "acp", "sessionId": sid}],
            node_id="local",
            markers=["READY_MARKER"],
            consumer="watcher-1",
            timeout=0.3,
        )
    )
    assert wait_res["status"] == "timeout"


def test_acp_permission_policies_and_unsupported_fs_callback(tmp_path: Path):
    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={"acp": {"profiles": {"mock": {"command": [str(mock_acp)], "permissionPolicy": "deny"}}}},
    )
    drv = reg.get("acp")

    # 1. Default conservative deny -> permission_denied (CLI exit 3) + recorded in events.jsonl
    denied = asyncio.run(drv.create(agent="mock", message="ASK_PERM_EXEC", wait=True, timeout=20.0))
    assert denied["status"] == "permission_denied"
    assert cli.status_code(denied) == 3
    read_d = asyncio.run(drv.read(denied["sessionId"]))
    perm_events = [e for e in read_d["events"] if (e.get("payload") or {}).get("acpEvent") == "permission_decision"]
    assert len(perm_events) == 1
    assert perm_events[0]["payload"]["decision"] == "denied"

    # 2. accept-edits allows `edit` tool call but denies `execute` tool call
    allow_edit = asyncio.run(
        drv.create(agent="mock", permission_mode="accept-edits", message="ASK_PERM_EDIT", wait=True, timeout=20.0)
    )
    assert allow_edit["status"] == "completed"
    assert "allowed:edit:opt-allow-once" in allow_edit["lastAssistantPreview"]

    deny_exec = asyncio.run(
        drv.create(agent="mock", permission_mode="accept-edits", message="ASK_PERM_EXEC", wait=True, timeout=20.0)
    )
    assert deny_exec["status"] == "permission_denied"

    # 3. bypass allows `execute` with allow_always
    allow_exec = asyncio.run(
        drv.create(agent="mock", permission_mode="bypass", message="ASK_PERM_EXEC", wait=True, timeout=20.0)
    )
    assert allow_exec["status"] == "completed"
    assert "allowed:execute:opt-allow-always" in allow_exec["lastAssistantPreview"]

    # 4. Invariant #5: unexpected fs/read_text_file request gets -32601 immediately without blocking
    fs_res = asyncio.run(drv.create(agent="mock", message="TEST_UNSUPPORTED_FS", wait=True, timeout=20.0))
    assert fs_res["status"] == "completed"
    assert fs_res["lastAssistantPreview"] == "fs-rejected-ok"


def test_acp_single_turn_only_detection_and_init_timeout(tmp_path: Path):
    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={
            "acp": {
                "profiles": {
                    "one-shot": {"command": [str(mock_acp), "--no-load-session"]},
                    "hanging": {"command": [str(mock_acp), "--hang-init"], "initTimeout": 0.4},
                }
            }
        },
    )
    drv = reg.get("acp")

    # Invariant #4: singleTurnOnly cached immediately on create + warning
    res = asyncio.run(drv.create(agent="one-shot", message="hello once", wait=True, timeout=20.0))
    assert res["status"] == "completed"
    assert res["singleTurnOnly"] is True
    assert "single-turn only" in res.get("warning", "")

    # Second send fails upfront with UnsupportedCapabilityError (exit 2)
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(drv.send(res["sessionId"], "second turn"))

    # Invariant #1: separate initTimeout fails promptly on hanging initialize
    t0 = time.monotonic()
    hung = asyncio.run(drv.create(agent="hanging", message="hello", wait=True, timeout=20.0))
    elapsed = time.monotonic() - t0
    assert hung["status"] == "failed"
    assert "timed out" in (hung.get("error") or "").lower()
    assert elapsed < 6.0


def test_acp_graceful_cancel_and_forced_teardown_and_ephemeral(tmp_path: Path):
    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")
    cancel_log = tmp_path / "cancel.json"
    reg = DriverRegistry(
        tmp_path / "state",
        drivers_config={
            "acp": {
                "profiles": {
                    "responsive": {"command": [str(mock_acp), "--cancel-log", str(cancel_log)]},
                    "stubborn": {"command": [str(mock_acp), "--ignore-cancel"]},
                }
            }
        },
    )
    drv = reg.get("acp")

    # 1. Responsive adapter: interrupt sends session/cancel and exits gracefully!
    started = asyncio.run(drv.create(agent="responsive", message="SLOW_CANCEL", wait=False))
    sid = started["sessionId"]
    # Wait until child produces initial chunk so nativeSessionId is established
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = asyncio.run(drv.status(sid))
        if st.get("nativeSessionId") and st.get("childPid"):
            break
        time.sleep(0.05)
    assert asyncio.run(drv.status(sid)).get("nativeSessionId") == "acp-native-001"

    inter = asyncio.run(drv.interrupt(sid))
    assert inter["interrupted"] is True
    assert inter["cancelSent"] is True
    assert inter["graceful"] is True
    assert inter["status"] == "interrupted"
    assert cancel_log.exists()
    assert json.loads(cancel_log.read_text(encoding="utf-8"))["method"] == "session/cancel"

    # 2. Stubborn adapter ignoring session/cancel: torn down via process-tree kill after grace window
    started2 = asyncio.run(drv.create(agent="stubborn", message="SLOW_CANCEL", wait=False))
    sid2 = started2["sessionId"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st2 = asyncio.run(drv.status(sid2))
        if st2.get("nativeSessionId") and st2.get("childPid"):
            break
        time.sleep(0.05)
    inter2 = asyncio.run(drv.interrupt(sid2))
    assert inter2["interrupted"] is True
    assert inter2["cancelSent"] is True
    assert inter2["status"] == "interrupted"

    # 3. Ephemeral create --wait purges overlay dir automatically
    eph = asyncio.run(drv.create(agent="responsive", ephemeral=True, message="quick one-shot", wait=True, timeout=20.0))
    assert eph["status"] == "completed"
    assert eph["ephemeral"] is True
    assert eph["purged"] is True
    assert not reg.store.session_dir("acp", eph["sessionId"]).exists()
