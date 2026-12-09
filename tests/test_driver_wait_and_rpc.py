"""Tests for CursorStore.sessions, lease-safe WaitSource multiplexing, remote driver.* RPC, and packaging manifest."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import time

import pytest

from harness_mux import cli, config, inbox, nodes, rpc, tasks
from harness_mux.drivers import (
    DriverRegistry,
    SessionOverlayStore,
    session_cursor_key,
    wait_driver_sessions,
)


def _write_marker_claude(path: Path) -> Path:
    path.write_text(
        """import json, sys, time
prompt = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-mk-1"}), flush=True)
print(json.dumps({"type": "assistant", "session_id": "cl-mk-1", "message": {"content": [{"type": "text", "text": "READY_FOR_REVIEW: step 1 done"}]}}), flush=True)
if "SLOW_TAIL" in prompt:
    time.sleep(2.5)
print(json.dumps({"type": "result", "session_id": "cl-mk-1", "is_error": False, "result": "All done"}), flush=True)
""",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. CursorStore.sessions persistence, _changes/_merge_changes, two-phase commit
# ---------------------------------------------------------------------------


def test_cursor_store_sessions_persistence_and_two_phase_commit(tmp_path: Path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    cs = inbox.CursorStore(state_dir, run_dir, node_id="n1")

    loaded = cs.load("watcher")
    assert loaded["sessions"] == {}

    skey = session_cursor_key("n1", "claude", "sess-1")
    asyncio.run(cs.anchor_session("watcher", skey, node="n1", harness="claude", session_id="sess-1", last_seq=3, log_generation=1))
    after_anchor = cs.load("watcher")
    assert after_anchor["sessions"][skey]["lastSeq"] == 3

    async def _stage_and_commit():
        async with cs.lease("watcher") as lease_id:
            base = cs.load("watcher")
            working = json.loads(json.dumps(base))
            working["sessions"][skey]["lastSeq"] = 7
            tok = cs.stage_commit(state_dir, "watcher", lease_id, base, working)
            # Before commit, cursor still at 3
            assert cs.load("watcher")["sessions"][skey]["lastSeq"] == 3
            res = await cs.apply_commit(state_dir, tok)
            assert res["committed"] is True
            assert cs.load("watcher")["sessions"][skey]["lastSeq"] == 7

    asyncio.run(_stage_and_commit())


# ---------------------------------------------------------------------------
# 2. Standalone & multiplexed WaitSource (single lease + --wake-on-marker)
# ---------------------------------------------------------------------------


def test_driver_wait_marker_wake_and_two_phase_peek_commit(tmp_path: Path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    mock_bin = _write_marker_claude(tmp_path / "mock_claude_mk.py")
    reg = DriverRegistry(state_dir, drivers_config={"claude": {"binary": str(mock_bin)}})

    created = asyncio.run(reg.get("claude").create(message="SLOW_TAIL", wait=False))
    sid = created["sessionId"]

    cs = inbox.CursorStore(state_dir, run_dir, node_id="local")
    # Wait with --wake-on-marker wakes up BEFORE the 2.5s sleep finishes!
    t0 = time.monotonic()
    res = asyncio.run(
        wait_driver_sessions(
            reg.store,
            cs,
            [{"harness": "claude", "sessionId": sid}],
            node_id="local",
            markers=["READY_FOR_REVIEW"],
            consumer="coord",
            peek_only=True,
            timeout=10.0,
            local_state_dir=state_dir,
        )
    )
    elapsed = time.monotonic() - t0
    assert res["status"] == "events"
    assert any(ev["kind"] == "session_marker" and ev["marker"] == "READY_FOR_REVIEW" for ev in res["events"])
    assert res.get("commitToken")
    assert elapsed < 4.0

    # Commit the peek token via driver.wait_commit RPC
    commit_res = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "driver.wait_commit",
                "args": {"stateDir": str(state_dir), "token": res["commitToken"]},
            }
        )
    )
    assert commit_res["committed"] is True

    # Subsequent wait without markers picks up the terminal turn_completed event cleanly
    res2 = asyncio.run(
        wait_driver_sessions(
            reg.store,
            cs,
            [{"harness": "claude", "sessionId": sid}],
            node_id="local",
            consumer="coord",
            timeout=10.0,
            local_state_dir=state_dir,
        )
    )
    assert res2["status"] == "events"
    assert any(ev["kind"] == "session_turn_completed" for ev in res2["events"])


def test_multiplexed_wait_shares_single_lease_between_inbox_and_driver_session(tmp_path: Path):
    """Combining --session + --inbox under ONE consumer MUST NOT trigger ConsumerBusyError."""
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    cfg_path = tmp_path / "config.json"

    store = SessionOverlayStore(state_dir)
    sess = store.create_session("claude", session_id="mix-sess-1", title="mixed")
    store.append_event(
        "claude",
        sess["sessionId"],
        {"kind": "turn_completed", "severity": "info", "turnId": "t1", "status": "completed", "summary": "done"},
    )

    from harness_mux.runtime import Runtime
    rt = Runtime(state_dir=str(state_dir), bus_dir=str(bus_dir), config_path=str(cfg_path), require_binary=False, bus_only=False)
    t = tasks.Tasks(rt)

    res = asyncio.run(
        t.wait_multi(
            [],
            driver_sessions=[{"harness": "claude", "sessionId": sess["sessionId"]}],
            inboxes=["alerts"],
            consumer="single-lease-consumer",
            timeout=5.0,
        )
    )
    assert res["status"] == "events"
    assert any(ev["source"] == "session" and ev["sessionId"] == "mix-sess-1" for ev in res["events"])
    assert res["cursor"]["advanced"] is True


# ---------------------------------------------------------------------------
# 3. Remote `driver.*` RPC dispatch & `ping.capabilities` & target parsing
# ---------------------------------------------------------------------------


def test_remote_driver_rpc_and_ping_capabilities(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    bus_dir = tmp_path / "bus"
    cfg_path = tmp_path / "config.json"
    mock_bin = _write_marker_claude(tmp_path / "mock_claude_rpc.py")
    config.save_config_fields(driver_updates={"claude": {"binary": str(mock_bin)}}, config_path=cfg_path)

    # `ping` advertises capabilities.harnesses, driverOps, tunnelOps
    ping = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "ping",
                "args": {"stateDir": str(state_dir), "busDir": str(bus_dir), "configFile": str(cfg_path)},
            }
        )
    )
    caps = ping["capabilities"]
    assert "driver.create" in caps["driverOps"]
    assert "driver.wait_peek" in caps["driverOps"]
    assert "tunnel.register" in caps["tunnelOps"]
    assert caps["harnesses"]["claude"]["installed"] is True

    # `driver.create` + `driver.status` + `driver.read` + `driver.wait_peek` work with empty PATH (no codex!)
    monkeypatch.setenv("PATH", "")
    created = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "driver.create",
                "requestId": "drv-rpc-1",
                "args": {
                    "stateDir": str(state_dir),
                    "configFile": str(cfg_path),
                    "harness": "claude",
                    "title": "remote-claude",
                    "message": "hello remote",
                    "wait": True,
                    "timeout": 20.0,
                },
            }
        )
    )
    assert created["status"] == "completed"
    sid = created["sessionId"]

    peek = asyncio.run(
        rpc.dispatch_rpc_request(
            {
                "protoVersion": rpc.PROTO_VERSION,
                "op": "driver.wait_peek",
                "args": {
                    "stateDir": str(state_dir),
                    "configFile": str(cfg_path),
                    "sessions": [{"harness": "claude", "sessionId": sid}],
                    "consumer": "remote-coord",
                    "peek": True,
                    "timeout": 5.0,
                },
            }
        )
    )
    assert peek["status"] == "events"
    assert peek.get("commitToken")


def test_parse_qualified_target_configured_node_beats_harness_prefix(tmp_path: Path):
    """If a user explicitly names a remote node 'claude', `claude:abc` resolves to node='claude', NOT harness='claude'."""
    cfg_path = tmp_path / "config.json"
    state_dir = tmp_path / "state"
    config.save_node_config("claude", {"transport": "ssh", "target": "claude-box"}, config_path=cfg_path)
    config.save_node_config("mac-mini", {"transport": "ssh", "target": "mac-ssh"}, config_path=cfg_path)

    reg = nodes.NodeRegistry.load(state_dir=str(state_dir), config_path=str(cfg_path))
    # Configured node 'claude' wins over harness prefix 'claude'
    assert reg.parse_qualified_target("claude:sess-1") == ("claude", None, "sess-1")
    # Unconfigured harness prefix resolves to local harness
    assert reg.parse_qualified_target("pi:sess-2") == (None, "pi", "sess-2")
    # Explicit node + harness + session
    assert reg.parse_qualified_target("mac-mini:pi:sess-3") == ("mac-mini", "pi", "sess-3")
    # Alias normalization (gemini -> agy)
    assert reg.parse_qualified_target("gemini:sess-4") == (None, "agy", "sess-4")


# ---------------------------------------------------------------------------
# 4. Dual-install packaging manifest & skill footer link integrity
# ---------------------------------------------------------------------------


def test_packaging_manifests_and_skill_footer_links():
    """Verify EN/ZH docs, skills, relative links, legacy anchors, and mutual exclusions across packaging manifests."""
    import tomllib

    repo = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    from harness_mux import __version__
    from harness_mux.harnesses.base import ALL_SKILLS

    assert pyproject["project"]["version"] == __version__
    assert re.match(r"^\d+\.\d+\.\d+", __version__)

    data_files = pyproject["tool"]["setuptools"]["data-files"]
    wheel_docs = (
        set(data_files["share/harness-mux/docs"])
        | set(data_files["share/harness-mux/docs/harnesses"])
        | set(data_files["share/harness-mux/docs/zh-CN"])
        | set(data_files["share/harness-mux/docs/zh-CN/harnesses"])
    )
    # Extract installer FILES tuple cleanly by importing scripts/install.py
    import importlib.util

    spec = importlib.util.spec_from_file_location("_hmux_install_check", repo / "scripts" / "install.py")
    assert spec and spec.loader
    inst_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst_mod)
    installer_docs = {p for p in inst_mod.FILES if p.startswith("docs/")}

    # 1. Exact destination-relative parity between pyproject.toml data-files and scripts/install.py FILES for all EN/ZH docs
    assert wheel_docs == installer_docs, f"Doc manifest mismatch: wheel-only={wheel_docs - installer_docs}, install-only={installer_docs - wheel_docs}"
    for rel in sorted(wheel_docs):
        assert (repo / rel).is_file(), f"Missing doc file listed in manifest: {rel}"

    # 2. Exact skill manifest parity between ALL_SKILLS, repo skills/, and pyproject.toml wheel data-files
    repo_skills = {p.parent.name for p in (repo / "skills").glob("*/SKILL.md")}
    assert set(ALL_SKILLS) == repo_skills
    for skill_name in ALL_SKILLS:
        key_name = f"share/harness-mux/skills/{skill_name}"
        assert data_files.get(key_name) == [f"skills/{skill_name}/SKILL.md"], f"Missing wheel skill entry: {key_name}"

    def _github_heading_slugs(md_path: Path) -> set[str]:
        slugs: set[str] = set()
        for line in md_path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
            if not m:
                continue
            raw = m.group(1).strip().lower()
            # GitHub heading slugger: strip punctuation (keeping letters, digits, CJK, underscores, hyphens, spaces), spaces -> '-'
            cleaned = re.sub(r"[^\w\s-]", "", raw)
            slug = cleaned.replace(" ", "-")
            slugs.add(slug)
        return slugs

    # 3. Every relative ../../docs/... link (with optional #fragment) in SKILL.md resolves in BOTH repo and installed layouts
    link_re = re.compile(r"\(\.\./\.\./(docs/[^)#\s]+\.md)(?:#([^)\s]+))?\)")
    for skill_md in sorted((repo / "skills").glob("*/SKILL.md")):
        text = skill_md.read_text(encoding="utf-8")
        # Skills link EN docs only (never EN + zh-CN duplication)
        assert "docs/zh-CN/" not in text, f"Skill {skill_md.parent.name} must link EN docs only"
        links = link_re.findall(text)
        assert links, f"Skill {skill_md.parent.name} has no doc links"
        for rel, frag in links:
            target = (skill_md.parent / ".." / ".." / rel).resolve()
            assert target.is_file(), f"Broken link {rel} in {skill_md}"
            assert rel in wheel_docs, f"Skill link {rel} missing from pyproject.toml"
            assert rel in installer_docs, f"Skill link {rel} missing from scripts/install.py"
            if frag:
                assert frag in _github_heading_slugs(target), f"Broken anchor #{frag} in {skill_md} -> {rel}"

    # 4. Verify all internal relative markdown links + exact GitHub heading anchors on the 4 slim hub pages
    hub_link_re = re.compile(r"\]\(([^)#\s:]+\.md)(?:#([^)\s]+))?\)")
    for hub_rel in ("docs/usage.md", "docs/messaging.md", "docs/zh-CN/usage.md", "docs/zh-CN/messaging.md"):
        hub_path = repo / hub_rel
        for rel, frag in hub_link_re.findall(hub_path.read_text(encoding="utf-8")):
            target = (hub_path.parent / rel).resolve()
            assert target.is_file(), f"Broken link {rel} in {hub_rel}"
            if frag:
                assert frag in _github_heading_slugs(target), f"Broken anchor #{frag} in {hub_rel} -> {rel}"

    # 5. Preserve key legacy deep-link anchors on slim usage.md / messaging.md hubs (EN & ZH)
    assert {"persistent-configuration", "reply-delivery", "external-agents", "upgrading-hmux-upgrade"} <= _github_heading_slugs(repo / "docs/usage.md")
    assert {"send-mail", "check-list-read--ack", "pi-and-dsh", "state-hygiene-hmux-gc"} <= _github_heading_slugs(repo / "docs/messaging.md")
    assert {"持久化配置", "回复投递与外部-agent", "显式升级hmux-upgrade"} <= _github_heading_slugs(repo / "docs/zh-CN/usage.md")
    assert {"发送邮件", "查收列表阅读与确认", "pi-与-dsh-专项说明", "状态清理hmux-gc"} <= _github_heading_slugs(repo / "docs/zh-CN/messaging.md")

    # 5. Mutual-exclusion lint across the 4 orthogonal skills (accepting host-safe `codex-provider-*` glob wording)
    descriptions: dict[str, str] = {}
    for skill_name in ALL_SKILLS:
        raw = (repo / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        m = re.search(r"^description:\s*(.+)$", raw, re.MULTILINE)
        assert m, f"Missing YAML description in {skill_name}"
        descriptions[skill_name] = m.group(1).strip()
        assert len(descriptions[skill_name].split()) <= 65, f"Description too long in {skill_name}"

    assert "codex-provider-*" in descriptions["agent-mailbox"] and "hmux-sessions" in descriptions["agent-mailbox"]
    assert "codex-provider-*" in descriptions["hmux-sessions"] and "agent-mailbox" in descriptions["hmux-sessions"]
    assert "agent-mailbox" in descriptions["codex-provider-external"] and "hmux-sessions" in descriptions["codex-provider-external"]
    assert "agent-mailbox" in descriptions["codex-provider-tasks"] and "hmux-sessions" in descriptions["codex-provider-tasks"]


def test_format_inventory_text_handles_dict_harnesses_and_rpc_global_flags(tmp_path: Path):
    """Regression: format_inventory_text accepts dict harnesses; `hmux --bus-dir ... rpc` honors global CLI flags."""
    txt = nodes.format_inventory_text({
        "nodes": [{
            "node": "win-1",
            "ok": True,
            "os": "windows",
            "version": "0.8.0",
            "harnesses": {
                "codex": {"harness": "codex", "installed": True, "capabilities": {"transport": "app-server"}},
                "dsh": {"harness": "dsh", "installed": False, "capabilities": {"transport": "detached-cli"}},
            },
            "driverSessions": [{"sessionId": "s1", "harness": "claude", "status": "completed", "title": "demo"}],
            "servers": [],
            "threads": [],
            "presence": [],
            "inboxChannels": [],
            "mailScopes": [],
        }]
    })
    assert "codex(ok,L1)" in txt
    assert "dsh(missing,L1)" in txt
    assert "Driver Sessions: 1" in txt

    # Verify global CLI flags flow into `hmux rpc` even when envelope args omit them
    import subprocess, sys, os
    state_dir = tmp_path / "iso-state"
    bus_dir = tmp_path / "iso-bus"
    cfg_path = tmp_path / "iso-config.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HMUX_", "CPR_"))}
    proc = subprocess.run(
        [
            sys.executable, "-m", "harness_mux.cli",
            "--config-file", str(cfg_path),
            "--state-dir", str(state_dir),
            "--bus-dir", str(bus_dir),
            "rpc",
        ],
        input=(json.dumps({"protoVersion": 1, "op": "ping", "args": {}}) + "\n").encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp["ok"] is True
    assert Path(resp["result"]["busDir"]).resolve() == bus_dir.resolve()
    assert Path(resp["result"]["stateDir"]).resolve() == state_dir.resolve()
