"""Tests for v0.9.0 CLI ergonomics: -V, list --limit, HMUX_NODE, --session last/prefix, --ephemeral, --format, stdin piping."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import time

import pytest

from harness_mux import __version__, cli, config, rpc
from harness_mux.drivers import DriverRegistry


def _write_mock_claude_fast(path: Path) -> Path:
    path.write_text(
        """import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
resume_id = args[args.index("--resume") + 1] if "--resume" in args else None
sid = resume_id or "cl-erg-1"
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
reply = f"REPLY:{prompt}"
print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": reply}]}}), flush=True)
print(json.dumps({"type": "result", "session_id": sid, "is_error": False, "result": reply}), flush=True)
""",
        encoding="utf-8",
    )
    return path


def _setup_env(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    cfg_file = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    mock_bin = _write_mock_claude_fast(tmp_path / "mock_claude.py")
    cfg_file.write_text(
        json.dumps({"stateDir": str(state_dir), "busDir": str(bus_dir), "drivers": {"claude": {"binary": str(mock_bin)}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("HMUX_NODE", raising=False)
    monkeypatch.delenv("CPR_NODE", raising=False)
    return cfg_file, state_dir, bus_dir


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.parser().parse_args(["-V"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert f"harness-mux {__version__}" in captured.out

    with pytest.raises(SystemExit) as exc2:
        cli.parser().parse_args(["--version"])
    assert exc2.value.code == 0
    captured2 = capsys.readouterr()
    assert f"harness-mux {__version__}" in captured2.out


def test_list_limit_session_last_prefix_and_formats(tmp_path: Path, monkeypatch, capsys):
    _setup_env(tmp_path, monkeypatch)
    reg = DriverRegistry(tmp_path / "state", drivers_config={"claude": {"binary": str(tmp_path / "mock_claude.py")}})

    # Create 3 sessions with controlled IDs (two sharing prefix "aa11")
    s1 = reg.store.create_session("claude", session_id="aa110001", title="first")
    time.sleep(0.02)
    s2 = reg.store.create_session("claude", session_id="aa110002", title="second")
    time.sleep(0.02)
    s3 = reg.store.create_session("claude", session_id="bb220003", title="newest")
    reg.store.append_event("claude", "bb220003", {"kind": "assistant_message", "text": "Hello from newest"})
    reg.store.append_event("claude", "bb220003", {"kind": "turn_completed", "status": "completed", "text": "Hello from newest"})
    reg.store.update_session("claude", "bb220003", {"status": "completed", "lastAssistantPreview": "Hello from newest"})

    # 1. list --limit 2 (JSON default)
    rc = cli.main(["list", "--harness", "claude", "--limit", "2"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["sessions"]) == 2
    assert [s["sessionId"] for s in out["sessions"]] == ["bb220003", "aa110002"]

    # 2. list --format text
    rc = cli.main(["list", "--harness", "claude", "--limit", "2", "--format", "text"])
    assert rc == 0
    txt = capsys.readouterr().out
    assert "HARNESS" in txt and "bb220003" in txt and "newest" in txt

    # 3. --session last (without and with --harness)
    rc = cli.main(["status", "--session", "last", "--format", "text"])
    assert rc == 0
    st_txt = capsys.readouterr().out
    assert "bb220003" in st_txt and "completed" in st_txt

    rc = cli.main(["read", "--harness", "claude", "--session", "last", "--format", "quiet"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "Hello from newest"

    # 4. Unique short prefix resolution (`bb22`)
    rc = cli.main(["read", "--session", "bb22", "--format", "text"])
    assert rc == 0
    rtxt = capsys.readouterr().out
    assert "bb220003" in rtxt and "Hello from newest" in rtxt

    # 5. Ambiguous short prefix (`aa11`) -> exit 2 with candidates!
    rc = cli.main(["status", "--session", "aa11"])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert "aa110001" in err["error"] and "aa110002" in err["error"]

    # 6. Incremental read --cursor
    rc = cli.main(["read", "--session", "bb220003"])
    assert rc == 0
    first_read = json.loads(capsys.readouterr().out)
    cursor = first_read["nextCursor"]
    assert cursor
    reg.store.append_event("claude", "bb220003", {"kind": "assistant_delta", "text": "Delta after cursor"})
    rc = cli.main(["read", "--session", "bb220003", "--cursor", cursor])
    assert rc == 0
    inc_read = json.loads(capsys.readouterr().out)
    assert len(inc_read["events"]) == 1
    assert inc_read["events"][0]["text"] == "Delta after cursor"

    # 7. RPC driver.list --limit works identically
    rpc_res = asyncio.run(
        rpc.dispatch_rpc_request({
            "protoVersion": 1,
            "op": "driver.list",
            "args": {"harness": "claude", "limit": 1, "stateDir": str(tmp_path / "state"), "busDir": str(tmp_path / "bus")},
        })
    )
    assert len(rpc_res["sessions"]) == 1
    assert rpc_res["sessions"][0]["sessionId"] == "bb220003"


def test_stdin_piping_concatenation_ephemeral_and_quiet(tmp_path: Path, monkeypatch, capsys):
    _setup_env(tmp_path, monkeypatch)

    # 1. Stdin piping + --message concatenation + --ephemeral + --wait + --format quiet
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/foo.py b/foo.py\n+print('hi')\n"))
    rc = cli.main([
        "create",
        "--harness", "claude",
        "--ephemeral",
        "--wait",
        "--format", "quiet",
        "--message-file", "-",
        "--message", "Check edge cases",
    ])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out == "REPLY:diff --git a/foo.py b/foo.py\n+print('hi')\n\nCheck edge cases"

    # Overlay dir was purged automatically!
    claude_dir = tmp_path / "state" / "sessions" / "claude"
    remaining = [p for p in claude_dir.iterdir() if p.is_dir() and not p.name.startswith(".")] if claude_dir.exists() else []
    assert remaining == []

    # 2. --format quiet without --wait -> exit 2
    rc = cli.main(["create", "--harness", "claude", "--format", "quiet", "--message", "hi"])
    assert rc == 2
    capsys.readouterr()

    # 3. --ephemeral without message -> exit 2
    rc = cli.main(["create", "--harness", "claude", "--ephemeral"])
    assert rc == 2
    capsys.readouterr()

    # 4. --ephemeral on codex -> exit 2 (UnsupportedCapabilityError)
    rc = cli.main(["create", "--harness", "codex", "--ephemeral", "--message", "hi"])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["errorType"] == "UnsupportedCapabilityError"

    # 5. --agent on non-acp harness -> exit 2
    rc = cli.main(["create", "--harness", "claude", "--agent", "cursor", "--message", "hi"])
    assert rc == 2
    capsys.readouterr()

    # 6. mail send --body-file - with stdin piping
    monkeypatch.setattr("sys.stdin", io.StringIO("Piped mail body"))
    rc = cli.main([
        "--as", "alice",
        "mail", "send",
        "--to", "bob",
        "--new",
        "--subject", "stdin-mail",
        "--body-file", "-",
    ])
    assert rc == 0
    mail_res = json.loads(capsys.readouterr().out)
    mid = mail_res["message"]["id"]

    rc = cli.main(["mail", "read", "--id", mid])
    assert rc == 0
    read_mail = json.loads(capsys.readouterr().out)
    assert read_mail["message"]["body"] == "Piped mail body"


def test_hmux_node_env_precedence(tmp_path: Path, monkeypatch, capsys):
    cfg_file, _, _ = _setup_env(tmp_path, monkeypatch)
    # Register a fake remote node in config
    cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
    cfg_data["nodes"] = {"remote-box": {"transport": "ssh", "target": "remote-box-ssh"}}
    cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

    monkeypatch.setenv("HMUX_NODE", "remote-box")

    # Local-only commands (`config show`, `tunnel list`) ignore HMUX_NODE cleanly
    rc = cli.main(["config", "show"])
    assert rc == 0
    capsys.readouterr()

    rc = cli.main(["tunnel", "list"])
    assert rc == 0
    capsys.readouterr()

    # Explicit `--node local` overrides HMUX_NODE and runs locally!
    rc = cli.main(["--node", "local", "list", "--harness", "claude"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["sessions"] == []

    # Without `--node`, HMUX_NODE routes to `remote-box` (verified by intercepting _dispatch_remote_command)
    called_nodes: list[str] = []

    async def _fake_remote(args, registry, spec, **kwargs):
        called_nodes.append(spec.name)
        return {"harness": "claude", "sessions": [], "node": spec.name}

    monkeypatch.setattr(cli, "_dispatch_remote_command", _fake_remote)
    rc = cli.main(["list", "--harness", "claude"])
    assert rc == 0
    assert called_nodes == ["remote-box"]
    capsys.readouterr()
