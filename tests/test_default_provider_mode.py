"""Tests for v0.7.0 defaultProviderMode (app-only / auto / managed), thread routing, and stop safety."""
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

    # Default is app-only.
    rt0 = runtime.Runtime(home=home, binary=str(fb))
    assert rt0.default_provider_mode == "app-only"

    # Persist via CLI config set; --home must STILL honor it.
    res = asyncio.run(cli.run(cli.parser().parse_args(["config", "set", "--default-provider-mode", "managed"])))
    assert res["defaultProviderMode"] == "managed"

    shown = asyncio.run(cli.run(cli.parser().parse_args(["config", "show"])))
    assert shown["defaultProviderMode"] == "managed"
    assert "defaultProviderMode: managed" in config.format_config_text(shown)

    rt_home = runtime.Runtime(home=home, binary=str(fb))
    assert rt_home.default_provider_mode == "managed"

    # Environment variable overrides config file (including legacy CPR_ alias).
    monkeypatch.setenv("CPR_DEFAULT_PROVIDER_MODE", "auto")
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "auto"
    monkeypatch.setenv("HMUX_DEFAULT_PROVIDER_MODE", "app-only")
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "app-only"
    monkeypatch.delenv("HMUX_DEFAULT_PROVIDER_MODE")
    monkeypatch.delenv("CPR_DEFAULT_PROVIDER_MODE")

    # Unset restores app-only.
    unset = asyncio.run(cli.run(cli.parser().parse_args(["config", "unset", "--default-provider-mode"])))
    assert unset["cleared"] is True
    assert runtime.Runtime(home=home, binary=str(fb)).default_provider_mode == "app-only"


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


def test_auto_mode_blocks_on_external_app_or_uncertain_scan_and_starts_when_clear(monkeypatch, tmp_path: Path):
    _iso(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    rt = runtime.Runtime(home=home, binary=str(_fake_bin(tmp_path)), default_provider_mode="auto")

    async def offline_app():
        raise TransportError("no app socket")

    monkeypatch.setattr(rt, "app", offline_app)

    # Case 1: External Codex App process detected -> refuse auto-start.
    monkeypatch.setattr(rt, "_detect_external_codex_app", lambda: ([{"pid": 9999, "kind": "app-server", "name": "codex"}], True))
    with pytest.raises(runtime.RuntimeFailure, match="PID 9999"):
        asyncio.run(rt.endpoint("openai", start=True))

    # Case 2: Process scan uncertain -> refuse auto-start conservatively.
    monkeypatch.setattr(rt, "_detect_external_codex_app", lambda: ([], False))
    with pytest.raises(runtime.RuntimeFailure, match="process inspection was incomplete"):
        asyncio.run(rt.endpoint("openai", start=True))

    # Case 3: No external process -> reaches managed launch path.
    monkeypatch.setattr(rt, "_detect_external_codex_app", lambda: ([], True))
    launched = {"called": False}

    def fake_popen(*_args, **_kwargs):
        launched["called"] = True
        raise RuntimeError("stop-before-real-spawn")

    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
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
        # Same-home app-server must be detected.
        FakeProc(2004, "codex", "/usr/bin/codex", ["codex", "app-server"], env_home=home),
        # Windows Desktop App main exe must be detected.
        FakeProc(2005, "Codex.exe", r"C:\Users\u\AppData\Local\OpenAI\Codex\Codex.exe", [r"C:\Users\u\AppData\Local\OpenAI\Codex\Codex.exe"]),
    ]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda _attrs: procs)
    matches, certain = rt._detect_external_codex_app()
    assert certain is True
    assert {m["pid"] for m in matches} == {2004, 2005}

    # Unreadable cmdline on a codex candidate marks certain=False.
    monkeypatch.setattr(
        runtime.psutil,
        "process_iter",
        lambda _attrs: [FakeProc(2006, "codex.exe", "", None)],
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

    # Actual subcommand parsing: `exec app-server` is NOT an app-server, while global flags before `app-server` are.
    assert rt._is_app_server_cmdline(["codex", "exec", "app-server"]) is False
    assert rt._is_app_server_cmdline(["codex", "app-server", "proxy", "--sock", "/tmp/x"]) is False
    assert rt._is_app_server_cmdline(["codex", "-c", 'model_provider="openai"', "app-server"]) is True
    assert rt._is_app_server_cmdline(["codex", "--profile", "work", "app-server", "--listen", "unix:///tmp/x"]) is True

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
