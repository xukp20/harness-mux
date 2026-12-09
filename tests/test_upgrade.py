"""Tests for explicit `hmux upgrade` (SHA-256 verification, safe extraction, offline & remote push)."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from harness_mux import upgrade as upg
from harness_mux.cli import main as cli_main
from harness_mux.nodes import NodeSpec


def _make_fake_bundle_source(base_dir: Path, version: str = "9.9.9") -> Path:
    """Create a minimal installable harness-mux source tree matching scripts/install.py FILES."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("hmux_inst_test", ROOT / "scripts/install.py")
    inst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst)

    src = base_dir / f"harness-mux-v{version}"
    src.mkdir(parents=True, exist_ok=True)
    for rel in inst.FILES:
        dst = src / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if rel.startswith("scripts/"):
            shutil.copy2(ROOT / rel, dst)
        else:
            dst.write_text("fixture\n", encoding="utf-8")
    (src / "pyproject.toml").write_text(
        f'[project]\nname = "harness-mux"\nversion = "{version}"\n'
        'dependencies = ["websockets>=14,<17", "wsproto>=1.2,<2", "psutil>=6,<8", "PyYAML>=6,<7"]\n',
        encoding="utf-8",
    )
    shutil.copytree(ROOT / "src/harness_mux", src / "src/harness_mux")
    shutil.copytree(ROOT / "src/codex_provider_runtime", src / "src/codex_provider_runtime")
    (src / "src/harness_mux/__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    for skill in inst.ALL_SKILLS:
        sdir = src / "skills" / skill
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
    return src


def _pack_tar_gz(src_dir: Path, out_path: Path) -> str:
    with tarfile.open(out_path, "w:gz") as tf:
        tf.add(src_dir, arcname=src_dir.name)
    return upg.sha256_file(out_path)


def _pack_zip(src_dir: Path, out_path: Path) -> str:
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                zf.write(path, arcname=str(Path(src_dir.name) / path.relative_to(src_dir)))
    return upg.sha256_file(out_path)


def _make_fake_wheel(out_path: Path, version: str = "9.9.9", name: str = "harness-mux") -> str:
    with zipfile.ZipFile(out_path, "w") as zf:
        zf.writestr(
            f"harness_mux-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n",
        )
        zf.writestr("harness_mux/__init__.py", f'__version__ = "{version}"\n')
    return upg.sha256_file(out_path)


class TestVersionAndChecksums:
    def test_version_normalization_and_compare(self):
        assert upg.normalize_version("0.8.1") == ("0.8.1", "v0.8.1")
        assert upg.normalize_version("v0.8.1-rc.1") == ("0.8.1-rc.1", "v0.8.1-rc.1")
        assert upg.compare_versions("0.8.0", "0.8.1") == -1
        assert upg.compare_versions("0.8.1", "0.10.0") == -1
        assert upg.compare_versions("0.8.1-rc.1", "0.8.1") == -1
        assert upg.compare_versions("0.8.1", "0.8.1") == 0
        assert upg.compare_versions("0.9.0", "0.8.1") == 1
        with pytest.raises(upg.UpgradeUsageError):
            upg.normalize_version("not-a-version")
        with pytest.raises(upg.UpgradeUsageError):
            upg.validate_repo("bad repo/name/extra")
        with pytest.raises(upg.UpgradeUsageError):
            upg.validate_sha256("short")

    def test_parse_sha256sums_strict(self):
        h1 = "a" * 64
        h2 = "b" * 64
        parsed = upg.parse_sha256sums(f"{h1}  harness-mux-v0.8.1-bundle.tar.gz\n{h2} *harness_mux-0.8.1-py3-none-any.whl\n")
        assert parsed == {
            "harness-mux-v0.8.1-bundle.tar.gz": h1,
            "harness_mux-0.8.1-py3-none-any.whl": h2,
        }
        with pytest.raises(upg.UpgradeError, match="Malformed"):
            upg.parse_sha256sums("not-a-valid-line\n")
        with pytest.raises(upg.UpgradeError, match="Conflicting"):
            upg.parse_sha256sums(f"{h1}  dup.tar.gz\n{h2}  dup.tar.gz\n")
        with pytest.raises(upg.UpgradeError, match="no checksum"):
            upg.parse_sha256sums("# comment only\n")


class TestSafeExtraction:
    def test_rejects_tar_traversal_and_symlinks(self, tmp_path):
        bad_trav = tmp_path / "trav.tar.gz"
        with tarfile.open(bad_trav, "w:gz") as tf:
            info = tarfile.TarInfo("../escape.txt")
            data = b"pwn"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with pytest.raises(upg.UpgradeError, match="traversal"):
            upg.safe_extract_archive(bad_trav, tmp_path / "out1")

        bad_sym = tmp_path / "sym.tar.gz"
        with tarfile.open(bad_sym, "w:gz") as tf:
            info = tarfile.TarInfo("harness-mux-v1.0.0/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        with pytest.raises(upg.UpgradeError, match="link"):
            upg.safe_extract_archive(bad_sym, tmp_path / "out2")

    def test_rejects_zip_traversal_and_symlinks(self, tmp_path):
        bad_zip = tmp_path / "trav.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../escape.txt", "pwn")
        with pytest.raises(upg.UpgradeError, match="traversal"):
            upg.safe_extract_archive(bad_zip, tmp_path / "out1")

        sym_zip = tmp_path / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            zi = zipfile.ZipInfo("harness-mux-v1.0.0/link")
            zi.external_attr = (0o120777 << 16)
            zf.writestr(zi, "/etc/passwd")
        with pytest.raises(upg.UpgradeError, match="symlink"):
            upg.safe_extract_archive(sym_zip, tmp_path / "out2")


class TestOfflineAndGitHubUpgrade:
    def test_offline_bundle_check_dry_run_apply_and_backup(self, tmp_path, monkeypatch):
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        digest = _pack_tar_gz(src, bundle)
        (tmp_path / "SHA256SUMS.txt").write_text(f"{digest}  {bundle.name}\n", encoding="utf-8")

        homes = {
            "codex": tmp_path / "home_codex",
            "claude": tmp_path / "home_claude",
            "gemini": tmp_path / "home_gemini",
            "pi": tmp_path / "home_pi",
            "dsh": tmp_path / "home_dsh",
        }
        # Pre-seed codex & gemini tool-sources so auto-detection picks only those two!
        for k in ("codex", "gemini"):
            existing = homes[k] / "tool-sources" / "harness-mux"
            existing.mkdir(parents=True)
            (existing / "MARKER.txt").write_text("old-version\n", encoding="utf-8")

        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: (None, None))

        # 1. --check
        chk = upg.run_local_upgrade(check_only=True, from_file=bundle, home_overrides=homes)
        assert chk["status"] == "update_available"
        assert chk["targetVersion"] == "9.9.9"
        assert chk["checksum"]["verified"] is True
        assert chk["detectedInstallation"]["toolSourcesTargets"] == ["codex", "gemini"]

        # 2. --dry-run
        dry = upg.run_local_upgrade(dry_run=True, from_file=bundle, skip_deps=True, home_overrides=homes)
        assert dry["status"] == "dry_run"
        assert dry["mode"] == "tool-sources"
        assert dry["targets"] == ["codex", "gemini"]
        assert (homes["codex"] / "tool-sources" / "harness-mux" / "MARKER.txt").is_file()

        # 3. Apply upgrade
        res = upg.run_local_upgrade(from_file=bundle, skip_deps=True, home_overrides=homes)
        assert res["status"] == "upgraded"
        assert res["newVersion"] == "9.9.9"
        assert res["mode"] == "tool-sources"
        installed = res["toolSources"]["installed"]
        assert len(installed) == 2
        for item in installed:
            assert item["backup"] is not None
            assert Path(item["backup"]).is_dir()
            meta = json.loads((Path(item["path"]) / "BUILD_META.json").read_text(encoding="utf-8"))
            assert meta["version"] == "9.9.9"
        # Uninstalled homes were not created!
        assert not (homes["claude"] / "tool-sources" / "harness-mux").exists()
        assert not (homes["pi"] / "tool-sources" / "harness-mux").exists()

    def test_offline_zip_checksum_mismatch_aborts(self, tmp_path, monkeypatch):
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.zip"
        _pack_zip(src, bundle)
        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: (None, None))
        with pytest.raises(upg.UpgradeError, match="SHA-256 verification failed"):
            upg.run_local_upgrade(
                from_file=bundle,
                expected_sha256="0" * 64,
                mode="tool-sources",
                target="both",
                skip_deps=True,
            )

    def test_up_to_date_and_downgrade_guards(self, tmp_path, monkeypatch):
        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: (None, None))
        homes = {k: tmp_path / k for k in ("codex", "claude", "gemini", "pi", "dsh")}
        ts = homes["codex"] / "tool-sources" / "harness-mux"
        ts.mkdir(parents=True)
        (ts / "BUILD_META.json").write_text(json.dumps({"version": upg.__version__}), encoding="utf-8")

        same_src = _make_fake_bundle_source(tmp_path / "same", version=upg.__version__)
        same_res = upg.run_local_upgrade(from_file=same_src, home_overrides=homes, skip_deps=True)
        assert same_res["status"] == "up_to_date"

        old_src = _make_fake_bundle_source(tmp_path / "old", version="0.1.0")
        with pytest.raises(upg.UpgradeUsageError, match="downgrade"):
            upg.run_local_upgrade(from_file=old_src, home_overrides=homes, skip_deps=True)

        with pytest.raises(upg.UpgradeUsageError, match="directory"):
            upg.run_local_upgrade(from_file=same_src, expected_sha256="a" * 64, home_overrides=homes, skip_deps=True)

    def test_github_release_both_mode_verifies_sha256_and_upgrades_both(self, tmp_path, monkeypatch):
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        b_sha = _pack_tar_gz(src, bundle)
        wheel = tmp_path / "harness_mux-9.9.9-py3-none-any.whl"
        w_sha = _make_fake_wheel(wheel, version="9.9.9")
        sums_bytes = f"{b_sha}  {bundle.name}\n{w_sha}  {wheel.name}\n".encode("utf-8")

        fake_release = {
            "repo": "xukp20/harness-mux",
            "tag": "v9.9.9",
            "version": "9.9.9",
            "name": "v9.9.9",
            "url": "https://github.com/xukp20/harness-mux/releases/tag/v9.9.9",
            "publishedAt": "2026-12-09T00:00:00Z",
            "prerelease": False,
            "assets": {
                "SHA256SUMS.txt": {"name": "SHA256SUMS.txt", "url": "https://example.invalid/SHA256SUMS.txt", "size": len(sums_bytes)},
                bundle.name: {"name": bundle.name, "url": f"https://example.invalid/{bundle.name}", "size": bundle.stat().st_size},
                wheel.name: {"name": wheel.name, "url": f"https://example.invalid/{wheel.name}", "size": wheel.stat().st_size},
            },
        }
        url_map = {
            "https://example.invalid/SHA256SUMS.txt": sums_bytes,
            f"https://example.invalid/{bundle.name}": bundle.read_bytes(),
            f"https://example.invalid/{wheel.name}": wheel.read_bytes(),
        }

        class _FakeResp:
            def __init__(self, data: bytes):
                self._buf = io.BytesIO(data)
            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        homes = {k: tmp_path / k for k in ("codex", "claude", "gemini", "pi", "dsh")}
        (homes["codex"] / "tool-sources" / "harness-mux").mkdir(parents=True)
        (homes["claude"] / "tool-sources" / "harness-mux").mkdir(parents=True)

        monkeypatch.setattr(upg, "fetch_release_metadata", lambda **kw: fake_release)
        monkeypatch.setattr(upg, "_open_https", lambda req, timeout=60: _FakeResp(url_map[req.full_url]))
        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: ("/fake/hmux", "/fake/venv/bin/python"))
        monkeypatch.setattr(upg, "_probe_wheel_python", lambda py: (True, "0.8.0"))

        wheel_calls = []
        def _fake_wheel_upgrade(path, *, wheel_python, expected_version, skip_deps, force=False):
            wheel_calls.append((path.name, wheel_python, expected_version, skip_deps, force))
            return {
                "python": wheel_python,
                "artifact": path.name,
                "verifiedVersion": expected_version,
                "websocketsVersion": "16.0",
                "dependencies": "enforced",
            }
        monkeypatch.setattr(upg, "_run_wheel_upgrade", _fake_wheel_upgrade)

        res = upg.run_local_upgrade(skip_deps=True, home_overrides=homes)
        assert res["status"] == "upgraded"
        assert res["mode"] == "both"
        assert res["verifiedSha256"][bundle.name] == b_sha
        assert res["verifiedSha256"][wheel.name] == w_sha
        assert len(res["toolSources"]["installed"]) == 2
        assert wheel_calls == [(wheel.name, "/fake/venv/bin/python", "9.9.9", True, False)]

    def test_run_py_fast_path_skips_psutil_import(self, tmp_path):
        """Windows DLL-lock guard: `scripts/run.py upgrade` must not import psutil."""
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        _pack_tar_gz(src, bundle)
        code = (
            "import sys, runpy\n"
            f"sys.argv = ['run.py', 'upgrade', '--check', '--from-file', {str(bundle)!r}]\n"
            "try:\n"
            f"    runpy.run_path({str(ROOT / 'scripts/run.py')!r}, run_name='__main__')\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0, e.code\n"
            "assert 'psutil' not in sys.modules, 'psutil must not be imported during local upgrade!'\n"
        )
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        parsed = json.loads(proc.stdout)
        assert parsed["status"] == "update_available"
        assert parsed["targetVersion"] == "9.9.9"


