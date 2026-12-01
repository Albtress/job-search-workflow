# -*- coding: utf-8 -*-
"""Offline integration tests for manual discovery intake."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import candidate_store as cs
import intake
import runtime_config as rc
import source_registry as registry
from workflow import initialize, read

JOB = {'company': '示例企业', 'title': '质量工程师', 'city': '上海', 'jd_text': '开展质检'}


class IntakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'config'
        initialize(self.root)
        self.roles = rc.load_roles(self.root)
        self.discovery = self.roles['discovery_root']
        self.db = self.discovery / 'candidates.sqlite3'
        cs.migrate(self.db, root=self.root)
        prefs_path = self.root / 'preferences.json'
        prefs = read(prefs_path)
        prefs['search']['allowed_cities'] = ['上海']
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding='utf-8')

    def args(self, fmt, *extra, source='manual_feishu'):
        return ['--root', str(self.root), '--db', 'candidates.sqlite3', '--format', fmt,
                '--source-label', source, *extra]

    def write_input(self, name, raw):
        path = self.discovery / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return name

    def records(self):
        with closing(cs.connect(self.db, read_only=True, root=self.root)) as db:
            return [dict(row) for row in db.execute('SELECT * FROM job_candidates ORDER BY candidate_key')]

    def test_csv_bom_chinese_headers_multicolumn_jd_and_bad_row(self):
        raw = ('企业名称,岗位名称,工作地点,岗位职责,任职要求,投递邮箱,岗位编号,发布时间\r\n'
               '示例企业,质量工程师,上海,"完成质检\r\n记录结果",本科及以上,hr@example.invalid,42,2026-11-13T23:00:00-05:00\r\n'
               '示例企业,缺地点,,无,无,,,\r\n').encode('utf-8-sig')
        name = self.write_input('inbox/jobs.csv', raw)
        summary = intake.run(self.args('csv', '--input', name, source=' Manual_Feishu '))
        self.assertEqual(summary['items_seen'], 2)
        self.assertEqual(summary['ingest']['inserted'], 1)
        self.assertEqual([error['row'] for error in summary['item_errors']], [3])
        self.assertFalse(summary['officially_verified'])
        self.assertEqual(Path(summary['raw_file']).read_bytes(), raw)
        self.assertEqual(read(Path(summary['snapshot_dir']) / 'summary.json')['status'], 'ok')
        row, = self.records()
        self.assertEqual(row['candidate_key'], 'manual_feishu:42')
        self.assertEqual(row['jd_text'], '完成质检\r\n记录结果\n本科及以上')
        self.assertEqual(row['apply_link'], 'mailto:hr@example.invalid')
        self.assertEqual(row['update_date'], '2026-11-13')

    def test_csv_blank_comma_rows_are_not_counted(self):
        raw = ('公司,岗位,城市\r\n'
               ',,\r\n'
               '示例企业,质量工程师,上海\r\n'
               ' ,\t,\u200b\x01\r\n'
               '\r\n').encode('utf-8')
        name = self.write_input('blank-rows.csv', raw)
        summary = intake.run(self.args('csv', '--input', name))
        self.assertEqual(summary['items_seen'], 1)
        self.assertEqual(summary['ingest']['inserted'], 1)
        self.assertEqual(summary['item_errors'], [])
        self.assertEqual(Path(summary['raw_file']).read_bytes(), raw)

    def test_csv_column_map_overrides_and_adds_aliases(self):
        name = self.write_input('custom.csv', '公司,公司全称,工种,站点,要做的事,任职要求\n'
                                '上海,示例企业,分析工程师,,样品分析,本科\n'.encode('utf-8'))
        mapping = {'公司': 'city', '公司全称': 'company', '工种': 'title',
                   '站点': 'city', '要做的事': 'jd_text'}
        config = self.write_input('maps/custom.json', json.dumps(mapping, ensure_ascii=False).encode('utf-8'))
        summary = intake.run(self.args('csv', '--input', name, '--column-map', config,
                                       '--snapshot-dir', 'manual-snapshots'))
        self.assertFalse(summary['item_errors'])
        self.assertEqual(Path(summary['snapshot_dir']).parent, self.discovery / 'manual-snapshots')
        row, = self.records()
        self.assertEqual((row['company'], row['title'], row['city']), ('示例企业', '分析工程师', '上海'))
        self.assertEqual(row['jd_text'], '样品分析\n本科')

    def test_json_object_and_array_dedupe_with_native_field_key(self):
        first = dict(JOB, source='offerio')
        summary = intake.run(self.args('json', '--stdin', source='manual_boss'),
                             stdin=io.StringIO(json.dumps(first)))
        self.assertEqual(summary['ingest']['inserted'], 1)
        repeated = [first, {'title': '缺字段'}, None]
        summary = intake.run(self.args('json', '--stdin', source='manual_boss'),
                             stdin=io.BytesIO(json.dumps(repeated).encode('utf-8')))
        self.assertEqual(summary['ingest']['updated'], 1)
        self.assertEqual(summary['ingest']['inserted'], 0)
        self.assertEqual(len(summary['item_errors']), 2)
        row, = self.records()
        self.assertEqual(row['candidate_key'], cs.candidate_key(
            'manual_boss', None, JOB['company'], JOB['title'], JOB['city']))
        self.assertIsNone(row['source_id'])
        self.assertEqual(row['dedup_kind'], 'fields')
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['jd_text'], JOB['jd_text'])

    def test_text_file_header_and_cli_precedence(self):
        raw = '公司：示例企业\n岗位: 旧标题\n城市：上海\n薪资: 面议\n \n岗位正文\u200b\x01\n第二行'.encode('utf-8')
        path = self.write_input('raw.txt', raw)
        summary = intake.run(self.args('text', '--input', path, '--title', '实验技术员',
                                       '--salary', '8-10K', source='manual_official'))
        self.assertEqual(Path(summary['raw_file']).read_bytes(), raw)
        row, = self.records()
        self.assertEqual(row['title'], '实验技术员')
        self.assertEqual(row['salary_raw'], '8-10K')
        self.assertEqual(row['company'], JOB['company'])
        self.assertEqual(row['jd_text'], '岗位正文\n第二行')

    def test_text_stdin_cli(self):
        raw = '招聘启事\n\n开展实验和数据整理'.encode('utf-8')
        args = self.args('text', '--stdin', '--company', '示例企业', '--title', '检测员',
                         '--city', '上海', '--source-id', '0', source='manual_51job')
        process = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'intake.py'), *args],
                                 input=raw, capture_output=True, timeout=15)
        self.assertEqual(process.returncode, 0, (process.stdout + process.stderr).decode('utf-8', errors='replace'))
        self.assertEqual(process.stderr, b'')
        self.assertEqual(json.loads(process.stdout)['entries_normalized'], 1)
        row, = self.records()
        self.assertEqual(row['candidate_key'], 'manual_51job:0')
        self.assertEqual(row['jd_text'], raw.decode('utf-8'))

    def test_unsafe_protocols_iso_dates_and_source_label_guard(self):
        item = dict(JOB, url='javascript:alert(1)', apply_link='file:///credential',
                    deadline='2026-12-20T23:59:59Z', update_date='2026-02-30T09:00:00Z')
        summary = intake.run(self.args('json', '--stdin', source='manual_xhs'),
                             stdin=io.StringIO(json.dumps(item)))
        self.assertEqual(summary['entries_normalized'], 1)
        row, = self.records()
        self.assertEqual((row['url'], row['apply_link']), ('', ''))
        self.assertEqual(row['deadline'], '2026-12-20')
        self.assertEqual(row['update_date'], '2026-02-30T09:00:00Z')
        for source in ('offerio', 'greenhouse_ats', 'json_feed', 'manual_../../x'):
            with (self.subTest(source=source),
                  redirect_stdout(io.StringIO()) as output,
                  redirect_stderr(io.StringIO()) as error):
                self.assertEqual(intake.main(self.args('json', '--stdin', source=source)), 2)
                self.assertEqual(output.getvalue(), '')
                self.assertEqual(json.loads(error.getvalue())['status'], 'blocked')

    def test_invalid_json_reports_failure_on_stderr(self):
        name = self.write_input('broken.json', b'{')
        with (redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as error):
            self.assertEqual(intake.main(self.args('json', '--input', name)), 1)
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(json.loads(error.getvalue())['status'], 'failed')

    def test_dry_run_export_round_trip_preserves_blank_id(self):
        items = [JOB, dict(JOB, title='研发技术员', id=77, url='https://example.invalid/job',
                          apply_link='http://example.invalid/apply')]
        with (patch.object(cs, 'CandidateStore') as store,
              patch.object(intake, 'hard_queue') as queue):
            summary = intake.run(self.args('json', '--stdin', '--dry-run', '--run-triage',
                                           '--export-feed', 'feeds/import.json'),
                                 stdin=io.StringIO(json.dumps(items)))
        store.assert_not_called()
        queue.assert_not_called()
        self.assertNotIn('triage', summary)
        self.assertNotIn('sweep', summary)
        self.assertNotIn('stats', summary)
        self.assertEqual(self.records(), [])
        exported = read(summary['export_feed'])
        self.assertEqual(set(exported[0]), set(cs.ENTRY_FIELDS))
        self.assertEqual([item['source_id'] for item in exported], ['', '77'])
        self.assertTrue(Path(summary['snapshot_dir']).is_relative_to(self.discovery))

        prefs_path = self.root / 'preferences.json'
        prefs = read(prefs_path)
        prefs['discovery'] = {'source_options': {'json_feed': {
            'feeds': [{'name': 'intake', 'path': 'feeds/import.json'}]}}}
        prefs_path.write_text(json.dumps(prefs), encoding='utf-8')
        fetch = Mock(side_effect=AssertionError('local feed tried to fetch'))
        rows, result = registry.run_source('json_feed', self.root, db=self.db, fetch=fetch)
        self.assertEqual(result['ingest']['inserted'], 2)
        self.assertEqual([row['source_id'] for row in rows], ['', 'intake:77'])
        self.assertEqual(rows[1]['url'], items[1]['url'])
        self.assertEqual(rows[1]['apply_link'], items[1]['apply_link'])
        fetch.assert_not_called()

    def test_import_sweeps_expired_candidate_before_triage(self):
        items = [dict(JOB, deadline='2000-01-01', source_id='expired'),
                 dict(JOB, source_id='open')]
        summary = intake.run(self.args('json', '--stdin', '--run-triage'),
                             stdin=io.StringIO(json.dumps(items)))
        self.assertEqual(summary['ingest']['inserted'], 2)
        self.assertEqual(summary['sweep']['expired'], ['manual_feishu:expired'])
        self.assertEqual(summary['stats'], {'expired': 1, 'needs_manual_check': 1})
        self.assertEqual(summary['triage']['open'], 1)
        self.assertEqual(self.records()[0]['status'], 'expired')
        snapshot = read(Path(summary['snapshot_dir']) / 'summary.json')
        self.assertEqual(snapshot['sweep'], summary['sweep'])
        self.assertEqual(snapshot['stats'], summary['stats'])

    def test_run_triage_returns_hard_stats_without_evaluations_or_network(self):
        payload = io.StringIO(json.dumps(JOB))
        with (patch.object(intake, 'hard_queue', wraps=intake.hard_queue) as queue,
              patch('urllib.request.urlopen', side_effect=AssertionError('network access')) as network):
            summary = intake.run(self.args('json', '--stdin', '--run-triage'), stdin=payload)
        queue.assert_called_once_with(self.db.resolve(), self.root)
        network.assert_not_called()
        self.assertEqual(summary['triage']['open'], 1)
        self.assertEqual(summary['triage']['queue'], 1)
        with closing(cs.connect(self.db, read_only=True, root=self.root)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM job_evaluations').fetchone()[0], 0)

    def test_live_role_rejects_all_data_paths_before_reading(self):
        live = self.roles['live_root']
        targets = {'--db': live / 'workflow.sqlite3', '--snapshot-dir': live / 'snapshots',
                   '--export-feed': live / 'feed.json', '--input': live / 'input.csv',
                   '--column-map': live / 'map.json'}
        ledger = targets['--db']
        before = ledger.read_bytes()
        for flag, path in targets.items():
            with self.subTest(flag=flag):
                origin = [] if flag == '--input' else ['--stdin']
                stdin = Mock()
                with self.assertRaises(rc.ConfigError):
                    intake.run(self.args('csv', *origin, flag, str(path)), stdin=stdin)
                stdin.read.assert_not_called()
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.discovery / 'discovery').exists())
        self.assertFalse((live / 'snapshots').exists())
        self.assertFalse((live / 'feed.json').exists())

    def test_intake_refuses_unc_and_windows_reserved_path_components(self):
        for path in (r'\\server\share\jobs.json', 'NUL.json', 'AUX/jobs.json', 'jobs.json:stream'):
            with self.subTest(path=path):
                with self.assertRaises(rc.ConfigError):
                    intake.run(self.args('json', '--input', path, '--dry-run'))
        self.assertFalse((self.discovery / 'discovery').exists())

    def test_existing_export_path_is_rejected_without_overwrite(self):
        name = self.write_input('feeds/saved.json', b'[]')
        with self.assertRaises(rc.ConfigError):
            intake.run(self.args('json', '--stdin', '--export-feed', name),
                       stdin=io.StringIO(json.dumps(JOB)))
        self.assertEqual((self.discovery / name).read_bytes(), b'[]')
        self.assertEqual(self.records(), [])


if __name__ == '__main__':
    unittest.main()
