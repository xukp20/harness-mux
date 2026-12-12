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

        if prompt == "PROMPT_ERROR":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": "prompt failed"}})
            continue
        if prompt == "EMPTY_COMPLETION":
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "max_tokens"}})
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
        if prompt in ("LONG_ANSWER", "LONG_FRAME"):
            payload = "HEAD" + "x" * 300000 + "TAIL"
        mid = len(payload) // 2
        for part in ([payload] if prompt == "LONG_FRAME" else [payload[:mid], payload[mid:]]):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}},
                },
            })
        result = json.loads(prompt[7:]) if prompt.startswith("RESULT:") else {"stopReason": "end_turn"}
        send({"jsonrpc": "2.0", "id": rid, "result": result})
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

    # Provider remains unsupported. Effort depends on negotiated session options.
    with pytest.raises(UnsupportedCapabilityError):
        asyncio.run(reg.get("acp").create(agent="custom-mock", provider="openai", message="hi"))
    assert acp_probe["capabilities"]["supportsEffort"] and acp_probe["capabilities"]["requiresSessionOptions"]
    failed = asyncio.run(reg.get("acp").create(agent="custom-mock", effort="high", message="hi", wait=True))
    assert failed["failedOption"] == "thought_level" and failed["promptSent"] is False


def test_acp_multiturn_replay_suppression_and_model_override(tmp_path: Path):
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    mock_acp = _write_mock_acp_server(tmp_path / "mock_acp.py")

    reg = DriverRegistry(
        state_dir,
        drivers_config={"acp": {"profiles": {"mock": {"command": [str(mock_acp)], "legacySetModel": True}}}},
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
    assert denied["stopReason"] == "refusal" and denied["truncated"] is False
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


@pytest.mark.parametrize(
    "response, truncated, status, code",
    [
        ({"stopReason": "end_turn"}, False, "completed", 0),
        ({"stopReason": " MAX_TOKENS "}, True, "completed", 0),
        ({"stopReason": "max_turn_requests"}, True, "completed", 0),
        ({"stopReason": "new_reason"}, None, "completed", 0),
        ({"stopReason": "   "}, None, "completed", 0),
        ({"stopReason": None}, None, "completed", 0),
        ({"stopReason": 42}, None, "completed", 0),
        ({}, None, "completed", 0),
        ({"stopReason": "cancelled"}, False, "interrupted", 4),
        ({"stopReason": "refusal"}, False, "failed", 3),
        (None, None, "failed", 3),
    ],
)
def test_acp_stop_reason(tmp_path, response, truncated, status, code, capsys):
    server = _write_mock_acp_server(tmp_path / "mock.py")
    reg = DriverRegistry(tmp_path / "state", drivers_config={
        "acp": {"profiles": {"mock": {"command": [str(server), "--no-load-session"]}}}
    })
    drv = reg.get("acp")
    msg = "RESULT:" + json.dumps(response) if response is not None else "PROMPT_ERROR"
    opts = dict(agent="mock", message=msg, request_id="r1", wait=True, timeout=20.0)
    created = asyncio.run(drv.create(**opts))
    assert created["status"] == status and cli.status_code(created) == code
    assert "single-turn" in created["warning"]
    sid = created["sessionId"]
    read = asyncio.run(drv.read(sid))
    event = read["events"][-1]
    replay = asyncio.run(drv.create(**opts))
    assert replay["idempotent"] and replay["turnId"] == created["turnId"]
    assert read["session"]["turnCount"] == 1
    assert cli.main(["--node", "local", "--state-dir", str(tmp_path / "state"), "read",
                     "--session", f"acp:{sid}", "--last", "--format", "quiet"]) == 0
    output = capsys.readouterr()
    if response == {"stopReason": "end_turn"}:
        assert json.loads(output.out)["echo"] == msg
    else:
        assert output.out == ""
    for item in (created, event, replay):
        if response is None:
            assert "stopReason" not in item and "completionWarning" not in item
            continue
        raw = response.get("stopReason")
        assert item["stopReason"] == (raw if isinstance(raw, str) else None)
        assert item["truncated"] is truncated
        assert bool(item.get("completionWarning")) == (truncated is not False)
    if response is not None:
        assert read["session"]["lastStopReason"] == event["stopReason"]
        assert read["session"]["lastTruncated"] == truncated
        assert read["session"]["lastCompletionWarning"] == event.get("completionWarning")
        if truncated is not False:
            assert event["kind"] == "turn_completed" and event["severity"] == "warning"


def test_acp_marker_wait_and_clean_next_turn(tmp_path):
    server = _write_mock_acp_server(tmp_path / "mock.py")
    reg = DriverRegistry(tmp_path / "state", drivers_config={
        "acp": {"profiles": {"mock": {"command": [str(server)]}}}
    })
    drv = reg.get("acp")
    msg = 'RESULT:{"stopReason":"max_tokens"}'
    created = asyncio.run(drv.create(agent="mock", message=msg, wait=True, timeout=20.0))
    sid = created["sessionId"]
    cursors = CursorStore(tmp_path / "state", tmp_path / "doorbell")
    targets = [{"harness": "acp", "sessionId": sid}]

    def wait(**kwargs):
        return asyncio.run(wait_driver_sessions(
            reg.store, cursors, targets, consumer="observer", timeout=0.1, markers=["ABSENT"], **kwargs,
        ))

    peek = wait(peek_only=True)
    assert peek["status"] == "events" and peek["worst"] == "warning"
    assert cli.status_code(peek) == 0
    event, = peek["events"]
    assert event["kind"] == "session_turn_completed"
    assert event["turnId"] == created["turnId"] and event["stopReason"] == "max_tokens"
    assert event["truncated"] is True and event["completionWarning"] == created["completionWarning"]
    assert wait()["events"] == [event]
    sent = asyncio.run(drv.send(sid, "normal", wait=True, timeout=20.0))
    assert sent["stopReason"] == "end_turn" and sent["truncated"] is False
    assert "completionWarning" not in sent
    assert asyncio.run(drv.status(sid))["lastCompletionWarning"] is None
    assert wait()["status"] == "timeout"
    eph = asyncio.run(drv.create(agent="mock", message=msg, ephemeral=True, wait=True, timeout=20.0))
    assert eph["purged"] and eph["truncated"] is True


@pytest.mark.parametrize("gc_during_replay", [True, False])
def test_acp_durable_terminal_recovery(tmp_path, monkeypatch, gc_during_replay):
    from harness_mux.drivers import runner

    store = DriverRegistry(tmp_path / "state").store
    sid = "crashed"
    store.create_session("acp", session_id=sid, extra={
        "status": "running", "activeTurnId": "t1", "lastTurnId": "t1", "activeRequestId": "req",
    })
    receipt = dict(harness="acp", op="send", session_id=sid, fingerprint_payload={"message": "test"})
    store.begin_receipt("req", **receipt)
    store.update_receipt("req", state="running", session_id=sid, result={"turnId": "t1", "status": "running"})
    fields = {"stopReason": "max_tokens", "truncated": True, "completionWarning": "Token limit"}
    store.append_event("acp", sid, {"kind": "turn_completed", "turnId": "t1", "severity": "warning", **fields})
    paths = [store.meta_path("acp", sid), store.events_path("acp", sid), store.receipt_path("req")]
    before = [p.read_bytes() for p in paths]
    inspected = runner.inspect_session_liveness(store, "acp", sid)
    assert inspected["lastTruncated"] is True and inspected["lastStopReason"] == "max_tokens"
    assert [p.read_bytes() for p in paths] == before

    if gc_during_replay:
        reconcile = runner.reconcile_session_liveness

        def reconcile_and_gc(*args):
            session = reconcile(*args)
            store.receipt_path("req").unlink()
            return session

        with monkeypatch.context() as mock:
            mock.setattr(runner, "reconcile_session_liveness", reconcile_and_gc)
            replay, _ = store.lookup_receipt("req", **receipt)
    else:
        def fail_write(*args, **kwargs):
            raise PermissionError

        with monkeypatch.context() as mock:
            mock.setattr(store, "update_receipt", fail_write)
            recovered = runner.reconcile_session_liveness(store, "acp", sid)
            deferred, = recovered["deferredReceipts"]
            assert deferred["result"]["completionWarning"] == fields["completionWarning"]
        assert not runner.reconcile_session_liveness(store, "acp", sid)["deferredReceipts"]
        replay, _ = store.lookup_receipt("req", **receipt)
    assert replay["status"] == "completed" and replay["idempotent"]
    assert fields.items() <= replay.items()
    assert store.read_session("acp", sid)["lastCompletionWarning"] == fields["completionWarning"]

    # The terminal event can fall out of the 20-entry returned tail and a newer turn can own the session.
    store.update_session("acp", sid, {"lastTurnId": "t2", "lastStopReason": "end_turn", "lastTruncated": False})
    for _ in range(20):
        store.append_event("acp", sid, {"turnId": "t1", "kind": "tool_event"})
    result = asyncio.run(runner.wait_for_turn_completion(store, "acp", sid, "t1", timeout=1))
    assert all(e["kind"] == "tool_event" for e in result["events"])
    assert fields.items() <= result.items()


async def test_acp_remote_read_and_cross_node_wait(tmp_path, monkeypatch):
    from harness_mux import rpc

    state = tmp_path / "state"
    reg = DriverRegistry(state)
    reg.store.create_session("acp", session_id="s1", extra={"status": "completed", "lastTurnId": "t1"})
    fields = {"stopReason": "custom", "truncated": None, "completionWarning": "Unknown reason"}
    reg.store.append_event("acp", "s1", {
        "kind": "turn_completed", "turnId": "t1", "severity": "warning", "status": "completed", **fields,
    })
    target = {"harness": "acp", "sessionId": "s1"}

    async def dispatch(op, args):
        return await rpc.dispatch_rpc_request({
            "protoVersion": 1, "op": op, "args": {**args, "stateDir": str(state)},
        })

    async def loopback(self, args, *, op, **kwargs):
        assert op == "driver.wait_peek"
        return await dispatch(op, args)

    monkeypatch.setattr(rpc.SshTransport, "call_wait", loopback)
    registry = NodeRegistry(local_node_id="A", local_bus=None, shared_bus=False, nodes={"B": NodeSpec("B", "peer")})
    read = await dispatch("driver.read", {**target, "readOnly": True})
    assert fields.items() <= read["events"][-1].items()
    opts = dict(
        registry=registry, local_tasks=None, local_rows=[], local_inboxes=[], remote_targets={"B": {"sessions": [target]}},
        inbox_kinds=[], markers=["ABSENT"], marker_mode="line", consumer="watcher", no_advance=False, peek=True,
        timeout=0.1, idle_timeout=0, sender=None, external=False, commit_callbacks=None,
    )
    wake = await rpc.wait_across_nodes(**opts)
    event, = wake["events"]
    assert fields.items() <= event.items() and event["severity"] == "warning"
    assert wake["status"] == "events" and wake["worst"] == "warning"
    assert (await dispatch("driver.wait_commit", {"token": wake["commitToken"]}))["committed"]
    assert (await rpc.wait_across_nodes(**opts))["status"] == "timeout"


@pytest.mark.parametrize("message", ['RESULT:{"stopReason":"max_tokens"}', "EMPTY_COMPLETION"])
def test_acp_quiet_cli_warning_once_per_turn(tmp_path, capsys, message):
    server = _write_mock_acp_server(tmp_path / "mock.py")
    cfg = tmp_path / "config.json"
    config.save_config_fields(
        config_path=cfg, state_dir=tmp_path / "state",
        driver_updates={"acp": {"profiles": {"mock": {"command": [str(server)]}}}},
    )
    args = ["--node", "local", "--config-file", str(cfg)]
    assert cli.main([*args, "create", "--harness", "acp", "--agent", "mock", "--message", message,
                     "--wait", "--timeout", "10", "--format", "quiet"]) == 0
    first = capsys.readouterr()
    if message == "EMPTY_COMPLETION":
        assert first.out == ""
    else:
        assert json.loads(first.out)["echo"] == message
    assert first.err.count("Warning: ACP stopReason=max_tokens") == 1
    for command in (["read", "--last"], ["watch", "--timeout", "2"]):
        assert cli.main([*args, *command, "--harness", "acp", "--session", "last", "--format", "quiet"]) == 0
        output = capsys.readouterr()
        assert output.out == ("" if command[0] == "read" else first.out)
        assert output.err == first.err


async def test_acp_non_wait_fast_completion(tmp_path, monkeypatch):
    from harness_mux.drivers import acp

    server = _write_mock_acp_server(tmp_path / "mock.py")
    reg = DriverRegistry(tmp_path / "state", drivers_config={
        "acp": {"profiles": {"mock": {"command": [str(server)]}}}
    })

    def finish_before_probe(store, *, session_id, turn_id, **kwargs):
        store.update_session("acp", session_id, {
            "status": "completed", "lastTurnId": turn_id, "lastStopReason": "max_tokens",
            "lastTruncated": True, "lastCompletionWarning": "Incomplete",
        })
        return {"sessionId": session_id, "turnId": turn_id, "status": "starting", "accepted": True}

    monkeypatch.setattr(acp, "spawn_detached_turn", finish_before_probe)
    drv = reg.get("acp")
    for _ in range(2):
        result = await drv.create(agent="mock", message="test", request_id="fast", wait=False)
        assert result["status"] == "completed" and result["stopReason"] == "max_tokens"
        assert result["truncated"] and result["completionWarning"] == "Incomplete"
    assert result["idempotent"]


@pytest.mark.parametrize("message", ["LONG_ANSWER", "LONG_FRAME"])
def test_acp_quiet_last_recovers_long_answer(tmp_path, capsys, message):
    server = _write_mock_acp_server(tmp_path / "mock.py")
    reg = DriverRegistry(tmp_path / "state", drivers_config={
        "acp": {"profiles": {"mock": {"command": [str(server)]}}}
    })
    drv = reg.get("acp")
    made = asyncio.run(drv.create(agent="mock", message=message, wait=True, timeout=20.0))
    sid = made["sessionId"]
    events = asyncio.run(drv.read(sid))["events"]
    expected = "HEAD" + "x" * 300000 + "TAIL"
    assert "".join(e["text"] for e in events if e["kind"] == "assistant_delta") == expected
    assert len(events[-1]["text"]) < len(expected) and expected.endswith(events[-1]["text"])
    if message == "LONG_ANSWER":
        assert len(events[-1]["text"]) == 150004
    assert cli.main(["--node", "local", "--state-dir", str(tmp_path / "state"), "read",
                     "--session", f"acp:{sid}", "--last", "--format", "quiet"]) == 0
    output = capsys.readouterr()
    assert len(output.out) == len(expected) + 1
    assert output.out == expected + "\n"


async def test_load_response_followed_by_queued_history(tmp_path, monkeypatch):
    import sys
    import threading
    from harness_mux.drivers import acp

    script = tmp_path / "late.py"
    decisions = tmp_path / "decisions"
    script.write_text(r'''
import json, sys
def send(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)
def update(kind, **fields):
    send(method="session/update", params={"sessionId": "native", "update": {"sessionUpdate": kind, **fields}})
def ask(i):
    send(method="session/request_permission", id=i, params={"sessionId": "native", "toolCall": {"kind": "read"},
         "options": [{"kind": "allow_once", "optionId": "once"}]})
for line in sys.stdin:
    frame = json.loads(line)
    method = frame.get("method")
    if method == "initialize":
        send(id=frame["id"], result={"agentCapabilities": {"loadSession": True}})
    elif method == "session/load":
        send(id=frame["id"], result={})
        update("agent_message_chunk", content={"type": "text", "text": "OLD_DONE\n"})
        update("tool_call", toolCallId="old-tool")
        ask(81)
        update("current_mode_update", currentModeId="queue-fence")
    elif method == "session/prompt":
        prompt = frame["id"]
        ask(82)
    elif frame["id"] in (81, 82):
        with open(sys.argv[1], "a") as out:
            print(json.dumps(frame["result"]["outcome"]), file=out)
        if frame["id"] == 82:
            update("agent_message_chunk", content={"type": "text", "text": "fresh"})
            send(id=prompt, result={"stopReason": "end_turn"})
''', encoding="utf-8")
    # Hold the worker after load until the reader has enqueued both the marker and request.
    queued = threading.Event()
    read, publish = acp._readline_checked, acp._update_session_if_turn_owned

    def observed_read(*args):
        raw, overflow = read(*args)
        if b"queue-fence" in raw:
            queued.set()
        return raw, overflow

    def gated_publish(store, harness, sid, tid, patch):
        if patch.get("acpPhase") == "load":
            assert queued.wait(timeout=5)
        return publish(store, harness, sid, tid, patch)

    monkeypatch.setattr(acp, "_readline_checked", observed_read)
    monkeypatch.setattr(acp, "_update_session_if_turn_owned", gated_publish)
    reg = DriverRegistry(tmp_path / "state")
    reg.store.create_session("acp", session_id="s", extra={
        "activeTurnId": "t", "lastTurnId": "t", "turnCount": 2, "nativeSessionId": "native"})
    spec = {"sessionId": "s", "turnId": "t", "binary": sys.executable, "cliArgs": [str(script), str(decisions)],
            "acpSpec": {"permissionPolicy": "auto"}}
    result = acp.run_acp_worker(reg.store, spec, b"hi", 1, 0)
    assert result["status"] == "completed" and queued.is_set()
    readback = await reg.get("acp").read("s")
    assert readback["session"]["acpModes"]["currentModeId"] == "queue-fence"
    assert [json.loads(line) for line in decisions.read_text().splitlines()] == [
        {"outcome": "cancelled"}, {"outcome": "selected", "optionId": "once"}]
    assert readback["session"]["lastAssistantPreview"] == "fresh"
    assert "OLD_DONE" not in json.dumps(readback) and "old-tool" not in json.dumps(readback)
    cursors = CursorStore(tmp_path / "state", tmp_path / "bell")
    await cursors.anchor_session("watcher", "local:acp:s", node="local", harness="acp", session_id="s",
                                 last_seq=0, log_generation=readback["logGeneration"])
    waited = await wait_driver_sessions(reg.store, cursors, [{"harness": "acp", "sessionId": "s"}],
                                        node_id="local", markers=["OLD_DONE"], consumer="watcher", timeout=0.2)
    assert waited["status"] == "timeout"