class TestRemotePushUpgrade:
    def test_remote_check_and_push_upgrade(self, tmp_path, monkeypatch):
        import asyncio

        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        b_sha = _pack_tar_gz(src, bundle)

        spec = NodeSpec(name="mac-local", transport="ssh", target="mac-local", remote_os="posix")
        fake_ping = {"version": "0.8.0", "os": "darwin", "node": "KangpingdeMacBook-Neo"}

        async def _run():
            with patch("harness_mux.rpc.SshTransport.call", new=AsyncMock(return_value=fake_ping)):
                chk = await upg.run_remote_push_upgrade(spec, check_only=True, from_file=bundle)
                assert chk["status"] == "update_available"
                assert chk["node"] == "mac-local"
                assert chk["currentVersion"] == "0.8.0"
                assert chk["targetVersion"] == "9.9.9"

                fake_proc = MagicMock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "result": {"status": "upgraded", "newVersion": "9.9.9"}}).encode("utf-8"),
                    stderr=b"",
                )
                captured = {}
                def _fake_run(argv, input=None, capture_output=True, timeout=120):
                    captured["argv"] = argv
                    captured["wire"] = json.loads(input.decode("utf-8"))
                    return fake_proc

                monkeypatch.setattr(upg.subprocess, "run", _fake_run)
                pushed = await upg.run_remote_push_upgrade(spec, from_file=bundle, skip_deps=True)
                assert pushed["status"] == "upgraded"
                assert pushed["node"] == "mac-local"
                assert pushed["bundleSha256"] == b_sha
                assert captured["wire"]["bundle"]["sha256"] == b_sha
                assert captured["wire"]["skipDeps"] is True

        asyncio.run(_run())

    def test_cli_rejects_node_all_for_upgrade(self, capsys):
        rc = cli_main(["--node", "all", "upgrade", "--check"])
        assert rc == 2
        err = json.loads(capsys.readouterr().err)
        assert "--node all" in err["error"]


