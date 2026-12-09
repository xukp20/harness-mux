"""Harness adapters inspect and configure disposable homes only."""
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from yaml import compose

from harness_mux import cli, presence
from harness_mux.harnesses import base as harness_base, dsh
from harness_mux.harnesses.setup import BACKUP_DIR


def _dir_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            harness_base.create_skill_link(link, target)
            return
        raise


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HMUX_CONFIG_FILE", str(tmp_path / "hmux.json"))
    monkeypatch.setenv("HMUX_BUS_DIR", str(tmp_path / "bus"))
    directory = {}
    for name, variable in (("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR"),
                           ("gemini", "GEMINI_CONFIG_DIR"), ("pi", "PI_CODING_AGENT_DIR"), ("dsh", "DSH_HOME")):
        directory[name] = tmp_path / name
        monkeypatch.setenv(variable, str(directory[name]))
    return directory


def call(capsys, *args, code=0):
    actual = cli.main(list(args))
    capture = capsys.readouterr()
    assert actual == code, capture.err
    return json.loads(capture.out if code == 0 else capture.err)


@pytest.mark.parametrize(("env", "harness", "session"), [
    ({"CODEX_THREAD_ID": "codex-session"}, "codex", "codex-session"),
    ({"CODEX_SANDBOX": "landlock"}, "codex", None),
    ({"CLAUDECODE": "1", "CLAUDE_SESSION_ID": "claude-session"}, "claude", "claude-session"),
    ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude", None),
    ({"ANTIGRAVITY_AGENT": "1", "AGY_CONVERSATION_ID": "agy-session"}, "gemini", "agy-session"),
    ({"GEMINI_CLI": "1"}, "gemini", None),
    ({"AI_AGENT": "pi", "PI_SESSION_ID": "pi-session"}, "pi", "pi-session"),
    ({"PI_CODING_AGENT": "true", "PI_CODING_AGENT_DIR": "fixture"}, "pi", None),
    ({"DSH_SHELL": "1", "DSH_SESSION_ID": "session-dsh"}, "dsh", "session-dsh"),
    ({"DSH_SHELL": "1", "DSH_HOME": "fixture"}, "dsh", None),
    ({"DSH_HOME": "fixture", "DSH_SHELL": "0", "DSH_SESSION_ID": "ignored"}, "script", None),
])
def test_presence_uses_only_the_selected_harness_session(monkeypatch, env, harness, session):
    values = {"CODEX_THREAD_ID": "parent-codex"} if harness not in ("script", "codex") else {}
    monkeypatch.setattr(presence, "os", SimpleNamespace(environ={**values, **env}, getpid=lambda: 42))
    monkeypatch.setattr(presence, "env_get", lambda _name: None)
    assert presence.infer_harness() == harness
    assert presence.infer_instance_id(harness, "node") == f"{harness}:node:{session or 'pid-42'}"


@pytest.mark.skipif(os.name != "posix", reason="fixture uses executable Unix symlinks")
def test_list_is_read_only_and_reports_static_versions(homes, tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    for name, package in (("codex", "@openai/codex"), ("claude", "@anthropic-ai/claude-code"),
                          ("gemini", "@google/gemini-cli"), ("pi", "@earendil-works/pi-coding-agent"),
                          ("dsh", "@deepseek-ai/dsh")):
        root = tmp_path / f"{name}-package"
        root.mkdir()
        (root / "package.json").write_text(json.dumps({"name": package, "version": "1.2.3"}))
        binary = root / "cli"
        binary.touch(mode=0o700)
        (bin_dir / name).symlink_to(binary)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("read-only binary probe executed a process"))
    rows = call(capsys, "harness", "list")["harnesses"]
    assert {row["name"] for row in rows} == set(homes)
    assert all(row["binary"]["version"] == "1.2.3" for row in rows)
    assert all(not row["homeExists"] for row in rows)
    assert cli.main(["harness", "list", "--format", "text"]) == 0
    output = capsys.readouterr().out
    assert "1.2.3" in output and str(homes["dsh"]) in output
    assert all(not home.exists() for home in homes.values())


