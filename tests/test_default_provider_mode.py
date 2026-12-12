"""Tests for 2-mode defaultProviderMode (managed / app-only + legacy auto alias), Windows hardening, thread routing, and stop safety."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_mux import cli, config, runtime, tasks
from harness_mux.transport import TransportError


def _iso(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(tmp_path / "runbase"))
    for key in (
        "CPR_RUNTIME_DIR",
        "HMUX_CONFIG_FILE",
        "CPR_CONFIG_FILE",
        "HMUX_STATE_DIR",
        "CPR_STATE_DIR",
        "HMUX_BUS_DIR",
        "CPR_BUS_DIR",
        "HMUX_DEFAULT_PROVIDER_MODE",
        "CPR_DEFAULT_PROVIDER_MODE",
        "CODEX_APP_SERVER_SOCKET",
    ):
        monkeypatch.delenv(key, raising=False)


def _fake_bin(tmp_path: Path) -> Path:
    b = tmp_path / ("codex.exe" if os.name == "nt" else "codex")
    b.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        b.chmod(0o755)
    return b


def test_config_set_unset_env_and_home_override_preserve_default_provider_mode(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "custom-home"
    home.mkdir()
    fb = _fake_bin(tmp_path)

    # Default is managed.
    rt0 = runtime.Runtime(home=home, binary=str(fb))
    assert rt0.default_provider_mode == "managed"

    # Persist app-only via CLI config set; --home must STILL honor it.
    res = asyncio.run(cli.run(cli.parser().parse_args(["config", "set", "--default-provider-mode", "app-only"])))
    assert res["defaultProviderMode"] == "app-only"

    shown = asyncio.run(cli.run(cli.parser().parse_args(["config", "show"])))
    assert shown["defaultProviderMode"] == "app-only"
    assert "defaultProviderMode: app-only" in config.format_config_text(shown)

    rt_home = runtime.Runtime(home=home, binary=str(fb))
    assert rt_home.default_provider_mode == "app-only"

    # Legacy `auto` via CLI normalizes to `managed`.
    res_legacy = asyncio.run(cli.run(cli.parser().parse_args(["config", "set", "--default-provider-mode", "auto"])))
    assert res_legacy["defaultProviderMode"] == "managed"

    # Environment variable overrides config file (including legacy CPR_ alias and `auto` -> `managed`).
    monkeypatch.setenv("HMUX_DEFAULT_PROVIDER_MODE", "app-only")
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "app-only"
    monkeypatch.delenv("HMUX_DEFAULT_PROVIDER_MODE")
    monkeypatch.setenv("CPR_DEFAULT_PROVIDER_MODE", "auto")
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "managed"
    monkeypatch.delenv("CPR_DEFAULT_PROVIDER_MODE")

    # Legacy config file with raw `"auto"` reports normalized `"managed"` and raw `"auto"`.
    cfg = config.default_config_path()
    cfg.write_text('{"defaultProviderMode": "auto"}\n', encoding="utf-8")
    shown_legacy = asyncio.run(cli.run(cli.parser().parse_args(["config", "show"])))
    assert shown_legacy["configuredDefaultProviderMode"] == "auto"
    assert shown_legacy["defaultProviderMode"] == "managed"

    # Unset restores default `managed`.
    unset = asyncio.run(cli.run(cli.parser().parse_args(["config", "unset", "--default-provider-mode"])))
    assert unset["cleared"] is True
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "managed"


def test_bus_only_commands_ignore_invalid_default_provider_mode(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    cfg = config.default_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('{"defaultProviderMode": "bogus-mode"}\n', encoding="utf-8")
    bus = tmp_path / "bus"

    # Pure Layer 2 bus command succeeds even with malformed defaultProviderMode.
    out = asyncio.run(
        cli.run(cli.parser().parse_args(["--bus-dir", str(bus), "mail", "check", "--as", "alice"]))
    )
    assert out["unreadCount"] == 0

    # Non-bus Codex runtime rejects the malformed setting cleanly.
    with pytest.raises(config.ConfigError, match="defaultProviderMode"):
        runtime.Runtime(home=tmp_path / "h", binary=str(_fake_bin(tmp_path)))


def test_profile_default_provider_is_not_clobbered_when_app_goes_offline(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        'profile = "work"\n[profiles.work]\nmodel_provider = "codeg"\n'
        '[model_providers.codeg]\nname = "Codeg"\n',
        encoding="utf-8",
    )
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="app-only")
    assert rt.configured_default_provider == "codeg"
    assert rt.default_provider == "codeg"

    app_online = {"yes": True}

    async def fake_app():
        if app_online["yes"]:
            rt._app_provider = "openai"
            rt._app_checked = True
            return runtime.Endpoint("openai", rt.app_socket, rt.binary)
        raise TransportError("app offline")

    monkeypatch.setattr(rt, "app", fake_app)

    ep_online = asyncio.run(rt.endpoint(None))
    assert ep_online.provider == "openai"
    assert rt.configured_default_provider == "codeg"

    # App drops offline: implicit default falls back to profile's `codeg`, NOT stale `openai`.
    app_online["yes"] = False
    with pytest.raises(runtime.RuntimeFailure, match="Default App endpoint unavailable for codeg"):
        asyncio.run(rt.endpoint(None))
    assert rt.default_provider == "codeg"


def test_managed_mode_allows_stdio_desktop_and_blocks_only_matching_unix_daemon(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="managed")

    async def offline_app():
        raise TransportError("no app socket")

    monkeypatch.setattr(rt, "app", offline_app)

    # Case 1: External unix-daemon bound to our exact app_socket -> block to prevent split-brain.
    monkeypatch.setattr(
        rt,
        "_detect_external_codex_app",
        lambda: (
            [{"pid": 9999, "kind": "unix-daemon", "name": "codex.exe", "socket": rt._normalize_unix_socket_path(rt.app_socket)}],
            True,
        ),
    )
    with pytest.raises(runtime.RuntimeFailure, match="PID 9999"):
        asyncio.run(rt.endpoint("openai", start=True))

    # Case 2: Windows Desktop private stdio:// child + ChatGPT.exe + unrelated unix socket -> MUST allow managed launch!
    monkeypatch.setattr(
        rt,
        "_detect_external_codex_app",
        lambda: ([
            {"pid": 44476, "kind": "stdio-desktop", "name": "codex.exe", "socket": None},
            {"pid": 53568, "kind": "desktop-app", "name": "ChatGPT.exe", "socket": None},
            {"pid": 77777, "kind": "unix-daemon", "name": "codex.exe", "socket": str(tmp_path / "other.sock")},
        ], True),
    )
    launched = {"called": False}

    def fake_popen(*_args, **_kwargs):
        launched["called"] = True
        raise RuntimeError("stop-before-real-spawn")

    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
    with pytest.raises(RuntimeError, match="stop-before-real-spawn"):
        asyncio.run(rt.endpoint("openai", start=True))
    assert launched["called"] is True

    # Case 3: Incomplete process inspection (certain=False) does NOT block managed launch.
    launched["called"] = False
    monkeypatch.setattr(rt, "_detect_external_codex_app", lambda: ([], False))
    with pytest.raises(RuntimeError, match="stop-before-real-spawn"):
        asyncio.run(rt.endpoint("openai", start=True))
    assert launched["called"] is True


def test_detect_external_codex_app_filters_proxy_other_home_and_catches_real_app(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="auto")

    my_uid = os.getuid() if hasattr(os, "getuid") else None

    class FakeProc:
        def __init__(self, pid, name, exe, cmdline, env_home=None):
            self.pid = pid
            self.info = {"pid": pid, "name": name, "exe": exe, "cmdline": cmdline, "create_time": 100.0}
            self._env = {"CODEX_HOME": str(env_home)} if env_home else {}

        def uids(self):
            return SimpleNamespace(real=my_uid)

        def environ(self):
            return self._env

    procs = [
        # Proxy client must be ignored.
        FakeProc(2001, "codex", "/usr/bin/codex", ["codex", "app-server", "proxy", "--sock", "/tmp/a.sock"]),
        # Different CODEX_HOME must be ignored.
        FakeProc(2002, "codex", "/usr/bin/codex", ["codex", "app-server"], env_home=other_home),
        # Ordinary TUI CLI must be ignored.
        FakeProc(2003, "codex", "/usr/bin/codex", ["codex", "exec", "hello"]),
        # Same-home stdio app-server must be classified as stdio-desktop.
        FakeProc(2004, "codex", "/usr/bin/codex", ["codex", "app-server"], env_home=home),
        # Windows Desktop App main exe (Codex.exe and Store ChatGPT.exe) must be detected.
        FakeProc(2005, "Codex.exe", r"C:\Users\u\AppData\Local\OpenAI\Codex\Codex.exe", [r"C:\Users\u\AppData\Local\OpenAI\Codex\Codex.exe"]),
        FakeProc(2006, "ChatGPT.exe", r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe", [r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe"]),
        # Electron renderer helper child must be skipped.
        FakeProc(2007, "ChatGPT.exe", r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe", [r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe", "--type=renderer"]),
        # Standalone unix daemon must be classified as unix-daemon.
        FakeProc(2008, "codex.exe", r"C:\codex\codex.exe", [r"C:\codex\codex.exe", "app-server", "--listen", "unix://", "--managed-daemon"], env_home=home),
        # Separate ChatGPT Desktop app (non-Codex) must be ignored.
        FakeProc(2009, "ChatGPT.exe", r"C:\Program Files\WindowsApps\OpenAI.ChatGPT-Desktop_1.0_x64__abc\app\ChatGPT.exe", [r"C:\Program Files\WindowsApps\OpenAI.ChatGPT-Desktop_1.0_x64__abc\app\ChatGPT.exe"]),
    ]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: procs)
    matches, certain = rt._detect_external_codex_app()
    assert certain is True
    by_pid = {m["pid"]: m for m in matches}
    assert set(by_pid) == {2004, 2005, 2006, 2008}
    assert by_pid[2004]["kind"] == "stdio-desktop"
    assert by_pid[2005]["kind"] == "desktop-app"
    assert by_pid[2006]["kind"] == "desktop-app"
    assert by_pid[2008]["kind"] == "unix-daemon" and by_pid[2008]["socket"] == rt._normalize_unix_socket_path(rt.app_socket)

    # Unreadable cmdline on a codex candidate marks certain=False.
    monkeypatch.setattr(
        runtime.psutil,
        "process_iter",
        lambda _attrs: [FakeProc(2010, "codex.exe", "", None)],
    )
    matches2, certain2 = rt._detect_external_codex_app()
    assert matches2 == []
    assert certain2 is False


def test_dual_endpoint_thread_routing_stop_pagination_and_doctor_warning(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="managed")

    app_ep = runtime.Endpoint("openai", rt.app_socket, rt.binary, owned=False)
    managed_sock = str(rt.run / (runtime.key("openai")[:12] + ".sock"))
    managed_ep = runtime.Endpoint("openai", managed_sock, rt.binary, owned=True, pid=55555)

    # Persist owned record for default provider.
    runtime.atomic_json(
        rt.record_path("openai"),
        {"provider": "openai", "socket": managed_sock, "binary": rt.binary, "owned": True, "pid": 55555, "created": 123.0},
    )
    monkeypatch.setattr(rt, "process_matches", lambda rec: bool(rec and rec.get("pid") == 55555))

    async def fake_app():
        rt._app_provider = "openai"
        rt._app_checked = True
        return app_ep

    async def fake_probe(ep):
        return ep

    loaded_map = {
        app_ep.socket: {"thr-app", "thr-both"},
        managed_ep.socket: {"thr-managed", "thr-both"},
    }

    async def fake_loaded(ep):
        return set(loaded_map[ep.socket])

    monkeypatch.setattr(rt, "app", fake_app)
    monkeypatch.setattr(rt, "_probe", fake_probe)
    monkeypatch.setattr(rt, "loaded_threads", fake_loaded)

    # Existing thread loaded only on managed stays routed to managed even when App is online!
    assert asyncio.run(rt.endpoint_for_thread("openai", "thr-managed")).socket == managed_sock
    # Existing thread loaded only on App routes to App.
    assert asyncio.run(rt.endpoint_for_thread("openai", "thr-app")).socket == app_ep.socket
    # Thread loaded in both raises an explicit ownership conflict.
    with pytest.raises(runtime.RuntimeFailure, match="loaded in both"):
        asyncio.run(rt.endpoint_for_thread("openai", "thr-both"))

    # Doctor detects split-brain dual endpoints for the default provider (even when filtered).
    report = asyncio.run(
        runtime.build_doctor_report(rt, tasks.Tasks(rt), version="0.7.0", provider="other-none", include_app_checks=True)
    )
    assert report["defaultProviderMode"] == "managed"
    assert any("Both the Codex App and an owned managed server are running" in w for w in report.get("warnings", []))

    # Paginated loaded_threads check inside stop(): page 2 has an active turn -> refuses stop!
    class FakeRpcClient:
        async def request(self, method, params):
            if method == "thread/loaded/list":
                if not params.get("cursor"):
                    return {"data": ["thr-idle"], "nextCursor": "p2"}
                return {"data": ["thr-busy"], "nextCursor": None}
            if method == "thread/read":
                status = "inProgress" if params["threadId"] == "thr-busy" else "completed"
                return {"thread": {"id": params["threadId"], "turns": [{"status": status}]}}
            raise AssertionError(method)

    @asynccontextmanager
    async def fake_rpc(self, timeout=15):
        yield FakeRpcClient()

    monkeypatch.setattr(runtime.Endpoint, "rpc", fake_rpc)
    # Restore real loaded_threads so pagination itself is exercised!
    monkeypatch.setattr(rt, "loaded_threads", runtime.Runtime.loaded_threads.__get__(rt, runtime.Runtime))
    with pytest.raises(runtime.RuntimeFailure, match="active tasks"):
        asyncio.run(rt.stop("openai"))

    # Without an owned managed record, stop("openai") still refuses to touch the external App.
    rt.record_path("openai").unlink()
    with pytest.raises(runtime.RuntimeFailure, match="never stopped"):
        asyncio.run(rt.stop("openai"))


def test_app_server_cmdline_subcommand_and_uids_access_denied(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="auto")

    # Actual subcommand parsing & transport classification.
    assert rt._is_app_server_cmdline(["codex", "exec", "app-server"]) is False
    assert rt._is_app_server_cmdline(["codex", "app-server", "proxy", "--sock", "/tmp/x"]) is False
    assert rt._is_app_server_cmdline(["codex", "app-server", "daemon", "start"]) is False
    assert rt._classify_app_server_cmdline(["codex", "-c", 'model_provider="openai"', "app-server"]) == ("stdio", None)
    assert rt._classify_app_server_cmdline(["codex", "--profile", "work", "app-server", "--listen", "unix:///tmp/x"])[0] == "unix"
    assert rt._classify_app_server_cmdline(["codex", "app-server", "--listen=unix:///tmp/y"])[0] == "unix"
    assert rt._classify_app_server_cmdline(["codex", "app-server", "--listen", "unix://", "--managed-daemon"]) == ("unix", None)
    assert rt._classify_app_server_cmdline(["codex", "app-server", "--listen", "ws://127.0.0.1:9999"]) == ("ws", None)

    # If uids() raises AccessDenied on a Codex-looking candidate (on POSIX), scan must mark certain=False.
    if hasattr(os, "getuid"):
        class DeniedUidProc:
            pid = 3001
            info = {
                "pid": 3001,
                "name": "codex",
                "exe": "/usr/bin/codex",
                "cmdline": ["codex", "app-server"],
                "create_time": 100.0,
            }

            def uids(self):
                raise runtime.psutil.AccessDenied(pid=3001)

            def environ(self):
                return {}

        monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: [DeniedUidProc()])
        matches, certain = rt._detect_external_codex_app()
        assert matches == []
        assert certain is False


def test_resolve_ensure_catalog_cold_starts_managed_default_server(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="auto")
    tk = tasks.Tasks(rt)

    started = []
    catalog_ready = {"yes": False}

    async def fake_catalogs():
        if not catalog_ready["yes"]:
            raise runtime.RuntimeFailure("No reachable Codex App or managed provider server.")
        return [runtime.Endpoint("openai", str(tmp_path / "m.sock"), rt.binary, owned=True)]

    async def fake_endpoint(provider=None, start=True):
        started.append((provider, start))
        catalog_ready["yes"] = True
        return runtime.Endpoint(provider or "openai", str(tmp_path / "m.sock"), rt.binary, owned=True)

    class FakeCatalogRpc:
        async def request(self, method, params):
            assert method == "thread/read"
            return {"thread": {"id": params["threadId"], "name": "cold-thread", "modelProvider": "openai"}}

    @asynccontextmanager
    async def fake_rpc(self, timeout=15):
        yield FakeCatalogRpc()

    monkeypatch.setattr(tk, "catalogs", fake_catalogs)
    monkeypatch.setattr(rt, "endpoint", fake_endpoint)
    monkeypatch.setattr(runtime.Endpoint, "rpc", fake_rpc)

    # Read-only resolve (ensure_catalog=False) does NOT auto-start a server.
    with pytest.raises(runtime.RuntimeFailure, match="No reachable Codex App"):
        asyncio.run(tk.resolve(thread="thr-cold-1", ensure_catalog=False))
    assert started == []

    # Mutating resolve (ensure_catalog=True) cold-starts the managed default server in auto mode.
    row_cold = asyncio.run(tk.resolve(thread="thr-cold-1", ensure_catalog=True))
    assert row_cold["id"] == "thr-cold-1"
    assert started == [(None, True)]

    # In app-only mode without explicit provider, ensure_catalog=True must NOT call endpoint(start=True).
    rt_app = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="app-only")
    tk_app = tasks.Tasks(rt_app)
    started_app = []

    async def always_no_catalog():
        raise runtime.RuntimeFailure("No reachable Codex App or managed provider server.")

    async def fake_endpoint_app(provider=None, start=True):
        started_app.append((provider, start))
        return runtime.Endpoint(provider or "openai", str(tmp_path / "m.sock"), rt_app.binary, owned=True)

    monkeypatch.setattr(tk_app, "catalogs", always_no_catalog)
    monkeypatch.setattr(rt_app, "endpoint", fake_endpoint_app)
    with pytest.raises(runtime.RuntimeFailure, match="No reachable Codex App"):
        asyncio.run(tk_app.resolve(thread="thr-cold-1", ensure_catalog=True))
    assert started_app == []


def test_doctor_warns_on_windows_elevation_and_existing_unreachable_socket(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    sock = home / "app-server-control" / "app-server-control.sock"
    sock.parent.mkdir(parents=True)
    sock.write_text("", encoding="utf-8")

    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), app_socket=str(sock), default_provider_mode="managed")

    async def offline_app():
        raise TransportError("cannot reach socket")

    monkeypatch.setattr(rt, "app", offline_app)
    monkeypatch.setattr(runtime, "windows_is_elevated", lambda: True)

    report = asyncio.run(runtime.build_doctor_report(rt, tasks.Tasks(rt), version="0.7.0", include_app_checks=True))
    assert report["elevated"] is True
    warnings = report.get("warnings", [])
    assert any("non-elevated" in w for w in warnings)
    assert any("exists on disk but is unreachable" in w for w in warnings)


def test_discover_windows_binary_skips_gui_and_empty_localappdata(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    store_exe = tmp_path / "store" / "app" / "resources" / "codex.exe"
    store_exe.parent.mkdir(parents=True)
    store_exe.write_text("", encoding="utf-8")

    # Place a decoy CLI in cwd to prove empty LOCALAPPDATA never falls back to Path(".").
    cwd_decoy = tmp_path / "OpenAI" / "Codex" / "bin" / "codex.exe"
    cwd_decoy.parent.mkdir(parents=True)
    cwd_decoy.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setenv("LOCALAPPDATA", "")
    monkeypatch.setattr(runtime, "_discover_windows_store_codex", lambda: store_exe)
    assert runtime._discover_windows_binary(home=home) == store_exe

    # Also verify %LOCALAPPDATA%\OpenAI\Codex\Codex.exe (Desktop GUI) is ignored in favor of MSIX CLI.
    local_root = tmp_path / "localappdata"
    gui_exe = local_root / "OpenAI" / "Codex" / "Codex.exe"
    gui_exe.parent.mkdir(parents=True)
    gui_exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_root))
    assert runtime._discover_windows_binary(home=home) == store_exe

    # A real nested CLI binary under LOCALAPPDATA\OpenAI\Codex\bin is still selected.
    nested_cli = local_root / "OpenAI" / "Codex" / "bin" / "codex.exe"
    nested_cli.parent.mkdir(parents=True)
    nested_cli.write_text("", encoding="utf-8")
    assert runtime._discover_windows_binary(home=home) == nested_cli


def test_app_only_blocks_both_provider_mismatch_and_existing_managed_thread(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="app-only")

    # Bypass 1: App is reachable on a different provider; requesting configured default 'openai' must fail in app-only.
    other_app = runtime.Endpoint("other-provider", rt.app_socket, rt.binary, owned=False)

    async def app_other_provider():
        return other_app

    started = []

    async def forbid_managed(*args, **kwargs):
        started.append((args, kwargs))
        return runtime.Endpoint("openai", str(tmp_path / "m.sock"), rt.binary, owned=True)

    monkeypatch.setattr(rt, "app", app_other_provider)
    monkeypatch.setattr(rt, "_managed_endpoint", forbid_managed)
    with pytest.raises(runtime.RuntimeFailure, match="defaultProviderMode=app-only"):
        asyncio.run(rt.endpoint("openai", start=True))
    assert started == []

    # Bypass 2: App is unreachable, an old managed 'openai' server exists; endpoint_for_thread must enforce app-only.
    managed_ep = runtime.Endpoint("openai", str(rt.run / "old.sock"), rt.binary, owned=True, pid=os.getpid())

    async def offline_app():
        raise TransportError("app offline")

    async def live_managed(provider):
        return managed_ep if provider == "openai" else None

    monkeypatch.setattr(rt, "app", offline_app)
    monkeypatch.setattr(rt, "_owned_managed_for_provider", live_managed)
    with pytest.raises(runtime.RuntimeFailure, match="defaultProviderMode=app-only"):
        asyncio.run(rt.endpoint_for_thread("openai", "thr-old", start=True))


def test_endpoint_for_thread_uses_healthy_app_when_managed_is_unreachable(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="managed")
    app_ep = runtime.Endpoint("openai", rt.app_socket, rt.binary, owned=False)

    async def hung_managed(provider):
        raise runtime.RuntimeFailure(f"Managed {provider} process is alive but unreachable; inspect server status")

    async def live_app():
        return app_ep

    async def fake_loaded(ep):
        assert ep is app_ep
        return {"thr-on-app"}

    monkeypatch.setattr(rt, "_owned_managed_for_provider", hung_managed)
    monkeypatch.setattr(rt, "app", live_app)
    monkeypatch.setattr(rt, "loaded_threads", fake_loaded)

    assert asyncio.run(rt.endpoint_for_thread("openai", "thr-on-app")) is app_ep
    with pytest.raises(runtime.RuntimeFailure, match="alive but unreachable"):
        asyncio.run(rt.endpoint_for_thread("openai", "thr-unknown-owner"))


def test_conflicting_unix_daemon_respects_home_and_explicit_socket_path(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    isolated_home = tmp_path / "isolated-codex"
    isolated_home.mkdir()
    custom_sock = isolated_home / "app-server-control" / "app-server-control.sock"
    rt = runtime.Runtime(home=isolated_home, binary=str(_fake_bin(tmp_path)), app_socket=str(custom_sock))

    class FakeProc:
        def __init__(self, pid, cmdline, environ):
            self.pid = pid
            self._environ = environ
            self.info = {
                "pid": pid,
                "name": "codex",
                "exe": "/usr/bin/codex",
                "cmdline": cmdline,
                "create_time": 100.0,
            }

        def uids(self):
            return type("U", (), {"real": os.getuid() if hasattr(os, "getuid") else 0})()

        def environ(self):
            return dict(self._environ)

    # Host daemon using default ~/.codex (no CODEX_HOME in env, implicit --listen unix://) must NOT block isolated_home.
    host_daemon = FakeProc(5001, ["codex", "app-server", "--listen", "unix://"], {})
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: [host_daemon])
    assert rt._conflicting_app_socket_daemons() == []

    # External daemon explicitly listening on custom_sock MUST block even if its CODEX_HOME differs.
    other_home = tmp_path / "other-home"
    explicit_conflict = FakeProc(
        5002,
        ["codex", "app-server", "--listen", f"unix://{custom_sock}"],
        {"CODEX_HOME": str(other_home)},
    )
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: [explicit_conflict])
    conflicts = rt._conflicting_app_socket_daemons()
    assert [c["pid"] for c in conflicts] == [5002]


def test_managed_endpoint_refuses_to_unlink_configured_app_socket(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="managed")
    managed_candidate = rt.run / (runtime.key("openai")[:12] + ".sock")
    managed_candidate.write_text("sentinel", encoding="utf-8")
    rt.app_socket = str(managed_candidate)

    monkeypatch.setattr(rt, "_conflicting_app_socket_daemons", lambda: [])
    with pytest.raises(runtime.RuntimeFailure, match="matches configured App control socket"):
        asyncio.run(rt._managed_endpoint("openai", start=True, is_default=True))
    assert managed_candidate.read_text(encoding="utf-8") == "sentinel"


def test_is_desktop_app_exe_matches_exact_msix_prefix_and_excludes_cli_resources():
    assert runtime.Runtime._is_desktop_app_exe(
        r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe"
    )
    assert runtime.Runtime._is_desktop_app_exe(r"C:\Users\u\AppData\Local\OpenAI\Codex\Codex.exe")
    assert not runtime.Runtime._is_desktop_app_exe(
        r"C:\Program Files\WindowsApps\OpenAI.CodexOther_1.0.0.0_x64__abc\app\ChatGPT.exe"
    )
    assert not runtime.Runtime._is_desktop_app_exe(
        r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\resources\codex.exe"
    )


def test_app_only_existing_socket_surfaces_elevation_and_does_not_blame_stdio(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    sock = home / "app-server-control" / "app-server-control.sock"
    sock.parent.mkdir(parents=True)
    sock.write_text("", encoding="utf-8")
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), app_socket=str(sock), default_provider_mode="app-only")

    async def elevated_error():
        raise TransportError("daemon connection requires non-elevated current-user tokens")

    monkeypatch.setattr(rt, "app", elevated_error)
    monkeypatch.setattr(runtime, "windows_is_elevated", lambda: True)
    with pytest.raises(runtime.RuntimeFailure) as exc_info:
        asyncio.run(rt.endpoint("openai", start=True))
    msg = str(exc_info.value)
    assert "exists on disk but is unreachable" in msg
    assert "non-elevated" in msg
    assert "stdio://" not in msg


@pytest.mark.parametrize("cursors", [["a", "a"], ["a", "b", "a"], [False], ["a", "b", "c"]])
async def test_loaded_threads_bounded_pagination(monkeypatch, cursors):
    monkeypatch.setattr(runtime, "_MAX_LOADED_PAGES", 3)
    pending = iter(cursors)

    async def request(method, params):
        assert method == "thread/loaded/list"
        return {"data": [], "nextCursor": next(pending)}

    @asynccontextmanager
    async def rpc():
        yield SimpleNamespace(request=request)

    with pytest.raises(runtime.RuntimeFailure, match="thread/loaded/list"):
        await runtime.Runtime.loaded_threads(None, SimpleNamespace(rpc=rpc))
