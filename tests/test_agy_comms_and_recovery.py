import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

from harness_mux import agy_app as app, cli
from harness_mux.drivers.runner import inspect_session_liveness, reconcile_session_liveness
from harness_mux.drivers.store import SessionOverlayStore
from harness_mux.mail import MailStore


@pytest.fixture
def env_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("HMUX_NODE", raising=False)
    app._data("hmux").mkdir(parents=True)
    return tmp_path


def write_project(home: Path, project_id: str, name: str, *, sidecar_id: str | None = None):
    pdir = home / ".gemini/config/projects"
    pdir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": project_id,
        "name": name,
        "projectResources": {"resources": [{"folderUri": "file:///workspace/demo"}]},
    }
    if sidecar_id:
        payload["sidecar"] = {"sidecarId": sidecar_id}
    app.atomic_json(pdir / f"{project_id}.json", payload)


def write_transcript(cid: str, rows: list[dict], *, full_rows: list[dict] | None = None) -> Path:
    log = app._transcript(cid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    if full_rows is not None:
        full_log = log.with_name("transcript_full.jsonl")
        full_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in full_rows) + "\n", encoding="utf-8")
    return log


# ---------------------------------------------------------------------------
# 1. Multi-project sidecar discovery, attach/detach, and dual-sidecar routing
# ---------------------------------------------------------------------------