def test_doctor_reads_dsh_profiles_and_preserves_dynamic_patch(homes, tmp_path, monkeypatch, capsys):
    home = homes["dsh"]
    bus = tmp_path / "bus"
    bus.mkdir()
    profiles = home / "profiles"
    for name in ("headless", "web"):
        (profiles / name).mkdir(parents=True)
    raw = b"- id: user-plugin\n  config:\n    command: !!js process.env.SOME_USER_SETTING\n"
    patch = home / "cordis.patch.yml"
    patch.write_bytes(raw)
    (profiles / "headless/cordis.patch.yml").write_text(
        f'- id: sandbox-policy\n  config: {{additionalWritableRoots: [{json.dumps(str(bus))}]}}\n'
        '- id: tool-jobs\n  config: {maxConsecutiveWakes: 4}\n'
    )
    (profiles / "web/cordis.patch.yml").write_text(
        "- id: tool-jobs\n  config: {completionDelivery: quiet, maxConsecutiveWakes: 2}\n"
    )
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in home.rglob("*.yml")}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("DSH doctor executed a subprocess"))
    result = call(capsys, "harness", "doctor", "dsh")
    assert result["bus"] == {"path": str(bus), "effectivePath": str(bus), "exists": True, "physical": True, "writable": True}
    info = result["harnesses"][0]
    assert info["profiles"]["headless"]["additionalWritableRoots"]["status"] == "includes-bus"
    assert info["profiles"]["headless"]["maxConsecutiveWakes"] == {"status": "limited", "limit": 4}
    assert info["profiles"]["web"]["maxConsecutiveWakes"]["status"] == "quiet"
    assert info["headlessCommand"][-2:] == ["--add-dir", str(bus)]
    assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in home.rglob("*.yml")}
    assert not (home / BACKUP_DIR).exists()
    preview = call(capsys, "harness", "setup", "dsh")
    assert preview["patchConflicts"] == [str(profiles / "headless/cordis.patch.yml")]
    assert "patchCommand" not in preview and not (home / "skills").exists()


@pytest.mark.parametrize(("bundles", "stock"), [
    (["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless"], True),
    (["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app", "@deepseek-ai/dsh-headless"], True),
    (["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless", "file:../read-only-policy"], False),
    (["@deepseek-ai/dsh-headless", "@deepseek-ai/dsh-base"], False),
])
def test_dsh_overlay_requires_stock_bundle_order(homes, capsys, bundles, stock):
    home = homes["dsh"]
    profile = home / "profiles/headless"
    profile.mkdir(parents=True)
    manifest = profile / "package.json"
    content = json.dumps({"dsh": {"profile": {"bundles": bundles}}})
    manifest.write_text(content)
    row = call(capsys, "harness", "doctor", "dsh")["harnesses"][0]
    assert row["additionalWritableRoots"]["status"] == ("cli" if stock else "unknown")
    assert row["maxConsecutiveWakes"]["status"] == ("unlimited" if stock else "unknown")
    result = call(capsys, "harness", "setup", "dsh", "--apply", "--yes")
    assert (home / dsh.PATCH_FILENAME).is_file() is stock
    assert ("patchCommand" in result) is stock
    if not stock:
        assert result["patchConflicts"] == [str(manifest)]
        assert "--add-dir" in result["patchHint"]
    assert manifest.read_text() == content


def test_dsh_doctor_preserves_dynamic_config_at_the_effective_layer(homes, capsys):
    home = homes["dsh"]
    profile = home / "profiles/headless"
    profile.mkdir(parents=True)
    (profile / "cordis.patch.yml").write_text(
        "- id: sandbox-policy\n  config: {additionalWritableRoots: ['/tmp/fixture']}\n"
        "- id: tool-jobs\n  config: {maxConsecutiveWakes: 4}\n"
    )
    patch = home / "cordis.patch.yml"
    contents = (
        "- id: sandbox-policy\n  config: !!js 'getSandboxSettings()'\n"
        "- id: tool-jobs\n  config: !!js 'getJobsSettings()'\n"
    )
    patch.write_text(contents)
    row = call(capsys, "harness", "doctor", "dsh")["harnesses"][0]
    assert row["additionalWritableRoots"]["status"] == "dynamic"
    assert row["maxConsecutiveWakes"] == {"status": "unknown", "limit": None}
    assert patch.read_text() == contents


def seed_codex_sources(home):
    for name in ("agent-mailbox", "hmux-sessions", "codex-provider-tasks"):
        path = home / "tool-sources/harness-mux/skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("fixture")


def test_pi_doctor_detects_installed_version_and_physical_bus(homes, tmp_path, capsys):
    manifest = homes["pi"] / "npm/node_modules/pi-async/package.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name":"pi-async","version":"0.5.4"}')
    (homes["pi"] / "settings.json").write_text('{"packages":[{"source":"npm:pi-async@0.5.4"}]}')
    alias = tmp_path / "bus-alias"
    bus = tmp_path / "bus"
    bus.mkdir()
    _dir_link(alias, bus)
    result = call(capsys, "--bus-dir", str(alias), "harness", "doctor", "pi")
    assert not result["bus"]["physical"] and not result["bus"]["writable"]
    extension = result["harnesses"][0]["asyncExtensions"][0]
    assert extension["installed"] and extension["configured"] and extension["version"] == "0.5.4"


