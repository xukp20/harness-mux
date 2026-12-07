"""Tests for persistent neutral stateDir configuration and precedence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

import pytest

from codex_provider_runtime import cli
from codex_provider_runtime.config import ConfigError, ConfigUsageError, load_user_config, resolve_state_dir
from codex_provider_runtime.runtime import Runtime


def _run_cli(argv: list[str], capsys) -> tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_config_lifecycle_and_zero_agent_home_pollution(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "neutral-config" / "config.json"
    fake_codex_home = tmp_path / "never-created-codex-home"
    custom_state = tmp_path / "clean-shared-bus"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("CODEX_HOME", str(fake_codex_home))
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME", str(tmp_path / "isolated-state"))
    monkeypatch.delenv("CPR_STATE_DIR", raising=False)

    # 1. Unconfigured show is strictly read-only
    code, out, err = _run_cli(["config", "show"], capsys)
    assert code == 0, err
    shown = json.loads(out)
    assert shown["configFile"] == str(cfg_file.resolve())
    assert shown["configExists"] is False
    assert shown["configuredStateDir"] is None
    base = tmp_path / "isolated-state"
    assert shown["effectiveStateDir"] == str(base / "harness-mux")
    assert shown["stateSource"] == "default"
    assert not cfg_file.exists()
    assert not fake_codex_home.exists()

    # 2. Set persistent stateDir
    code, out, err = _run_cli(["config", "set", "--state-dir", str(custom_state)], capsys)
    assert code == 0, err
    saved = json.loads(out)
    assert saved["stateDir"] == str(custom_state.resolve())
    assert saved["updated"] is True
    assert cfg_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    # 3. Text show reflects configured stateDir
    code, out, err = _run_cli(["config", "show", "--format", "text"], capsys)
    assert code == 0, err
    assert "(source: config)" in out
    assert str(custom_state.resolve()) in out

    # 4. Layer 2 mail + inbox use configured stateDir without creating CODEX_HOME
    code, out, err = _run_cli(
        [
            "mail", "send", "--as", "gemini-a", "--scope", "demo",
            "--to", "claude-b", "--new", "--subject", "Hello", "--body", "Clean bus",
        ],
        capsys,
    )
    assert code == 0, err
    sent = json.loads(out)
    assert sent["message"]["id"] == "m-1"
    assert (custom_state / "mail" / "demo" / "messages.jsonl").is_file()
    assert not fake_codex_home.exists()

    code, out, err = _run_cli(["mail", "check", "--as", "claude-b", "--scope", "demo"], capsys)
    assert code == 0, err
    checked = json.loads(out)
    assert checked["unreadCount"] == 1
    assert checked["storePath"] == str((custom_state / "mail" / "demo").resolve())
    assert not fake_codex_home.exists()

    # 5. Unset retains an empty config and selects the default state.
    code, out, err = _run_cli(["config", "unset", "--state-dir"], capsys)
    assert code == 0, err
    cleared = json.loads(out)
    assert cleared["cleared"] is True
    assert json.loads(cfg_file.read_bytes()) == {}

    code, out, err = _run_cli(["config", "show"], capsys)
    assert code == 0, err
    assert json.loads(out)["stateSource"] == "default"


def test_state_dir_precedence_and_shared_doorbell_run_dir(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "cfg" / "config.json"
    cfg_state = tmp_path / "from-config"
    env_state = tmp_path / "from-env"
    cli_state = tmp_path / "from-cli"
    explicit_home = tmp_path / "explicit-home"
    codex_home_a = tmp_path / "codex-a"
    codex_home_b = tmp_path / "codex-b"

    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text(json.dumps({"stateDir": str(cfg_state)}), encoding="utf-8")
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("CODEX_HOME", str(codex_home_a))
    monkeypatch.delenv("CPR_STATE_DIR", raising=False)

    # Config wins over CODEX_HOME for persistent state, and the bus is shared.
    rt_a = Runtime(require_binary=False)
    monkeypatch.setenv("CODEX_HOME", str(codex_home_b))
    rt_b = Runtime(require_binary=False)
    assert rt_a.state == cfg_state.resolve()
    assert rt_a.state_source == "config"
    assert rt_a.custom_state == str(cfg_state.resolve())
    assert rt_a.doorbell_dir == rt_b.doorbell_dir
    assert rt_a.run != rt_b.run

    # Explicit --home isolates from global config.json (protects tests and --home overrides)
    res_home = resolve_state_dir(home=explicit_home)
    assert res_home["stateSource"] == "home"
    assert res_home["effectiveStateDir"] == (explicit_home / "provider-runtime").resolve()
    assert res_home["usingCustomState"] is False

    # CPR_STATE_DIR overrides explicit --home and config.json
    monkeypatch.setenv("CPR_STATE_DIR", str(env_state))
    res_env = resolve_state_dir(home=explicit_home)
    assert res_env["stateSource"] == "env"
    assert res_env["effectiveStateDir"] == env_state.resolve()
    assert res_env["usingCustomState"] is True

    # CLI --state-dir overrides everything
    res_cli = resolve_state_dir(home=explicit_home, state_dir=cli_state)
    assert res_cli["stateSource"] == "cli"
    assert res_cli["effectiveStateDir"] == cli_state.resolve()
    assert res_cli["usingCustomState"] is True


def test_explicit_shared_bus_isolates_managed_services(tmp_path, monkeypatch):
    monkeypatch.setenv("CPR_CONFIG_FILE", str(tmp_path / "config.json"))
    bus = tmp_path / "bus"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home-a"))
    first = Runtime(state_dir=tmp_path / "state-a", bus_dir=bus, require_binary=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home-b"))
    second = Runtime(state_dir=tmp_path / "state-b", bus_dir=bus, require_binary=False)
    assert first.doorbell_dir == second.doorbell_dir
    assert first.run != second.run
    assert first.doorbell_dir not in (first.run, second.run)
    first.record_path("fixture-provider").write_text('{"owned": true}', encoding="utf-8")
    assert second.record("fixture-provider") is None
    other_bus = Runtime(state_dir=second.state, bus_dir=tmp_path / "other-bus", require_binary=False)
    assert other_bus.run == second.run
    assert other_bus.doorbell_dir != second.doorbell_dir


def test_explicit_state_dir_isolates_configured_bus_and_loads_normalized_nodes(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "busDir": str(tmp_path / "configured"),
        "bus": "shared",
        "nodes": {"peer": {"target": " host ", "remoteOs": " POSIX ", "sshOptions": ["Port 22"]}},
    }), encoding="utf-8")
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg))
    monkeypatch.delenv("CPR_BUS_DIR", raising=False)
    state = tmp_path / "isolated"
    resolved = resolve_state_dir(state_dir=state)
    assert resolved["effectiveBusDir"] == state
    assert resolved["busSource"] == "state" and not resolved["sharedBus"]
    assert resolved["configuredBusDir"] == str(tmp_path / "configured")
    _, loaded, _ = load_user_config(cfg)
    assert resolved["nodes"] == loaded["nodes"] == {
        "peer": {"transport": "ssh", "target": "host", "remoteOs": "posix", "sshOptions": ["Port=22"]},
    }
    monkeypatch.setenv("CPR_BUS_DIR", str(tmp_path / "env"))
    assert resolve_state_dir(state_dir=state)["effectiveBusDir"] == tmp_path / "env"
    assert resolve_state_dir(state_dir=state, bus_dir=tmp_path / "explicit")["effectiveBusDir"] == tmp_path / "explicit"


def test_config_validation_and_corrupt_config_handling(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "cfg" / "config.json"
    monkeypatch.setenv("CPR_CONFIG_FILE", str(cfg_file))
    monkeypatch.delenv("CPR_STATE_DIR", raising=False)

    # Existing regular file rejected as --state-dir (exit 2)
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("oops", encoding="utf-8")
    code, _, err = _run_cli(["config", "set", "--state-dir", str(not_a_dir)], capsys)
    assert code == 2
    assert json.loads(err)["errorType"] == "ConfigUsageError"

    # Whitespace --state-dir rejected (exit 2)
    code, _, err = _run_cli(["config", "set", "--state-dir", "   "], capsys)
    assert code == 2
    assert json.loads(err)["errorType"] == "ConfigUsageError"

    # Unset preserves unrelated keys if present
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps({"stateDir": str(tmp_path / "s"), "futureKey": 1}), encoding="utf-8")
    code, out, _ = _run_cli(["config", "unset", "--state-dir"], capsys)
    assert code == 0
    assert json.loads(out)["cleared"] is True
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {"futureKey": 1}

    # Corrupt config fails loud with exit 1 instead of silently splitting state
    cfg_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ConfigError):
        resolve_state_dir()
    code, _, err = _run_cli(["config", "show"], capsys)
    assert code == 1
    assert json.loads(err)["errorType"] == "ConfigError"

    # Explicit --state-dir bypasses corrupt config cleanly
    override_dir = tmp_path / "override"
    code, out, err = _run_cli(["--state-dir", str(override_dir), "mail", "check", "--as", "a"], capsys)
    assert code == 0, err
    assert json.loads(out)["unreadCount"] == 0

    # Empty CPR_STATE_DIR fails with ConfigUsageError (exit 2)
    monkeypatch.setenv("CPR_STATE_DIR", "  ")
    with pytest.raises(ConfigUsageError):
        resolve_state_dir()


@pytest.fixture
def neutral_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME", str(tmp_path / "state"))
    for setting in ("CONFIG_FILE", "STATE_DIR", "BUS_DIR", "BUS", "NODE_ID"):
        for prefix in ("HMUX_", "CPR_"):
            monkeypatch.delenv(prefix + setting, raising=False)
    return tmp_path


@pytest.mark.parametrize("command", ["config-set", "node-add"])
def test_first_write_preserves_all_legacy_fields(neutral_home, capsys, command):
    home = neutral_home
    legacy = home / "config/cpr/config.json"
    primary = home / "config/hmux/config.json"
    legacy.parent.mkdir(parents=True)
    fields = {
        "stateDir": str(home / "original-state"),
        "busDir": str(home / "shared-bus"),
        "bus": "cluster",
        "nodes": {"old-peer": {"target": "host", "remoteCpr": ["python3", "/old/run.py"], "future": True}},
        "unknown": {"preserve": ["exactly"]},
    }
    legacy.write_text(json.dumps(fields), encoding="utf-8")
    original_bytes = legacy.read_bytes()

    code, out, err = _run_cli(["config", "show"], capsys)
    assert code == 0, err
    shown = json.loads(out)
    assert shown["configFile"] == str(primary)
    assert shown["configSource"] == str(legacy) and shown["legacyFallback"] is True
    assert shown["effectiveBusDir"] == fields["busDir"]
    assert shown["nodeCount"] == 1
    assert not primary.exists()

    code, out, err = _run_cli(["--config-file", str(primary), "config", "show"], capsys)
    assert code == 0, err
    assert json.loads(out)["configSource"] is None
    assert json.loads(out)["legacyFallback"] is False
    if command == "config-set":
        args = ["config", "set", "--state-dir", str(home / "override")]
        fields["stateDir"] = str(home / "override")
    else:
        args = ["node", "add", "new-peer", "--ssh", "new-host"]
        fields["nodes"]["new-peer"] = {"transport": "ssh", "target": "new-host", "remoteOs": "auto"}
    code, _, err = _run_cli(args, capsys)
    assert code == 0, err
    fields["nodes"]["old-peer"]["remoteCommand"] = ["python3", "/old/run.py"]
    assert json.loads(primary.read_bytes()) == fields
    assert legacy.read_bytes() == original_bytes

    code, out, err = _run_cli(["config", "show", "--format", "text"], capsys)
    assert code == 0, err
    assert f"configSource: {primary} (legacyFallback: false)" in out


def test_unset_empty_primary_masks_remaining_legacy_config(neutral_home, capsys):
    home = neutral_home
    for namespace in ("hmux", "cpr"):
        config = home / "config" / namespace / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"stateDir": str(home / namespace)}), encoding="utf-8")

    code, out, err = _run_cli(["config", "unset", "--state-dir"], capsys)
    assert code == 0, err
    assert json.loads(out)["cleared"] is True
    assert json.loads((home / "config/hmux/config.json").read_bytes()) == {}

    code, out, err = _run_cli(["config", "show"], capsys)
    assert code == 0, err
    assert json.loads(out)["effectiveStateDir"] == str(home / "state/harness-mux")
    assert json.loads(out)["legacyFallback"] is False


def test_removing_last_legacy_node_creates_empty_primary(neutral_home, capsys):
    legacy = neutral_home / "config/cpr/config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"nodes":{"peer":{"target":"host"}}}')
    code, out, err = _run_cli(["node", "remove", "peer"], capsys)
    assert code == 0, err
    assert json.loads(out)["removed"]
    assert json.loads((neutral_home / "config/hmux/config.json").read_bytes()) == {}
    code, out, err = _run_cli(["node", "list"], capsys)
    assert code == 0, err
    assert json.loads(out)["nodes"] == []
    assert json.loads(legacy.read_bytes())["nodes"]


@pytest.mark.parametrize("variable", ["HMUX_CONFIG_FILE", "CPR_CONFIG_FILE"])
def test_explicit_missing_config_environment_never_falls_back(neutral_home, capsys, monkeypatch, variable):
    legacy = neutral_home / "config/cpr/config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"busDir": str(neutral_home / "legacy-bus"), "nodes": {"peer": {"target": "host"}}}))
    explicit = neutral_home / "isolated.json"
    monkeypatch.setenv(variable, str(explicit))
    code, out, err = _run_cli(["config", "show"], capsys)
    assert code == 0, err
    assert json.loads(out)["configSource"] is None
    assert json.loads(out)["nodeCount"] == 0
    code, _, err = _run_cli(["node", "add", "new", "--ssh", "other"], capsys)
    assert code == 0, err
    assert set(json.loads(explicit.read_bytes())["nodes"]) == {"new"}


def test_default_state_probe_uses_neutral_or_legacy_and_refuses_split(neutral_home, capsys):
    home = neutral_home
    legacy = home / ".codex/provider-runtime"
    primary = home / "state/harness-mux"
    result = resolve_state_dir()
    assert result["effectiveStateDir"] == result["effectiveBusDir"] == primary
    assert not primary.exists() and not legacy.parent.exists()

    code, _, err = _run_cli(["gc", "--dry-run"], capsys)
    assert code == 0, err
    assert primary.is_dir() and not legacy.parent.exists()

    (legacy / "watches").mkdir(parents=True)
    assert resolve_state_dir()["effectiveStateDir"] == legacy
    assert not list(primary.iterdir())

    (primary / "mail").mkdir()
    code, out, err = _run_cli(["mail", "check", "--as", "reader"], capsys)
    assert code == 1 and not out
    error = json.loads(err)
    assert error["errorType"] == "ConfigError"
    assert all(word in error["error"] for word in (str(legacy), str(primary), "--state-dir", "hmux config set"))
    assert sorted(p.name for p in primary.iterdir()) == ["mail"]
    assert sorted(p.name for p in legacy.iterdir()) == ["watches"]

    assert resolve_state_dir(state_dir=legacy)["effectiveStateDir"] == legacy
    assert resolve_state_dir(home=legacy.parent)["effectiveBusDir"] == legacy
    code, _, err = _run_cli(["config", "set", "--state-dir", str(primary)], capsys)
    assert code == 0, err
    assert resolve_state_dir()["effectiveBusDir"] == primary


def test_neutral_state_without_platform_override(neutral_home, monkeypatch):
    home = neutral_home
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME", raising=False)
    parent = home / "AppData/Local" if os.name == "nt" else home / ".local/share"
    assert resolve_state_dir()["effectiveStateDir"] == parent / "harness-mux"
    assert not parent.exists() and not (home / ".codex").exists()


def test_new_environment_wins_over_legacy_and_cli_wins_over_both(neutral_home, monkeypatch):
    home = neutral_home
    for prefix, label in (("CPR_", "old"), ("HMUX_", "new")):
        for setting in ("STATE_DIR", "BUS_DIR", "CONFIG_FILE"):
            monkeypatch.setenv(prefix + setting, str(home / f"{label}-{setting.lower()}"))
        monkeypatch.setenv(prefix + "BUS", label + "-bus")
        monkeypatch.setenv(prefix + "NODE_ID", label + "-node")

    (home / "new-config_file").write_text('{"nodeId":"from-config"}', encoding="utf-8")
    resolved = resolve_state_dir()
    assert resolved["effectiveStateDir"] == home / "new-state_dir"
    assert resolved["effectiveBusDir"] == home / "new-bus_dir"
    assert resolved["configFile"] == home / "new-config_file"
    assert resolved["effectiveBus"] == "new-bus"
    assert resolved["effectiveNodeId"] == "new-node"

    direct = resolve_state_dir(state_dir=home / "cli-state", bus_dir=home / "cli-bus", config_path=home / "cli-cfg")
    assert direct["effectiveStateDir"] == home / "cli-state"
    assert direct["effectiveBusDir"] == home / "cli-bus"
    assert direct["configFile"] == home / "cli-cfg"

    for setting in ("STATE_DIR", "BUS_DIR", "CONFIG_FILE", "BUS", "NODE_ID"):
        monkeypatch.delenv("HMUX_" + setting)
    resolved = resolve_state_dir()
    assert resolved["effectiveStateDir"] == home / "old-state_dir"
    assert resolved["effectiveBusDir"] == home / "old-bus_dir"
    assert resolved["configFile"] == home / "old-config_file"
    assert resolved["effectiveBus"] == "old-bus"
    assert resolved["effectiveNodeId"] == "old-node"


@pytest.mark.parametrize("suffix", [
    "STATE_DIR", "BUS_DIR", "BUS", "NODE_ID", "RUNTIME_DIR", "AGENT", "HARNESS", "INSTANCE_ID",
    "CODEX_BINARY", "CONFIG_FILE", "SCOPE", "FORCE_PROXY", "TEST_BINARY",
])
def test_legacy_environment_aliases(monkeypatch, suffix):
    from harness_mux.compat import env_get

    primary = "HMUX_" + suffix
    legacy = "CPR_" + suffix
    monkeypatch.delenv(primary, raising=False)
    monkeypatch.setenv(legacy, "old")
    assert env_get(primary) == "old"
    monkeypatch.setenv(primary, "new")
    assert env_get(primary) == "new"
    monkeypatch.setenv(primary, "")
    assert env_get(primary) == ""


def test_cli_entry_points_share_bus_and_exit_status(neutral_home, capsys):
    from harness_mux import cli as hmux_cli

    assert cli is hmux_cli
    common = ["--state-dir", str(neutral_home / "shared")]
    sent = ["mail", "send", "--as", "from", "--to", "to", "--new", "--subject", "hello", "--body", "world"]
    assert hmux_cli.main([*common, *sent]) == 0
    capsys.readouterr()
    check = [*common, "mail", "check", "--as", "to"]
    assert hmux_cli.main(check) == 0
    direct = json.loads(capsys.readouterr().out)
    assert hmux_cli.main_cpr_compat(check) == 0
    assert json.loads(capsys.readouterr().out) == direct
    assert direct["unreadCount"] == 1
    invalid = ["config", "set"]
    assert hmux_cli.main(invalid) == hmux_cli.main_cpr_compat(invalid) == 2


@pytest.mark.skipif(os.name == "nt", reason="Fixture requires Unix symlinks")
def test_existing_symlinked_state_keeps_legacy_runtime_socket_identity(neutral_home, monkeypatch):
    home = neutral_home / ".codex"
    home.mkdir()
    actual = neutral_home / "state/harness-mux"
    (actual / "receipts").mkdir(parents=True)
    (home / "provider-runtime").symlink_to(actual, target_is_directory=True)
    monkeypatch.setenv("HMUX_RUNTIME_DIR", str(neutral_home))
    default = Runtime(require_binary=False)
    explicit_home = Runtime(home=home, require_binary=False)
    assert default.state == explicit_home.state == home / "provider-runtime"
    assert default.run == explicit_home.run
    assert default.doorbell_dir == explicit_home.doorbell_dir
    assert default.custom_state is None
