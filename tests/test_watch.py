"""Tests for strictly read-only `hmux watch` (zero lease, zero cursor mutation, Ctrl+C safe, remote long-poll)."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import time

import pytest

from harness_mux import cli, rpc
from harness_mux.drivers import DriverRegistry
from harness_mux.drivers.watch import watch_local_driver_session, watch_remote_driver_session
from harness_mux.inbox import CursorStore


def _write_streaming_claude(path: Path) -> Path:
    path.write_text(
        """import json, sys, time
prompt = sys.stdin.read()
sid = "cl-watch-1"
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
if "SLOW_STREAM" in prompt:
    for i in range(3):
        print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": f"chunk-{i}"}]}}), flush=True)
        time.sleep(0.12)
    print(json.dumps({"type": "result", "session_id": sid, "is_error": False, "result": "chunk-0 chunk-1 chunk-2"}), flush=True)
else:
    print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": "quick done"}]}}), flush=True)
    print(json.dumps({"type": "result", "session_id": sid, "is_error": False, "result": "quick done"}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def test_watch_local_live_stream_zero_lease_and_zero_cursor_mutation(tmp_path: Path):
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    mock_bin = _write_streaming_claude(tmp_path / "mock_claude.py")
    reg = DriverRegistry(state_dir, drivers_config={"claude": {"binary": str(mock_bin)}})
    drv = reg.get("claude")

    # Anchor an existing wait consumer at seq 0 so we verify `watch` NEVER mutates it or takes a lease!
    started = asyncio.run(drv.create(title="live-watch", message="SLOW_STREAM", wait=False))
    sid = started["sessionId"]
    cursors = CursorStore(bus_dir, tmp_path / "doorbell")
    skey = f"local:claude:{sid}"
    asyncio.run(
        cursors.anchor_session("agent-consumer", skey, node="local", harness="claude", session_id=sid, last_seq=0, log_generation=1)
    )
    cursor_before = cursors.load("agent-consumer")

    # Stream live in text mode
    buf = io.StringIO()
    summary = asyncio.run(
        watch_local_driver_session(reg.store, "claude", sid, fmt="text", timeout=15.0, stream=buf)
    )
    assert summary["status"] == "completed"
    assert summary["eventsEmitted"] >= 3
    text_out = buf.getvalue()
    assert "chunk-0" in text_out and "chunk-1" in text_out and "chunk-2" in text_out
    assert "[turn_completed]" in text_out

    # Verify ZERO cursor mutation and ZERO lease files created!
    assert cursors.load("agent-consumer") == cursor_before
    leases_dir = bus_dir / "leases"
    assert not leases_dir.exists() or list(leases_dir.iterdir()) == []

    # Resume from `nextCursor` -> emits 0 duplicate events!
    buf2 = io.StringIO()
    summary2 = asyncio.run(
        watch_local_driver_session(reg.store, "claude", sid, cursor=summary["nextCursor"], fmt="json", timeout=5.0, stream=buf2)
    )
    assert summary2["eventsEmitted"] == 0
    lines = [json.loads(ln) for ln in buf2.getvalue().strip().splitlines()]
    assert len(lines) == 1 and lines[0]["type"] == "done"

    # Append a new event and resume from `nextCursor` in `quiet` mode -> prints ONLY the new text!
    reg.store.append_event("claude", sid, {"kind": "assistant_delta", "text": "fresh tail"})
    buf3 = io.StringIO()
    summary3 = asyncio.run(
        watch_local_driver_session(reg.store, "claude", sid, cursor=summary["nextCursor"], fmt="quiet", timeout=5.0, stream=buf3)
    )
    assert summary3["eventsEmitted"] == 1
    assert buf3.getvalue().strip() == "fresh tail"


def test_watch_cli_and_ctrl_c_detach_does_not_interrupt_turn(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    mock_bin = _write_streaming_claude(tmp_path / "mock_claude.py")
    cfg_file.write_text(
        json.dumps({"stateDir": str(state_dir), "busDir": str(bus_dir), "drivers": {"claude": {"binary": str(mock_bin)}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("HMUX_NODE", raising=False)

    # 1. Create a finished session and watch it via CLI `--session last --format json`
    rc = cli.main(["create", "--harness", "claude", "--message", "fast", "--wait"])
    assert rc == 0
    created = json.loads(capsys.readouterr().out)
    sid = created["sessionId"]

    rc = cli.main(["watch", "--session", "last", "--format", "json"])
    assert rc == 0
    out_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert any(l["type"] == "event" for l in out_lines)
    assert out_lines[-1]["type"] == "done"
    assert out_lines[-1]["sessionId"] == sid

    # 2. Ctrl+C (KeyboardInterrupt) inside `watch` detaches cleanly (exit 130, zero stderr JSON noise)
    async def _raise_kb(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "_run_watch_command", _raise_kb)
    rc = cli.main(["watch", "--session", "last"])
    assert rc == 130
    captured = capsys.readouterr()
    assert captured.err == ""


def test_watch_remote_driver_session_long_poll(tmp_path: Path):
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    mock_bin = _write_streaming_claude(tmp_path / "mock_claude.py")
    reg = DriverRegistry(state_dir, drivers_config={"claude": {"binary": str(mock_bin)}})
    drv = reg.get("claude")

    started = asyncio.run(drv.create(title="remote-watch", message="SLOW_STREAM", wait=False))
    sid = started["sessionId"]

    class _FakeTransport:
        async def call(self, op, args, **kwargs):
            return await rpc.dispatch_rpc_request({
                "protoVersion": 1,
                "op": op,
                "args": {**args, "stateDir": str(state_dir), "busDir": str(bus_dir)},
            })

    buf = io.StringIO()
    summary = asyncio.run(
        watch_remote_driver_session(
            _FakeTransport(),
            harness="claude",
            session_id="last",
            name=None,
            origin_node="local",
            fmt="json",
            timeout=15.0,
            wait_slice=0.5,
            stream=buf,
        )
    )
    assert summary["status"] == "completed"
    assert summary["sessionId"] == sid
    lines = [json.loads(ln) for ln in buf.getvalue().strip().splitlines()]
    texts = " ".join(
        str((l.get("event") or {}).get("text") or "")
        for l in lines
        if l.get("type") == "event" and (l.get("event") or {}).get("kind") in {"assistant_delta", "assistant_message"}
    )
    assert "chunk-0" in texts and "chunk-1" in texts and "chunk-2" in texts
    assert lines[-1]["type"] == "done"


def _turn(tid, status, text="", *, phase=None):
    return {"id": tid, "status": status,
            "items": [{"type": "agentMessage", "id": "shared", "text": text, "phase": phase}]}


async def _watch_frames(frames, fmt, **kwargs):
    from harness_mux.drivers.watch import watch_codex_thread

    frames = iter(frames)
    out = io.StringIO()

    async def read():
        return next(frames)

    summary = await watch_codex_thread(read, thread_id="sid", fmt=fmt, stream=out, poll_interval=0, **kwargs)
    return out.getvalue(), summary


async def test_codex_watch_snapshot_updates():
    frames = [{"turns": [_turn("A", "inProgress", s)]} for s in ("", "he", "he", "  ", "hello", "good", "go")]
    done = _turn("A", "completed")
    done["items"][0]["content"] = [{"text": "go"}, {"text": "!\n"}]
    frames.append({"turns": [done]})
    out, summary = await _watch_frames(frames, "json")
    lines = [json.loads(line) for line in out.splitlines()]
    assert lines[-1] == {"type": "done", **summary}
    events = [line["event"] for line in lines[:-1]]
    assert [(e["update"], e["text"]) for e in events] == [
        ("initial", "he"), ("append", "llo"), ("replace", "good"), ("replace", "go"), ("append", "!\n")
    ]
    assert summary["eventsEmitted"] == 5
    out, _ = await _watch_frames(frames, "text")
    assert out == "[agentMessage] hello\n[replace shared] good\n[replace shared] go!\n"
    out, summary = await _watch_frames(frames, "quiet")
    assert out == "go!\n" and summary["eventsEmitted"] == 1


async def test_codex_watch_quiet_history_active_then_delayed_final():
    old = _turn("A", "completed", "history")
    done = _turn("B", "completed", "  fresh\n", phase="final_answer")
    done["items"] += [
        {"type": "agentMessage", "text": "comment", "phase": "commentary"},
        {"type": "assistant", "text": "partial", "phase": "partial_answer"},
        {"type": "message", "role": "user", "text": "input"},
        {"type": "commandExecution", "text": "tool"},
        {"type": "agent_message", "text": "unphased"},
    ]
    frames = [
        {"status": {"type": "active"}, "turns": [old]},
        {"status": {"type": "active"}, "turns": []},
        {"turns": [old, _turn("B", "inProgress", "half")]},
        {"turns": []},
        {"turns": [old, _turn("B", "completed")]},
        {"turns": [old, done]},
    ]
    out, summary = await _watch_frames(frames, "quiet")
    assert out == "  fresh\n" and summary["status"] == "completed"
    out, _ = await _watch_frames([{"turns": [old, done]}], "json")
    events = [json.loads(line)["event"] for line in out.splitlines()[:-1]]
    assert [(e["turnId"], e["text"]) for e in events[:2]] == [("A", "history"), ("B", "  fresh\n")]
    assert events[2]["itemId"] == "B:1"


@pytest.mark.parametrize("status,exit_code", [("failed", 3), ("interrupted", 4)])
async def test_codex_watch_quiet_unsuccessful(status, exit_code):
    out, summary = await _watch_frames([{"turns": [_turn("A", status, "half")]}], "quiet")
    assert not out and cli.status_code(summary) == exit_code


async def test_codex_watch_follow_and_own_timeout(monkeypatch):
    from harness_mux.drivers import watch

    turns = [_turn(tid, "completed", tid) for tid in "ABCD"]
    clock = iter([0, 0, 0, 0, 0, 0, 0, 10])
    monkeypatch.setattr(watch, "time", type("Clock", (), {"monotonic": lambda: next(clock, 10)}))
    frames = [{"turns": turns[:2]}] + [{"turns": turns}] * 8
    out, summary = await _watch_frames(frames, "quiet", follow=True, timeout=5)
    assert out == "B\nC\nD\n" and summary["eventsEmitted"] == 3
    assert cli.status_code(summary) == 5


async def test_codex_watch_deadline_bounds_read_not_transport_errors():
    from harness_mux.drivers.watch import watch_codex_thread

    async def blocked():
        await asyncio.Future()

    out = io.StringIO()
    result = await asyncio.wait_for(watch_codex_thread(
        blocked, thread_id="T", timeout=0.02, fmt="quiet", stream=out,
    ), timeout=1)
    assert result["status"] == "timeout" and not out.getvalue()

    async def disconnected():
        raise TimeoutError("upstream")

    with pytest.raises(TimeoutError, match="upstream"):
        await watch_codex_thread(disconnected, thread_id="T", timeout=1)


def test_codex_list_diagnostics_and_status():
    from harness_mux.drivers.watch import format_list_text, format_status_text

    status = {"type": "active", "activeFlags": ["waitingOnApproval", "waitingOnUserInput", "custom\n", "custom"]}
    data = {"node": "A", "sessions": [], "threads": [{"id": "T", "status": status, "modelProvider": "P"}],
            "harnessWarnings": {"pi": "missing"}, "nodes": [
                {"node": "A", "harnessWarnings": {"pi": "missing"}},
                {"node": "B", "ok": False, "error": "offline"},
            ]}
    text = format_list_text(data)
    assert "codex(P)" in text and "active[approval,input,custom]" in text
    assert text.count("missing") == text.count("offline") == 1
    data["threads"] = []
    text = format_list_text(data)
    assert text.startswith("(no sessions)") and "offline" in text and "missing" in text
    text = format_status_text({"threadStatus": {"type": "systemError"}, "turnStatus": "completed",
                               "turnCount": 2, "latestTurnId": "T2", "status": "completed"})
    assert "systemError" in text and "completed" in text and "last=T2" in text and "{" not in text


def test_codex_read_last_phases_and_transcript():
    from harness_mux.drivers.watch import extract_quiet_text, format_read_text

    current = _turn("B", "inProgress", "half")
    result = {"thread": {"id": "sid", "turns": [_turn("A", "completed", "old"), current]}}
    assert not extract_quiet_text(result, last=True)
    current.update(status="completed", items=[
        {"type": "userMessage", "content": [{"text": "  user\n    code"}]},
        {"type": "agentMessage", "text": "waiting", "phase": "commentary"},
        {"type": "message", "text": "raw input"},
        {"type": "tool", "text": "sensitive tool output"},
    ])
    assert not extract_quiet_text(result, last=True)
    current["items"].append({"type": "message", "role": "assistant", "text": "  final"})
    assert extract_quiet_text(result, last=True) == "  final"
    text = format_read_text(result)
    assert "  user\n    code" in text and "  final" in text and "sensitive tool output" not in text


def test_driver_read_warning_and_delta_deduplication():
    from harness_mux.drivers.watch import extract_quiet_text, format_read_text, quiet_warnings

    warning = {"stopReason": "max_tokens", "truncated": True, "completionWarning": "may be incomplete"}
    session = {"harness": "acp", "status": "completed", "lastTurnId": "T", "lastAssistantPreview": "old",
               "lastStopReason": "max_tokens", "lastCompletionWarning": "may be incomplete"}
    events = [{"turnId": "T", "kind": "assistant_delta", "text": text} for text in ("  ", "new")]
    events += [{"turnId": "T", "kind": "assistant_message", "text": "  new"},
               {"turnId": "T", "kind": "turn_completed", "text": "  new", **warning}]
    result = {"session": session, "events": events, "nextCursor": "NEXT", "gaps": [{"fromSeq": 1, "toSeq": 4}]}
    text = format_read_text(result)
    assert text.count("  new") == 1 and "max_tokens" in text and "NEXT" in text and "gap" in text
    assert extract_quiet_text(result) == "  new"
    assert not extract_quiet_text(result, last=True)
    assert quiet_warnings(result, last=True) == ["Warning: ACP stopReason=max_tokens may be incomplete"]
    result["events"] = []
    assert not extract_quiet_text(result, last=True)


def test_models_text_optional_metadata():
    from harness_mux.drivers.watch import format_models_text

    text = format_models_text({"provider": "provider-a", "models": [
        {"id": "one", "isDefault": True, "serviceTiers": [{"id": "fast", "name": "Fast"}],
         "defaultServiceTier": None, "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}]},
        {"id": "two", "serviceTiers": []},
    ]})
    assert "provider-a" in text and "one" in text and "default" in text and "[fast]" in text
    assert "xhigh" in text and "[]" in text and "-" in text and "?" in text and "{" not in text


async def test_codex_watch_empty_terminal_recheck_and_fallback_ids():
    draft = {"type": "assistant", "text": "draft"}
    partial = {"type": "agentMessage", "phase": "final_answer", "text": "par"}
    completed = {"turns": [{"status": "completed", "items": [draft, {**partial, "text": ""}]}]}
    frames = [
        {"status": "active", "turns": []},
        {"turns": [{"status": "inProgress", "items": [draft, partial]}]},
        completed, completed,
    ]
    out, summary = await _watch_frames(frames, "quiet")
    assert not out and summary["eventsEmitted"] == 0 and summary["status"] == "completed"
    frames[-1] = {"turns": [{"status": "completed", "items": [draft, {**partial, "text": "part"}]}]}
    out, _ = await _watch_frames(frames, "json")
    updates = [json.loads(line)["event"] for line in out.splitlines()[:-1]]
    assert [(e["turnId"], e["itemId"], e["text"]) for e in updates] == [
        ("t0", "t0:0", "draft"), ("t0", "t0:1", "par"), ("t0", "t0:1", "t")
    ]
    out, summary = await _watch_frames([{"status": {"type": "idle"}, "turns": []}], "quiet")
    assert not out and summary["status"] == "idle"


async def test_codex_watch_initially_active_empty_history():
    old = _turn("old", "completed", "stale")
    frames = [
        {"status": {"type": "active"}, "turns": []},
        {"status": {"type": "active"}, "turns": [old]},
        {"status": "active", "turns": [old, _turn("new", "inProgress", "p")]},
        {"status": "active", "turns": [old, _turn("new", "completed", "present")]},
    ]
    out, summary = await _watch_frames(frames, "quiet")
    assert out == "present\n" and summary["status"] == "completed"


def test_acp_cli_quiet_no_answer_warning_and_status(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"stateDir": str(state_dir), "busDir": str(tmp_path / "bus")}))
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(config))
    monkeypatch.delenv("HMUX_NODE", raising=False)
    monkeypatch.delenv("CPR_NODE", raising=False)
    store = DriverRegistry(state_dir).store
    store.create_session("acp", session_id="demo", extra={
        "status": "completed", "lastTurnId": "B", "lastAssistantPreview": "stale",
        "lastStopReason": "max_turn_requests", "lastTruncated": True, "lastCompletionWarning": "incomplete",
    })
    store.append_event("acp", "demo", {"turnId": "A", "kind": "turn_completed", "text": "first", "stopReason": "end_turn"})
    store.append_event("acp", "demo", {
        "kind": "turn_completed", "turnId": "B", "status": "completed", "stopReason": "max_turn_requests",
        "completionWarning": "incomplete", "truncated": True, "severity": "warning",
    })
    for op, args, expected in (("read", ["--last"], ""), ("watch", [], "first\n")):
        assert cli.main([op, "--session", "acp:demo", *args, "--format", "quiet"]) == 0
        captured = capsys.readouterr()
        assert captured.out == expected
        assert captured.err == "Warning: ACP stopReason=max_turn_requests incomplete\n"
    for op in ("read", "watch", "status"):
        assert cli.main([op, "--session", "acp:demo", "--format", "text"]) == 0
        captured = capsys.readouterr()
        assert captured.out.count("stopReason=max_turn_requests") == 1
        assert not captured.err


async def test_remote_acp_watch_warns_once_per_turn(capsys):
    warning = {"kind": "turn_completed", "status": "completed", "stopReason": "unknown", "completionWarning": "verify"}
    events = [
        {"turnId": "A", "kind": "turn_started"}, {"turnId": "A", "kind": "assistant_delta", "text": "A"},
        {"turnId": "A", **warning}, {"turnId": "A", **warning},
        {"turnId": "B", "kind": "turn_started"}, {"turnId": "B", "kind": "assistant_delta", "text": "B"},
        {"turnId": "B", **warning},
    ]

    class Transport:
        async def call(self, op, args, **kwargs):
            if op == "ping":
                return {"capabilities": {"readOnlyWatch": True}}
            assert op == "driver.read" and args["readOnly"]
            return {"session": {"status": "completed"}, "nextCursor": "next",
                    "events": [] if args["cursor"] else events}

    buf = io.StringIO()
    await watch_remote_driver_session(Transport(), harness="acp", session_id="s", name=None,
                                      origin_node="A", fmt="quiet", stream=buf)
    assert buf.getvalue() == "A\nB\n"
    assert capsys.readouterr().err == "Warning: ACP stopReason=unknown verify\n" * 2


@pytest.mark.parametrize("status", [{"type": "active"}, "active", "inProgress"])
def test_quiet_last_hides_stale_turn_on_active_thread(status):
    from harness_mux.drivers.watch import extract_quiet_text

    result = {"thread": {"status": status, "turns": [_turn("A", "completed", "stale")]}}
    assert extract_quiet_text(result) == "stale"
    assert not extract_quiet_text(result, last=True)


@pytest.mark.parametrize("status", ["failed", "interrupted", "inProgress", "cancelled", "refusal"])
def test_quiet_last_requires_successful_session_and_turn(status):
    from harness_mux.drivers.watch import extract_quiet_text

    session = {"status": status, "lastTurnId": "T", "harness": "acp"}
    terminal = {"turnId": "T", "kind": "turn_completed", "stopReason": "end_turn", "text": "old"}
    events = [{"turnId": "T", "kind": "assistant_delta", "text": "draft"}, terminal]
    result = {"session": session, "events": events}
    assert not extract_quiet_text(result, last=True)
    session["status"] = "completed"
    terminal["status"] = status
    assert not extract_quiet_text(result, last=True)
    events.pop()
    assert not extract_quiet_text(result, last=True)


async def test_follow_empty_active_baseline_keeps_all_new_turns(monkeypatch):
    from harness_mux.drivers import watch

    clock = iter([0] * 9 + [10])
    monkeypatch.setattr(watch, "time", type("Clock", (), {"monotonic": lambda: next(clock, 10)}))
    turns = [_turn("A", "completed", "A"), _turn("B", "completed", "B")]
    frames = [{"status": {"type": "active"}, "turns": []}] + [{"status": "idle", "turns": turns}] * 4
    out, summary = await _watch_frames(frames, "quiet", follow=True, timeout=5)
    assert out == "A\nB\n"
    assert summary["eventsEmitted"] == 2 and summary["status"] == "timeout"


def test_quiet_last_acp_reconstructs_only_the_selected_answer():
    from harness_mux.drivers.watch import extract_quiet_text

    session = {"harness": "acp", "lastTurnId": "B", "status": "completed"}
    terminal = {"turnId": "B", "kind": "turn_completed", "stopReason": "end_turn", "text": "final"}
    events = [{"turnId": "A", "kind": "assistant_delta", "text": "old"},
              {"turnId": "B", "kind": "assistant_delta", "text": "longer streamed answer"}, terminal]
    result = {"session": session, "events": events}
    assert extract_quiet_text(result, last=True) == "final"
    terminal["textTruncated"] = True
    assert extract_quiet_text(result, last=True) == "longer streamed answer"
    terminal["kind"] = "turn_failed"
    assert not extract_quiet_text(result, last=True)