@pytest.mark.parametrize("name", ["codex", "claude", "gemini", "pi", "dsh"])
def test_setup_dry_run_apply_and_revert_exact_skill_set(homes, name, tmp_path, capsys, monkeypatch):
    home = homes[name]
    if name == "codex":
        seed_codex_sources(home)
    expected = {"agent-mailbox", "hmux-sessions", "codex-provider-tasks" if name == "codex" else "codex-provider-external"}
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    preview = call(capsys, "harness", "setup", name)
    assert preview["dryRun"] and not (home / "skills").exists()
    assert {Path(change["path"]).name for change in preview["changes"] if change["action"] == "link"} == expected
    assert "requires --apply --yes" in call(capsys, "harness", "setup", name, "--apply", code=2)["error"]
    assert not (home / "skills").exists()
    result = call(capsys, "harness", "setup", name, "--apply", "--yes")
    assert result["applied"] and (Path(result["backup"]) / "manifest.json").is_file()
    assert {entry.name for entry in (home / "skills").iterdir()} == expected
    assert all((home / "skills" / skill / "SKILL.md").is_file() for skill in expected)
    if name == "codex":
        assert all((home / "skills" / skill).resolve().is_relative_to(home) for skill in expected)
    if name == "dsh":
        patch = (home / dsh.PATCH_FILENAME).read_text()
        assert "headlessStartup.additionalWritableRoots ?? []" in patch and "!!js" in patch
        assert compose(patch).value
        assert result["patchCommand"][3:5] == ["--patch", str(home / dsh.PATCH_FILENAME)]
        assert call(capsys, "harness", "doctor", "dsh")["harnesses"][0]["maxConsecutiveWakes"]["status"] == "unlimited"
    assert call(capsys, "harness", "setup", name, "--revert")["dryRun"]
    assert set((home / "skills").iterdir())
    restored = call(capsys, "harness", "setup", name, "--revert", "--apply", "--yes")
    assert restored["restoreFrom"] == result["backup"] and not list((home / "skills").iterdir())
    assert not (home / dsh.PATCH_FILENAME).exists()
    # Dry-run and apply --home override the adapter home without altering it.
    other = tmp_path / "custom"
    assert call(capsys, "harness", "setup", name, "--home", str(other))["home"] == str(other)
    assert not other.exists()


def test_setup_detects_and_restores_old_codex_links(homes, capsys):
    home = homes["codex"]
    seed_codex_sources(home)
    skills = home / "skills"
    skills.mkdir(parents=True)
    wrong = skills / "codex-provider-external"
    legacy = "../tool-sources/codex-provider-runtime/skills/codex-provider-external"
    used_junction = False
    try:
        wrong.symlink_to(legacy, target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            legacy_dir = home / "tool-sources/codex-provider-runtime/skills/codex-provider-external"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            harness_base.create_skill_link(wrong, legacy_dir)
            used_junction = True
        else:
            raise
    row = call(capsys, "harness", "doctor", "codex")["harnesses"][0]
    assert any(skill["status"] == "wrong-harness" for skill in row["skills"])
    call(capsys, "harness", "setup", "codex", "--apply", "--yes")
    assert not os.path.lexists(wrong)
    call(capsys, "harness", "setup", "codex", "--revert", "--apply", "--yes")
    if used_junction:
        assert wrong.resolve() == (home / "tool-sources/codex-provider-runtime/skills/codex-provider-external").resolve()
    else:
        assert os.readlink(wrong) == legacy


@pytest.mark.parametrize("external_source", [False, True])
def test_codex_setup_refuses_missing_or_external_source(homes, tmp_path, capsys, external_source):
    home = homes["codex"]
    if external_source:
        outside = tmp_path / "outside"
        seed_codex_sources(outside)
        (home / "tool-sources").mkdir(parents=True)
        _dir_link(home / "tool-sources/harness-mux", outside / "tool-sources/harness-mux")
    preview = call(capsys, "harness", "setup", "codex")
    assert not preview["changes"] and "scripts/install.py --target codex" in preview["installHint"]
    error = call(capsys, "harness", "setup", "codex", "--apply", "--yes", code=2)
    assert "scripts/install.py --target codex" in error["error"]
    assert not (home / "skills").exists() and not (home / BACKUP_DIR).exists()


def test_pi_async_install_runs_only_on_apply_and_restores_backup(homes, capsys, monkeypatch):
    home = homes["pi"]
    home.mkdir()
    settings = home / "settings.json"
    original = '{"packages":["npm:prior@1.0.0"],"theme":"editor"}\n'
    settings.write_text(original)
    calls = []

    real_run = subprocess.run

    def fake_install(command, *args, **kwargs):
        if not command or command[0] != "pi":
            return real_run(command, *args, **kwargs)
        calls.append(command)
        env = kwargs["env"]
        cwd = kwargs["cwd"]
        assert env["PI_CODING_AGENT_DIR"] == str(home)
        assert env["npm_config_ignore_scripts"] == "true"
        assert cwd.is_relative_to(home / BACKUP_DIR)
        settings.write_text('{"packages":["npm:pi-async@0.5.4"]}')
        (home / "npm").mkdir()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_install)
    preview = call(capsys, "harness", "setup", "pi", "--with-async-ext")
    assert preview["command"]["argv"] == ["pi", "install", "npm:pi-async@0.5.4"]
    assert not calls and not (home / BACKUP_DIR).exists()
    call(capsys, "harness", "setup", "pi", "--apply", "--yes")
    assert not calls
    call(capsys, "harness", "setup", "pi", "--with-async-ext", "--apply", "--yes")
    assert calls == [preview["command"]["argv"]]
    assert settings.read_text() != original and (home / "npm").is_dir()
    call(capsys, "harness", "setup", "pi", "--revert", "--apply", "--yes")
    assert settings.read_text() == original and not (home / "npm").exists()
    assert (home / "skills/agent-mailbox").is_dir()
    call(capsys, "harness", "setup", "dsh", "--with-async-ext", code=2)


