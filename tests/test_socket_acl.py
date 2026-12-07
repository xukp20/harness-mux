"""Cross-platform tests for socket ACL hardening, Windows parity, lock cancel, gc dry-run, and doctor."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import threading
import time

import pytest

from harness_mux import cli, inbox, runtime, socket_acl, state
from harness_mux.harnesses import base as harness_base


def _isolated_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(tmp_path / "runbase"))
    monkeypatch.delenv("CPR_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("HMUX_CONFIG_FILE", raising=False)
    monkeypatch.delenv("CPR_CONFIG_FILE", raising=False)
    monkeypatch.delenv("HMUX_STATE_DIR", raising=False)
    monkeypatch.delenv("CPR_STATE_DIR", raising=False)
    monkeypatch.delenv("HMUX_BUS_DIR", raising=False)
    monkeypatch.delenv("CPR_BUS_DIR", raising=False)
    monkeypatch.delenv("CODEX_APP_SERVER_SOCKET", raising=False)


def test_format_sid_labels_well_known_windows_principals():
    assert socket_acl.format_sid("S-1-5-18") == "NT AUTHORITY\\SYSTEM (S-1-5-18)"
    assert socket_acl.format_sid("S-1-5-32-544") == "BUILTIN\\Administrators (S-1-5-32-544)"
    assert socket_acl.format_sid("S-1-5-21-100-200-300-1001") == "S-1-5-21-100-200-300-1001"


def test_evaluate_windows_dacl_matches_native_codex_strict_predicate(tmp_path: Path):
    sid = "S-1-5-21-111-222-333-1001"
    valid_ace = {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": sid}

    # Exact match passes.
    ok = socket_acl.evaluate_windows_dacl(
        tmp_path, expected_sid=sid, owner_sid=sid, protected=True, null_dacl=False, aces=[valid_ace]
    )
    assert ok["private"] is True
    assert ok["unexpectedPrincipals"] == []

    # Read-only mask for current user must NOT pass.
    readonly = socket_acl.evaluate_windows_dacl(
        tmp_path,
        expected_sid=sid,
        owner_sid=sid,
        protected=True,
        null_dacl=False,
        aces=[{"type": 0x00, "flags": 0x03, "mask": 0x001200A9, "sid": sid}],
    )
    assert readonly["private"] is False
    assert any("mask" in item for item in readonly["unexpectedPrincipals"])

    # Missing OI|CI flags must NOT pass.
    bad_flags = socket_acl.evaluate_windows_dacl(
        tmp_path,
        expected_sid=sid,
        owner_sid=sid,
        protected=True,
        null_dacl=False,
        aces=[{"type": 0x00, "flags": 0x00, "mask": 0x001F01FF, "sid": sid}],
    )
    assert bad_flags["private"] is False
    assert any("flags" in item for item in bad_flags["unexpectedPrincipals"])

    # Split duplicate ACEs for current user must NOT pass.
    dup_aces = socket_acl.evaluate_windows_dacl(
        tmp_path,
        expected_sid=sid,
        owner_sid=sid,
        protected=True,
        null_dacl=False,
        aces=[valid_ace, valid_ace],
    )
    assert dup_aces["private"] is False
    assert any("multiple ACEs" in item for item in dup_aces["unexpectedPrincipals"])

    # Leftover SYSTEM and Administrators ACEs must NOT pass.
    extra = socket_acl.evaluate_windows_dacl(
        tmp_path,
        expected_sid=sid,
        owner_sid=sid,
        protected=True,
        null_dacl=False,
        aces=[
            valid_ace,
            {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-18"},
            {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-32-544"},
        ],
    )
    assert extra["private"] is False
    assert "NT AUTHORITY\\SYSTEM (S-1-5-18)" in extra["unexpectedPrincipals"]
    assert "BUILTIN\\Administrators (S-1-5-32-544)" in extra["unexpectedPrincipals"]

    # NULL DACL must NOT pass.
    null_res = socket_acl.evaluate_windows_dacl(
        tmp_path, expected_sid=sid, owner_sid=sid, protected=True, null_dacl=True, aces=[]
    )
    assert null_res["private"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode-bit semantics")
def test_posix_auto_repairs_loose_and_readonly_socket_directories(tmp_path: Path):
    for bad_mode, expected_fragment in ((0o755, "0o755"), (0o500, "0o500")):
        target = tmp_path / f"cpr-{bad_mode:o}"
        target.mkdir(mode=0o700)
        os.chmod(target, bad_mode)

        before = socket_acl.inspect_socket_directory(target)
        assert before["private"] is False
        assert any(expected_fragment in item for item in before["unexpectedPrincipals"])

        result = runtime.private_socket_directory(target)
        assert result["private"] is True
        assert result["repaired"] is True
        assert any(expected_fragment in item for item in result["removedPrincipals"])
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

        second = runtime.private_socket_directory(target)
        assert second["private"] is True
        assert second["repaired"] is False
        assert second["removedPrincipals"] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink check")
def test_symlink_and_regular_file_socket_directory_are_rejected(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)

    with pytest.raises(runtime.RuntimeFailure, match="symbolic link"):
        runtime.private_socket_directory(link)

    regular = tmp_path / "not-a-dir"
    regular.write_text("oops", encoding="utf-8")
    with pytest.raises(runtime.RuntimeFailure, match="not a directory"):
        runtime.private_socket_directory(regular)


def test_windows_junction_reparse_point_is_rejected(monkeypatch, tmp_path: Path):
    target = tmp_path / "cpr-junction"
    target.mkdir()

    class _FakeStat:
        st_mode = stat.S_IFDIR | 0o700
        st_file_attributes = 0x00000400 | 0x00000010

    monkeypatch.setattr(socket_acl, "_is_windows", lambda: True)
    real_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda self: _FakeStat() if self == target else real_lstat(self))

    inspected = socket_acl.inspect_socket_directory(target)
    assert inspected["private"] is False
    assert "junction" in (inspected["error"] or "")

    with pytest.raises(runtime.RuntimeFailure, match="junction"):
        runtime.private_socket_directory(target)


def test_windows_auto_repairs_legacy_explicit_system_and_admins_aces(monkeypatch, tmp_path: Path):
    target = tmp_path / "cpr-e1ee42deb8d6"
    target.mkdir()
    user_sid = "S-1-5-21-111-222-333-1001"

    state_box = {"repaired": False, "apply_calls": []}

    def fake_inspect(path: Path, expected_sid: str):
        assert expected_sid == user_sid
        aces = (
            [{"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": user_sid}]
            if state_box["repaired"]
            else [
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": user_sid},
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-18"},
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-32-544"},
            ]
        )
        return socket_acl.evaluate_windows_dacl(
            path,
            expected_sid=expected_sid,
            owner_sid=user_sid,
            protected=state_box["repaired"],
            null_dacl=False,
            aces=aces,
        )

    def fake_apply(path: Path, sid: str, *, set_owner: bool = False):
        state_box["apply_calls"].append((path, sid, set_owner))
        state_box["repaired"] = True

    monkeypatch.setattr(socket_acl, "_is_windows", lambda: True)
    monkeypatch.setattr(socket_acl, "_windows_current_user_sid", lambda: user_sid)
    monkeypatch.setattr(socket_acl, "_windows_inspect_acl", fake_inspect)
    monkeypatch.setattr(socket_acl, "_windows_apply_private_acl", fake_apply)

    report = runtime.private_socket_directory(target)
    assert report["private"] is True
    assert report["repaired"] is True
    assert report["removedPrincipals"] == [
        "NT AUTHORITY\\SYSTEM (S-1-5-18)",
        "BUILTIN\\Administrators (S-1-5-32-544)",
    ]
    assert state_box["apply_calls"] == [(target, user_sid, False)]


def test_windows_new_directory_hardening_is_not_flagged_as_legacy_repair(monkeypatch, tmp_path: Path):
    target = tmp_path / "cpr-brand-new"
    user_sid = "S-1-5-21-111-222-333-1001"
    hardened = {"done": False}

    def fake_inspect(path: Path, expected_sid: str):
        aces = (
            [{"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": user_sid}]
            if hardened["done"]
            else [
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": user_sid},
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-18"},
            ]
        )
        return socket_acl.evaluate_windows_dacl(
            path,
            expected_sid=expected_sid,
            owner_sid=user_sid,
            protected=hardened["done"],
            null_dacl=False,
            aces=aces,
        )

    def fake_apply(path: Path, sid: str, *, set_owner: bool = False):
        hardened["done"] = True

    monkeypatch.setattr(socket_acl, "_is_windows", lambda: True)
    monkeypatch.setattr(socket_acl, "_windows_current_user_sid", lambda: user_sid)
    monkeypatch.setattr(socket_acl, "_windows_inspect_acl", fake_inspect)
    monkeypatch.setattr(socket_acl, "_windows_apply_private_acl", fake_apply)

    report = runtime.private_socket_directory(target)
    assert report["private"] is True
    assert report["repaired"] is False
    assert report["removedPrincipals"] == []


def test_windows_unrepairable_acl_raises_actionable_error_and_doctor_survives(monkeypatch, tmp_path: Path):
    _isolated_env(monkeypatch, tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    fake_bin = tmp_path / "fake-codex"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        fake_bin.chmod(0o755)

    user_sid = "S-1-5-21-111-222-333-1001"

    def always_exposed(path: Path, expected_sid: str):
        return socket_acl.evaluate_windows_dacl(
            path,
            expected_sid=expected_sid,
            owner_sid="S-1-5-32-544",
            protected=False,
            null_dacl=False,
            aces=[
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": user_sid},
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-18"},
                {"type": 0x00, "flags": 0x03, "mask": 0x001F01FF, "sid": "S-1-5-32-544"},
            ],
        )

    def denied_apply(path: Path, sid: str, *, set_owner: bool = False):
        raise OSError(5, "SetNamedSecurityInfoW failed (Win32 error 5)")

    monkeypatch.setattr(socket_acl, "_is_windows", lambda: True)
    monkeypatch.setattr(socket_acl, "_windows_current_user_sid", lambda: user_sid)
    monkeypatch.setattr(socket_acl, "_windows_inspect_acl", always_exposed)
    monkeypatch.setattr(socket_acl, "_windows_apply_private_acl", denied_apply)

    with pytest.raises(runtime.RuntimeFailure) as exc_info:
        runtime.Runtime(home=home, binary=str(fake_bin))
    msg = str(exc_info.value)
    assert "NT AUTHORITY\\SYSTEM (S-1-5-18)" in msg
    assert "BUILTIN\\Administrators (S-1-5-32-544)" in msg
    assert "HMUX_RUNTIME_DIR" in msg

    args = cli.parser().parse_args(
        ["--home", str(home), "--binary", str(fake_bin), "doctor"]
    )
    out = asyncio.run(cli.run(args))
    sec = out["runtimeDirectorySecurity"]
    assert sec["private"] is False
    assert sec["repaired"] is False
    assert "NT AUTHORITY\\SYSTEM (S-1-5-18)" in sec["unexpectedPrincipals"]
    assert any("NT AUTHORITY\\SYSTEM (S-1-5-18)" in w for w in out.get("warnings", []))
    assert any("Default Codex App control socket" in w for w in out.get("warnings", []))


def test_doctor_survives_regular_file_blocking_runtime_dir_and_missing_binary(monkeypatch, tmp_path: Path):
    _isolated_env(monkeypatch, tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    # Create a file where HMUX_RUNTIME_DIR itself lives so mkdir fails with FileExistsError/OSError.
    blocker = tmp_path / "runbase"
    blocker.write_text("file-blocker", encoding="utf-8")

    monkeypatch.setattr(runtime, "discover_binary", lambda *a, **k: (_ for _ in ()).throw(runtime.RuntimeFailure("missing")))

    args = cli.parser().parse_args(["--home", str(home), "doctor"])
    out = asyncio.run(cli.run(args))
    assert out["runtimeDirectorySecurity"]["private"] is False
    assert out.get("warnings")


@pytest.mark.skipif(os.name == "nt", reason="POSIX doctor auto-repair integration test")
def test_doctor_reports_auto_repaired_legacy_runtime_dir_and_read_only_app_parent(monkeypatch, tmp_path: Path):
    _isolated_env(monkeypatch, tmp_path)
    home = tmp_path / "codex-home"
    app_dir = home / "app-server-control"
    app_dir.mkdir(parents=True)
    os.chmod(app_dir, 0o755)
    fake_bin = tmp_path / "fake-codex"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    probe_rt = runtime.Runtime(home=home, binary=str(fake_bin))
    os.chmod(probe_rt.run, 0o755)

    args = cli.parser().parse_args(
        ["--home", str(home), "--binary", str(fake_bin), "doctor"]
    )
    out = asyncio.run(cli.run(args))
    sec = out["runtimeDirectorySecurity"]
    assert sec["private"] is True
    assert sec["repaired"] is True
    assert any("0o755" in item for item in sec["removedPrincipals"])
    assert stat.S_IMODE(probe_rt.run.stat().st_mode) == 0o700
    assert any("Default Codex App control socket" in w for w in out.get("warnings", []))
    assert any("permissions broader than 0700" in w for w in out.get("warnings", []))
    # Must remain read-only for Codex App's own directory.
    assert stat.S_IMODE(app_dir.stat().st_mode) == 0o755


def test_windows_npm_wrapper_resolves_to_native_codex_exe(tmp_path: Path):
    npm_root = tmp_path / "npm"
    npm_root.mkdir()
    wrapper = npm_root / "codex.cmd"
    wrapper.write_text("@ECHO off\nnode \"%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js\" %*\n", encoding="utf-8")
    native_exe = npm_root / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "codex" / "codex.exe"
    native_exe.parent.mkdir(parents=True)
    native_exe.write_bytes(b"MZ")

    resolved = runtime._resolve_windows_native_codex(wrapper)
    assert resolved == native_exe


def test_safe_link_target_falls_back_to_absolute_on_cross_drive_value_error(monkeypatch, tmp_path: Path):
    target = tmp_path / "skills" / "agent-mailbox"
    target.mkdir(parents=True)
    parent = tmp_path / "other"

    def raise_value_error(*_args, **_kwargs):
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", raise_value_error)
    assert harness_base.safe_link_target(target, parent) == str(target.resolve())


def test_locked_releases_lock_even_on_double_cancellation(monkeypatch, tmp_path: Path):
    lock_path = tmp_path / "double-cancel.lock"
    entered = threading.Event()
    unblock = threading.Event()
    released = threading.Event()

    orig_acquire = state.FileLock.acquire
    orig_release = state.FileLock.release

    def slow_acquire(self):
        entered.set()
        unblock.wait(5)
        return orig_acquire(self)

    def tracked_release(self):
        try:
            return orig_release(self)
        finally:
            released.set()

    monkeypatch.setattr(state.FileLock, "acquire", slow_acquire)
    monkeypatch.setattr(state.FileLock, "release", tracked_release)

    async def scenario():
        async def waiter():
            async with state.locked(lock_path, timeout=5):
                await asyncio.sleep(10)

        t = asyncio.create_task(waiter())
        while not entered.is_set():
            await asyncio.sleep(0.01)
        # First cancel interrupts initial shield; second cancel interrupts cleanup wait.
        t.cancel()
        await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        unblock.set()
        for _ in range(100):
            if released.is_set():
                break
            await asyncio.sleep(0.02)
        assert released.is_set()

    asyncio.run(scenario())


def test_gc_dry_run_creates_no_lock_files_or_bus_only_state_dirs(monkeypatch, tmp_path: Path):
    _isolated_env(monkeypatch, tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    bus_dir = tmp_path / "bus"
    store = inbox.InboxStore(bus_dir, tmp_path / "doorbells")
    events_file = store.events_path("alerts")
    events_file.parent.mkdir(parents=True)
    old_row = {"id": "ibx:1", "seq": 1, "ts": 100.0, "channel": "alerts", "kind": "info", "summary": "old"}
    events_file.write_text(json.dumps(old_row) + "\n", encoding="utf-8")
    store.meta_path("alerts").write_text(
        json.dumps({"channel": "alerts", "lastSeq": 1, "updatedAt": 100.0}),
        encoding="utf-8",
    )

    res = store.trim_before("alerts", cutoff_ts=time.time(), dry_run=True)
    assert res["removedEvents"] == 1
    assert not store.lock_path("alerts").exists()

    # Bus-only gc --dry-run must not create missing state directories or lock files.
    missing_state = tmp_path / "never-created-state"
    args = cli.parser().parse_args([
        "--home", str(home),
        "--state-dir", str(missing_state),
        "--bus-dir", str(bus_dir),
        "gc", "--bus-only", "--dry-run", "--trim-inbox-days", "1",
    ])
    gc_out = asyncio.run(cli.run(args))
    assert gc_out["dryRun"] is True
    assert not missing_state.exists()
    assert not store.lock_path("alerts").exists()


@pytest.mark.skipif(os.name != "nt", reason="Real Windows ACL, junction, and shared-read verification")
def test_real_windows_repairs_explicit_system_admins_rejects_junction_and_shares_reads(tmp_path: Path):
    # 1. Reproduce the exact user bug: explicit SYSTEM + Administrators ACEs on an existing dir.
    legacy = tmp_path / "cpr-e1ee42deb8d6"
    legacy.mkdir()
    subprocess.run(
        ["icacls", str(legacy), "/inheritance:r",
         "/grant:r", "*S-1-5-18:(OI)(CI)F",
         "/grant:r", "*S-1-5-32-544:(OI)(CI)F",
         "/grant:r", f"*{socket_acl._windows_current_user_sid()}:(OI)(CI)F"],
        check=True,
        capture_output=True,
        text=True,
    )
    before = socket_acl.inspect_socket_directory(legacy)
    assert before["private"] is False
    assert "NT AUTHORITY\\SYSTEM (S-1-5-18)" in before["unexpectedPrincipals"]
    assert "BUILTIN\\Administrators (S-1-5-32-544)" in before["unexpectedPrincipals"]

    repaired = runtime.private_socket_directory(legacy)
    assert repaired["private"] is True
    assert repaired["repaired"] is True
    assert "NT AUTHORITY\\SYSTEM (S-1-5-18)" in repaired["removedPrincipals"]
    assert "BUILTIN\\Administrators (S-1-5-32-544)" in repaired["removedPrincipals"]

    # Double-check with real icacls output that neither SYSTEM nor Administrators remain.
    icacls_out = subprocess.run(["icacls", str(legacy)], check=True, capture_output=True, text=True).stdout
    assert "NT AUTHORITY\\SYSTEM" not in icacls_out
    assert "BUILTIN\\Administrators" not in icacls_out

    # 2. Real NTFS junction must be rejected.
    target = tmp_path / "real-target"
    target.mkdir()
    junction = tmp_path / "cpr-junction"
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         f"New-Item -ItemType Junction -Path '{junction}' -Target '{target}' | Out-Null"],
        check=True,
        capture_output=True,
        text=True,
    )
    with pytest.raises(runtime.RuntimeFailure, match="junction"):
        runtime.private_socket_directory(junction)

    # 3. Concurrent read_json + atomic_json must not hit sharing violations.
    shared_file = tmp_path / "concurrent.json"
    state.atomic_json(shared_file, {"seq": 0})
    errors: list[Exception] = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                data = state.read_json(shared_file)
                assert isinstance(data, dict)
            except Exception as err:
                errors.append(err)
                break

    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(1, 51):
            state.atomic_json(shared_file, {"seq": i})
    finally:
        stop.set()
        t.join(timeout=5)
    assert errors == []
