"""Installation fixtures use temporary homes and never invoke network pip."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('cpr_install', ROOT / 'scripts/install.py')
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)

from codex_provider_runtime import config


def test_config_and_installer_serialize_updates_with_node_add(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    writing = Event()
    release = Event()
    node_loaded = Event()
    write_config = config._write_config_file
    load_config = config._load_config_file

    def blocked_write(path, data):
        if "bus" in data and "nodes" not in data:
            writing.set()
            assert release.wait(5)
        write_config(path, data)

    def node_read(path, **kwargs):
        if writing.is_set():
            node_loaded.set()
        return load_config(path, **kwargs)

    monkeypatch.setattr(config, "_write_config_file", blocked_write)
    monkeypatch.setattr(config, "_load_config_file", node_read)
    with ThreadPoolExecutor(3) as pool:
        setting = pool.submit(config.save_config_fields, bus="lab", config_path=cfg)
        try:
            assert writing.wait(5)
            installing = pool.submit(config.save_state_dir, tmp_path / "state", cfg)
            adding = pool.submit(config.save_node_config, "peer", {"target": "host"}, cfg)
            assert not node_loaded.wait(0.1)
        finally:
            release.set()
        for change in (setting, installing, adding):
            change.result(timeout=5)
    assert (tmp_path / "config.json.lock").is_file()
    assert json.loads(cfg.read_text(encoding="utf-8")) == {
        "bus": "lab",
        "stateDir": str(tmp_path / "state"),
        "nodes": {"peer": {"transport": "ssh", "target": "host", "remoteOs": "auto"}},
    }


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cpr-install-fixture-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / 'source'
        self.codex, self.claude = self.root / 'codex', self.root / 'claude'
        self.source.mkdir()
        for relative in installer.FILES:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if relative.startswith('scripts/'):
                shutil.copy2(ROOT / relative, path)
            else:
                path.write_text('fixture\n', encoding='utf-8')
        (self.source / 'pyproject.toml').write_text('[project]\nname="fixture"\ndependencies=["websockets>=14,<17", "wsproto>=1.2,<2", "psutil>=6,<8"]\n')
        package = self.source / 'src/harness_mux'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / 'cli.py').write_text('import json\ndef main():\n print(json.dumps({"fixture": True}))\n return 0\n')
        compat = self.source / 'src/codex_provider_runtime'
        compat.mkdir()
        (compat / '__init__.py').write_text('')
        for name in (*installer.ALL_SKILLS, 'codex-delegation'):
            path = self.source / 'skills' / name
            path.mkdir(parents=True)
            (path / 'SKILL.md').write_text('fixture skill')
        for relative in ['.git/private', '.venv/private', 'experiments/private', 'tests/private', 'docs/private.md', 'src/harness_mux/__pycache__/cached.pyc']:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('must not ship')
        for home in [self.codex, self.claude]:
            home.mkdir()
            (home / 'config.toml').write_text('fixture = "preserve"\n')

    def install(self, **kwargs):
        return installer.install(self.source, self.codex, self.claude, skip_deps=True, **kwargs)

    def destination(self, home):
        return home / 'tool-sources' / installer.NAME

    def test_both_real_trees_relative_skills_and_no_private_content(self):
        result = self.install()
        self.assertEqual(result['dependencies'], 'skipped')
        for home in [self.codex, self.claude]:
            destination = self.destination(home)
            self.assertTrue(destination.is_dir())
            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.name, 'harness-mux')
            self.assertEqual(sorted(p.name for p in (destination / 'skills').iterdir()), sorted(installer.ALL_SKILLS))
            self.assertTrue((destination / 'src/codex_provider_runtime/__init__.py').is_file())
            self.assertEqual(sorted(p.name for p in (destination / 'docs').iterdir()), ['architecture.md', 'codex-threads.md', 'drivers.md', 'harnesses', 'inbox-wait.md', 'mail.md', 'messaging.md', 'multi-node.md', 'ops-and-config.md', 'tunnel.md', 'usage.md', 'windows.md', 'zh-CN'])
            self.assertEqual(sorted(p.name for p in (destination / 'docs/zh-CN').iterdir()), ['architecture.md', 'codex-threads.md', 'drivers.md', 'harnesses', 'inbox-wait.md', 'mail.md', 'messaging.md', 'multi-node.md', 'ops-and-config.md', 'tunnel.md', 'usage.md', 'windows.md'])
            for excluded in ['.git', '.venv', 'experiments', 'tests', 'src/harness_mux/__pycache__']:
                self.assertFalse((destination / excluded).exists())
            self.assertEqual((home / 'config.toml').read_text(), 'fixture = "preserve"\n')
        self.assertEqual(sorted(p.name for p in (self.codex / 'skills').iterdir()), sorted(installer.CODEX_SKILLS))
        self.assertEqual(sorted(p.name for p in (self.claude / 'skills').iterdir()), sorted(installer.EXTERNAL_SKILLS))
        for home, names in [(self.codex, installer.CODEX_SKILLS), (self.claude, installer.EXTERNAL_SKILLS)]:
            for name in names:
                link = home / 'skills' / name
                self.assertEqual(link.resolve(), self.destination(home) / 'skills' / name)
                if link.is_symlink():
                    self.assertFalse(os.path.isabs(os.readlink(link)))

    def test_installed_launcher_survives_source_removal_and_vendors_path(self):
        (self.source / 'src/harness_mux/cli.py').write_text('import json\nimport fixture_dependency\ndef main():\n print(json.dumps({"dependency": fixture_dependency.VALUE}))\n return 0\n')
        def dependencies(stage, python):
            deps = stage / 'runtime-deps'
            deps.mkdir()
            (deps / 'fixture_dependency.py').write_text('VALUE = "vendored"\n')
        with patch.object(installer, 'install_dependencies', side_effect=dependencies) as vendor:
            installer.install(self.source, self.codex, self.claude)
        self.assertEqual(vendor.call_count, 1)
        shutil.rmtree(self.source)
        for home in [self.codex, self.claude]:
            result = subprocess.run([sys.executable, '-I', '-B', str(self.destination(home) / 'scripts/run.py')], cwd=self.root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {'dependency': 'vendored'})

    def test_update_retains_prior_tree_and_uses_same_skill_links(self):
        self.install()
        old_link = os.readlink(self.codex / 'skills/codex-provider-tasks') if os.name != 'nt' else None
        (self.destination(self.codex) / 'old-only.txt').write_text('prior version')
        (self.source / 'README.md').write_text('new version')
        result = self.install()
        codex = next(item for item in result['installed'] if item['target'] == 'codex')
        self.assertEqual((self.destination(self.codex) / 'README.md').read_text(), 'new version')
        self.assertEqual((Path(codex['backup']) / 'old-only.txt').read_text(), 'prior version')
        self.assertFalse((self.destination(self.codex) / 'old-only.txt').exists())
        if old_link:
            self.assertEqual(os.readlink(self.codex / 'skills/codex-provider-tasks'), old_link)

    def test_failed_dependencies_leave_both_existing_trees_intact(self):
        self.install()
        with patch.object(installer, 'install_dependencies', side_effect=installer.InstallError('fixture pip failure')):
            with self.assertRaisesRegex(installer.InstallError, 'pip failure'):
                installer.install(self.source, self.codex, self.claude)
        for home in [self.codex, self.claude]:
            self.assertEqual((self.destination(home) / 'README.md').read_text(), 'fixture\n')
            self.assertFalse(list((home / 'tool-sources').glob('.hmux-stage-*')))
            self.assertFalse(list((home / 'tool-sources').glob('*.lock')))

    def test_failed_link_activation_rolls_back_both_trees(self):
        self.install()
        (self.source / 'README.md').write_text('candidate')
        with patch.object(installer, 'link_skill', side_effect=installer.InstallError('fixture link failure')):
            with self.assertRaisesRegex(installer.InstallError, 'link failure'):
                self.install()
        for home in [self.codex, self.claude]:
            self.assertEqual((self.destination(home) / 'README.md').read_text(), 'fixture\n')
            self.assertTrue((home / 'skills/agent-mailbox/SKILL.md').is_file())

    def test_failed_directory_switch_restores_old_tree(self):
        self.install(target='codex')
        replace = installer.os.replace
        fired = False
        def fail_switch(source, target):
            nonlocal fired
            if not fired and Path(source).name.startswith('.hmux-stage-') and Path(target) == self.destination(self.codex):
                fired = True
                raise OSError('fixture switch failure')
            return replace(source, target)
        with patch.object(installer.os, 'replace', side_effect=fail_switch):
            with self.assertRaisesRegex(OSError, 'switch failure'):
                self.install(target='codex')
        self.assertEqual((self.destination(self.codex) / 'README.md').read_text(), 'fixture\n')

    @unittest.skipIf(os.name == 'nt', 'Source symlink fixture requires symlink privileges')
    def test_source_symlink_cannot_pull_external_private_content(self):
        private = self.root / 'private'
        private.mkdir()
        (private / 'secret.py').write_text('private fixture')
        package = self.source / 'src/harness_mux'
        package.rename(self.source / 'old-package')
        package.symlink_to(private, target_is_directory=True)
        with self.assertRaisesRegex(installer.InstallError, 'symlinks'):
            self.install()
        self.assertFalse(self.destination(self.codex).exists())

    @unittest.skipIf(os.name == 'nt', 'Source symlink fixture requires symlink privileges')
    def test_symlinked_source_parent_cannot_escape_allowlist(self):
        private = self.root / 'external-docs'
        private.mkdir()
        (private / 'usage.md').write_text('private fixture')
        shutil.rmtree(self.source / 'docs')
        (self.source / 'docs').symlink_to(private, target_is_directory=True)
        with self.assertRaisesRegex(installer.InstallError, 'symlinks'):
            self.install()
        self.assertFalse(self.destination(self.codex).exists())

    def test_unrelated_skill_directory_is_preserved(self):
        skill = self.codex / 'skills/codex-provider-external'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('user-owned')
        self.install()
        self.assertEqual((skill / 'SKILL.md').read_text(), 'user-owned')
        self.assertTrue(self.destination(self.codex).exists())

    def test_single_target_does_not_touch_other_home(self):
        self.install(target='claude')
        self.assertFalse((self.codex / 'tool-sources').exists())
        self.assertTrue(self.destination(self.claude).is_dir())

    def test_external_home_installs_external_skill_and_build_meta(self):
        gemini = self.root / 'gemini-config'
        gemini.mkdir()
        result = self.install(target='external', external_homes=[gemini])
        self.assertEqual(len(result['installed']), 1)
        self.assertFalse((self.codex / 'tool-sources').exists())
        dest = self.destination(gemini)
        self.assertTrue(dest.is_dir())
        self.assertEqual(sorted(p.name for p in (gemini / 'skills').iterdir()), sorted(installer.EXTERNAL_SKILLS))
        meta = json.loads((dest / 'BUILD_META.json').read_text(encoding='utf-8'))
        self.assertIn('version', meta) and self.assertIn('installedAtUtc', meta)

    def test_pi_and_dsh_targets_have_self_contained_relative_skill_links(self):
        for kind in ('pi', 'dsh'):
            with self.subTest(target=kind):
                home = self.root / kind
                command = [sys.executable, str(ROOT / 'scripts/install.py'), '--source', str(self.source),
                           '--target', kind, f'--{kind}-home', str(home), '--skip-deps']
                result = subprocess.run(command, capture_output=True, text=True, check=True)
                row, = json.loads(result.stdout)['installed']
                self.assertEqual(row['target'], kind)
                self.assertEqual(Path(row['path']), self.destination(home))
                for skill in installer.EXTERNAL_SKILLS:
                    link = home / 'skills' / skill
                    self.assertEqual(link.resolve(), self.destination(home) / 'skills' / skill)
                    if link.is_symlink():
                        self.assertFalse(Path(os.readlink(link)).is_absolute())
                self.assertFalse((home / 'skills/codex-provider-tasks').exists())
                self.assertFalse((home / 'settings.json').exists())
                self.assertFalse((home / 'cordis.patch.yml').exists())

    def test_all_targets_include_the_five_harnesses(self):
        gemini = self.root / 'gemini'
        with patch.dict(os.environ, {'GEMINI_CONFIG_DIR': str(gemini)}):
            result = self.install(target='all', pi_home=self.root / 'pi', dsh_home=self.root / 'dsh')
        self.assertEqual({row['target'] for row in result['installed']}, {'codex', 'claude', 'gemini', 'pi', 'dsh'})
        self.assertTrue((gemini / 'skills/codex-provider-external/SKILL.md').is_file())

    def test_dependency_command_vendors_and_redacts_pip_failure(self):
        stage = self.root / 'stage'
        stage.mkdir()
        shutil.copy2(self.source / 'pyproject.toml', stage / 'pyproject.toml')
        secret = 'fixture-private-index-value'
        with patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', secret)) as run:
            with self.assertRaises(installer.InstallError) as caught:
                installer.install_dependencies(stage, sys.executable)
        command = run.call_args.args[0]
        self.assertIn('--target', command)
        self.assertIn(str(stage / 'runtime-deps'), command)
        self.assertNotIn(secret, str(caught.exception))

    def test_state_dir_option_writes_neutral_config_and_omitting_it_leaves_config_untouched(self):
        cfg_file = self.root / 'neutral-cfg' / 'config.json'
        custom_state = self.root / 'shared-bus'

        # Without --state-dir, config file is not created
        result_default = self.install(target='claude', config_file=cfg_file)
        self.assertNotIn('stateDir', result_default)
        self.assertFalse(cfg_file.exists())

        # With --state-dir, config file is written atomically after install succeeds
        result_custom = self.install(target='claude', state_dir=custom_state, config_file=cfg_file)
        self.assertEqual(result_custom['stateDir'], str(custom_state.resolve()))
        self.assertEqual(result_custom['configFile'], str(cfg_file.resolve()))
        self.assertEqual(json.loads(cfg_file.read_text(encoding='utf-8')), {'stateDir': str(custom_state.resolve())})

    def install_legacy_skill_links(self, home, names):
        links = home / 'skills'
        links.mkdir(exist_ok=True)
        for name in names:
            target = home / 'tool-sources' / 'codex-provider-runtime' / 'skills' / name
            target.mkdir(parents=True)
            (target / 'SKILL.md').write_text('old installation')
            (links / name).symlink_to(os.path.relpath(target, links), target_is_directory=True)

    @unittest.skipIf(os.name == 'nt', 'Legacy symlink fixture requires symlink privileges')
    def test_migrates_owned_skill_links_and_removes_old_codex_external_link(self):
        self.install_legacy_skill_links(self.codex, installer.ALL_SKILLS)
        self.install_legacy_skill_links(self.claude, installer.EXTERNAL_SKILLS)
        independent = self.codex / 'skills/codex-delegation'
        independent.mkdir()
        (independent / 'SKILL.md').write_text('independent installation')
        self.install()
        for home, names in [(self.codex, installer.CODEX_SKILLS), (self.claude, installer.EXTERNAL_SKILLS)]:
            for name in names:
                self.assertEqual((home / 'skills' / name).resolve(), self.destination(home) / 'skills' / name)
        removed = self.codex / 'skills/codex-provider-external'
        self.assertFalse(os.path.lexists(removed))
        self.assertEqual((installer.legacy_skill(self.codex, removed.name) / 'SKILL.md').read_text(),
                         'old installation')
        self.assertEqual((independent / 'SKILL.md').read_text(), 'independent installation')
        self.assertFalse((ROOT / 'skills/codex-delegation').exists())

    @unittest.skipIf(os.name == 'nt', 'Legacy symlink fixture requires symlink privileges')
    def test_unrelated_skill_link_is_never_replaced_or_removed(self):
        other = self.root / 'other-install'
        other.mkdir()
        (other / 'SKILL.md').write_text('user owned')
        links = self.codex / 'skills'
        links.mkdir()
        required = links / 'codex-provider-tasks'
        external = links / 'codex-provider-external'
        for link in (required, external):
            link.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(installer.InstallError, 'unrelated skill'):
            self.install(target='codex')
        self.assertEqual(required.resolve(), other)
        required.unlink()
        self.install(target='codex')
        self.assertEqual(external.resolve(), other)

    @unittest.skipIf(os.name == 'nt', 'Legacy symlink fixture requires symlink privileges')
    def test_failed_config_write_restores_migrated_and_removed_links(self):
        self.install_legacy_skill_links(self.codex, installer.ALL_SKILLS)
        with patch.object(installer, 'save_state_dir', side_effect=config.ConfigError('fixture write failure')):
            with self.assertRaisesRegex(config.ConfigError, 'write failure'):
                self.install(target='codex', state_dir=self.root / 'state', config_file=self.root / 'new.json')
        self.assertFalse(self.destination(self.codex).exists())
        for name in installer.ALL_SKILLS:
            self.assertEqual((self.codex / 'skills' / name).resolve(), installer.legacy_skill(self.codex, name))

    def test_first_installer_config_write_preserves_legacy_fields(self):
        cfg_root = self.root / 'config'
        legacy = cfg_root / 'cpr/config.json'
        legacy.parent.mkdir(parents=True)
        fields = {
            'busDir': str(self.root / 'bus'),
            'nodes': {'peer': {'target': 'host', 'remoteCpr': 'cpr'}},
            'unknown': {'preserve': True},
        }
        legacy.write_text(json.dumps(fields), encoding='utf-8')
        env = 'APPDATA' if os.name == 'nt' else 'XDG_CONFIG_HOME'
        with patch.dict(os.environ, {env: str(cfg_root)}):
            os.environ.pop('CPR_CONFIG_FILE', None)
            os.environ.pop('HMUX_CONFIG_FILE', None)
            result = self.install(target='codex', state_dir=self.root / 'state')
        primary = cfg_root / 'hmux/config.json'
        self.assertEqual(result['configFile'], str(primary))
        self.assertEqual(json.loads(primary.read_bytes()), {
            **fields, 'stateDir': str(self.root / 'state'),
            'nodes': {'peer': {**fields['nodes']['peer'], 'remoteCommand': 'cpr'}},
        })
        self.assertEqual(json.loads(legacy.read_bytes()), fields)

    def test_invalid_state_dir_or_failed_install_does_not_mutate_config(self):
        cfg_file = self.root / 'neutral-cfg' / 'config.json'
        not_a_dir = self.root / 'regular-file'
        not_a_dir.write_text('x', encoding='utf-8')

        with self.assertRaisesRegex(installer.InstallError, 'not a directory'):
            self.install(target='claude', state_dir=not_a_dir, config_file=cfg_file)
        self.assertFalse(self.destination(self.claude).exists())
        self.assertFalse(cfg_file.exists())

        # Rollback on link failure must not write config
        with patch.object(installer, 'link_skill', side_effect=installer.InstallError('fixture link failure')):
            with self.assertRaisesRegex(installer.InstallError, 'link failure'):
                self.install(target='claude', state_dir=self.root / 'bus', config_file=cfg_file)
        self.assertFalse(cfg_file.exists())

    def test_windows_untrusted_mount_point_winerror_448_junction_upgrade_and_status(self):
        from harness_mux.harnesses import base as hbase
        from harness_mux.harnesses.registry import ADAPTERS

        # First perform a normal install so destination & skill links exist.
        self.install(target='codex')
        link_path = self.codex / 'skills' / 'agent-mailbox'
        target_path = self.destination(self.codex) / 'skills' / 'agent-mailbox'

        err448 = OSError('untrusted mount point')
        err448.winerror = 448

        real_resolve = Path.resolve
        real_is_file = Path.is_file
        real_readlink = os.readlink

        def fake_resolve(path_self, *args, **kwargs):
            if path_self == link_path:
                raise err448
            return real_resolve(path_self, *args, **kwargs)

        def fake_is_file(path_self, *args, **kwargs):
            if path_self == link_path / 'SKILL.md':
                raise err448
            return real_is_file(path_self, *args, **kwargs)

        def fake_readlink(p):
            if Path(p) == link_path:
                return '\\\\?\\' + str(target_path)
            return real_readlink(p)

        self.assertEqual(hbase._strip_win32_device_prefix(r'\\?\C:\foo\bar'), r'C:\foo\bar')
        self.assertEqual(hbase._strip_win32_device_prefix(r'\??\C:\foo\bar'), r'C:\foo\bar')
        self.assertEqual(hbase._strip_win32_device_prefix(r'\\?\UNC\srv\share\x'), r'\\srv\share\x')

        with patch.object(hbase.sys, 'platform', 'win32'), \
             patch.object(installer.sys, 'platform', 'win32'), \
             patch.object(Path, 'resolve', fake_resolve), \
             patch.object(Path, 'is_file', fake_is_file), \
             patch.object(hbase.os, 'readlink', fake_readlink), \
             patch.object(installer.os, 'readlink', fake_readlink), \
             patch.object(Path, 'is_symlink', lambda p: False if p == link_path else os.path.islink(p)), \
             patch.object(installer, 'is_link', lambda p: True if p == link_path else os.path.islink(p)), \
             patch.object(hbase, 'is_link', lambda p: True if p == link_path else os.path.islink(p)):
            self.assertEqual(hbase.resolve_link_target(link_path), target_path.resolve())
            self.assertTrue(installer.linked_to(link_path, target_path))
            self.assertIsNone(installer.link_skill(self.codex, 'agent-mailbox', target_path))

            rows = hbase.skill_status(ADAPTERS['codex'], self.codex, self.destination(self.codex) / 'skills')
            mailbox_row = next(r for r in rows if r['name'] == 'agent-mailbox')
            self.assertEqual(mailbox_row['status'], 'installed')
            self.assertEqual(mailbox_row['target'], str(target_path.resolve()))

            # An unrelated junction still returns False even under WinError 448.
            other_dir = self.root / 'other-skill'
            other_dir.mkdir()
            self.assertFalse(installer.linked_to(link_path, other_dir))


if __name__ == '__main__':
    unittest.main()
