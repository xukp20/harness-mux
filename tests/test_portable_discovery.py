"""Metadata-only CLI discovery, isolated from the machine's PATH and app bundles."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_mux import runtime
from harness_mux.drivers import agy, claude
from harness_mux.drivers.codex import CodexDriver
from harness_mux.drivers.store import SessionOverlayStore


def executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fixture")
    path.chmod(0o755)
    return path


@pytest.fixture
def profile(tmp_path, monkeypatch):
    for key in ("CPR_CODEX_BINARY", "HMUX_CODEX_BINARY", "HMUX_CLAUDE_BINARY", "HMUX_AGY_BINARY", "LOCALAPPDATA"):
        monkeypatch.delenv(key, raising=False)
    user = tmp_path / "User Name"
    user.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("PATH", str(tmp_path / "path-bin"))
    monkeypatch.setenv("CODEX_HOME", str(user / ".codex"))
    monkeypatch.setattr(runtime, "_MAC_APPLICATIONS", tmp_path / "Applications")
    monkeypatch.setattr(runtime, "_POSIX_CLI_DIRS", (tmp_path / "brew" / "bin",))
    monkeypatch.setattr(runtime, "_discover_windows_store_codex", lambda: None)
    return user


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable discovery")
@pytest.mark.parametrize(("app", "layout"), [
    ("ChatGPT.app", "codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    ("ChatGPT.app", "codex-cli/bin/codex"),
    ("Codex.app", "codex"),
])
def test_desktop_only_mac_install_uses_bundled_cli(profile, monkeypatch, app, layout):
    monkeypatch.setattr(runtime.platform, "system", lambda: "Darwin")
    folder = runtime._MAC_APPLICATIONS if app == "ChatGPT.app" else profile / "Applications"
    contents = folder / app / "Contents"
    executable(contents / "MacOS" / app[:-4])  # GUI
    executable(Path.cwd() / "codex")
    executable(profile / "Downloads" / "codex")
    stale = executable(profile / ".local/bin/codex")
    stale.chmod(0o644)
    assert not CodexDriver().probe()["installed"]
    binary = executable(contents / "Resources" / layout)
    assert CodexDriver().probe()["binary"] == runtime.discover_binary() == str(binary)


def test_codex_overrides_precede_automatic_discovery(profile, monkeypatch):
    name = "codex.exe" if os.name == "nt" else "codex"
    path = executable(Path(os.environ["PATH"]) / name)
    explicit = executable(profile / "override" / name)
    configured = executable(profile / "config" / name)
    environment = executable(profile / "env" / name)
    executable(profile / ".local" / "bin" / name)
    assert Path(runtime.discover_binary()) == path
    monkeypatch.setenv("HMUX_CODEX_BINARY", str(environment))
    assert CodexDriver().probe()["binary"] == str(environment)
    driver = {"binary": str(configured)}
    assert CodexDriver(driver_config=driver).probe()["binary"] == str(configured)
    assert CodexDriver(binary=str(explicit), driver_config=driver).probe()["binary"] == str(explicit)
    assert not CodexDriver(binary=str(profile / "missing")).probe()["installed"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable discovery")
def test_linux_profile_selection_matches_launch(profile, monkeypatch):
    monkeypatch.setattr(runtime.platform, "system", lambda: "Linux")
    executable(runtime._MAC_APPLICATIONS / "Codex.app/Contents/Resources/codex")
    assert not CodexDriver().probe()["installed"]
    default = executable(profile / ".codex/packages/standalone/current/bin/codex")
    custom = profile / "custom"
    daemon = executable(custom / "packages/app-server-daemon/current/bin/codex")
    assert runtime.discover_binary() == str(default)
    assert CodexDriver(home=str(custom)).probe()["binary"] == runtime.discover_binary(home=custom) == str(daemon)
    launcher = executable(profile / ".local/bin/codex")
    assert runtime.discover_binary() == str(launcher)


@pytest.mark.parametrize("driver", [claude.ClaudeDriver, agy.AgyDriver])
def test_detached_driver_fallback_and_priority(profile, monkeypatch, driver):
    store = SessionOverlayStore(profile / "state")
    name = driver.name + (".exe" if os.name == "nt" else "")
    local = executable(profile / ".local/bin" / name)
    assert driver(store).resolve_binary()[0] == str(local)
    command = executable(Path(os.environ["PATH"]) / name)
    assert Path(driver(store).resolve_binary()[0]) == command
    custom = executable(profile / "env" / name)
    monkeypatch.setenv(driver.env_binary_var, str(custom))
    assert driver(store).resolve_binary()[0] == str(custom)
    configured = executable(profile / "cfg" / name)
    assert driver(store, driver_config={"binary": str(configured)}).resolve_binary()[0] == str(configured)


def test_claude_extension_only_checks_known_publisher_and_binary(profile, monkeypatch):
    driver = claude.ClaudeDriver(SessionOverlayStore(profile / "state"))
    extensions = profile / ".vscode/extensions"
    name = "claude.exe" if os.name == "nt" else "claude"
    for suffix in ("2.1.9", "2.1.100", "unrelated"):
        executable(extensions / ("anthropic.claude-code-" + suffix) / "resources/native-binary" / name)
    executable(extensions / "other.claude-code-9.9.9/resources/native-binary" / name)
    paths = [p for p in driver.candidate_binary_paths() if p.is_relative_to(profile)]
    monkeypatch.setattr(driver, "candidate_binary_paths", lambda: paths)
    binary, _ = driver.resolve_binary()
    assert Path(binary).parents[2].name == "anthropic.claude-code-2.1.100"


def test_windows_derived_agy_folder_never_uses_cwd(profile, monkeypatch):
    monkeypatch.setattr(agy, "os", SimpleNamespace(name="nt", environ={}))
    driver = agy.AgyDriver(SessionOverlayStore(profile / "state"))
    executable(Path.cwd() / "agy/bin/agy.exe")
    cli = executable(profile / "AppData/Local/agy/bin/agy.exe")
    assert driver.resolve_binary()[0] == str(cli)
