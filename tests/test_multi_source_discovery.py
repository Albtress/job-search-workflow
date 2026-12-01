# -*- coding: utf-8 -*-
"""Offline contracts and end-to-end scheduling for the multi-source discovery path."""
import ast
import io
import json
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import candidate_store as cs
import discovery_cron as cron
import offerio_scraper as offerio
import runtime_config as rc
import scraper_common as sc
import source_registry as registry
from adapters import greenhouse_ats as greenhouse
from adapters import json_feed
from workflow import initialize, read

ALLOW = b'User-agent: *\nAllow: /\n'
JSON_JOB = {'id': '11', 'company': '示例企业', 'title': '检验工程师',
            'city': '上海', 'jd_text': ['岗位职责', '开展质量检测']}
GREENHOUSE_JOB = {'id': 11, 'title': '\u200bQuality Engineer', 'location': {'name': '上海'},
                  'absolute_url': 'https://job-boards.greenhouse.io/example/jobs/11',
                  'updated_at': '2026-11-13T11:12:13-05:00',
                  'content': '&lt;p&gt;Perform QC&lt;/p&gt;&lt;script&gt;hidden()&lt;/script&gt;'
                             '&lt;li&gt;Maintain records&lt;/li&gt;'}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8')


class RobotsTests(unittest.TestCase):
    def test_agent_query_and_octets(self):
        fetch = Mock(return_value=b'User-agent: *\nAllow: /\n'
                                  b'User-agent: PersonalBot\nDisallow: /%E5%B2%97?state=\n'
                                  b'Allow: /%E5%B2%97?state=open$\n')
        base = 'https://jobs.example.invalid'
        with self.assertRaises(sc.GateError):
            sc.robots_gate(fetch, base, '/岗?state=closed', ua='PersonalBot/1')
        self.assertEqual(sc.robots_gate(fetch, base, '/岗?state=%6Fpen', ua='PersonalBot/1')['status'], 'ok')
        self.assertEqual(sc.robots_gate(fetch, base, '/岗?state=closed', ua='OtherBot')['rules_applied'], 1)
        self.assertTrue(sc.rule_matches('/files/%2A$', '/files/*'))
        self.assertFalse(sc.rule_matches('/files/%2F$', '/files//'))

    def test_robots_failure_is_closed(self):
        fetch = Mock(side_effect=urllib.error.URLError('offline fixture'))
        with self.assertRaisesRegex(sc.GateError, 'robots.txt 获取失败'):
            sc.robots_gate(fetch, 'https://jobs.example.invalid', '/jobs')

    def test_redirects_cannot_bypass_checked_target_or_tls(self):
        request = urllib.request.Request('https://jobs.example.invalid/jobs')
        for allowed_robots, target in ((False, 'https://else.example.invalid/jobs'),
                                       (True, 'http://else.example.invalid/robots.txt')):
            handler = sc._DiscoveryRedirect(robots=allowed_robots)
            with self.assertRaises(sc.GateError):
                handler.redirect_request(request, None, 302, '', {}, target)


class NormalizationTests(unittest.TestCase):
    def test_greenhouse_source_date_normalization(self):
        cases = [
            ('2026-11-13T23:12:13-05:00', '2026-11-12T00:00:00Z', '2026-11-13', '2026-11-13'),
            (None, '2026-11-12T00:00:00.123Z', '2026-11-12', '2026-11-12'),
            ('2026-11-10', None, '2026-11-10', '2026-11-10'),
            ('2026-02-30T11:45:12Z', '2026-11-12T00:00:00Z', '2026-02-30T11:45:12Z', ''),
        ]
        for updated, published, normalized, source_date in cases:
            with self.subTest(updated=updated, published=published):
                item = dict(GREENHOUSE_JOB, updated_at=updated, first_published=published,
                            application_deadline='2026-12-20T23:59:59Z')
                row = greenhouse.normalize_item(item, board='example', company='示例企业')
                self.assertEqual(row['update_date'], normalized)
                self.assertEqual(cs._source_date(row), source_date)
                self.assertEqual(row['deadline'], '2026-12-20')

    def test_feed_invalid_primary_id_falls_back_and_zero_is_valid(self):
        for source_id in (False, True, [], ['bad'], {}, None, '  '):
            with self.subTest(source_id=source_id):
                row = json_feed.normalize_item(dict(JSON_JOB, source_id=source_id), feed='public')
                self.assertEqual(row['source_id'], 'public:11')
        row = json_feed.normalize_item(dict(JSON_JOB, source_id=0), feed='public')
        self.assertEqual(row['source_id'], 'public:0')

    def test_feed_explicit_blank_primary_id_with_empty_alias_uses_field_key(self):
        for alias in ('', None, ' \t\u200b', False, []):
            with self.subTest(alias=alias):
                row = json_feed.normalize_item(dict(JSON_JOB, source_id='', id=alias), feed='public')
                self.assertEqual(row['source_id'], '')
                self.assertEqual(row['source'], 'json_feed')
        row = json_feed.normalize_item(dict(JSON_JOB, source_id='', id=0), feed='public')
        self.assertEqual(row['source_id'], 'public:0')

    def test_feed_url_and_application_protocols(self):
        links = [
            ('http://jobs.example.invalid/11', 'http://jobs.example.invalid/11'),
            ('https://jobs.example.invalid/11', 'https://jobs.example.invalid/11'),
            ('mailto:jobs@example.invalid', ''),
            ('javascript:alert(1)', ''),
            ('file:///untrusted', ''),
            ('//jobs.example.invalid/11', ''),
        ]
        for link, expected_url in links:
            with self.subTest(link=link):
                row = json_feed.normalize_item(dict(JSON_JOB, url=link, apply_link=link), feed='public')
                self.assertEqual(row['url'], expected_url)
                self.assertEqual(row['apply_link'], link if link.startswith('mailto:') else expected_url)


