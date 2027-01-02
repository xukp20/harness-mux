"""Failure delivery uses the terminal driver status, never the worker's text."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import uuid

import pytest

from harness_mux import agy_app, cli
from harness_mux.drivers import runner
from harness_mux.drivers.store import SessionOverlayStore


THREAD = str(uuid.uuid4())


@pytest.mark.parametrize("status", ["failed", "delivery_unknown", "completed"])
def test_app_terminal_notification(tmp_path, monkeypatch, status):
    store = SessionOverlayStore(tmp_path)
    sid = store.create_session("agy", extra={"backend": "app"})["sessionId"]
    store.update_session("agy", sid, {"status": "starting", "activeTurnId": "t1", "lastTurnId": "t1"})
    prompt = tmp_path / "prompt"
    prompt.write_text("private question")
    spec = tmp_path / "spec"
    spec.write_text(json.dumps({
        "stateDir": str(tmp_path), "harness": "agy", "sessionId": sid, "turnId": "t1",
        "promptPath": str(prompt), "promptDelivery": "stdin", "binary": sys.executable,
        "cliArgs": [], "cwd": str(tmp_path), "failureTarget": {"thread": THREAD},
    }))
    monkeypatch.setattr(agy_app, "run_turn", lambda *a: {
        "status": status, "reply": "private answer", "error": "private details",
    })
    sent = []

    def publish(argv, **kwargs):
        assert store.read_session("agy", sid)["status"] == status
        assert "private" not in argv[-1]
        args = cli.parser().parse_args(argv[argv.index("--state-dir"):])
        assert args.node == "local" and args.thread == THREAD
        assert args.queue_command == "publish" and args.kind == "failure"
        assert args.request_id == "driver-failure-t1"
        assert args.message == f"agy session={sid} turn=t1 status={status}"
        sent.append(args)
        return subprocess.CompletedProcess(argv, 0, stdout=b'{"accepted":true}')

    monkeypatch.setattr(runner.subprocess, "run", publish)
    assert runner.run_driver_worker(spec)["status"] == status
    assert len(sent) == (0 if status == "completed" else 1)


def test_notification_failure_does_not_hide_turn(tmp_path, monkeypatch):
    store = SessionOverlayStore(tmp_path)
    sid = store.create_session("agy")["sessionId"]
    spec = {"harness": "agy", "sessionId": sid, "turnId": "t2"}
    calls = []

    def offline(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(runner.subprocess, "run", offline)
    runner.notify_turn_failure(store, spec, "failed")
    spec["failureTarget"] = {"thread": THREAD}
    for status in ("interrupted", "waitingForInput", "permission_denied"):
        runner.notify_turn_failure(store, spec, status)
    assert len(calls) == 1
    assert "delivery unconfirmed" in (store.session_dir("agy", sid) / "events.jsonl").read_text()


@pytest.mark.parametrize("args", [
    ["--message", "hi", "--notify-failure", THREAD],
    ["--harness", "agy", "--notify-failure", THREAD],
    ["--harness", "agy", "--message", "hi", "--notify-failure", "bad-id"],
])
async def test_invalid_notification_rejected_before_launch(tmp_path, args):
    with pytest.raises(cli.UsageFailure, match="notify-failure"):
        await cli.run(cli.parser().parse_args(["--home", str(tmp_path), "create", *args]))


async def test_app_cli_binds_only_requested_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("HMUX_NODE", raising=False)
    monkeypatch.setattr(agy_app, "project_id", lambda _: "example")
    monkeypatch.setattr(agy_app, "is_project_available", lambda _: True)
    monkeypatch.setattr(agy_app, "data_dir_for_project", lambda *a, **kw: (None, tmp_path))
    specs = []

    def capture(argv, **kwargs):
        assert argv[-2] == "_driver-run"
        specs.append(json.loads(Path(argv[-1]).read_text()))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(runner.subprocess, "Popen", capture)
    argv = ["--home", str(tmp_path), "--state-dir", str(tmp_path / "state"),
            "create", "--harness", "agy", "--backend", "app", "--message", "hi"]
    await cli.run(cli.parser().parse_args([*argv, "--notify-failure", THREAD]))
    await cli.run(cli.parser().parse_args(argv))
    assert specs[0]["failureTarget"]["thread"] == THREAD
    assert "failureTarget" not in specs[1]