def test_projects_attach_detach_preserves_default_sidecar(env_home, capsys):
    hmux_pid = str(uuid.uuid4())
    dev_pid = str(uuid.uuid4())
    write_project(env_home, hmux_pid, "hmux", sidecar_id="hmux")
    write_project(env_home, dev_pid, "dev")
    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {"sidecars": {"hmux": {"enabled": True, "projectId": hmux_pid, "schemaVersion": 1}}},
    )

    assert cli.main(["agy-app", "projects"]) == 0
    listed = json.loads(capsys.readouterr().out)
    by_name = {p["name"]: p for p in listed["projects"]}
    assert by_name["hmux"]["hmuxSidecar"] == "hmux"
    assert by_name["dev"]["hmuxSidecar"] is None

    # Preview does not mutate files
    assert cli.main(["agy-app", "attach", "--project", "dev"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["applied"] is False
    assert preview["sidecarId"] == "hmux-dev"
    assert preview["projectId"] == dev_pid
    assert "securityNote" in preview
    assert not (env_home / ".gemini/config/sidecars/hmux-dev/sidecar.json").exists()

    # Apply creates hmux-dev sidecar & config entry while preserving default hmux
    assert cli.main(["agy-app", "attach", "--project", "dev", "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["applied"] is True
    assert Path(applied["backup"]).is_dir()
    cfg = app.read_json(env_home / ".gemini/config/config.json")
    assert cfg["sidecars"]["hmux"]["projectId"] == hmux_pid
    assert cfg["sidecars"]["hmux-dev"]["projectId"] == dev_pid
    assert cfg["sidecars"]["hmux-dev"]["enabled"] is True
    manifest = app.read_json(env_home / ".gemini/config/sidecars/hmux-dev/sidecar.json")
    assert manifest["args"][-4:] == ["agy-app", "serve", "--sidecar", "hmux-dev"]

    # Idempotent second attach
    assert cli.main(["agy-app", "attach", "--project", "dev", "--apply"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["alreadyAttached"] is True and again["changes"] == []

    # Detach refuses to drop default hmux via --project
    assert cli.main(["agy-app", "detach", "--project", "hmux", "--apply"]) == 2
    assert "Refusing" in capsys.readouterr().err

    # Detach hmux-dev cleanly removes sidecar without touching dev project or default hmux
    assert cli.main(["agy-app", "detach", "--project", "dev", "--apply"]) == 0
    detached = json.loads(capsys.readouterr().out)
    assert detached["applied"] is True and detached["sidecarId"] == "hmux-dev"
    cfg_after = app.read_json(env_home / ".gemini/config/config.json")
    assert "hmux-dev" not in cfg_after["sidecars"]
    assert cfg_after["sidecars"]["hmux"]["projectId"] == hmux_pid
    assert (env_home / f".gemini/config/projects/{dev_pid}.json").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable fixture")
def test_dual_sidecar_routing_notify_and_adopt(env_home, capsys, monkeypatch):
    proj_a = str(uuid.uuid4())
    proj_b = str(uuid.uuid4())
    cid_a = str(uuid.uuid4())
    cid_b_manual = str(uuid.uuid4())
    cid_b_new = str(uuid.uuid4())
    write_project(env_home, proj_a, "hmux", sidecar_id="hmux")
    write_project(env_home, proj_b, "dev")

    root_a = app._data("hmux")
    root_b = app._data("hmux-dev")
    root_a.mkdir(parents=True, exist_ok=True)
    root_b.mkdir(parents=True, exist_ok=True)

    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {
            "sidecars": {
                "hmux": {"enabled": True, "projectId": proj_a, "schemaVersion": 1},
                "hmux-dev": {"enabled": True, "projectId": proj_b, "schemaVersion": 1},
            }
        },
    )
    app.atomic_json(
        env_home / ".gemini/config/sidecars/hmux-dev/sidecar.json",
        {"command": sys.executable, "args": ["-m", "harness_mux.cli", "agy-app", "serve", "--sidecar", "hmux-dev"]},
    )

    def make_fake_api(root: Path, pid: str, new_cid: str, owned_cids: list[str]):
        fake = root / "agentapi"
        fake.write_text(f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
with open("calls", "a") as f:
    print(json.dumps(args), file=f)
cmd = args[0]
if cmd == "get-conversation-metadata":
    cid = args[1]
    if cid in {owned_cids!r}:
        print(json.dumps({{"response": {{"conversationMetadata": {{"metadata": {{"conversationId": cid, "projectId": "{pid}", "status": "IDLE"}}}}}}}}))
    else:
        print(json.dumps({{"response": {{}}, "error": "permission_denied: wrong project"}}))
        sys.exit(1)
elif cmd == "new-conversation":
    print(json.dumps({{"response": {{"newConversation": {{"conversationId": "{new_cid}", "projectId": "{pid}"}}}}}}))
elif cmd == "send-message":
    cid = args[-2]
    print(json.dumps({{"response": {{"sendMessage": {{"recipientId": cid, "projectId": "{pid}"}}}}}}))
""")
        fake.chmod(0o700)
        return fake

    make_fake_api(root_a, proj_a, cid_a, [cid_a])
    make_fake_api(root_b, proj_b, cid_b_new, [cid_b_manual, cid_b_new])

    def spawn_sidecar(root: Path, pid: str, sid: str):
        env = dict(
            os.environ,
            HOME=str(env_home),
            ANTIGRAVITY_EXECUTABLE_DATA_DIR=str(root),
            ANTIGRAVITY_PROJECT_ID=pid,
            PATH=str(root) + os.pathsep + os.environ["PATH"],
            PYTHONPATH=str(Path(app.__file__).resolve().parents[1]),
        )
        return subprocess.Popen(
            [sys.executable, "-m", "harness_mux.cli", "agy-app", "serve", "--sidecar", sid],
            cwd=root,
            env=env,
        )

    proc_a = spawn_sidecar(root_a, proj_a, "hmux")
    proc_b = spawn_sidecar(root_b, proj_b, "hmux-dev")
    common = ["--state-dir", str(env_home / "state"), "--config-file", str(env_home / "hmux-cfg.json")]

    def call(*args, code=0):
        assert cli.main([*common, *args]) == code
        out = capsys.readouterr()
        raw = out.out if out.out.strip() else out.err
        return json.loads(raw)

    def eventually(check):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.1)
        pytest.fail("Condition timed out")

    try:
        eventually(lambda: len([s for s in app.doctor()["sidecars"] if s["running"]]) == 2)

        # 1) Lightweight notify to unmanaged manual conversation in dev (auto-detected without --project!)
        notified = call(
            "agy-app", "notify",
            "--conversation", cid_b_manual,
            "--title", "Heads up",
            "--message", "CI finished",
            "--request-id", "notify-dev-1",
        )
        assert notified["status"] == "delivered"
        assert notified["deliveryState"] == "delivered"
        assert notified["project"] == proj_b
        # Idempotent replay does not re-send
        assert call(
            "agy-app", "notify",
            "--conversation", cid_b_manual,
            "--title", "Heads up",
            "--message", "CI finished",
            "--request-id", "notify-dev-1",
        ) == notified
        # Different payload with same requestId fails
        call(
            "agy-app", "notify",
            "--conversation", cid_b_manual,
            "--message", "changed body",
            "--request-id", "notify-dev-1",
            code=3,
        )
        # Verify agentapi was invoked WITHOUT --as-user
        b_calls = [json.loads(line) for line in (root_b / "calls").read_text().splitlines()]
        send_calls = [c for c in b_calls if c[0] == "send-message"]
        assert send_calls == [["send-message", "--title=Heads up", "--", cid_b_manual, "CI finished"]]

        # 2) Adopt existing manual dev conversation preserving prior history
        write_transcript(
            cid_b_manual,
            [
                {"type": "USER_INPUT", "content": "<USER_REQUEST>\nOld prompt 1\n</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "flash", "content": "Old answer 1"},
                {"type": "USER_INPUT", "content": "<USER_REQUEST>\nOld prompt 2\n</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "flash", "content": "Old answer 2"},
            ],
        )
        adopted = call(
            "agy-app", "adopt",
            "--project", "dev",
            "--conversation", cid_b_manual,
            "--title", "Manual Dev Chat",
            "--request-id", "adopt-dev-1",
        )
        assert adopted["status"] == "adopted"
        assert adopted["inputCount"] == 2
        assert adopted["sessionId"]
        adopted_sid = "agy:" + adopted["sessionId"]

        # Re-adopt reuses the exact same overlay sessionId
        adopted_again = call(
            "agy-app", "adopt",
            "--project", "dev",
            "--conversation", cid_b_manual,
            "--request-id", "adopt-dev-1",
        )
        assert adopted_again["sessionId"] == adopted["sessionId"]

        # Follow-up send on adopted session uses --as-user and preserves all 2 prior input hashes!
        follow = call("send", "--session", adopted_sid, "--message", "Turn 3 after adopt", "--request-id", "dev-turn-3")
        assert follow["backend"] == "app"
        eventually(lambda: app._session(root_b, cid_b_manual, proj_b)["requestId"] == "dev-turn-3")
        rec_b = app._session(root_b, cid_b_manual, proj_b)
        assert len(rec_b["inputs"]) == 3

        # Append turn 3 reply and fire single global observe-stop -> routes automatically to root_b!
        with app._transcript(cid_b_manual).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "Turn 3 after adopt"}) + "\n")
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "model": "pro", "content": "Answer 3"}) + "\n")
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({
                "hookEventName": "Stop",
                "fullyIdle": True,
                "conversationId": cid_b_manual,
                "lastUserInput": "Turn 3 after adopt",
                "transcriptPath": str(app._transcript(cid_b_manual)),
                "terminationReason": "NO_TOOL_CALL",
            })),
        )
        assert call("agy-app", "observe-stop") == {"decision": "allow"}
        eventually(lambda: call("status", "--session", adopted_sid)["status"] == "completed")
        assert call("read", "--session", adopted_sid, "--last")["events"][-1]["text"] == "Answer 3"

        # 3) Create new session in default project (hmux) vs explicit --app-project dev
        c_hmux = call("create", "--harness", "agy", "--backend", "app", "--message", "Hi hmux", "--request-id", "c-a-1")
        eventually(lambda: (root_a / (cid_a + ".json")).exists())
        c_dev = call("create", "--harness", "agy", "--backend", "app", "--app-project", "dev",
                     "--message", "Hi dev", "--request-id", "c-b-1")
        eventually(lambda: (root_b / (cid_b_new + ".json")).exists())
        assert c_hmux["sessionId"] != c_dev["sessionId"]

        # 4) Default project via config set --agy-app-project dev
        cfg_saved = call("config", "set", "--agy-backend", "app", "--agy-app-project", "dev")
        assert cfg_saved["drivers"]["agy"]["appProject"] == "dev"
    finally:
        for proc in (proc_a, proc_b):
            proc.terminate()
            proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# 2. Full-text transcript recovery (<truncated N bytes>)
# ---------------------------------------------------------------------------


def test_full_text_recovery_from_transcript_full_and_fallback_warning(env_home, monkeypatch):
    root = app._data("hmux")
    cid = str(uuid.uuid4())
    monkeypatch.setattr(app, "_api", lambda *a: {"conversationId": cid, "status": "IDLE"})
    app._dispatch(root, "example", {"action": "create", "conversationId": None, "project": "example",
                                    "message": "Audit engine", "requestId": "req-trunc-1", "model": "pro"})

    prefix = "HEAD " + ("A" * 200)
    middle = "MIDDLE_CONTENT_" * 500  # ~7500 bytes
    suffix = ("Z" * 200) + " TAIL"
    full_reply = f"{prefix}\n{middle}\n{suffix}"
    compact_reply = f"{prefix}\n<truncated 7461 bytes>\n{suffix}"

    compact_rows = [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\nAudit engine\n</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon-high",
         "content": compact_reply, "truncated_fields": ["content"]},
    ]
    full_rows = [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\nAudit engine\n</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon-high",
         "content": full_reply},
    ]
    log = write_transcript(cid, compact_rows, full_rows=full_rows)
    app._stop(root, {
        "hookEventName": "Stop",
        "fullyIdle": True,
        "conversationId": cid,
        "lastUserInput": "Audit engine",
        "transcriptPath": str(log),
        "terminationReason": "NO_TOOL_CALL",
    })

    record = app._session(root, cid, "example")
    obs = app._observe(root, cid, record)
    assert obs["status"] == "completed"
    assert obs["reply"] == full_reply
    assert "<truncated" not in obs["reply"]
    assert "truncated" not in obs

    # Remove transcript_full.jsonl -> must explicitly signal truncation instead of silent partial text!
    log.with_name("transcript_full.jsonl").unlink()
    obs_missing = app._observe(root, cid, record)
    assert obs_missing["status"] == "completed"
    assert obs_missing["reply"] == compact_reply
    assert obs_missing["truncated"] is True
    assert "truncated" in obs_missing["completionWarning"]
    assert obs_missing["fullTranscriptPath"].endswith("transcript_full.jsonl")


# ---------------------------------------------------------------------------
# 3. Non-Codex wait/read by --turn, --request-id, and --from-now
# ---------------------------------------------------------------------------


def _seed_two_turn_session(state_dir: Path) -> tuple[SessionOverlayStore, str]:
    store = SessionOverlayStore(state_dir)
    sess = store.create_session(
        "agy",
        session_id="agysess001",
        native_session_id=str(uuid.uuid4()),
        title="Two Turn Fixture",
        extra={"backend": "app", "appProject": "example", "status": "completed", "turnCount": 2,
               "lastTurnId": "turn-0002", "activeTurnId": None},
    )
    store.append_event("agy", "agysess001", {"kind": "turn_started", "turnId": "turn-0001"})
    store.append_event("agy", "agysess001", {"kind": "turn_completed", "turnId": "turn-0001", "status": "completed", "text": "Reply One"})
    store.append_event("agy", "agysess001", {"kind": "turn_started", "turnId": "turn-0002"})
    store.append_event("agy", "agysess001", {"kind": "turn_completed", "turnId": "turn-0002", "status": "completed", "text": "Reply Two"})
    store.begin_receipt("req-turn-1", harness="agy", op="send", session_id="agysess001",
                        reservation_id="res-1", fingerprint_payload={"msg": "1"}, extra={"preSeq": 0})
    store.update_receipt("req-turn-1", state="finished", session_id="agysess001", reservation_id="res-1",
                         result={"harness": "agy", "sessionId": "agysess001", "turnId": "turn-0001", "status": "completed", "accepted": True})
    store.begin_receipt("req-turn-2", harness="agy", op="send", session_id="agysess001",
                        reservation_id="res-2", fingerprint_payload={"msg": "2"}, extra={"preSeq": 2})
    store.update_receipt("req-turn-2", state="finished", session_id="agysess001", reservation_id="res-2",
                         result={"harness": "agy", "sessionId": "agysess001", "turnId": "turn-0002", "status": "completed", "accepted": True})
    return store, sess["sessionId"]


def test_wait_and_read_by_turn_request_id_and_from_now(env_home, capsys):
    state_dir = env_home / "state"
    _seed_two_turn_session(state_dir)
    common = ["--state-dir", str(state_dir), "--bus-dir", str(state_dir)]

    # 1) wait --session --turn works for AGY and returns exact turn-0001 without moving any cursor
    assert cli.main([*common, "wait", "--session", "agy:agysess001", "--turn", "turn-0001", "--timeout", "1"]) == 0
    w1 = json.loads(capsys.readouterr().out)
    assert w1["turnId"] == "turn-0001" and w1["status"] == "completed"
    assert w1["lastAssistantPreview"] == "Reply One"

    # 2) wait --request-id works EVEN WITHOUT --session!
    assert cli.main([*common, "wait", "--request-id", "req-turn-2", "--timeout", "1"]) == 0
    w2 = json.loads(capsys.readouterr().out)
    assert w2["turnId"] == "turn-0002" and w2["requestId"] == "req-turn-2"
    assert w2["lastAssistantPreview"] == "Reply Two"

    # 3) wait --from-now skips already-completed turns and times out (exit 5)
    assert cli.main([*common, "wait", "--session", "agy:agysess001", "--from-now", "--timeout", "0.2"]) == 5
    w_now = json.loads(capsys.readouterr().out)
    assert w_now["status"] == "timeout" and w_now["events"] == []

    # 4) read --turn and read --request-id (without --session) return exact turn events only
    assert cli.main([*common, "read", "--session", "agy:agysess001", "--turn", "turn-0001"]) == 0
    r1 = json.loads(capsys.readouterr().out)
    assert r1["turnId"] == "turn-0001"
    assert [e["turnId"] for e in r1["events"]] == ["turn-0001", "turn-0001"]
    assert r1["events"][-1]["text"] == "Reply One"

    assert cli.main([*common, "read", "--request-id", "req-turn-2"]) == 0
    r2 = json.loads(capsys.readouterr().out)
    assert r2["turnId"] == "turn-0002" and r2["requestId"] == "req-turn-2"
    assert r2["events"][-1]["text"] == "Reply Two"

    # 5) Mismatched --turn and --request-id fails with exit 2
    assert cli.main([*common, "wait", "--session", "agy:agysess001", "--turn", "turn-0001", "--request-id", "req-turn-2"]) == 2
    assert "does not match" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 4. Dead-runner reconciliation and 4-state `hmux recover`
# ---------------------------------------------------------------------------


def test_dead_runner_reconciles_app_completed_and_delivered_states(env_home, capsys, monkeypatch):
    root = app._data("hmux")
    state_dir = env_home / "state"
    store = SessionOverlayStore(state_dir)
    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {"sidecars": {"hmux": {"enabled": True, "projectId": "example", "schemaVersion": 1}}},
    )

    # Case A: Runner died AFTER App finished -> must reconcile to completed (NOT failed!)
    cid_done = str(uuid.uuid4())
    monkeypatch.setattr(app, "_api", lambda *a: {"conversationId": cid_done, "status": "IDLE"})
    app._dispatch(root, "example", {"action": "create", "conversationId": None, "project": "example",
                                    "message": "Finish well", "requestId": "req-dead-done", "model": "pro"})
    log_done = write_transcript(cid_done, [
        {"type": "USER_INPUT", "content": "Finish well"},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "pro", "content": "Recovered full reply"},
    ])
    app._stop(root, {
        "hookEventName": "Stop", "fullyIdle": True, "conversationId": cid_done,
        "lastUserInput": "Finish well", "transcriptPath": str(log_done), "terminationReason": "NO_TOOL_CALL",
    })
    store.create_session(
        "agy", session_id="dead0001", native_session_id=cid_done, title="Runner Died After Done",
        extra={"backend": "app", "appProject": "example", "appRequest": "req-dead-done",
               "status": "running", "activeTurnId": "turn-dead-1", "lastTurnId": "turn-dead-1",
               "activeRequestId": "req-dead-done", "runnerPid": 999999, "runnerPidCreated": 1.0},
    )
    store.begin_receipt("req-dead-done", harness="agy", op="create", session_id="dead0001",
                        reservation_id="res-d1", fingerprint_payload={"m": "done"})
    store.update_receipt("req-dead-done", state="running", session_id="dead0001", reservation_id="res-d1",
                         result={"harness": "agy", "sessionId": "dead0001", "turnId": "turn-dead-1", "accepted": True, "status": "running"})

    inspected = inspect_session_liveness(store, "agy", "dead0001")
    assert inspected["status"] == "completed"
    reconciled = reconcile_session_liveness(store, "agy", "dead0001")
    assert reconciled["status"] == "completed"
    assert reconciled["lastAssistantPreview"] == "Recovered full reply"

    assert cli.main(["--state-dir", str(state_dir), "recover", "--request-id", "req-dead-done"]) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["deliveryState"] == "completed" and rec_out["reply"] == "Recovered full reply"

    # Case B: Runner died WHILE App is still running (no Stop yet) -> delivery_unknown with deliveryState='delivered' (NOT failed!)
    cid_pend = str(uuid.uuid4())
    monkeypatch.setattr(app, "_api", lambda *a: {"conversationId": cid_pend, "status": "IDLE"})
    app._dispatch(root, "example", {"action": "create", "conversationId": None, "project": "example",
                                    "message": "Still working", "requestId": "req-dead-pend", "model": "pro"})
    store.create_session(
        "agy", session_id="dead0002", native_session_id=cid_pend, title="Runner Died While Running",
        extra={"backend": "app", "appProject": "example", "appRequest": "req-dead-pend",
               "status": "running", "activeTurnId": "turn-dead-2", "lastTurnId": "turn-dead-2",
               "activeRequestId": "req-dead-pend", "runnerPid": 999999, "runnerPidCreated": 1.0},
    )
    store.begin_receipt("req-dead-pend", harness="agy", op="create", session_id="dead0002",
                        reservation_id="res-d2", fingerprint_payload={"m": "pend"})
    store.update_receipt("req-dead-pend", state="running", session_id="dead0002", reservation_id="res-d2",
                         result={"harness": "agy", "sessionId": "dead0002", "turnId": "turn-dead-2", "accepted": True, "status": "running"})

    reconciled_p = reconcile_session_liveness(store, "agy", "dead0002")
    assert reconciled_p["status"] == "delivery_unknown"
    assert cli.main(["--state-dir", str(state_dir), "recover", "--request-id", "req-dead-pend"]) == 0
    rec_p = json.loads(capsys.readouterr().out)
    assert rec_p["deliveryState"] == "delivered" and rec_p["status"] == "pending"


# ---------------------------------------------------------------------------
# 5. Delta-only progress & blocker digest (`hmux digest`)
# ---------------------------------------------------------------------------


def test_digest_only_reports_changes_blockers_and_blocking_mail(env_home, capsys):
    import asyncio
    from harness_mux.drivers.runner import _pid_create_time

    state_dir = env_home / "state"
    store = SessionOverlayStore(state_dir)
    my_pid = os.getpid()
    store.create_session("agy", session_id="s1", title="Worker 1", extra={
        "status": "running", "activeTurnId": "t1", "runnerPid": my_pid, "runnerPidCreated": _pid_create_time(my_pid),
    })
    store.create_session("agy", session_id="s2", title="Worker 2", extra={"status": "completed", "lastTurnId": "t2"})
    common = ["--state-dir", str(state_dir), "--bus-dir", str(state_dir)]

    # 1) First digest initializes baseline and reports both sessions
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "agy"]) == 0
    d1 = json.loads(capsys.readouterr().out)
    assert d1["baselineInitialized"] is False and d1["advanced"] is True
    assert len(d1["changed"]) == 2 and d1["unchangedCount"] == 0

    # 2) Second digest with no changes stays completely quiet!
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "agy"]) == 0
    d2 = json.loads(capsys.readouterr().out)
    assert d2["baselineInitialized"] is True and d2["hasUpdates"] is False
    assert d2["changed"] == [] and d2["blockers"] == [] and d2["unchangedCount"] == 2

    # 3) One session transitions to waitingForInput + send one normal and one blocking mail
    store.update_session("agy", "s1", {"status": "waitingForInput", "activeTurnId": None, "lastTurnId": "t1",
                                       "lastError": "Need approval"})
    mail = MailStore(state_dir)
    asyncio.run(mail.send(scope="proj", sender="peer", to=["coord"], allow_new=True, priority="normal",
                          subject="FYI", body="normal note", request_id="m-norm"))
    asyncio.run(mail.send(scope="proj", sender="peer", to=["coord"], allow_new=False, priority="blocking",
                          subject="Blocked on schema", body="need ruling", request_id="m-blk"))

    # --no-advance inspects without updating baseline
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "agy",
                     "--scope", "proj", "--as", "coord", "--no-advance"]) == 0
    d3 = json.loads(capsys.readouterr().out)
    assert d3["advanced"] is False and d3["hasUpdates"] is True
    assert len(d3["changed"]) == 1 and d3["changed"][0]["sessionId"] == "s1"
    assert d3["changed"][0]["from"] == "running" and d3["changed"][0]["to"] == "waitingForInput"
    assert len(d3["blockers"]) == 1 and d3["blockers"][0]["attention"] == "needs_input"
    assert len(d3["unreadMail"]) == 1 and d3["unreadMail"][0]["subject"] == "Blocked on schema"
    assert d3["unchangedCount"] == 1

    # Text format works cleanly and advances baseline
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "agy",
                     "--scope", "proj", "--as", "coord", "--format", "text"]) == 0
    txt = capsys.readouterr().out
    assert "Blockers:" in txt and "Blocked on schema" in txt and "Worker 1" in txt


def test_audit_regressions_detach_digest_cursor_stale_trunc_and_cli_guards(env_home, capsys, monkeypatch):
    import asyncio
    from harness_mux.inbox import CursorStore

    # 1) Third-party hmux-* sidecar must not be listed or detached by hmux
    other_pid = str(uuid.uuid4())
    write_project(env_home, other_pid, "metrics")
    app.atomic_json(
        env_home / ".gemini/config/sidecars/hmux-metrics/sidecar.json",
        {"command": "/usr/bin/python3", "args": ["metrics_daemon.py"]},
    )
    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {"sidecars": {"hmux-metrics": {"enabled": True, "projectId": other_pid, "schemaVersion": 1}}},
    )
    assert all(sc["sidecarId"] != "hmux-metrics" for sc in app.list_hmux_sidecars())
    assert cli.main(["agy-app", "detach", "--sidecar", "hmux-metrics", "--apply"]) == 2
    assert (env_home / ".gemini/config/sidecars/hmux-metrics/sidecar.json").is_file()

    # 2) digest preserves existing wait cursors and other-harness digest baselines
    state_dir = env_home / "state"
    store = SessionOverlayStore(state_dir)
    store.create_session("agy", session_id="a1", title="Agy1", extra={"status": "completed", "lastTurnId": "t1"})
    store.create_session("claude", session_id="c1", title="Claude1", extra={"status": "completed", "lastTurnId": "t1"})
    cursors = CursorStore(state_dir, state_dir)
    asyncio.run(cursors.ack_inbox("coord", "ch1", 42))
    common = ["--state-dir", str(state_dir), "--bus-dir", str(state_dir)]
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "all"]) == 0
    capsys.readouterr()
    assert cli.main([*common, "digest", "--consumer", "coord", "--harness", "agy"]) == 0
    capsys.readouterr()
    loaded = cursors.load("coord")
    assert loaded["inboxes"]["ch1"]["lastSeq"] == 42
    assert "claude:c1" in loaded["digest"]["sessions"]

    # 3) Dead-runner reconciliation clears stale lastTruncated / lastCompletionWarning
    root = app._data("hmux")
    cid = str(uuid.uuid4())
    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {"sidecars": {"hmux": {"enabled": True, "projectId": "example", "schemaVersion": 1}}},
    )
    monkeypatch.setattr(app, "_api", lambda *a: {"conversationId": cid, "status": "IDLE"})
    app._dispatch(root, "example", {"action": "create", "conversationId": None, "project": "example",
                                    "message": "Clean", "requestId": "req-clean-1", "model": "pro"})
    log = write_transcript(cid, [
        {"type": "USER_INPUT", "content": "Clean"},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "pro", "content": "Short clean reply"},
    ])
    app._stop(root, {
        "hookEventName": "Stop", "fullyIdle": True, "conversationId": cid,
        "lastUserInput": "Clean", "transcriptPath": str(log), "terminationReason": "NO_TOOL_CALL",
    })
    store.create_session(
        "agy", session_id="stale001", native_session_id=cid,
        extra={"backend": "app", "appProject": "example", "appRequest": "req-clean-1",
               "status": "running", "activeTurnId": "t-clean", "lastTurnId": "t-clean",
               "activeRequestId": "req-clean-1", "runnerPid": 999999, "runnerPidCreated": 1.0,
               "lastTruncated": True, "lastCompletionWarning": "old truncation"},
    )
    rec = reconcile_session_liveness(store, "agy", "stale001")
    assert rec["status"] == "completed"
    assert rec["lastTruncated"] is False
    assert rec["lastCompletionWarning"] is None

    # 4) Codex & cross-harness CLI guards reject unsupported flags cleanly (exit 2)
    assert cli.main([*common, "read", "--thread", "thr1", "--turn", "t1"]) == 2
    capsys.readouterr()
    assert cli.main([*common, "read", "--thread", "thr1", "--request-id", "req1"]) == 2
    capsys.readouterr()
    assert cli.main([*common, "wait", "--thread", "thr1", "--request-id", "req1"]) == 2
    capsys.readouterr()
    assert cli.main([*common, "wait", "--thread", "thr1", "--from-now"]) == 2
    capsys.readouterr()
    store.begin_receipt("req-agy-only", harness="agy", op="send", session_id="a1",
                        reservation_id="r-a", fingerprint_payload={"m": "x"})
    store.update_receipt("req-agy-only", state="finished", session_id="a1", reservation_id="r-a",
                         result={"harness": "agy", "sessionId": "a1", "turnId": "t1", "status": "completed", "accepted": True})
    assert cli.main([*common, "read", "--harness", "claude", "--session", "c1", "--request-id", "req-agy-only"]) == 2
    assert "belongs to harness 'agy'" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 6. Cross-node RPC forwarding & capability negotiation
# ---------------------------------------------------------------------------


def test_cross_node_rpc_new_capabilities_end_to_end(env_home, monkeypatch, capsys):
    from harness_mux import rpc

    caps = rpc.ping_capabilities()
    for cap in ("agyAppProject", "agyAppNotify", "driverReadTurn", "driverWaitTurn", "requestRecover", "sessionDigest"):
        assert caps[cap] is True
    assert "driver.wait_turn" in rpc.DRIVER_RPC_OPS

    local_state = env_home / "local-state"
    remote_state = env_home / "remote-state"
    _seed_two_turn_session(remote_state)

    cfg_path = env_home / "nodes-config.json"
    app.atomic_json(
        cfg_path,
        {
            "nodeId": "mac-client",
            "stateDir": str(local_state),
            "busDir": str(local_state),
            "nodes": {
                "peer": {"target": "peer-host", "bus": "remote-bus"},
            },
        },
    )

    remote_cfg_path = env_home / "remote-config.json"
    app.atomic_json(
        remote_cfg_path,
        {
            "nodeId": "peer",
            "stateDir": str(remote_state),
            "busDir": str(remote_state),
        },
    )

    async def fake_call(self, op, args, *, request_id=None, sender=None, origin_node=None,
                        external=False, mutating=False, timeout=60.0):
        env = {
            "protoVersion": rpc.PROTO_VERSION,
            "op": op,
            "args": args,
            "requestId": request_id,
            "sender": sender,
            "originNode": origin_node,
            "external": external,
        }
        return await rpc.dispatch_rpc_request(
            env,
            defaults={
                "stateDir": str(remote_state),
                "busDir": str(remote_state),
                "configFile": str(remote_cfg_path),
            },
        )

    async def fake_call_wait(self, args, *, op="wait", sender=None, origin_node=None,
                             external=False, cancel_event=None, timeout=3600.0):
        env = {
            "protoVersion": rpc.PROTO_VERSION,
            "op": op,
            "args": args,
            "sender": sender,
            "originNode": origin_node,
            "external": external,
        }
        return await rpc.dispatch_rpc_request(
            env,
            cancel_event=cancel_event,
            defaults={
                "stateDir": str(remote_state),
                "busDir": str(remote_state),
                "configFile": str(remote_cfg_path),
            },
        )

    monkeypatch.setattr(rpc.SshTransport, "call", fake_call)
    monkeypatch.setattr(rpc.SshTransport, "call_wait", fake_call_wait)

    common = ["--config-file", str(cfg_path), "--state-dir", str(local_state), "--bus-dir", str(local_state)]

    # 1) Remote create --harness agy --backend app --app-project dev
    captured_create: dict = {}
    from harness_mux.drivers.agy import AgyDriver

    async def fake_agy_create(self, **kwargs):
        captured_create.update(kwargs)
        return {"harness": "agy", "backend": "app", "sessionId": "rem001", "status": "running", "accepted": True}

    monkeypatch.setattr(AgyDriver, "create", fake_agy_create)
    assert cli.main([
        *common, "--node", "peer", "create", "--harness", "agy",
        "--backend", "app", "--app-project", "dev", "--message", "Hi remote", "--request-id", "req-rem-create",
    ]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["node"] == "peer" and created["sessionId"] == "rem001"
    assert captured_create["backend"] == "app" and captured_create["app_project"] == "dev"

    # 2) Remote read --turn and read --request-id (without --session!)
    assert cli.main([*common, "--node", "peer", "read", "--session", "agy:agysess001", "--turn", "turn-0001"]) == 0
    r1 = json.loads(capsys.readouterr().out)
    assert r1["turnId"] == "turn-0001" and r1["node"] == "peer"
    assert any(e.get("text") == "Reply One" for e in r1["events"])

    assert cli.main([*common, "--node", "peer", "read", "--request-id", "req-turn-2"]) == 0
    r2 = json.loads(capsys.readouterr().out)
    assert r2["turnId"] == "turn-0002" and r2["requestId"] == "req-turn-2" and r2["node"] == "peer"

    # 3) Remote wait --request-id, wait --session peer:agy:id --turn, and wait --from-now
    assert cli.main([*common, "--node", "peer", "wait", "--request-id", "req-turn-1", "--timeout", "1"]) == 0
    w1 = json.loads(capsys.readouterr().out)
    assert w1["turnId"] == "turn-0001" and w1["requestId"] == "req-turn-1" and w1["node"] == "peer"

    assert cli.main([*common, "wait", "--session", "peer:agy:agysess001", "--turn", "turn-0002", "--timeout", "1"]) == 0
    w2 = json.loads(capsys.readouterr().out)
    assert w2["turnId"] == "turn-0002" and w2["node"] == "peer"

    assert cli.main([*common, "--node", "peer", "wait", "--session", "agy:agysess001", "--from-now", "--timeout", "0.2"]) == 5
    w_now = json.loads(capsys.readouterr().out)
    assert w_now["status"] == "timeout"

    # 4) Remote recover (both unconfirmed App receipt -> exit 7 AND confirmed CLI receipt -> exit 0)
    assert cli.main([*common, "--node", "peer", "recover", "--request-id", "req-turn-1"]) == 7
    rec_unc = json.loads(capsys.readouterr().out)
    assert rec_unc["deliveryState"] == "accepted" and rec_unc["node"] == "peer"

    remote_store = SessionOverlayStore(remote_state)
    remote_store.create_session("claude", session_id="clsess01", title="Remote CLI", extra={"status": "completed", "lastTurnId": "turn-c1"})
    remote_store.append_event("claude", "clsess01", {"kind": "turn_completed", "turnId": "turn-c1", "status": "completed", "text": "CLI done"})
    remote_store.begin_receipt("req-cli-done", harness="claude", op="send", session_id="clsess01", reservation_id="rc1", fingerprint_payload={"m": "ok"})
    remote_store.update_receipt("req-cli-done", state="finished", session_id="clsess01", reservation_id="rc1",
                                result={"harness": "claude", "sessionId": "clsess01", "turnId": "turn-c1", "status": "completed"})
    assert cli.main([*common, "--node", "peer", "recover", "--request-id", "req-cli-done"]) == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["deliveryState"] == "completed" and rec["node"] == "peer" and rec["reply"] == "CLI done"

    # 5) Remote digest (baseline advance + no-delta second call)
    assert cli.main([*common, "--node", "peer", "digest", "--consumer", "mac-watcher", "--harness", "agy"]) == 0
    d1 = json.loads(capsys.readouterr().out)
    assert d1["node"] == "peer" and d1["hasUpdates"] is True and d1["advanced"] is True

    assert cli.main([*common, "--node", "peer", "digest", "--consumer", "mac-watcher", "--harness", "agy"]) == 0
    d2 = json.loads(capsys.readouterr().out)
    assert d2["node"] == "peer" and d2["hasUpdates"] is False and d2["changed"] == []

    # 6) Remote agy-app notify (with external attribution) & host-only guard on attach
    cid = str(uuid.uuid4())
    captured_notify: dict = {}

    def fake_notify(**kwargs):
        captured_notify.update(kwargs)
        return {"status": "delivered", "deliveryState": "delivered", "conversationId": cid, "project": "dev", "requestId": kwargs["request_id"]}

    monkeypatch.setattr(app, "notify_conversation", fake_notify)
    assert cli.main([
        *common, "--node", "peer", "--external", "--as", "MacAgent",
        "agy-app", "notify", "--conversation", cid, "--message", "Wake up", "--request-id", "req-rn-1",
    ]) == 0
    n_res = json.loads(capsys.readouterr().out)
    assert n_res["status"] == "delivered" and n_res["node"] == "peer"
    assert captured_notify["conversation"] == cid and captured_notify["request_id"] == "req-rn-1"

    assert cli.main([*common, "--node", "peer", "agy-app", "attach", "--project", "dev"]) == 2
    assert "only 'agy-app notify' supports remote --node" in capsys.readouterr().err


def test_cross_node_capability_negotiation_rejects_old_peer(env_home, monkeypatch, capsys):
    from harness_mux import rpc

    local_state = env_home / "local-state-old"
    cfg_path = env_home / "old-peer-config.json"
    app.atomic_json(
        cfg_path,
        {
            "nodeId": "mac-client",
            "stateDir": str(local_state),
            "busDir": str(local_state),
            "nodes": {"oldpeer": {"target": "old-host"}},
        },
    )

    seen_ops: list[str] = []

    async def fake_old_call(self, op, args, **kwargs):
        seen_ops.append(op)
        if op == "ping":
            return {"ok": True, "node": "oldpeer", "version": "1.0.0", "capabilities": {}}
        raise AssertionError(f"Should not send unsupported op {op} to old peer")

    monkeypatch.setattr(rpc.SshTransport, "call", fake_old_call)
    common = ["--config-file", str(cfg_path), "--state-dir", str(local_state), "--bus-dir", str(local_state)]
    cid = str(uuid.uuid4())

    for argv, expected_cap in [
        (["--node", "oldpeer", "create", "--harness", "agy", "--app-project", "dev", "--message", "hi", "--request-id", "r1"], "agyAppProject"),
        (["--node", "oldpeer", "read", "--session", "agy:s1", "--turn", "t1"], "driverReadTurn"),
        (["--node", "oldpeer", "read", "--request-id", "r1"], "driverReadTurn"),
        (["--node", "oldpeer", "wait", "--request-id", "r1"], "driverWaitTurn"),
        (["wait", "--session", "oldpeer:agy:s1", "--turn", "t1"], "driverWaitTurn"),
        (["wait", "--session", "oldpeer:agy:s1", "--from-now", "--timeout", "1"], "driverWaitTurn"),
        (["--node", "oldpeer", "recover", "--request-id", "r1"], "requestRecover"),
        (["--node", "oldpeer", "digest", "--consumer", "c1"], "sessionDigest"),
        (["--node", "oldpeer", "agy-app", "notify", "--conversation", cid, "--message", "hi", "--request-id", "r1"], "agyAppNotify"),
    ]:
        assert cli.main([*common, *argv]) == 2
        err = capsys.readouterr().err
        assert expected_cap in err
    assert all(op == "ping" for op in seen_ops)


def test_adopt_overlay_rejects_cli_ephemeral_busy_wrong_project_and_duplicates(env_home, monkeypatch):
    import concurrent.futures
    from types import SimpleNamespace
    from harness_mux.config import ConfigUsageError

    state_dir = env_home / "adopt-guard-state"
    store = SessionOverlayStore(state_dir)
    proj_id = "4445393d-6cd7-4e36-91de-0edbdb4b3956"
    write_project(env_home, proj_id, "dev")
    app.atomic_json(
        env_home / ".gemini/config/config.json",
        {"sidecars": {"hmux-dev": {"enabled": True, "projectId": proj_id, "schemaVersion": 1}}},
    )
    app.atomic_json(
        env_home / ".gemini/config/sidecars/hmux-dev/sidecar.json",
        {"command": "python", "args": ["-m", "harness_mux", "agy-app", "serve", "--sidecar", "hmux-dev"]},
    )
    args = SimpleNamespace(home=None, state_dir=str(state_dir), bus_dir=str(state_dir), config_file=None, title=None, tags=None, model=None)

    # 1) Reject CLI overlay collision BEFORE contacting sidecar (_exchange must not be called!)
    cid_cli = str(uuid.uuid4())
    store.create_session("agy", session_id="cli01", native_session_id=cid_cli, extra={"backend": "cli", "status": "completed"})
    exchanged = []
    monkeypatch.setattr(app, "_exchange", lambda root, req: exchanged.append(req) or {"status": "adopted"})
    run_args = SimpleNamespace(
        app_action="adopt", conversation=cid_cli, project="dev", request_id="adopt-cli-1",
        home=None, state_dir=str(state_dir), bus_dir=str(state_dir), config_file=None, title=None, tags=None, model=None,
    )
    with pytest.raises(ConfigUsageError, match="not a persistent App session"):
        app.run(run_args, None)
    assert exchanged == []

    # 2) Reject wrong project overlay collision
    cid_proj = str(uuid.uuid4())
    store.create_session("agy", session_id="otherproj01", native_session_id=cid_proj,
                         extra={"backend": "app", "appProject": "other-proj", "status": "completed"})
    with pytest.raises(ConfigUsageError, match="different App project"):
        app._ensure_adopted_overlay(args, {"conversationId": cid_proj, "project": proj_id, "requestId": "adopt-2"})

    # 3) Reject duplicate overlays referencing same conversation
    cid_dup = str(uuid.uuid4())
    store.create_session("agy", session_id="dup01", native_session_id=cid_dup, extra={"backend": "app", "appProject": proj_id, "status": "completed"})
    store.create_session("agy", session_id="dup02", native_session_id=cid_dup, extra={"backend": "app", "appProject": proj_id, "status": "completed"})
    with pytest.raises(ConfigUsageError, match="Multiple hmux overlays"):
        app._ensure_adopted_overlay(args, {"conversationId": cid_dup, "project": proj_id, "requestId": "adopt-3"})

    # 4) Concurrent adopts for the same native conversation serialize cleanly and share one overlay
    cid_conc = str(uuid.uuid4())
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(app._ensure_adopted_overlay, args, {"conversationId": cid_conc, "project": proj_id, "requestId": "adopt-c1"})
        f2 = pool.submit(app._ensure_adopted_overlay, args, {"conversationId": cid_conc, "project": proj_id, "requestId": "adopt-c2"})
        r1, r2 = f1.result(), f2.result()
    assert r1["sessionId"] == r2["sessionId"]
    assert sorted([r1["overlayReused"], r2["overlayReused"]]) == [False, True]
    assert len([s for s in store.list_sessions("agy") if s.get("nativeSessionId") == cid_conc]) == 1





def _long_request():
    middle = "三段\n" * 800
    prefix, suffix = "<USER_REQUEST>\nstart", "end\n</USER_REQUEST>"
    step = {"type": "USER_INPUT", "step_index": 0, "status": "DONE"}
    full = {**step, "content": prefix + middle + suffix}
    marker = f"\n<truncated {len(middle.encode())} bytes>\n"
    compact = {**step, "truncated_fields": ["content"], "content": prefix + marker + suffix}
    return "start" + middle + "end", compact, full


def test_long_input_stop_read_and_next_turn(env_home, monkeypatch):
    root, cid = app._data("hmux"), str(uuid.uuid4())
    monkeypatch.setattr(app, "_api", lambda *args: {"conversationId": cid, "status": "IDLE"})
    message, compact, full = _long_request()
    req = {"action": "create", "project": "example", "message": message, "requestId": "long"}
    app._dispatch(root, "example", req)
    record = app._session(root, cid, "example")
    answer = {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "pro", "content": "ok"}
    log = write_transcript(cid, [compact, answer], full_rows=[full, answer])
    event = {"hookEventName": "Stop", "fullyIdle": True, "conversationId": cid,
             "lastUserInput": message, "transcriptPath": str(log), "terminationReason": "NO_TOOL_CALL"}
    app._stop(root, {**event, "lastUserInput": "unrelated"})
    assert app._observe(root, cid, record)["status"] == "pending"
    app._stop(root, event)
    obs = app._observe(root, cid, record)
    assert (obs["status"], obs["observedModel"], obs["reply"]) == ("completed", "pro", "ok")
    app._dispatch(root, "example", {**req, "action": "send", "conversationId": cid,
                                    "requestId": "short", "message": "more", "after": "long"})
    record = app._session(root, cid, "example")
    tail = [answer, {"type": "USER_INPUT", "content": "more"}, {**answer, "content": "second"}]
    write_transcript(cid, [compact, *tail], full_rows=[full, *tail])
    assert app._extract_inputs(log.read_bytes(), cid)[0] == record["inputs"]
    app._stop(root, {**event, "lastUserInput": "more"})
    assert app._observe(root, cid, record)["reply"] == "second"
    # Same visible prefix, suffix and byte count, changed only in the omitted part.
    full["content"] = full["content"].replace("三", "四")
    write_transcript(cid, [compact, *tail], full_rows=[full, *tail])
    assert app._observe(root, cid, record)["status"] == "failed"


@pytest.mark.parametrize("bad", ["missing", "incomplete", "wrong_type", "wrong_index",
                                  "different_prefix", "different_size", "clipped", "wrong_conversation"])
def test_long_input_requires_matching_full_log(env_home, bad):
    root, cid = app._data("hmux"), str(uuid.uuid4())
    message, compact, full = _long_request()
    record = {"conversationId": cid, "project": "example", "requestId": "long",
              "inputs": [app._digest(message)]}
    if bad == "wrong_type":
        full["type"] = "PLANNER_RESPONSE"
    elif bad == "wrong_index":
        full["step_index"] = 1
    elif bad == "different_prefix":
        compact["content"] = compact["content"].replace("start", "other")
    elif bad == "different_size":
        compact["content"] = compact["content"].replace(" bytes>", "0 bytes>")
    elif bad == "clipped":
        full["truncated_fields"] = ["content"]
    elif bad == "wrong_conversation":
        record["conversationId"] = str(uuid.uuid4())
    app.atomic_json(root / (cid + ".json"), record)
    answer = {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"}
    log = write_transcript(cid, [compact, answer], full_rows=None if bad == "missing" else [full, answer])
    if bad == "incomplete":
        log.with_name("transcript_full.jsonl").write_bytes(b'{"content":')
    app._stop(root, {"hookEventName": "Stop", "fullyIdle": True, "conversationId": cid,
                     "lastUserInput": message, "transcriptPath": str(log), "terminationReason": "NO_TOOL_CALL"})
    assert not (root / (cid + ".stop")).exists()
    assert "reply" not in app._observe(root, cid, record)


def test_inline_marker_is_ordinary_user_text():
    text = "Explain the <truncated 123 bytes> marker."
    data = json.dumps({"type": "USER_INPUT", "content": text}).encode()
    assert app._extract_inputs(data)[0] == [app._digest(text)]