class OfferioTlsTests(unittest.TestCase):
    def test_reset_rebuilds_legacy_context_even_with_populated_common_cache(self):
        shared_context = sc._new_ssl_context()
        url = 'https://jobs.example.invalid/11'
        with patch.object(sc, '_SSL_CTX', shared_context), patch.object(offerio, '_SSL_CTX', None):
            with patch.object(sc, '_new_ssl_context', wraps=sc._new_ssl_context) as create:
                with patch.object(urllib.request, 'urlopen', side_effect=lambda *args, **kw: io.BytesIO(b'ok')) as fetch:
                    offerio.fetch_bytes(url)
                    first = fetch.call_args.kwargs['context']
                    offerio.fetch_bytes(url)
                    self.assertIs(fetch.call_args.kwargs['context'], first)
                    offerio._SSL_CTX = None
                    offerio.fetch_bytes(url)
                    second = fetch.call_args.kwargs['context']
                    self.assertEqual(create.call_count, 2)
        self.assertIsNot(first, shared_context)
        self.assertIsNot(second, first)
        self.assertEqual(second.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(second.check_hostname)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'config'
        initialize(self.root)
        self.prefs_path = self.root / 'preferences.json'
        self.prefs = read(self.prefs_path)
        self.prefs['search']['allowed_cities'] = ['上海']
        self.roles = rc.load_roles(self.root)
        self.discovery = self.roles['discovery_root']
        self.db = self.discovery / 'candidates.sqlite3'
        cs.migrate(self.db, root=self.root)
        self.state_path = self.discovery / 'cron-state.json'
        self.prefs['discovery'] = {
            'source_options': {
                'greenhouse_ats': {'companies': [{'board': 'example', 'company': '示例企业'}]},
                'json_feed': {'feeds': [{'name': 'export', 'path': 'jobs.json'}]},
            },
        }
        (self.discovery / 'jobs.json').write_bytes(encoded([JSON_JOB]))
        self.save_prefs()

    def save_prefs(self):
        self.prefs_path.write_bytes(encoded(self.prefs))

    def run_cron(self, runner, *extra):
        output = io.StringIO()
        args = ['--mode', 'discovery_only', '--root', str(self.root), '--db', str(self.db), *extra]
        with redirect_stdout(output):
            code = cron.run(args, runner=runner)
        return code, json.loads(output.getvalue())

    def test_greenhouse_contract_bad_items_raw_snapshot_and_read_only(self):
        companies = self.prefs['discovery']['source_options']['greenhouse_ats']['companies']
        companies.append({'board': 'another', 'company': '另一企业'})
        self.save_prefs()
        payload = encoded({'jobs': [None, dict(GREENHOUSE_JOB, location={}), GREENHOUSE_JOB],
                           'meta': {'total': 3}})
        base = greenhouse.BASE
        responses = {base + '/robots.txt': ALLOW,
                     base + '/v1/boards/example/jobs?content=true': payload,
                     base + '/v1/boards/another/jobs?content=true': payload}
        fetch = Mock(side_effect=responses.__getitem__)
        entries, summary = registry.run_source('greenhouse_ats', self.root, fetch=fetch)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual([row['source_id'] for row in entries], ['example:11', 'another:11'])
        self.assertEqual(set(entries[0]), set(cs.ENTRY_FIELDS))
        self.assertEqual(entries[0]['title'], 'Quality Engineer')
        self.assertEqual(entries[0]['jd_text'], 'Perform QC\nMaintain records')
        self.assertEqual(len(summary['item_errors']), 4)
        path = Path(summary['snapshot_dir'])
        self.assertTrue(path.is_relative_to(self.discovery))
        self.assertEqual((path / 'page-001.json').read_bytes(), payload)
        self.assertEqual(read(path / 'summary.json')['status'], 'ok')
        with closing(cs.connect(self.db, read_only=True, root=self.root)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM job_candidates').fetchone()[0], 0)

    def test_feed_local_and_public_json_have_same_contract(self):
        config = self.prefs['discovery']['source_options']['json_feed']
        config['feeds'].append({'name': 'public', 'url': 'https://jobs.example.invalid/jobs.json'})
        self.save_prefs()
        payload = encoded([JSON_JOB, {'title': '缺字段'}, 'invalid'])
        fetch = Mock(side_effect=[ALLOW, payload])
        rows, summary = registry.run_source('json_feed', self.root, db=self.db, fetch=fetch)
        self.assertEqual([r['source_id'] for r in rows], ['export:11', 'public:11'])
        self.assertEqual(rows[0]['jd_text'], '岗位职责\n开展质量检测')
        self.assertEqual(summary['ingest']['inserted'], 2)
        self.assertEqual(len(summary['item_errors']), 2)
        self.assertEqual((Path(summary['snapshot_dir']) / 'page-002.json').read_bytes(), payload)

    def test_public_feed_stops_at_robots_disallow_or_html(self):
        self.prefs['discovery']['source_options']['json_feed']['feeds'] = [
            {'name': 'public', 'url': 'https://jobs.example.invalid/jobs.json'}]
        self.save_prefs()
        for robots in (b'User-agent: *\nDisallow: /jobs.json\n', b'<html>Login</html>'):
            with self.subTest(robots=robots):
                fetch = Mock(return_value=robots)
                with self.assertRaises(sc.GateError):
                    registry.run_source('json_feed', self.root, fetch=fetch)
                fetch.assert_called_once_with('https://jobs.example.invalid/robots.txt')
        summaries = list((self.discovery / 'discovery').glob('json_feed-*/summary.json'))
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(read(path)['status'] == 'blocked' for path in summaries))

    def test_config_selection_defaults_and_cli_precedence(self):
        self.assertEqual(registry.enabled_sources(self.root), ['offerio'])
        self.prefs['discovery']['sources'] = ['json_feed']
        self.save_prefs()
        self.assertEqual(registry.enabled_sources(self.root), ['json_feed'])
        self.assertEqual(registry.enabled_sources(self.root, ' offerio, json_feed, offerio '),
                         ['offerio', 'json_feed'])
        with self.assertRaises(rc.ConfigError):
            registry.enabled_sources(self.root, 'json_feed,unknown')

    def test_offerio_config_and_registry_cli_override(self):
        self.prefs['discovery']['source_options']['offerio'] = {
            'query': '配置词', 'job_type': '实习', 'page_size': 10}
        self.save_prefs()
        fetch = Mock(side_effect=[ALLOW, encoded({'jobs': [], 'page': 1, 'totalPages': 0})])
        _, summary = registry.run_source('offerio', self.root, overrides={'query': '命令行词'}, fetch=fetch)
        self.assertEqual(summary['params'], {'search': '命令行词', 'jobType': '实习'})
        self.assertIn('pageSize=10', fetch.call_args.args[0])

    def test_failure_then_independent_circuit_and_selected_reset(self):
        self.prefs['discovery']['sources'] = ['offerio', 'json_feed']
        self.save_prefs()
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        self.state_path.write_bytes(encoded(
            {'consecutive_failures': 2, 'first_failure_at': old, 'runs': 4,
             'last_failure_at': old, 'source_unreachable': False}))
        calls = []
        fail_offerio = True

        def runner(command, timeout):
            source = command[command.index('--source') + 1]
            calls.append(source)
            if source == 'json_feed':
                return subprocess.run(command, capture_output=True, timeout=timeout)
            if fail_offerio:
                return subprocess.CompletedProcess(command, 2, b'', b'fake robots block')
            return subprocess.CompletedProcess(command, 0, encoded({'source': source}), b'')

        with patch.object(cron, 'hard_queue', wraps=cron.hard_queue) as queue:
            code, summary = self.run_cron(runner)
            queue.assert_called_once()
        self.assertEqual(code, 1)
        self.assertEqual(summary['status'], 'partial')
        self.assertEqual(calls, ['offerio', 'json_feed'])
        self.assertEqual(summary['sources']['offerio']['error']['type'], 'gate_blocked')
        self.assertEqual(summary['sources']['json_feed']['scrape']['ingest']['inserted'], 1)
        self.assertEqual(len(read(summary['queue_file'])), 1)
        state = read(self.state_path)
        self.assertEqual(state['runs'], 5)
        self.assertEqual(state['sources']['offerio']['consecutive_failures'], 3)
        self.assertTrue(state['sources']['offerio']['source_unreachable'])
        self.assertEqual(state['sources']['json_feed']['consecutive_failures'], 0)

        calls.clear()
        code, summary = self.run_cron(runner, '--sources', 'offerio,json_feed')
        self.assertEqual(code, 1)
        self.assertEqual(calls, ['json_feed'])
        self.assertEqual(summary['sources']['offerio']['reason'], 'source_unreachable')

        fail_offerio = False
        calls.clear()
        code, summary = self.run_cron(runner, '--sources', 'offerio', '--reset-failures')
        self.assertEqual(code, 0)
        self.assertEqual(calls, ['offerio'])
        state = read(self.state_path)
        self.assertFalse(state['sources']['offerio']['source_unreachable'])
        self.assertIn('reset_at', state['sources']['offerio'])
        self.assertNotIn('reset_at', state['sources']['json_feed'])

    def test_all_sources_fail_or_are_blocked_without_hard_queue(self):
        cases = [
            (2, False, 2),
            (2, True, 2),
            (1, False, 1),
        ]
        for child_exit, offerio_unreachable, expected_exit in cases:
            with self.subTest(child_exit=child_exit, offerio_unreachable=offerio_unreachable):
                self.state_path.write_bytes(encoded({'sources': {
                    'offerio': {'source_unreachable': offerio_unreachable},
                }}))
                runner = Mock(return_value=subprocess.CompletedProcess([], child_exit, b'', b'fixture'))
                with patch.object(cron, 'hard_queue') as queue:
                    code, summary = self.run_cron(runner, '--sources', 'offerio,json_feed')
                self.assertEqual(code, expected_exit)
                self.assertEqual(runner.call_count, 1 if offerio_unreachable else 2)
                if offerio_unreachable:
                    self.assertEqual(summary['sources']['offerio']['reason'], 'source_unreachable')
                queue.assert_not_called()
                self.assertNotIn('wake_llm', summary)
                run_dir = Path(summary['summary_file']).parent
                self.assertFalse((run_dir / 'queue.json').exists())
                self.assertFalse((run_dir / 'pending.json').exists())

    def test_live_paths_blocked_before_network_or_lock(self):
        live = self.roles['live_root']
        fetch, runner = Mock(), Mock()
        with self.assertRaises(rc.ConfigError):
            registry.run_source('greenhouse_ats', self.root, snapshot_dir=live / 'snap', fetch=fetch)
        with self.assertRaises(rc.ConfigError):
            self.run_cron(runner, '--sources', 'offerio,json_feed',
                          '--db', str(live / 'workflow.sqlite3'))
        self.prefs['discovery']['source_options']['json_feed']['feeds'] = [
            {'name': 'live', 'path': str(live / 'workflow.sqlite3')}]
        self.save_prefs()
        with self.assertRaises(rc.ConfigError):
            registry.run_source('json_feed', self.root, fetch=fetch)
        fetch.assert_not_called()
        runner.assert_not_called()
        self.assertFalse((self.discovery / 'cron.lock').exists())
        self.assertFalse((live / 'snap').exists())


class DiscoveryImportTests(unittest.TestCase):
    def test_no_send_path_imports_in_discovery_modules(self):
        files = [SCRIPTS / name for name in ('discovery_cron.py', 'scraper_common.py',
                                            'offerio_scraper.py', 'source_registry.py', 'intake.py',
                                            'company_intel.py', 'interview_prep.py')]
        files.extend((SCRIPTS / 'adapters').glob('*.py'))
        forbidden = {'submissions', 'mail_transport', 'mail_sent_copy', 'mail_reader', 'web_executor'}
        for path in files:
            with self.subTest(path=path.name):
                tree = ast.parse(path.read_text(encoding='utf-8'))
                for node in ast.walk(tree):
                    modules = []
                    if isinstance(node, ast.Import):
                        modules = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        modules = [node.module or '', *(alias.name for alias in node.names)]
                    self.assertFalse({module.split('.')[0] for module in modules} & forbidden)