class TestAuditRegressions:
    def test_https_redirect_handler_blocks_http_and_strips_auth_cross_origin(self):
        from urllib.request import Request

        handler = upg._SafeHttpsRedirectHandler()
        orig = Request(
            "https://api.github.com/repos/xukp20/harness-mux/releases/latest",
            headers={"Authorization": "Bearer secret-token", "Accept": "application/json"},
        )
        # Cross-origin HTTPS redirect strips Authorization
        redirected = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://objects.githubusercontent.com/asset.tar.gz"
        )
        assert redirected is not None
        assert redirected.get_header("Authorization") is None
        assert all(k.lower() != "authorization" for k in redirected.headers)
        assert all(k.lower() != "authorization" for k in redirected.unredirected_hdrs)

        # Same-origin HTTPS redirect keeps Authorization
        same_origin = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://api.github.com/repositories/123/releases/latest"
        )
        assert same_origin is not None
        assert same_origin.get_header("Authorization") == "Bearer secret-token"

        # Downgrade redirect to HTTP is blocked
        with pytest.raises(upg.UpgradeError, match="non-HTTPS"):
            handler.redirect_request(orig, None, 302, "Found", {}, "http://objects.githubusercontent.com/asset.tar.gz")

    def test_pep440_and_semver_prerelease_equivalence(self):
        assert upg.compare_versions("0.8.1-rc.1", "0.8.1rc1") == 0
        assert upg.compare_versions("v0.8.1-rc.1", "0.8.1rc1") == 0
        assert upg.compare_versions("0.8.1rc1", "0.8.1") == -1
        assert upg.compare_versions("0.8.1a1", "0.8.1-beta.1") == -1

    def test_dual_install_target_version_skew_and_downgrade_guard(self, tmp_path, monkeypatch):
        src = _make_fake_bundle_source(tmp_path / "build", version=upg.__version__)
        bundle = tmp_path / f"harness-mux-v{upg.__version__}-bundle.tar.gz"
        digest = _pack_tar_gz(src, bundle)
        (tmp_path / "SHA256SUMS.txt").write_text(f"{digest}  {bundle.name}\n", encoding="utf-8")

        homes = {k: tmp_path / k for k in ("codex", "claude", "gemini", "pi", "dsh")}
        ts = homes["codex"] / "tool-sources" / "harness-mux"
        ts.mkdir(parents=True)
        # tool-sources is OLDER (0.8.0) even though launcher/wheel is already at current __version__!
        (ts / "BUILD_META.json").write_text(json.dumps({"version": "0.8.0"}), encoding="utf-8")

        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: ("/fake/hmux", "/fake/venv/python"))
        monkeypatch.setattr(upg, "_probe_wheel_python", lambda py: (True, upg.__version__))

        # Should NOT return up_to_date; must upgrade stale tool-sources while skipping already-current wheel!
        res = upg.run_local_upgrade(from_file=bundle, skip_deps=True, home_overrides=homes)
        assert res["status"] == "upgraded"
        assert res["toolSources"] is not None
        assert res["wheel"] is None
        meta = json.loads((ts / "BUILD_META.json").read_text(encoding="utf-8"))
        assert meta["version"] == upg.__version__

        # Now wheel is newer (9.0.0) while tool-sources is current: upgrading to 0.9.0 must refuse downgrade!
        monkeypatch.setattr(upg, "_probe_wheel_python", lambda py: (True, "9.0.0"))
        mid_src = _make_fake_bundle_source(tmp_path / "mid", version="0.9.0")
        with pytest.raises(upg.UpgradeUsageError, match="Refusing to downgrade"):
            upg.run_local_upgrade(from_file=mid_src, skip_deps=True, home_overrides=homes)

    def test_sibling_sums_missing_entry_errors_and_unverified_sibling_wheel_ignored(self, tmp_path, monkeypatch):
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        _pack_tar_gz(src, bundle)
        # Sibling SHA256SUMS.txt exists but lacks bundle.name -> must fail instead of falling back!
        (tmp_path / "SHA256SUMS.txt").write_text(f"{'a' * 64}  other-file.tar.gz\n", encoding="utf-8")
        monkeypatch.setattr(upg, "_detect_shim_wheel_python", lambda extra_shim_paths=None: (None, None))
        with pytest.raises(upg.UpgradeError, match="does not contain an entry"):
            upg.run_local_upgrade(from_file=bundle, mode="tool-sources", target="codex", skip_deps=True)

    def test_build_install_argv_preserves_claude_config_dir_and_custom_gemini_home(self, tmp_path, monkeypatch):
        custom_claude = tmp_path / "my-claude"
        custom_gemini = tmp_path / "my-gemini"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_claude))
        argv = upg._build_install_argv(
            ROOT / "scripts/install.py",
            ROOT,
            ["codex", "claude", "gemini", "pi", "dsh"],
            python_exe=sys.executable,
            skip_deps=True,
            home_overrides={"gemini": custom_gemini},
        )
        assert "--claude-home" in argv
        assert argv[argv.index("--claude-home") + 1] == str(custom_claude.resolve())
        # Must NOT use `--target all` when gemini home differs from default adapter home!
        assert "--target" in argv and argv[argv.index("--target") + 1] == "both"
        assert str(custom_gemini.resolve()) in argv

    def test_run_py_fast_path_handles_leading_global_flags(self, tmp_path):
        src = _make_fake_bundle_source(tmp_path / "build", version="9.9.9")
        bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        _pack_tar_gz(src, bundle)
        code = (
            "import sys, runpy\n"
            f"sys.argv = ['run.py', '--config-file', '/tmp/nonexistent.json', '--node', 'local', 'upgrade', '--check', '--from-file', {str(bundle)!r}]\n"
            "try:\n"
            f"    runpy.run_path({str(ROOT / 'scripts/run.py')!r}, run_name='__main__')\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0, e.code\n"
            "assert 'psutil' not in sys.modules, 'psutil must not be imported on local upgrade with leading flags!'\n"
        )
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert json.loads(proc.stdout)["targetVersion"] == "9.9.9"

    def test_infer_remote_python_command_env_shebang_and_windows_quoted_path(self):
        # Windows quoted python path with spaces
        win_spec = NodeSpec(
            name="win",
            transport="ssh",
            target="win",
            remote_os="windows",
            remote_command='"C:\\Program Files\\Python 311\\python.exe" "C:\\Users\\a\\run.py"',
        )
        cmd, shims = upg._infer_remote_python_command(win_spec, "windows")
        assert cmd.startswith('"C:\\Program Files\\Python 311\\python.exe" -I -B -c ')
        assert shims == []

        # POSIX custom launcher path passed as extra_shim and inspected before PATH hmux; handles `env` shebang
        posix_spec = NodeSpec(
            name="mac",
            transport="ssh",
            target="mac",
            remote_os="posix",
            remote_command="/opt/hmux-venv/bin/hmux",
        )
        cmd_p, shims_p = upg._infer_remote_python_command(posix_spec, "posix")
        assert shims_p == ["/opt/hmux-venv/bin/hmux"]
        assert "/opt/hmux-venv/bin/hmux" in cmd_p
        assert "env)" in cmd_p

    def test_remote_push_rejects_mismatched_bundle_version_and_handles_timeout(self, tmp_path, monkeypatch):
        import asyncio

        # Bundle internally claims 0.1.0 while GitHub release tag says v9.9.9 -> must reject before SSH!
        bad_src = _make_fake_bundle_source(tmp_path / "bad", version="0.1.0")
        bad_bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        b_sha = _pack_tar_gz(bad_src, bad_bundle)
        sums_bytes = f"{b_sha}  {bad_bundle.name}\n".encode("utf-8")

        fake_release = {
            "repo": "xukp20/harness-mux",
            "tag": "v9.9.9",
            "version": "9.9.9",
            "name": "v9.9.9",
            "url": "https://github.com/xukp20/harness-mux/releases/tag/v9.9.9",
            "publishedAt": "2026-12-09T00:00:00Z",
            "prerelease": False,
            "assets": {
                "SHA256SUMS.txt": {"name": "SHA256SUMS.txt", "url": "https://example.invalid/SHA256SUMS.txt", "size": len(sums_bytes)},
                bad_bundle.name: {"name": bad_bundle.name, "url": f"https://example.invalid/{bad_bundle.name}", "size": bad_bundle.stat().st_size},
            },
        }
        url_map = {
            "https://example.invalid/SHA256SUMS.txt": sums_bytes,
            f"https://example.invalid/{bad_bundle.name}": bad_bundle.read_bytes(),
        }

        class _FakeResp:
            def __init__(self, data: bytes):
                self._buf = io.BytesIO(data)
            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        spec = NodeSpec(name="mac-local", transport="ssh", target="mac-local", remote_os="posix")
        fake_ping = {"version": "0.8.0", "os": "darwin", "node": "KangpingdeMacBook-Neo"}

        monkeypatch.setattr(upg, "fetch_release_metadata", lambda **kw: fake_release)
        monkeypatch.setattr(upg, "_open_https", lambda req, timeout=60: _FakeResp(url_map[req.full_url]))

        async def _check_mismatch():
            with patch("harness_mux.rpc.SshTransport.call", new=AsyncMock(return_value=fake_ping)):
                with pytest.raises(upg.UpgradeError, match="Bundle version mismatch"):
                    await upg.run_remote_push_upgrade(spec)

        asyncio.run(_check_mismatch())

        # TimeoutExpired on SSH push -> structured UpgradeError noting unknown remote state
        good_src = _make_fake_bundle_source(tmp_path / "good", version="9.9.9")
        good_bundle = tmp_path / "harness-mux-v9.9.9-good.tar.gz"
        _pack_tar_gz(good_src, good_bundle)

        def _timeout_run(*a, **kw):
            raise subprocess.TimeoutExpired(cmd=["ssh"], timeout=120)

        monkeypatch.setattr(upg.subprocess, "run", _timeout_run)

        async def _check_timeout():
            with patch("harness_mux.rpc.SshTransport.call", new=AsyncMock(return_value=fake_ping)):
                with pytest.raises(upg.UpgradeError, match="outcome is unknown"):
                    await upg.run_remote_push_upgrade(spec, from_file=good_bundle)

        asyncio.run(_check_timeout())

    def test_windows_hmux_exe_lock_detects_pip_stripped_argv(self, tmp_path, monkeypatch):
        fake_py = tmp_path / "python.exe"
        fake_py.write_text("", encoding="utf-8")
        fake_exe = tmp_path / "hmux.exe"
        fake_exe.write_text("", encoding="utf-8")

        monkeypatch.setattr(upg.sys, "platform", "win32")
        monkeypatch.setattr(upg.sys, "executable", str(fake_py))
        # Simulate pip console_script stripping `.exe` from sys.argv[0]
        monkeypatch.setattr(upg.sys, "argv", [str(tmp_path / "hmux"), "upgrade"])
        monkeypatch.setattr(upg.sys, "orig_argv", [str(fake_exe), "upgrade"], raising=False)
        with pytest.raises(upg.UpgradeError, match="locks the executable"):
            upg._check_windows_wheel_exe_lock(str(fake_py))

    def test_windows_venv_exe_and_posix_pip_sh_shim_detection(self, tmp_path, monkeypatch):
        win_venv = NodeSpec(
            name="win",
            transport="ssh",
            target="win",
            remote_os="windows",
            remote_command=r"C:\my venv\Scripts\hmux.exe",
        )
        cmd, shims = upg._infer_remote_python_command(win_venv, "windows")
        assert r'if exist "C:\my venv\Scripts\python.exe"' in cmd
        assert shims == [r"C:\my venv\Scripts\hmux.exe"]

        # POSIX pip `#!/bin/sh` + `'''exec'` launcher with space in venv path (POSIX-only branch)
        if upg.os.name != "nt":
            shim_file = tmp_path / "hmux"
            shim_file.write_text(
                "#!/bin/sh\n"
                "'''exec' '/opt/my venv/bin/python3.12' \"$0\" \"$@\"\n"
                "' '''\n"
                "from harness_mux.cli import main\n",
                encoding="utf-8",
            )
            monkeypatch.setattr(upg, "_probe_wheel_python", lambda p: (str(p) == "/opt/my venv/bin/python3.12", "0.8.0"))
            shim_str, py_str, ver = upg._inspect_shim_file(shim_file)
            assert shim_str == str(shim_file)
            assert py_str == "/opt/my venv/bin/python3.12"
            assert ver == "0.8.0"

    def test_remote_push_rejects_pre_081_bundle_and_preserves_unverified_checksum_status(self, tmp_path, monkeypatch):
        import asyncio

        spec = NodeSpec(name="mac-local", transport="ssh", target="mac-local", remote_os="posix")
        fake_ping = {"version": "0.8.1", "os": "darwin", "node": "KangpingdeMacBook-Neo"}

        # Pre-0.8.1 bundle without src/harness_mux/upgrade.py -> rejected cleanly before SSH
        old_src = _make_fake_bundle_source(tmp_path / "old080", version="0.8.0")
        (old_src / "src/harness_mux/upgrade.py").unlink()
        old_bundle = tmp_path / "harness-mux-v0.8.0-bundle.tar.gz"
        _pack_tar_gz(old_src, old_bundle)

        async def _check_pre081():
            with patch("harness_mux.rpc.SshTransport.call", new=AsyncMock(return_value=fake_ping)):
                with pytest.raises(upg.UpgradeError, match=">= 0.8.1"):
                    await upg.run_remote_push_upgrade(spec, from_file=old_bundle, force=True)

        asyncio.run(_check_pre081())

        # Unverified local bundle push preserves checksum.verified == False + note
        new_src = _make_fake_bundle_source(tmp_path / "new999", version="9.9.9")
        new_bundle = tmp_path / "harness-mux-v9.9.9-bundle.tar.gz"
        _pack_tar_gz(new_src, new_bundle)
        fake_proc = MagicMock(
            returncode=0,
            stdout=json.dumps({"ok": True, "result": {"status": "upgraded", "newVersion": "9.9.9"}}).encode("utf-8"),
            stderr=b"",
        )
        monkeypatch.setattr(upg.subprocess, "run", lambda *a, **kw: fake_proc)

        async def _check_unverified():
            with patch("harness_mux.rpc.SshTransport.call", new=AsyncMock(return_value=fake_ping)):
                res = await upg.run_remote_push_upgrade(spec, from_file=new_bundle, skip_deps=True)
                assert res["checksum"]["verified"] is False
                assert res["transferSha256"]["bundle"] == res["bundleSha256"]
                assert any("without external SHA-256 verification" in n for n in res["notes"])

        asyncio.run(_check_unverified())

    def test_v082_three_skill_to_v090_four_skill_upgrade_links_hmux_sessions(self, tmp_path, monkeypatch):
        """Regression: upgrading a v0.8.2 host (3 skills, no hmux-sessions) to v0.9.0 adds hmux-sessions cleanly."""
        from harness_mux.harnesses.base import create_skill_link

        codex_home = tmp_path / "codex"
        claude_home = tmp_path / "claude"
        # Seed v0.8.2 tool-sources install with ONLY the old 3-skill layout
        old_dest_codex = codex_home / "tool-sources" / "harness-mux"
        old_dest_claude = claude_home / "tool-sources" / "harness-mux"
        for home, dest, old_skills in (
            (codex_home, old_dest_codex, ("agent-mailbox", "codex-provider-tasks")),
            (claude_home, old_dest_claude, ("agent-mailbox", "codex-provider-external")),
        ):
            (dest / "src" / "harness_mux").mkdir(parents=True)
            (dest / "src" / "harness_mux" / "__init__.py").write_text('__version__ = "0.8.2"\n', encoding="utf-8")
            (home / "skills").mkdir(parents=True)
            for s in old_skills:
                sdir = dest / "skills" / s
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(f"# {s}\n", encoding="utf-8")
                create_skill_link(home / "skills" / s, sdir)

        assert not (codex_home / "skills" / "hmux-sessions").exists()
        assert not (claude_home / "skills" / "hmux-sessions").exists()

        # Pack a v0.9.0 bundle containing the new 4-skill layout
        new_src = _make_fake_bundle_source(tmp_path / "src090", version="0.9.0")
        bundle = tmp_path / "harness-mux-v0.9.0-bundle.tar.gz"
        _pack_tar_gz(new_src, bundle)

        homes = {
            "codex": codex_home,
            "claude": claude_home,
            "gemini": tmp_path / "unused-gemini",
            "pi": tmp_path / "unused-pi",
            "dsh": tmp_path / "unused-dsh",
        }
        res = upg.run_local_upgrade(
            from_file=bundle,
            mode="tool-sources",
            skip_deps=True,
            force=True,
            home_overrides=homes,
        )
        assert res["status"] == "upgraded"
        assert (codex_home / "skills" / "hmux-sessions" / "SKILL.md").is_file()
        assert (claude_home / "skills" / "hmux-sessions" / "SKILL.md").is_file()
        assert not (codex_home / "skills" / "codex-provider-external").exists()
        assert not (claude_home / "skills" / "codex-provider-tasks").exists()
