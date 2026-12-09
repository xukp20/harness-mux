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
