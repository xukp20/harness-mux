"""Tests for multi-node config, security validation, JSON-RPC stdio, two-phase wait, presence, and shared bus."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from codex_provider_runtime import cli, presence as presence_mod, rpc as rpc_mod
from codex_provider_runtime.config import (
    ConfigUsageError,
    save_config_fields,
    save_node_config,
    validate_ssh_options,
)
from codex_provider_runtime.inbox import ConsumerBusyError, CursorStore, InboxDoorbell, InboxStore
from codex_provider_runtime.mail import MailStore
from codex_provider_runtime.nodes import NodeRegistry, NodeSpec
from codex_provider_runtime.presence import PresenceStore
from codex_provider_runtime.rpc import DeliveryUnknownError, PROTO_VERSION, SshTransport, build_ssh_argv
from codex_provider_runtime.tasks import Tasks
from codex_provider_runtime.transport import TransportError


ROOT = Path(__file__).resolve().parents[1]
RUN_PY = ROOT / "scripts" / "run.py"


def _run_cli(argv: list[str], capsys) -> tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_node_config_security_and_cross_platform_ssh_argv(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "cfg" / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))

    # Reject dangerous SSH options
    for bad in (
        ["ProxyCommand=nc evil 22"],
        ["StrictHostKeyChecking=no"],
        ["UserKnownHostsFile=/dev/null"],
        ["LocalCommand=whoami"],
        ["PermitLocalCommand=yes"],
        ["RemoteCommand=sh"],
    ):
        with pytest.raises(ConfigUsageError):
            validate_ssh_options(bad)

    # Reserved names rejected
    code, _, err = _run_cli(["node", "add", "local", "--ssh", "h1"], capsys)
    assert code == 2
    assert "reserved" in json.loads(err)["error"]
    code, _, err = _run_cli(["node", "add", "all", "--ssh", "h1"], capsys)
    assert code == 2

    # Valid Linux & Windows node additions
    code, out, err = _run_cli(
        [
            "node", "add", "cpu05", "--ssh", "cpu05.internal",
            "--remote-cpr", "python3 /opt/cpr/scripts/run.py",
            "--ssh-option", "ConnectTimeout=10",
        ],
        capsys,
    )
    assert code == 0, err
    assert json.loads(out)["added"] is True

    code, out, err = _run_cli(
        [
            "node", "add", "win-pc", "--ssh", "my-win",
            "--remote-os", "windows",
            "--remote-cpr", "python C:/Users/alice/cpr/scripts/run.py",
        ],
        capsys,
    )
    assert code == 0, err

    # List nodes in text format
    code, out, err = _run_cli(["node", "list", "--format", "text"], capsys)
    assert code == 0, err
    assert "cpu05" in out and "win-pc" in out

    # POSIX client includes ControlMaster; Windows client cleanly omits ControlMaster
    reg = NodeRegistry.load(config_path=cfg_file)
    spec_posix = reg.get("cpu05")
    spec_win = reg.get("win-pc")

    monkeypatch.setattr(rpc_mod.sys, "platform", "linux")
    argv_linux = build_ssh_argv(spec_posix)
    assert "ControlMaster=auto" in argv_linux
    assert "--" in argv_linux
    assert argv_linux[-2] == "cpu05.internal"
    assert argv_linux[-1].endswith("rpc")

    monkeypatch.setattr(rpc_mod.sys, "platform", "win32")
    argv_win_client = build_ssh_argv(spec_win)
    assert "ControlMaster=auto" not in argv_win_client
    assert argv_win_client[-2] == "my-win"
    assert "rpc" in argv_win_client[-1]

    # Remove node cleans up config
    code, out, err = _run_cli(["node", "remove", "win-pc"], capsys)
    assert code == 0, err
    assert json.loads(out)["removed"] is True


def test_object_ownership_node_vs_bus_and_qualified_refs(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "cfg" / "config.json"
    bus_dir = tmp_path / "shared-ceph-bus"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))

    save_config_fields(node_id="cpu04", bus="ceph-a", bus_dir=bus_dir, config_path=cfg_file)
    save_node_config("cpu05", {"transport": "ssh", "target": "host5", "bus": "ceph-a"}, config_path=cfg_file)
    save_node_config("win-pc", {"transport": "ssh", "target": "my-win"}, config_path=cfg_file)

    reg = NodeRegistry.load(config_path=cfg_file)

    # Layer 1 always routes remote nodes via SSH even when sharing a bus
    assert reg.resolve_layer1(None) is None
    assert reg.resolve_layer1("local") is None
    assert reg.resolve_layer1("cpu04") is None
    assert reg.resolve_layer1("cpu05").name == "cpu05"
    assert reg.resolve_layer1("win-pc").name == "win-pc"

    # Layer 2 routes same-bus nodes directly to local busDir (None), different-bus via SSH
    assert reg.resolve_layer2("cpu05") is None
    assert reg.resolve_layer2("win-pc").name == "win-pc"

    # Qualified ref parser never misparses Windows drive letters, markers, or unconfigured prefixes
    assert reg.parse_qualified_ref("cpu05:thr-123") == ("cpu05", "thr-123")
    assert reg.parse_qualified_ref("local:lead") == (None, "lead")
    assert reg.parse_qualified_ref("cpu04:lead") == (None, "lead")
    assert reg.parse_qualified_ref("C:\\Users\\alice\\file.txt") == (None, "C:\\Users\\alice\\file.txt")
    assert reg.parse_qualified_ref("::cpr:escalate") == (None, "::cpr:escalate")
    assert reg.parse_qualified_ref("proj:subchannel") == (None, "proj:subchannel")


def test_rpc_stdio_utf8_two_phase_wait_and_stdin_eof(tmp_path: Path):
    state_dir = tmp_path / "remote-state"
    bus_dir = tmp_path / "remote-bus"
    env = {
        **os.environ,
        "CPR_CONFIG_FILE": str(tmp_path / "remote-cfg.json"),
        "CPR_STATE_DIR": str(state_dir),
        "CPR_BUS_DIR": str(bus_dir),
        "CPR_NODE_ID": "cpu05",
    }

    def call_rpc(envelope: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, str(RUN_PY), "rpc"],
            input=(json.dumps(envelope, ensure_ascii=False) + "\n").encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr.decode(errors="replace")
        payload = json.loads(proc.stdout.decode("utf-8"))
        assert payload["ok"] is True
        return payload["result"]

    # 1. Handshake ping
    ping = call_rpc({"protoVersion": PROTO_VERSION, "op": "ping", "args": {}})
    assert ping["protoVersion"] == PROTO_VERSION
    assert ping["node"] == "cpu05"

    # 2. UTF-8 Chinese mail roundtrip via stdin JSON envelope
    sent = call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "mail.send",
        "sender": "gemini@cpu04",
        "requestId": "req-zh-1",
        "args": {
            "scope": "cluster",
            "to": ["astra@cpu05"],
            "allowNew": True,
            "subject": "跨机中文测试",
            "body": "支持 Windows / macOS / Linux 异构协作！",
        },
    })
    assert sent["message"]["id"] == "m-1"

    checked = call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "mail.check",
        "sender": "astra@cpu05",
        "args": {"scope": "cluster"},
    })
    assert checked["unreadCount"] == 1
    assert checked["previews"][0]["subject"] == "跨机中文测试"

    # 3. Push inbox event, then remote peek-only wait returns commitToken without advancing cursor
    call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "inbox.push",
        "sender": "astra@cpu05",
        "requestId": "req-ibx-1",
        "args": {"channel": "coord", "kind": "milestone", "summary": "远端节点就绪"},
    })
    peeked = call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "wait",
        "sender": "gemini@cpu04",
        "args": {"inbox": ["coord"], "consumer": "lead@cpu04", "peek": True, "timeout": 5},
    })
    assert peeked["status"] == "events"
    assert peeked["cursor"]["advanced"] is False
    assert peeked["cursor"]["peek"] is True
    token = peeked["commitToken"]
    assert token.startswith("cmt-")

    # Before commit, unread list still shows seq 1 (at-least-once!)
    listed_before = call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "inbox.list",
        "args": {"channel": "coord", "consumer": "lead@cpu04", "unreadOnly": True},
    })
    assert len(listed_before["messages"]) == 1

    # Commit advances cursor; re-committing same token is idempotent
    c1 = call_rpc({"protoVersion": PROTO_VERSION, "op": "commit", "args": {"token": token}})
    assert c1["committed"] is True and c1["alreadyCommitted"] is False
    c2 = call_rpc({"protoVersion": PROTO_VERSION, "op": "commit", "args": {"token": token}})
    assert c2["committed"] is True and c2["alreadyCommitted"] is True

    listed_after = call_rpc({
        "protoVersion": PROTO_VERSION,
        "op": "inbox.list",
        "args": {"channel": "coord", "consumer": "lead@cpu04", "unreadOnly": True},
    })
    assert len(listed_after["messages"]) == 0

    # 4. Stdin-EOF cancels remote wait immediately without hanging for timeout
    proc = subprocess.Popen(
        [sys.executable, str(RUN_PY), "rpc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None
    req = {
        "protoVersion": PROTO_VERSION,
        "op": "wait",
        "sender": "gemini@cpu04",
        "exitOnStdinEof": True,
        "args": {"inbox": ["coord"], "consumer": "lead@cpu04", "peek": True, "timeout": 60},
    }
    proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
    proc.stdin.flush()
    time.sleep(0.35)
    t0 = time.monotonic()
    proc.stdin.close()
    assert proc.stdout is not None and proc.stderr is not None
    out_bytes = proc.stdout.read()
    err_bytes = proc.stderr.read()
    proc.wait(timeout=5)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert proc.returncode == 0, err_bytes.decode(errors="replace")
    payload = json.loads(out_bytes.decode("utf-8"))
    assert payload["ok"] is True
    assert payload["result"]["status"] == "cancelled"


def test_delivery_unknown_on_ssh_exit_255():
    spec = NodeSpec(name="cpu05", target="host5")
    transport = SshTransport(spec)
    with pytest.raises(DeliveryUnknownError) as exc_info:
        transport._parse_response(b"", b"Connection reset by peer", 255, mutating=True, request_id="req-99")
    err_dict = exc_info.value.to_dict()
    assert err_dict["status"] == "delivery_unknown"
    assert err_dict["requestId"] == "req-99"
    assert err_dict["retryable"] is True


@pytest.mark.asyncio
async def test_epoch_lease_preemption_and_shared_bus_hybrid_wake(tmp_path: Path):
    bus_dir = tmp_path / "shared-bus"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"

    # 1. Epoch-based lease preemption (same logical consumer with higher epoch wins cleanly)
    cursors_a = CursorStore(bus_dir, run_a, shared_fs=True, node_id="cpu04")
    cursors_b = CursorStore(bus_dir, run_b, shared_fs=True, node_id="cpu05")

    async with cursors_a.lease("lead", epoch=100):
        # Equal or lower epoch rejected
        with pytest.raises(ConsumerBusyError):
            async with cursors_b.lease("lead", epoch=100):
                pass
        # Strictly higher epoch preempts stale/half-open lease
        async with cursors_b.lease("lead", epoch=200):
            pass

    # 2. Hybrid wake: Node B writes to shared busDir with a DIFFERENT /tmp run_dir (no AF_UNIX poke to Node A!)
    store_b = InboxStore(bus_dir, run_b, shared_fs=True)
    async with InboxDoorbell(run_a, bus_dir, ["shared-ch"], poll_interval=0.1, hybrid_poll=True) as bell_a:
        async def _push_from_b():
            await asyncio.sleep(0.15)
            await store_b.push("shared-ch", kind="milestone", summary="Cross-host CephFS write", sender="b@cpu05")

        pusher = asyncio.create_task(_push_from_b())
        woken = await bell_a.wait(timeout=3.0)
        await pusher
        assert woken is True


async def test_released_epoch_fences_delayed_wait_without_invalidating_peek(tmp_path):
    store = CursorStore(tmp_path, tmp_path / "run", node_id="remote")
    consumer = "lead"
    async with store.lease(consumer, epoch=200) as lease:
        baseline = store.load(consumer)
        working = {**baseline, "inboxes": {"coord": {"lastSeq": 1}}}
        token = store.stage_commit(tmp_path, consumer, lease, baseline, working, bus_only=True)
    metadata = json.loads(store.lease_meta_path(consumer).read_bytes())
    assert not metadata["active"] and metadata["lastEpoch"] == 200
    for delayed in (100, 200):
        with pytest.raises(ConsumerBusyError, match=f"stale epoch {delayed}"):
            async with store.lease(consumer, epoch=delayed):
                pytest.fail("A delayed lease superseded a released cursor token")
    assert (await store.apply_commit(tmp_path, token))["committed"]
    assert store.load(consumer)["inboxes"]["coord"]["lastSeq"] == 1


@pytest.mark.parametrize("active", [False, True])
async def test_millisecond_epoch_can_follow_microsecond_epoch(tmp_path, active):
    store = CursorStore(tmp_path, tmp_path / "run", node_id="remote")
    milliseconds = 1_800_000_000_000
    microseconds = milliseconds * 1_000

    async def reject_replays():
        for replay in (milliseconds, microseconds):
            with pytest.raises(ConsumerBusyError, match="stale epoch"):
                async with store.lease("lead", epoch=replay):
                    pytest.fail("Equivalent epochs must be rejected in either unit")

    if active:
        async with store.lease("lead", epoch=microseconds):
            await reject_replays()
            async with store.lease("lead", epoch=milliseconds + 1_000):
                pass
    else:
        async with store.lease("lead", epoch=microseconds):
            pass
        await reject_replays()
        async with store.lease("lead", epoch=milliseconds + 1_000):
            pass

    meta = json.loads(store.lease_meta_path("lead").read_bytes())
    assert meta["lastEpoch"] == milliseconds + 1_000
    for replay in (milliseconds + 1_000, microseconds + 1_000_000):
        with pytest.raises(ConsumerBusyError, match="stale epoch"):
            async with store.lease("lead", epoch=replay):
                pytest.fail("A replay must remain fenced after release")


async def test_cross_node_wait_lease_epochs_increase_during_a_clock_tie(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    save_node_config("peer", {"target": "peer-host"}, config_path=config)
    registry = NodeRegistry.load(config_path=config, state_dir=tmp_path / "state")
    clock = 1_800_000_000
    monkeypatch.setattr(rpc_mod.time, "time", lambda: clock)
    monkeypatch.setattr(rpc_mod, "_last_lease_epoch", 0)
    delivered = []

    async def call_wait(self, args, **_kwargs):
        delivered.append(args["leaseEpoch"])
        return {"status": "timeout", "events": []}

    monkeypatch.setattr(SshTransport, "call_wait", call_wait)

    async def wait():
        return await rpc_mod.wait_across_nodes(
            registry=registry, local_tasks=None, local_rows=[], local_inboxes=[],
            remote_targets={"peer": {"threads": [], "names": [], "inboxes": ["coord"]}},
            inbox_kinds=[], markers=[], marker_mode="line", consumer="lead", no_advance=False,
            timeout=1, idle_timeout=0, sender=None, external=False, commit_callbacks=None,
        )

    await asyncio.gather(wait(), wait())
    clock -= 1
    await wait()
    first = 1_800_000_000_000
    assert sorted(delivered[:2]) == [first, first + 1]
    assert delivered[2] == first + 2


def test_daemon_free_presence_states_and_gc(tmp_path: Path):
    bus_dir = tmp_path / "bus"
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"

    store = PresenceStore(bus_dir, node_id="cpu04")
    rec = store.touch("gemini", channels=["lead"], armed=True, harness="gemini", instance_id="gemini:cpu04:s1", ttl=300)
    assert rec is not None

    items = store.list_instances()
    assert len(items) == 1
    assert items[0]["status"] == "armed"
    assert items[0]["harness"] == "gemini"

    store.disarm(instance_id="gemini:cpu04:s1", harness="gemini")
    items2 = store.list_instances()
    assert items2[0]["status"] == "recent"

    # Simulate stale presence older than TTL
    p_file = store.path("gemini:cpu04:s1")
    data = json.loads(p_file.read_text(encoding="utf-8"))
    data["lastSeen"] = time.time() - 999999
    p_file.write_text(json.dumps(data), encoding="utf-8")
    assert store.list_instances()[0]["status"] == "stale"

    from codex_provider_runtime.gc import run_gc
    gc_res = run_gc(state_dir, run_dir, bus_dir=bus_dir, max_age_days=1.0)
    assert gc_res["presenceFilesRemoved"] == 1
    assert store.list_instances() == []


@pytest.mark.parametrize("peek", [False, True])
def test_cross_node_multiplexed_wait_over_mock_ssh(tmp_path: Path, monkeypatch, capsys, peek):
    """Verify real local-vs-remote wait orchestration + two-phase commit after stdout flush."""
    cfg_file = tmp_path / "local-cfg.json"
    local_state = tmp_path / "local-state"
    remote_state = tmp_path / "remote-state"

    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("CPR_STATE_DIR", str(local_state))
    monkeypatch.delenv("CPR_BUS_DIR", raising=False)

    # Register fake remote node whose transport command is patched to invoke local `python run.py rpc` with remote stateDir
    save_node_config(
        "cpu05",
        {
            "transport": "ssh",
            "target": "mock-cpu05",
            "stateDir": str(remote_state),
            "busDir": str(remote_state),
        },
        config_path=cfg_file,
    )

    monkeypatch.setattr(
        rpc_mod,
        "build_ssh_argv",
        lambda spec, **kw: [sys.executable, str(RUN_PY), "rpc"],
    )

    # Push an event AFTER wait has armed (proving call_wait keeps stdin open until an event arrives)
    import threading

    def _delayed_push():
        time.sleep(0.35)
        subprocess.run(
            [
                sys.executable, str(RUN_PY), "--state-dir", str(remote_state),
                "inbox", "push", "--as", "worker",
                "--channel", "remote-ch", "--kind", "milestone", "--summary", "Remote task done",
            ],
            check=True,
            capture_output=True,
            env={**os.environ, "CPR_CONFIG_FILE": str(tmp_path / "other-cfg.json")},
        )

    t_push = threading.Thread(target=_delayed_push, daemon=True)
    t_push.start()

    # Multiplexed wait watching both local inbox and remote inbox (`cpu05:remote-ch`)
    code, out, err = _run_cli(
        [
            "wait", "--inbox", "local-ch", "--inbox", "cpu05:remote-ch",
            "--consumer", "lead", "--timeout", "10",
        ] + (["--peek"] if peek else []),
        capsys,
    )
    t_push.join(timeout=5)
    assert code == 0, err
    waited = json.loads(out)
    assert waited["status"] == "events"
    assert waited["node"] == "cpu05"
    assert waited["cursor"]["twoPhaseCommit"] is True
    assert waited["events"][0]["node"] == "cpu05"
    assert waited["events"][0]["summary"] == "Remote task done"
    assert waited["cursor"]["advanced"] is False
    assert bool(waited["cursor"].get("commitPending")) is not peek

    # Verify subcommand-level --as works identically on `wait` (matches mail/inbox UX)
    code, out, err = _run_cli(
        [
            "wait", "--inbox", "local-ch", "--consumer", "lead-sub-as",
            "--as", "lead-sub-as", "--timeout", "0.1",
        ],
        capsys,
    )
    assert code == 5, err
    assert json.loads(out)["status"] == "timeout"

    unread = [
        "--node", "cpu05", "inbox", "list", "--channel", "remote-ch",
        "--consumer", "lead", "--unread-only",
    ]
    if peek:
        code, out, err = _run_cli(unread, capsys)
        assert code == 0, err
        assert [row["seq"] for row in json.loads(out)["messages"]] == [1]
        code, out, err = _run_cli(["--node", "cpu05", "commit", "--token", waited["commitToken"]], capsys)
        assert code == 0, err
        assert json.loads(out)["committed"] is True
    else:
        assert waited["commitToken"].startswith("cmt-bus-")

    code, out, err = _run_cli(
        unread, capsys,
    )
    assert code == 0, err
    assert json.loads(out)["messages"] == []


def test_ssh_control_path_distinguishes_connection_options(tmp_path, monkeypatch):
    monkeypatch.setenv("CPR_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(rpc_mod.sys, "platform", "linux")

    def socket_for(*options):
        spec = NodeSpec(name="peer", target="same-host", ssh_options=options)
        return next(arg for arg in build_ssh_argv(spec) if arg.startswith("ControlPath="))

    first = socket_for("Port=22", "User=alice", "IdentityFile=/first", "IdentityFile=/second")
    assert first == socket_for("user alice", "IdentityFile=/first", "PORT = 22", "IdentityFile=/second")
    assert first != socket_for("Port=2222", "User=alice", "IdentityFile=/first", "IdentityFile=/second")
    assert first != socket_for("Port=22", "User=bob", "IdentityFile=/first", "IdentityFile=/second")
    assert first != socket_for("Port=22", "User=alice", "IdentityFile=/second", "IdentityFile=/first")
    assert first != socket_for("Port=22", "User=alice", "IdentityFile=/first", "IdentityFile=/second", "Hostname=another")


@pytest.mark.parametrize("error_response", ["raise", "not-committed"])
def test_cross_node_wait_reports_commit_failure_after_one_flushed_event(tmp_path, monkeypatch, capsys, error_response):
    cfg = tmp_path / "config.json"
    save_config_fields(node_id="local-id", state_dir=tmp_path / "state", config_path=cfg)
    save_node_config("peer", {"target": "peer-host"}, config_path=cfg)
    token = "cmt-bus-retry"
    stdout = []

    async def remote_wait(self, args, **kwargs):
        assert args["peek"] and args["consumer"] == "lead@local-id"
        return {"status": "events", "events": [{"summary": "ready"}], "commitToken": token}

    async def commit(self, op, args, **kwargs):
        assert op == "commit" and args == {"token": token}
        out = capsys.readouterr()
        assert not out.err and len(out.out.splitlines()) > 1
        stdout.append(json.loads(out.out))
        if error_response == "raise":
            raise TransportError("fixture connection lost")
        return {"committed": False}

    monkeypatch.setattr(SshTransport, "call_wait", remote_wait)
    monkeypatch.setattr(SshTransport, "call", commit)
    code = cli.main(["--config-file", str(cfg), "wait", "--inbox", "peer:coord", "--consumer", "lead", "--timeout", "1"])
    output = capsys.readouterr()
    assert code == 1 and not output.out
    assert "Cursor commit failed on peer" in json.loads(output.err)["error"]
    assert len(stdout) == 1 and stdout[0]["events"][0]["summary"] == "ready"
    assert stdout[0]["commitToken"] == token
    assert not stdout[0]["cursor"]["advanced"] and stdout[0]["cursor"]["commitPending"]


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("ssh"), reason="OpenSSH POSIX multiplexing")
def test_ssh_control_path_escapes_literal_percent(tmp_path, monkeypatch):
    directory = tmp_path / "contains-%q"
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(directory))
    argv = build_ssh_argv(NodeSpec(name="peer", target="example.test"))
    assert any(arg.startswith(f"ControlPath={str(directory).replace('%', '%%')}/") for arg in argv)
    result = subprocess.run([argv[0], "-G", "-F", os.devnull, *argv[1:]], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert any(str(directory) in row for row in result.stdout.splitlines() if row.startswith("controlpath "))


@pytest.mark.parametrize("qualifier", ["local", "peer"])
@pytest.mark.parametrize("mixed", [False, True])
def test_wait_uses_bare_same_bus_target_and_preserves_local_peek(tmp_path, monkeypatch, capsys, qualifier, mixed):
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    save_config_fields(bus="lab", node_id="this-node", config_path=cfg)
    save_node_config("peer", {"target": "peer-host", "bus": "lab"}, config_path=cfg)
    save_node_config("other", {"target": "other-host"}, config_path=cfg)
    base = ["--state-dir", str(tmp_path / "state"), "--bus-dir", str(tmp_path / "bus")]

    async def inactive_remote(self, args, **kwargs):
        assert mixed and self.spec.name == "other"
        await asyncio.Future()

    monkeypatch.setattr(SshTransport, "call_wait", inactive_remote)
    code, _, err = _run_cli(base + ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "ready"], capsys)
    assert code == 0, err
    targets = ["--inbox", f"{qualifier}:coord"] + (["--inbox", "other:coord"] if mixed else [])
    code, out, err = _run_cli(base + ["wait", *targets, "--peek", "--consumer", "lead", "--timeout", "1"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["events"][0]["channel"] == "coord"
    assert result["cursor"]["advanced"] is False
    if mixed:
        assert result["node"] == "this-node"
    assert CursorStore(tmp_path / "bus", tmp_path / "run").load("lead")["inboxes"] == {}
    code, out, err = _run_cli(base + ["commit", "--token", result["commitToken"]], capsys)
    assert code == 0 and json.loads(out)["committed"], err


def test_cross_node_wait_passes_provider_to_remote_thread_resolution(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    save_node_config("peer", {"target": "peer-host"}, config_path=cfg)
    resolved = []

    async def call_wait(self, args, **kwargs):
        envelope = self._build_envelope("wait", {
            **args, "stateDir": str(tmp_path / "remote"), "binary": sys.executable,
        })
        return await rpc_mod.dispatch_rpc_request(envelope)

    async def resolve(self, thread=None, name=None, provider=None):
        resolved.append((thread, name, provider))
        return {"id": thread or "by-name", "modelProvider": provider}

    async def wait_multi(self, rows, **kwargs):
        return {"status": "events", "events": [{"id": row["id"]} for row in rows]}

    monkeypatch.setattr(SshTransport, "call_wait", call_wait)
    monkeypatch.setattr(Tasks, "resolve", resolve)
    monkeypatch.setattr(Tasks, "wait_multi", wait_multi)
    code, out, err = _run_cli([
        "wait", "--thread", "peer:t1", "--name", "peer:Named thread", "--provider", "fixture",
    ], capsys)
    assert code == 0, err
    assert json.loads(out)["node"] == "peer"
    assert resolved == [("t1", None, "fixture"), (None, "Named thread", "fixture")]


@pytest.mark.parametrize("timeouts", [False, True])
def test_cross_node_wait_reports_all_failures_but_preserves_real_timeout(tmp_path, monkeypatch, capsys, timeouts):
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    for node in ("one", "two"):
        save_node_config(node, {"target": node}, config_path=cfg)

    async def call_wait(self, args, **kwargs):
        if timeouts and self.spec.name == "two":
            return {"status": "timeout"}
        raise TransportError(f"{self.spec.name} unreachable")

    monkeypatch.setattr(SshTransport, "call_wait", call_wait)
    code, out, err = _run_cli(["wait", "--inbox", "one:coord", "--inbox", "two:coord", "--timeout", "0"], capsys)
    if timeouts:
        assert code == 5
        assert json.loads(out)["nodeErrors"][0]["error"] == "one unreachable"
    else:
        assert code == 1 and not out
        assert "unreachable" in json.loads(err)["error"]


@pytest.mark.parametrize("command", ["send", "create", "fork", "resume"])
@pytest.mark.parametrize("disconnect", [False, True])
def test_remote_mutation_wait_zero_has_no_deadline_and_preserves_delivery_unknown(
    tmp_path, monkeypatch, capsys, command, disconnect,
):
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    save_node_config("peer", {"target": "peer-host"}, config_path=cfg)
    original = SshTransport.call
    timeouts = []

    async def call(self, op, args, **kwargs):
        assert op == command and args["wait"] and args["timeout"] == 0
        timeouts.append(kwargs["timeout"])
        return await original(self, op, args, **kwargs)

    success = 'import sys; sys.stdin.read(); print(\'{"ok":true,"result":{"status":"completed"}}\')'
    lost = 'import sys; sys.stdin.read(); sys.exit(255)'
    monkeypatch.setattr(SshTransport, "call", call)
    monkeypatch.setattr(rpc_mod, "build_ssh_argv", lambda spec: [sys.executable, "-c", lost if disconnect else success])
    target = [] if command == "create" else ["--thread", "t1"]
    code, out, err = _run_cli([
        "--node", "peer", command, *target, "--message", "fixture", "--wait", "--timeout", "0",
        "--request-id", "disconnect-fixture",
    ], capsys)
    assert timeouts == [None]
    if disconnect:
        assert code == 7 and not out
        result = json.loads(err)
        assert result["status"] == "delivery_unknown" and result["requestId"] == "disconnect-fixture"
    else:
        assert code == 0, err
        assert json.loads(out)["status"] == "completed"


def test_presence_activity_keeps_listener_pid_sockets_and_owner(tmp_path, monkeypatch, capsys):
    bus = tmp_path / "bus"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("CPR_NODE_ID", "test-node")
    monkeypatch.setenv("CPR_INSTANCE_ID", "script:test-node:session")
    store = PresenceStore(bus, "test-node")
    pid = os.getpid()
    listener_pid = pid + 1
    monkeypatch.setattr(presence_mod.psutil, "pid_exists", lambda value: value in {pid, listener_pid})
    doorbell = tmp_path / "listener.sock"
    doorbell.touch()

    from types import SimpleNamespace

    monkeypatch.setattr(presence_mod, "os", SimpleNamespace(getpid=lambda: listener_pid, environ=os.environ))
    listener = store.touch("agent", armed=True, channels=["coord"], socket_paths=[str(doorbell)])
    monkeypatch.setattr(presence_mod, "os", os)
    base = ["--state-dir", str(tmp_path / "state"), "--bus-dir", str(bus), "--as", "agent"]
    assert _run_cli(base + ["mail", "check"], capsys)[0] == 0
    assert _run_cli(base + ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "ready"], capsys)[0] == 0

    store.disarm(listener["instanceId"])
    record = json.loads(store.path(listener["instanceId"]).read_text(encoding="utf-8"))
    assert record["pid"] == listener_pid and record["lastSeen"] >= listener["lastSeen"]
    assert record["armed"] and record["socketPaths"] == [str(doorbell)]
    assert store.list_instances()[0]["status"] == "armed"

    replacement = store.touch("agent", armed=True, channels=["coord"], socket_paths=[str(doorbell)])
    store.disarm(listener["instanceId"], listener_id=listener["listenerId"])
    assert store.list_instances()[0]["status"] == "armed"
    store.disarm(replacement["instanceId"], listener_id=replacement["listenerId"])
    assert store.list_instances()[0]["status"] == "armed"


async def test_legacy_commit_token_applies_and_rejects_newer_cursor_progress(tmp_path):
    from codex_provider_runtime.inbox import InboxUsageError
    from codex_provider_runtime.state import atomic_json

    store = CursorStore(tmp_path, tmp_path / "run")
    await store.anchor_thread("lead", "thread", baseline_turn_id="t1")

    def stage_legacy(token, turn, seq):
        atomic_json(tmp_path / "commits" / f"{token}.json", {
            "token": token, "consumer": "lead", "stagedAt": time.time(), "committed": False,
            "cursor": {"threads": {"thread": {"baselineTurnId": turn}}, "inboxes": {"coord": {"lastSeq": seq}}},
        })

    stage_legacy("cmt-legacy", "t2", 2)
    assert (await store.apply_commit(tmp_path, "cmt-legacy"))["committed"]
    assert store.load("lead")["threads"]["thread"]["baselineTurnId"] == "t2"
    stage_legacy("cmt-legacy-stale", "t3", 3)
    await store.anchor_thread("lead", "thread", baseline_turn_id="t4")
    await store.ack_inbox("lead", "coord", 4)
    with pytest.raises(InboxUsageError, match="Stale commit token"):
        await store.apply_commit(tmp_path, "cmt-legacy-stale")
    current = store.load("lead")
    assert current["threads"]["thread"]["baselineTurnId"] == "t4"
    assert current["inboxes"]["coord"]["lastSeq"] == 4


@pytest.mark.parametrize("remote", [False, True])
def test_inbox_payload_file_uses_same_parser_for_local_and_remote(tmp_path, monkeypatch, capsys, remote):
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    save_node_config("peer", {"target": "peer-host"}, config_path=cfg)

    async def call(self, op, args, **kwargs):
        return await rpc_mod.dispatch_rpc_request(self._build_envelope(op, {
            **args, "stateDir": str(tmp_path / "remote"),
        }))

    monkeypatch.setattr(SshTransport, "call", call)
    payload_file = tmp_path / "payload.json"
    payload = {"phase": "阶段", "items": [1, 2]}
    payload_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    base = ["--node", "peer"] if remote else ["--state-dir", str(tmp_path / "local")]
    argv = base + ["inbox", "push", "--channel", "coord", "--kind", "done", "--summary", "ready",
                   "--payload-file", str(payload_file)]
    code, out, err = _run_cli(argv, capsys)
    assert code == 0, err
    assert json.loads(out)["payload"] == payload
    payload_file.write_text("{bad", encoding="utf-8")
    code, out, err = _run_cli(argv, capsys)
    assert code == 2 and not out
    assert "Invalid --payload-file JSON" in json.loads(err)["error"]


async def test_rpc_flushes_one_response_before_deferred_cursor_commit(monkeypatch, capsys):
    import io
    from types import SimpleNamespace

    class FlushedOutput(io.StringIO):
        flushed = False

        def flush(self):
            self.flushed = True
            super().flush()

    output = FlushedOutput()

    def commit():
        assert output.flushed
        raise ConsumerBusyError("lease superseded during flush")

    async def dispatch(envelope, *, commit_callbacks, **kwargs):
        commit_callbacks.append(commit)
        return {"status": "events"}

    with monkeypatch.context() as patcher:
        patcher.setattr(rpc_mod.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"op":"wait"}\n')))
        patcher.setattr(rpc_mod.sys, "stdout", output)
        patcher.setattr(rpc_mod, "dispatch_rpc_request", dispatch)
        assert await rpc_mod.run_rpc_stdio() == 2
    assert json.loads(output.getvalue())["result"]["status"] == "events"
    assert json.loads(capsys.readouterr().err)["errorType"] == "ConsumerBusyError"


def test_remote_command_precedence_and_legacy_flag(tmp_path, capsys):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"nodes": {
        "old": {"target": "old-host", "remoteCpr": ["python3", "/old/run.py"]},
        "both": {"target": "new-host", "remoteCpr": "ignored", "remoteCommand": ["python3", "/new/run.py"]},
    }}), encoding="utf-8")
    registry = NodeRegistry.load(config_path=cfg, state_dir=tmp_path / "local")
    assert build_ssh_argv(registry.get("old"), multiplex=False)[-1] == "python3 /old/run.py rpc"
    assert build_ssh_argv(registry.get("both"), multiplex=False)[-1] == "python3 /new/run.py rpc"
    assert registry.get("both").to_public_dict()["remoteCommand"] == ["python3", "/new/run.py"]

    for flag in ("--remote-command", "--remote-cpr"):
        code, out, err = _run_cli([
            "--config-file", str(cfg), "node", "add", "custom", "--ssh", "host", flag, "cpr",
        ], capsys)
        assert code == 0, err
        assert json.loads(out)["spec"]["remoteCommand"] == "cpr"
    persisted = json.loads(cfg.read_bytes())["nodes"]
    assert persisted["old"]["remoteCpr"] == persisted["old"]["remoteCommand"] == ["python3", "/old/run.py"]
    assert persisted["both"]["remoteCpr"] == persisted["both"]["remoteCommand"] == ["python3", "/new/run.py"]
    assert persisted["custom"]["remoteCpr"] == persisted["custom"]["remoteCommand"] == "cpr"


@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("hmux_available", [False, True])
@pytest.mark.asyncio
async def test_default_ssh_bootstrap_uses_legacy_only_when_hmux_is_missing(monkeypatch, wait, hmux_available):
    attempts = []
    build = rpc_mod.build_ssh_argv
    missing = 'import sys; print("sh: 1: hmux: not found", file=sys.stderr); sys.exit(127)'
    success = (
        'import json, sys; request = json.loads(sys.stdin.readline()); '
        'print(json.dumps({"ok": True, "result": {"request": request}}))'
    )

    def fake_ssh(spec):
        command = build(spec, multiplex=False)[-1]
        attempts.append(command)
        response = missing if command == "hmux rpc" and not hmux_available else success
        return [sys.executable, "-c", response]

    monkeypatch.setattr(rpc_mod, "build_ssh_argv", fake_ssh)
    transport = SshTransport(NodeSpec(name="peer", target="host"))
    if wait:
        result = await transport.call_wait({"inbox": ["demo"]}, timeout=1)
        assert result["request"]["exitOnStdinEof"] is True
    else:
        result = await transport.call("mail.send", {}, mutating=True, request_id="fixture-id", timeout=1)
        assert result["request"]["requestId"] == "fixture-id"
    assert attempts == (["hmux rpc"] if hmux_available else ["hmux rpc", "cpr rpc"])


@pytest.mark.parametrize(("code", "diagnostic"), [
    (127, b"bash: line 1: hmux: command not found"),
    (127, b"zsh:1: command not found: hmux"),
    (9009, b"'hmux' is not recognized as an internal or external command,\r\noperable program or batch file."),
    (1, b"hmux : The term 'hmux' is not recognized\r\nFullyQualifiedErrorId : CommandNotFoundException"),
])
def test_ssh_missing_command_is_only_recognized_before_rpc_output(code, diagnostic):
    from harness_mux.compat import hmux_command_missing

    assert hmux_command_missing(b"", diagnostic, code)
    assert not hmux_command_missing(b'{"ok":false}', diagnostic, code)
    assert not hmux_command_missing(b"", diagnostic, 255)
    assert not hmux_command_missing(b"", b"sh: python: command not found", code)


@pytest.mark.parametrize("shared,identity,expected", [
    (False, "alice", "alice@A"), (False, "alice@origin", "alice@origin"), (True, "alice", "alice"),
])
async def test_mail_reply_command_roundtrip(tmp_path, monkeypatch, shared, identity, expected):
    import shlex

    remote, local = tmp_path / "B", tmp_path / "A"
    monkeypatch.setenv("HMUX_NODE", "alias")
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setenv("HMUX_STATE_DIR", str(local))
    monkeypatch.setenv("HMUX_BUS_DIR", str(local / "bus"))
    monkeypatch.setenv("HMUX_NODE_ID", "B")
    spec = NodeSpec(name="alias", target="example", state_dir=str(remote), bus_dir=str(remote / "bus"), bus="shared")
    registry = NodeRegistry(local_node_id="A", shared_bus=shared, local_bus="shared", nodes={"alias": spec})
    monkeypatch.setattr(NodeRegistry, "load", lambda **kw: registry)

    async def exchange(self, op, args, **kw):
        assert not shared
        return await rpc_mod.dispatch_rpc_request(self._build_envelope(
            op, args, sender=kw.get("sender"), request_id=kw.get("request_id")))

    monkeypatch.setattr(SshTransport, "call", exchange)

    async def run_cmd(*argv):
        return await cli.run(cli.parser().parse_args(list(argv)))

    async def send():
        return await run_cmd("mail", "send", "--as", identity, "--scope", "demo", "--new",
                             "--to", "bob", "--subject", "Review", "--request-id", "request")

    result = await send()
    route = "local" if shared else "alias"
    assert result["replyAddress"] == result["message"]["from"] == expected
    assert result["replyNode"] == route
    if not shared:
        assert result["node"] == "B"
    assert (await send())["deduplicated"]
    store = MailStore((local if shared else remote) / "bus")
    reply = await store.send(scope="demo", sender="bob", in_reply_to="m-1", body="Done")
    assert reply["message"]["to"] == [expected]
    check = shlex.split(result["checkCommand"])[1:]
    checked = await run_cmd(*check)
    assert checked["unreadCount"] == 1
    assert checked["effectiveReader"] == checked["reader"] == expected and checked["mailNode"] == route
    if not shared:
        assert (await store.check(scope="demo", reader="alice"))["unreadCount"] == 0
        with pytest.raises(ValueError):
            await store.ack(scope="demo", reader="alice", mail_id="m-2")
    ack = await run_cmd("--node", route, "mail", "ack", "--scope", "demo", "--as", expected, "--id", "m-2")
    assert ack["ackedCount"] == 1 and ack["effectiveReader"] == expected and ack["mailNode"] == route
    assert (await run_cmd(*check))["unreadCount"] == 0
