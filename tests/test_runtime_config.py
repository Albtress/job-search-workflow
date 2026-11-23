# -*- coding: utf-8 -*-
"""runtime_config tests: fail-closed role validation, alias rejection, mail binding.

All paths are temporary; nothing touches any real workspace.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / 'skills' / 'job-search-workflow' / 'scripts'))
import runtime_config as rc  # noqa: E402


def write_prefs(root, live, disc):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'preferences.json').write_text(json.dumps(
        {'data_roles': {'live_root': str(live), 'discovery_root': str(disc)}}), encoding='utf-8')


class TestRoles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.live = self.root / 'live'
        self.disc = self.root / 'disc'
        self.live.mkdir()
        self.disc.mkdir()

    def test_empty_default_root_environment_uses_home_data_directory(self):
        script = ('import os; from pathlib import Path; '
                  'os.environ["JOB_SEARCH_DATA"] = ""; '
                  'from runtime_config import DEFAULT_ROOT; '
                  'assert DEFAULT_ROOT == Path.home() / ".local/share/job-search-workflow"')
        subprocess.run([sys.executable, '-B', '-c', script],
                       cwd=Path(rc.__file__).parent, check=True)

    def test_missing_prefs_fail_closed(self):
        with self.assertRaises(rc.ConfigError):
            rc.load_roles(self.root)

    def test_missing_or_empty_roles_fail_closed(self):
        for roles in ({}, {'live_root': str(self.live)}, {'discovery_root': str(self.disc)},
                      {'live_root': '', 'discovery_root': str(self.disc)},
                      {'live_root': str(self.live), 'discovery_root': '   '}):
            (self.root / 'preferences.json').write_text(json.dumps({'data_roles': roles}), encoding='utf-8')
            with self.assertRaises(rc.ConfigError):
                rc.load_roles(self.root)

    def test_same_root_rejected(self):
        write_prefs(self.root, self.live, self.live)
        with self.assertRaises(rc.ConfigError):
            rc.load_roles(self.root)

    def test_nested_roots_rejected(self):
        write_prefs(self.root, self.live, self.live / 'sub')
        with self.assertRaises(rc.ConfigError):
            rc.load_roles(self.root)
        write_prefs(self.root, self.disc / 'sub', self.disc)
        with self.assertRaises(rc.ConfigError):
            rc.load_roles(self.root)

    def test_valid_roles_load(self):
        write_prefs(self.root, self.live, self.disc)
        roles = rc.load_roles(self.root)
        self.assertEqual(roles['live_root'], self.live)
        self.assertEqual(roles['discovery_root'], self.disc)

    def test_discovery_guard_rejects_live_subpath_and_normalization(self):
        write_prefs(self.root, self.live, self.disc)
        roles = rc.load_roles(self.root)
        for target in (self.live, self.live / 'workflow.sqlite3',
                       self.disc / '..' / 'live' / 'x.sqlite3',
                       Path(str(self.live).upper()) / 'x.sqlite3'):
            with self.assertRaises(rc.ConfigError):
                rc.guard_discovery_target(target, roles)
        ok = self.disc / 'copy.sqlite3'
        self.assertEqual(rc.guard_discovery_target(ok, roles), ok)

    def test_discovery_guard_rejects_symlink_alias(self):
        write_prefs(self.root, self.live, self.disc)
        roles = rc.load_roles(self.root)
        alias = self.disc / 'looks-like-disc'
        try:
            os.symlink(str(self.live), str(alias), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlink creation not permitted on this host')
        with self.assertRaises(rc.ConfigError):
            rc.guard_discovery_target(alias / 'workflow.sqlite3', roles)

    def test_samefile_hardlink_alias_detected(self):
        a = self.disc / 'real.sqlite3'
        a.write_bytes(b'x')
        b = self.disc / 'alias.sqlite3'
        try:
            os.link(str(a), str(b))
        except OSError:
            self.skipTest('hardlink creation not permitted on this host')
        self.assertTrue(rc.same_path(a, b))


class TestBridgePair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.live = self.root / 'live'
        self.disc = self.root / 'disc'
        self.live.mkdir()
        self.disc.mkdir()
        write_prefs(self.root, self.live, self.disc)
        self.roles = rc.load_roles(self.root)
        self.copy = self.disc / 'copy.sqlite3'
        self.livedb = self.live / 'workflow.sqlite3'
        self.copy.write_bytes(b'x')
        self.livedb.write_bytes(b'y')

    def test_requires_allow_live(self):
        with self.assertRaises(rc.ConfigError):
            rc.guard_bridge_pair(self.copy, self.livedb, self.roles, allow_live=False)

    def test_copy_outside_discovery_rejected(self):
        stray = self.root / 'stray.sqlite3'
        stray.write_bytes(b'x')
        with self.assertRaises(rc.ConfigError):
            rc.guard_bridge_pair(stray, self.livedb, self.roles, allow_live=True)

    def test_target_outside_live_rejected(self):
        with self.assertRaises(rc.ConfigError):
            rc.guard_bridge_pair(self.copy, self.copy, self.roles, allow_live=True)

    def test_hardlink_same_file_rejected(self):
        alias = self.disc / 'alias-of-live.sqlite3'
        try:
            os.link(str(self.livedb), str(alias))
        except OSError:
            self.skipTest('hardlink creation not permitted on this host')
        with self.assertRaises(rc.ConfigError):
            rc.guard_bridge_pair(alias, self.livedb, self.roles, allow_live=True)

    def test_missing_files_rejected_without_creation(self):
        ghost = self.disc / 'ghost.sqlite3'
        with self.assertRaises(rc.ConfigError):
            rc.guard_bridge_pair(ghost, self.livedb, self.roles, allow_live=True)
        self.assertFalse(ghost.exists())

    def test_valid_pair_passes(self):
        c, l = rc.guard_bridge_pair(self.copy, self.livedb, self.roles, allow_live=True)
        self.assertEqual((c, l), (self.copy, self.livedb))


class TestMailConfirmation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.private = self.root / 'private'
        self.private.mkdir()
        self.conf = {'confirmed': True,
                     'smtp': {'host': 'smtp.example.test', 'username': 'user@example.test', 'port': 465},
                     'imap': {'host': 'imap.example.test', 'username': 'user@example.test', 'port': 993}}

    def write(self, conf):
        (self.private / 'mail-endpoint.json').write_text(json.dumps(conf), encoding='utf-8')

    def test_missing_confirmation_fail_closed(self):
        with self.assertRaises(rc.ConfigError):
            rc.load_mail_confirmation(self.root)

    def test_unconfirmed_or_incomplete_rejected(self):
        bad = dict(self.conf, confirmed=False)
        self.write(bad)
        with self.assertRaises(rc.ConfigError):
            rc.load_mail_confirmation(self.root)
        for section, field in (('smtp', 'host'), ('smtp', 'username'), ('imap', 'port')):
            bad = json.loads(json.dumps(self.conf))
            bad[section][field] = '' if field != 'port' else 0
            self.write(bad)
            with self.assertRaises(rc.ConfigError):
                rc.load_mail_confirmation(self.root)

    def test_valid_confirmation_loads(self):
        self.write(self.conf)
        conf = rc.load_mail_confirmation(self.root)
        self.assertEqual(conf['smtp']['host'], 'smtp.example.test')

    def test_credential_binding(self):
        secret = self.private / 'smtp-auth.dpapi'
        secret.write_bytes(b'blob')
        meta = secret.with_suffix(secret.suffix + '.endpoint.json')
        with self.assertRaises(rc.ConfigError):
            rc.check_credential_binding(secret, 'smtp.example.test', 'user@example.test')
        meta.write_text(json.dumps({'smtp_host': 'smtp.example.test',
                                    'imap_host': 'imap.example.test',
                                    'username': 'user@example.test'}), encoding='utf-8')
        self.assertTrue(rc.check_credential_binding(secret, 'smtp.example.test', 'user@example.test'))
        self.assertTrue(rc.check_credential_binding(secret, 'imap.example.test', 'user@example.test',
                                                    protocol='imap'))
        with self.assertRaises(rc.ConfigError):
            rc.check_credential_binding(secret, 'smtp.other.test', 'user@example.test')
        with self.assertRaises(rc.ConfigError):
            rc.check_credential_binding(secret, 'smtp.example.test', 'other@example.test')
        with self.assertRaises(rc.ConfigError):
            rc.check_credential_binding(secret, 'smtp.example.test', 'user@example.test',
                                        protocol='imap')
        with self.assertRaises(rc.ConfigError):
            rc.check_credential_binding(secret, 'smtp.example.test', 'user@example.test',
                                        protocol='pop3')


if __name__ == '__main__':
    unittest.main()