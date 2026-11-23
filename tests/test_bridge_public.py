# -*- coding: utf-8 -*-
"""Public bridge tests: role guards, G13 binding clear + provenance, degradation.

Minimal inline schema (jobs + job_candidates) keeps this test self-contained
until candidate_store is ported; the full-schema migration fixtures come with G9.
All databases are temporary; no real workspace is touched.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import runtime_config as rc  # noqa: E402
import bridge_to_live as bl  # noqa: E402

JOBS_DDL = ('CREATE TABLE jobs (key TEXT PRIMARY KEY, identity TEXT, body TEXT, jd_hash TEXT,'
            ' first_seen TEXT, updated TEXT, assessment TEXT, binding TEXT)')
CAND_DDL = ('CREATE TABLE job_candidates (candidate_key TEXT PRIMARY KEY, source TEXT, dedup_kind TEXT,'
            ' company TEXT, title TEXT, city TEXT, content_hash TEXT, raw TEXT, first_seen TEXT,'
            ' last_seen TEXT, status TEXT, job_key TEXT)')


@contextmanager
def db(path):
    c = sqlite3.connect(path)
    try:
        with c:
            yield c
    finally:
        c.close()


class TestPublicBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.live = self.root / 'live'
        self.disc = self.root / 'disc'
        self.live.mkdir()
        self.disc.mkdir()
        (self.root / 'preferences.json').write_text(json.dumps(
            {'data_roles': {'live_root': str(self.live), 'discovery_root': str(self.disc)}}),
            encoding='utf-8')
        self.copy = self.disc / 'copy.sqlite3'
        self.livedb = self.live / 'workflow.sqlite3'
        with db(self.copy) as c:
            c.execute(JOBS_DDL)
            c.execute(CAND_DDL)
            c.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)',
                      ('offerio:x1', 'A|B|City', '{"company":"A"}', 'h1', 't0', 't0',
                       '{"decision":"review"}', '{"pdf":"/copy/path/resume.pdf"}'))
            c.execute('INSERT INTO job_candidates VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                      ('offerio:x1', 'offerio', 'exact', 'A', 'B', 'City', 'ch1', '{}',
                       't0', 't0', 'promoted', 'offerio:x1'))
        with db(self.livedb) as c:
            c.execute(JOBS_DDL)

    def bridge(self, note='user confirmed this batch for the live ledger', **kw):
        return bl.bridge(self.copy, note, allow_live=True, root=self.root, **kw)

    def test_requires_allow_live_and_note(self):
        with self.assertRaises(rc.ConfigError):
            bl.bridge(self.copy, 'user confirmed this batch', allow_live=False, root=self.root)
        with self.assertRaises(rc.ConfigError):
            bl.bridge(self.copy, 'short', allow_live=True, root=self.root)
        with db(self.livedb) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)

    def test_missing_config_fails_before_any_db_access(self):
        (self.root / 'preferences.json').unlink()
        ghost = self.disc / 'ghost.sqlite3'
        with self.assertRaises(rc.ConfigError):
            bl.bridge(ghost, 'user confirmed this batch', allow_live=True, root=self.root)
        self.assertFalse(ghost.exists())

    def test_g13_binding_cleared_with_provenance(self):
        out = self.bridge()
        self.assertEqual(out['inserted'], ['offerio:x1'])
        with db(self.livedb) as c:
            row = c.execute('SELECT assessment,binding FROM jobs WHERE key=?', ('offerio:x1',)).fetchone()
        self.assertIsNone(row[1])                      # G13: binding must be NULL in live
        self.assertEqual(json.loads(row[0])['decision'], 'review')
        original = '{"pdf":"/copy/path/resume.pdf"}'
        self.assertEqual(out['binding_cleared'],
                         [{'key': 'offerio:x1',
                           'original_binding_sha256': hashlib.sha256(original.encode('utf-8')).hexdigest()}])
        log = json.loads((self.disc / 'bridge-log.json').read_text(encoding='utf-8'))
        self.assertEqual(log[0]['source_copy_db'], str(self.copy))
        self.assertEqual(log[0]['binding_cleared'], out['binding_cleared'])

    def test_null_binding_has_no_cleared_entry(self):
        with db(self.copy) as c:
            c.execute('UPDATE jobs SET binding=NULL WHERE key=?', ('offerio:x1',))
        out = self.bridge()
        self.assertEqual(out['binding_cleared'], [])

    def test_second_batch_skips_existing(self):
        self.bridge()
        out2 = self.bridge(note='user confirmed the duplicate second batch')
        self.assertEqual(out2['inserted'], [])
        self.assertEqual(out2['skipped_existing'], ['offerio:x1'])

    def test_copy_outside_discovery_rejected(self):
        stray = self.root / 'stray.sqlite3'
        stray.write_bytes(self.copy.read_bytes())
        with self.assertRaises(rc.ConfigError):
            bl.bridge(stray, 'user confirmed this batch', allow_live=True, root=self.root)

    def test_hardlink_alias_of_live_rejected(self):
        alias = self.disc / 'alias-of-live.sqlite3'
        try:
            os.link(str(self.livedb), str(alias))
        except OSError:
            self.skipTest('hardlink creation not permitted on this host')
        with db(alias) as c:
            c.execute(CAND_DDL)
            c.execute('INSERT INTO job_candidates VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                      ('offerio:x1', 'offerio', 'exact', 'A', 'B', 'City', 'ch1', '{}',
                       't0', 't0', 'promoted', 'offerio:x1'))
        with self.assertRaises(rc.ConfigError):
            bl.bridge(alias, 'user confirmed this batch', allow_live=True, root=self.root)

    def test_missing_db_files_rejected_without_creation(self):
        ghost = self.disc / 'ghost.sqlite3'
        with self.assertRaises(rc.ConfigError):
            bl.bridge(ghost, 'user confirmed this batch', allow_live=True, root=self.root)
        self.assertFalse(ghost.exists())
        self.livedb.unlink()
        with self.assertRaises(rc.ConfigError):
            self.bridge()
        self.assertFalse(self.livedb.exists())

    def test_missing_copy_job_row_fails_atomic(self):
        with db(self.copy) as c:
            c.execute("UPDATE job_candidates SET job_key='offerio:ghost' WHERE candidate_key='offerio:x1'")
        with self.assertRaises(rc.ConfigError):
            self.bridge()
        with db(self.livedb) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)

    def test_log_failure_degrades_to_committed_unlogged(self):
        (self.disc / 'bridge-log.json').mkdir()
        out = self.bridge()
        self.assertEqual(out['inserted'], ['offerio:x1'])
        self.assertTrue(out['log_warning']['committed_unlogged'])
        with db(self.livedb) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)

    def test_cli_error_is_json_not_traceback(self):
        self.livedb.write_bytes(b'not a sqlite database at all')
        proc = subprocess.run(
            [sys.executable, '-B', str(SCRIPTS / 'bridge_to_live.py'),
             '--db', str(self.copy), '--note', 'user confirmed this batch',
             '--allow-live', '--root', str(self.root)],
            capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn(b'Traceback', proc.stderr)
        self.assertIn('error', json.loads(proc.stdout.decode('utf-8')))


if __name__ == '__main__':
    unittest.main()