def test_pi_failed_install_rolls_back_links_and_settings(homes, capsys, monkeypatch):
    home = homes["pi"]
    home.mkdir()
    settings = home / "settings.json"
    settings.write_text('{"preserve": true}')

    real_run = subprocess.run

    def fake_install(command, *args, **kwargs):
        if not command or command[0] != "pi":
            return real_run(command, *args, **kwargs)
        settings.write_text('{"preserve": false}')
        (home / "npm").mkdir()
        return subprocess.CompletedProcess(command, 42)

    monkeypatch.setattr(subprocess, "run", fake_install)
    assert "exit 42" in call(capsys, "harness", "setup", "pi", "--apply", "--yes", "--with-async-ext", code=1)["error"]
    assert not (home / "skills/agent-mailbox").exists() and not (home / "npm").exists()
    assert json.loads(settings.read_text()) == {"preserve": True}


def test_windows_cmd_shim_package_version_for_scoped_and_pnpm_packages(tmp_path):
    # Standard npm global .CMD shim (uppercase extension) with scoped package.
    npm_bin = tmp_path / "nodejs"
    pkg_dir = npm_bin / "node_modules" / "@openai" / "codex"
    (pkg_dir / "bin").mkdir(parents=True)
    (pkg_dir / "package.json").write_text('{"name":"@openai/codex","version":"0.174.0"}', encoding="utf-8")
    (pkg_dir / "bin" / "codex.js").write_text("", encoding="utf-8")
    cmd_shim = npm_bin / "codex.CMD"
    cmd_shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")
    assert harness_base.package_version(cmd_shim, ("@openai/codex",)) == "0.174.0"

    # pnpm-style nested node_modules path referenced inside a .cmd shim.
    pnpm_bin = tmp_path / "pnpm"
    pnpm_pkg = pnpm_bin / "global" / "5" / "node_modules" / "@google" / "gemini-cli"
    (pnpm_pkg / "dist").mkdir(parents=True)
    (pnpm_pkg / "package.json").write_text('{"name":"@google/gemini-cli","version":"0.25.1"}', encoding="utf-8")
    (pnpm_pkg / "dist" / "index.js").write_text("", encoding="utf-8")
    pnpm_shim = pnpm_bin / "gemini.cmd"
    pnpm_shim.write_text(
        '@ECHO off\r\nnode "%~dp0\\global\\5\\node_modules\\@google\\gemini-cli\\dist\\index.js" %*\r\n',
        encoding="utf-8",
    )
    assert harness_base.package_version(pnpm_shim, ("@google/gemini-cli",)) == "0.25.1"

    # PowerShell .ps1 shim referencing a scoped package entrypoint.
    ps1_shim = npm_bin / "codex.ps1"
    ps1_shim.write_text(
        '& "node$exe" "$basedir/node_modules/@openai/codex/bin/codex.js" $args\r\n',
        encoding="utf-8",
    )
    assert harness_base.package_version(ps1_shim, ("@openai/codex",)) == "0.174.0"

    # Unresolvable / unrelated shim target must cleanly return None.
    broken_shim = tmp_path / "broken.ps1"
    broken_shim.write_text('& "node" "$basedir/node_modules/other/missing.js" $args\r\n', encoding="utf-8")
    assert harness_base.package_version(broken_shim, ("@openai/codex",)) is None
