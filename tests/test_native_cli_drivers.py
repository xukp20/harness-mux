"""Exercise detached OpenCode worker with an isolated native CLI fixture, no model calls."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

import pytest

from harness_mux import cli
from harness_mux.config import ConfigUsageError
from harness_mux.drivers import detached as detached_mod, runner as runner_mod
from harness_mux.drivers.opencode import OpenCodeDriver, opencode_db, opencode_home
from harness_mux.drivers.registry import DriverRegistry


OPENCODE_ID = "ses_123456789abcABCdef01234567"

# Generate the same wire format as `opencode run --format json`.
_MOCK = r'''
import json, os, sqlite3, sys
from pathlib import Path

args = sys.argv[1:]
message = sys.stdin.buffer.read().decode()
assert message and message not in " ".join(args)
assert args[:3] == ["run", "--format", "json"]
assert "--attach" not in args
resume = args[args.index("--session") + 1] if "--session" in args else None
sid = OPENCODE_ID
if resume:
    assert resume == sid
file = Path(os.environ["OPENCODE_DB"])
assert file.is_absolute()
if not resume:
    file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(file) as db:
        db.execute("CREATE TABLE session(id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_updated INTEGER)")
        db.execute("INSERT INTO session VALUES (?, ?, 'Fixture', 1000)", (sid, str(Path.cwd())))
with Path("calls.jsonl").open("a", encoding="utf-8") as output:
    print(json.dumps([args, message]), file=output)

def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)

if message == "mismatch":
    sid = "ses_different"
print("banner must not appear as the answer")
emit("unknown", session_id="foreign", text="private")

def part(kind, **fields):
    emit(kind, sessionID=sid, part=dict(sessionID=sid, **fields))

part("step_start", type="step-start")
part("reasoning", text="private")
part("tool_use", state={"output": "private"})
part("step_finish", type="step-finish", reason="tool-calls")
if message == "partial":
    sys.exit(0)
part("step_start", type="step-start")
part("text", type="text", text="Hello 世界")
if message == "error":
    emit("error", sessionID=sid, error={"name": "APIError", "data": {"message": "fixture rejected"}})
part("step_finish", type="step-finish", reason="stop")
if message == "trailing-step":
    part("step_start", type="step-start")
    part("text", type="text", text="unfinished")
'''


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OPENCODE_DB", "custom/profile.db")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.delenv("HMUX_NODE", raising=False)
    executable = tmp_path / "fixture.py"
    executable.write_text(f"OPENCODE_ID = {OPENCODE_ID!r}\n" + _MOCK, encoding="utf-8")
    return DriverRegistry(tmp_path / "state", drivers_config={"opencode": {"binary": str(executable)}})


def test_cli_round_trip_through_real_hmux_cli(registry, tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"drivers": registry.drivers_config}))
    common = [
        "--home", str(tmp_path / "codex"), "--config-file", str(config),
        "--state-dir", str(registry.state_dir), "--bus-dir", str(tmp_path / "bus"),
    ]
    assert cli.main([
        *common, "create", "--harness", "opencode", "--cwd", str(tmp_path),
        "--title", "Test", "--message", "new create", "--request-id", "opencode-create", "--wait",
    ]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["status"] == "completed" and created["lastAssistantPreview"] == "Hello 世界"

    assert cli.main([
        *common, "send", "--harness", "opencode", "--session", created["sessionId"],
        "--message", "new send", "--request-id", "opencode-send", "--wait",
    ]) == 0
    sent = json.loads(capsys.readouterr().out)
    assert sent["status"] == "completed" and sent["lastAssistantPreview"] == "Hello 世界"

    assert cli.main([
        *common, "read", "--harness", "opencode", "--session", created["sessionId"],
        "--turn", sent["turnId"], "--format", "quiet",
    ]) == 0
    assert capsys.readouterr().out.strip() == "Hello 世界"


async def test_native_opencode_turns_are_piped_and_preserve_idempotent_replay(registry, tmp_path):
    driver = registry.get("opencode")
    project = tmp_path / "project"
    project.mkdir()
    prompt = "用户输入\n--help $(do not run)"
    first = await driver.create(cwd=str(project), message=prompt, model="fixture/model", wait=True, timeout=15)
    second = await driver.send(first["sessionId"], "new message", wait=True, timeout=15)
    for result in (first, second):
        assert result["status"] == "completed" and result["nativeSessionId"] == OPENCODE_ID
        assert result["lastAssistantPreview"] == "Hello 世界"
        assert "private" not in str(result["events"])
    calls = [json.loads(row) for row in (project / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [message for _, message in calls] == [prompt, "new message"]
    assert "--session" not in calls[0][0]
    assert calls[1][0][calls[1][0].index("--session") + 1] == OPENCODE_ID
    assert all("--model=fixture/model" in args for args, _ in calls)

    # Replaying an already-completed request_id must succeed even after the native DB row disappears.
    req_id = "opencode-replay-1"
    third = await driver.send(first["sessionId"], "idempotent msg", request_id=req_id, wait=True, timeout=15)
    assert third["status"] == "completed"
    with sqlite3.connect(opencode_db()) as db:
        db.execute("DELETE FROM session")
    replayed = await driver.send(first["sessionId"], "idempotent msg", request_id=req_id, wait=True, timeout=15)
    assert replayed["idempotent"] is True and replayed["turnId"] == third["turnId"]
    with pytest.raises(ConfigUsageError, match="unavailable"):
        await driver.send(first["sessionId"], "must not create replacement")
    assert len((project / "calls.jsonl").read_text(encoding="utf-8").splitlines()) == 3


async def test_worker_rejects_missing_terminal_errors_mismatch_and_trailing_step(registry, tmp_path):
    driver = registry.get("opencode")
    first = await driver.create(cwd=str(tmp_path), message="initial", wait=True, timeout=15)
    assert first["status"] == "completed"
    for prompt, reason in [
        ("partial", "completion"),
        ("error", "fixture rejected"),
        ("mismatch", "different native"),
        ("trailing-step", "completion"),
    ]:
        result = await driver.send(first["sessionId"], prompt, wait=True, timeout=15)
        assert result["status"] == "failed" and reason in result["error"]
        assert result["nativeSessionId"] == first["nativeSessionId"]


def test_opencode_profile_paths_validation_and_windows_cmd_guard(registry, tmp_path, monkeypatch):
    assert registry.get("gemini").name == "agy"
    assert opencode_home() == tmp_path / "data/opencode"
    assert opencode_db() == tmp_path / "data/opencode/custom/profile.db"
    driver = registry.get("opencode")
    session = dict(nativeStorageRoot=driver.native_storage_root(), cwd=str(tmp_path), turnCount=1)
    for bad in (None, "last", "latest", "1", "../file", "--help", "ses_"):
        with pytest.raises(ConfigUsageError):
            driver.validate_session(dict(session, nativeSessionId=bad))
    old = driver.native_storage_root()
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "other.db"))
    assert opencode_db() == tmp_path / "other.db"
    with pytest.raises(ConfigUsageError, match="database"):
        driver.validate_session(dict(nativeStorageRoot=old, nativeSessionId=OPENCODE_ID))
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    with pytest.raises(ConfigUsageError, match="persistent"):
        driver.native_storage_root()

    # Simulated Windows PATH returning an unresolved extensionless npm .cmd shim must not report installed=True.
    shim = tmp_path / "opencode.cmd"
    shim.write_text('@echo off\r\n"%~dp0\\node_modules\\opencode-ai\\bin\\opencode" %*\r\n', encoding="utf-8")
    monkeypatch.setattr(runner_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(detached_mod.shutil, "which", lambda name: str(shim) if name == "opencode" else None)
    clean_drv = OpenCodeDriver(registry.store)
    monkeypatch.setattr(clean_drv, "candidate_binary_paths", lambda: [])
    assert clean_drv.resolve_binary()[0] is None


def test_parse_errors_and_non_answer_frames():
    assert OpenCodeDriver.parse_frame("not JSON") is None
    assert OpenCodeDriver.parse_frame("[]") is None
    assert OpenCodeDriver.parse_frame(json.dumps(dict(
        type="text", sessionID=OPENCODE_ID,
        part=dict(type="text", sessionID="ses_other", text="hidden"),
    )))["kind"] == "turn_failed"


def test_write_private_temp_file_passes_o_binary_when_available(tmp_path, monkeypatch):
    seen_flags: list[int] = []
    real_open = os.open
    native_o_binary = getattr(os, "O_BINARY", 0)
    expected_flag = native_o_binary or 0x8000
    if not native_o_binary:
        monkeypatch.setattr(runner_mod.os, "O_BINARY", expected_flag, raising=False)

    def _spy_open(path, flags, mode=0o777, *args, **kwargs):
        seen_flags.append(flags)
        open_flags = flags if native_o_binary else (flags & ~expected_flag)
        return real_open(path, open_flags, mode, *args, **kwargs)

    monkeypatch.setattr(runner_mod.os, "open", _spy_open)
    target = tmp_path / "prompt.txt"
    runner_mod.write_private_temp_file(target, b"line1\nline2")
    assert seen_flags and (seen_flags[0] & expected_flag) == expected_flag
    assert target.read_bytes() == b"line1\nline2"
