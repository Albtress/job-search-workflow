# -*- coding: utf-8 -*-
"""Offline checks for company intelligence storage, feeds and exports."""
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
import company_intel as intel
import runtime_config as rc
from workflow import initialize, read

COMPANY = 'ＡＣＭＥ 科技'
JOB = {'company': COMPANY, 'category': 'interview', 'source': 'nowcoder',
       'role_hint': '质量控制', 'title': '一轮面试', 'body': '讨论质量控制与岗位职责'}
FEED = 'https://feeds.example.invalid/company.xml'
ROBOTS = 'https://feeds.example.invalid/robots.txt'
ALLOW = b'User-agent: *\nAllow: /\n'


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode('utf-8')


class CompanyIntelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'config'
        initialize(self.root)
        self.roles = rc.load_roles(self.root)
        self.discovery = self.roles['discovery_root']
        self.db = self.discovery / 'candidates.sqlite3'
        cs.migrate(self.db, root=self.root)

    def args(self, *command, db='candidates.sqlite3'):
        return ['--root', str(self.root), '--db', str(db), *command]

    def invoke(self, *command, code=0, fetch=None, stdin=None, db='candidates.sqlite3'):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            rc_value = intel.main(self.args(*command, db=db), fetch=fetch, stdin=stdin)
        self.assertEqual(rc_value, code, output.getvalue() + error.getvalue())
        self.assertEqual((error if code == 0 else output).getvalue(), '')
        return json.loads((output if code == 0 else error).getvalue())

    def ingest(self, data, *extra):
        return self.invoke('import', '--format', 'json', '--stdin', *extra,
                           stdin=io.BytesIO(json_bytes(data)))

    def test_migration_idempotent_and_rollback_keep_other_tables(self):
        with closing(cs.CandidateStore(self.db, root=self.root)) as store:
            store.ingest([{'source': 'example', 'source_id': '1', 'company': COMPANY,
                           'title': '质量工程师', 'city': '上海'}])

        def baseline():
            with closing(cs.connect(self.db, read_only=True, root=self.root)) as conn:
                legacy = cs.legacy_fingerprint(conn)
                extensions = {
                    name: (conn.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0],
                           [tuple(row) for row in conn.execute('SELECT * FROM ' + name)])
                    for name in ('job_candidates', 'job_evaluations', 'job_outcomes')
                }
                return legacy, extensions

        before = baseline()
        self.invoke('migrate')
        self.ingest(JOB)
        self.invoke('migrate')
        self.assertEqual(self.invoke('list')['count'], 1)
        with closing(cs.connect(self.db, read_only=True, root=self.root)) as conn:
            info = conn.execute('PRAGMA index_info(company_intel_company)')
            self.assertEqual([row['name'] for row in info], ['company_norm', 'category'])
        self.assertEqual(baseline(), before)
        self.invoke('migrate', '--rollback')
        self.invoke('migrate', '--rollback')
        with closing(cs.connect(self.db, read_only=True, root=self.root)) as conn:
            names = {row[0] for row in conn.execute('SELECT name FROM sqlite_master')}
        self.assertNotIn('company_intel', names)
        self.assertNotIn('company_intel_company', names)
        self.assertEqual(baseline(), before)

    def test_json_import_normalized_url_upserts_and_bad_rows_continue(self):
        self.invoke('migrate')
        first = dict(JOB, url='HTTPS://EXAMPLE.invalid:443/posts/1#comment',
                     published_date='2026-11-22T23:50:00-05:00', tags=[' 面试 ', '面试', '流程'])
        second = dict(first, body='补充内容\u200b\x01', url='https://example.invalid/posts/1',
                      published_date='2026-02-30T10:00:00Z')
        timestamps = ('2026-11-23T10:00:00+08:00', '2026-11-24T10:00:00+08:00')
        with patch.object(cs, 'now', side_effect=timestamps):
            imported = self.ingest(first)
            original = self.invoke('list')['items'][0]
            updated = self.ingest([None, dict(JOB, body=' '), dict(JOB, category='fake'),
                                   dict(JOB, trust_level='official_notice'), second])
        self.assertEqual(imported['ingest'], {'inserted': 1, 'updated': 0})
        self.assertEqual(original['published_date'], '2026-11-22')
        self.assertEqual(Path(imported['raw_file']).read_bytes(), json_bytes(first))
        self.assertEqual(updated['ingest'], {'inserted': 0, 'updated': 1})
        self.assertEqual([item['row'] for item in updated['item_errors']], [1, 2, 3, 4])
        result = self.invoke('list', '--company', 'acme科技')
        self.assertEqual(result['count'], 1)
        row = result['items'][0]
        self.assertEqual(row['body'], '补充内容')
        self.assertEqual(row['trust_level'], 'unverified_community')
        self.assertEqual(row['company_norm'], 'acme科技')
        self.assertEqual(row['tags'], ['面试', '流程'])
        self.assertEqual(row['url'], 'https://example.invalid/posts/1')
        self.assertEqual(row['published_date'], second['published_date'])
        self.assertEqual(row['first_seen'], timestamps[0])
        self.assertEqual(row['last_seen'], timestamps[1])
        self.assertEqual(json.loads(row['raw']), second)

    def test_csv_bom_invalid_links_and_fallback_dedupe(self):
        self.invoke('migrate')
        raw = ('公司,分类,来源,标题,正文,标签,链接,日期\n'
               'ACME科技,review_negative,kanzhun,需要核实,分享者称有加班,"加班,匿名",javascript:alert(1),2026-11-18\n'
               'ACME科技,review_negative,kanzhun,需要核实,分享者称有加班,"加班,匿名",file:///tmp/x,2026-11-18\n'
               'ACME科技,interview,nowcoder,,,,,\n'
               ',,,,,,,\n').encode('utf-8-sig')
        path = self.discovery / 'intel.csv'
        path.write_bytes(raw)
        result = self.invoke('import', '--format', 'csv', '--input', path.name)
        self.assertEqual(result['items_seen'], 3)
        self.assertEqual(result['ingest'], {'inserted': 1, 'updated': 1})
        self.assertEqual(result['item_errors'][0]['row'], 4)
        entry, = self.invoke('list')['items']
        self.assertEqual(entry['url'], '')
        self.assertEqual(entry['intel_key'], 'kanzhun:acme科技:review_negative:'
                         + cs.sha('需要核实\x00分享者称有加班')[:12])
        self.assertEqual(Path(result['raw_file']).read_bytes(), raw)

    def test_fallback_dedupe_distinguishes_title_body_boundaries(self):
        self.invoke('migrate')
        result = self.ingest([dict(JOB, title='ab', body='c'), dict(JOB, title='a', body='bc')])
        self.assertEqual(result['ingest'], {'inserted': 2, 'updated': 0})
        self.assertEqual(self.invoke('list')['count'], 2)

    def test_text_file_metadata_and_stdin_dry_run(self):
        self.invoke('migrate')
        raw = ('公司：ＡＣＭＥ 科技\r\n来源: boss\r\n分类: salary_report\r\n标签：薪资、税前\r\n'
               '标题: 旧标题\r\n \r\n分享者称薪资范围待核实').encode('utf-8')
        path = self.discovery / 'intel.txt'
        path.write_bytes(raw)
        imported = self.invoke('import', '--format', 'text', '--input', path.name,
                               '--title', '薪资口径', '--role-hint', '质量控制')
        self.assertEqual(Path(imported['raw_file']).read_bytes(), raw)
        row, = self.invoke('list')['items']
        self.assertEqual((row['title'], row['body']), ('薪资口径', '分享者称薪资范围待核实'))
        self.assertEqual(row['tags'], ['薪资', '税前'])
        args = self.args('import', '--format', 'text', '--stdin', '--dry-run',
                         '--company', COMPANY, '--category', 'company_news', '--source', 'official',
                         '--trust-level', 'official_notice')
        command = [sys.executable, '-B', str(SCRIPTS / 'company_intel.py'), *args]
        completed = subprocess.run(command, input='公司公告正文'.encode('utf-8'),
                                   capture_output=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode('utf-8'))
        summary = json.loads(completed.stdout)
        self.assertEqual(summary['entries_normalized'], 1)
        self.assertNotIn('ingest', summary)
        self.assertEqual(self.invoke('list')['count'], 1)

    def test_fetch_json_preserves_item_source_and_ignores_self_reported_trust(self):
        self.invoke('migrate')
        items = [dict(JOB, url='https://example.invalid/a#comment', trust_level='official_notice'),
                 {'company': COMPANY, 'body': '公开新闻', 'url': 'https://example.invalid/b'}]
        payload = json_bytes(items)
        fetch = Mock(side_effect=[ALLOW, payload])
        result = self.invoke('fetch-feed', '--url', FEED, fetch=fetch)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [ROBOTS, FEED])
        self.assertEqual(Path(result['raw_file']).read_bytes(), payload)
        self.assertEqual(result['ingest']['inserted'], 2)
        rows = self.invoke('list')['items']
        self.assertEqual({row['category'] for row in rows}, {'company_news', 'interview'})
        self.assertEqual({row['url'] for row in rows}, {'https://example.invalid/a', 'https://example.invalid/b'})
        by_url = {row['url']: row for row in rows}
        community = by_url['https://example.invalid/a']
        public = by_url['https://example.invalid/b']
        self.assertEqual((community['source'], community['trust_level']),
                         ('nowcoder', 'unverified_community'))
        self.assertEqual((public['source'], public['trust_level']), ('other', 'public_news'))

    def test_fetch_json_rejects_incompatible_cli_trust_for_final_community_source(self):
        self.invoke('migrate')
        items = [dict(JOB, source='other', url='https://example.invalid/a'),
                 dict(JOB, url='https://example.invalid/b')]
        payload = json_bytes(items)
        rejected = self.invoke('fetch-feed', '--url', FEED, '--trust-level', 'official_notice',
                               fetch=Mock(side_effect=[ALLOW, payload]), code=2)
        self.assertIn('unverified_community', rejected['error'])
        self.assertEqual(self.invoke('list')['count'], 0)

        fetch = Mock()
        self.invoke('fetch-feed', '--url', FEED, '--source', 'nowcoder', '--trust-level',
                    'public_news', fetch=fetch, code=2)
        fetch.assert_not_called()

        result = self.invoke('fetch-feed', '--url', FEED, '--source', 'official', '--trust-level',
                             'official_notice', fetch=Mock(side_effect=[ALLOW, payload]))
        self.assertEqual(result['ingest']['inserted'], 2)
        rows = self.invoke('list')['items']
        self.assertEqual({(row['source'], row['trust_level']) for row in rows},
                         {('official', 'official_notice')})

    def test_fetch_feed_dry_run_keeps_snapshot_without_ingesting(self):
        self.invoke('migrate')
        payload = json_bytes([JOB, {}])
        fetch = Mock(side_effect=[ALLOW, payload])
        with patch.object(intel, '_ingest') as ingest:
            result = self.invoke('fetch-feed', '--url', FEED, '--dry-run', fetch=fetch)
        ingest.assert_not_called()
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [ROBOTS, FEED])
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['entries_normalized'], 1)
        self.assertEqual(len(result['item_errors']), 1)
        self.assertEqual(Path(result['raw_file']).read_bytes(), payload)
        self.assertNotIn('ingest', result)
        self.assertTrue(read(Path(result['snapshot_dir']) / 'summary.json')['dry_run'])
        self.assertEqual(self.invoke('list')['count'], 0)

    def test_fetch_rss_and_atom_default_and_explicit_fields(self):
        self.invoke('migrate')
        rss = (b'<rss version="2.0"><channel><item><title>Official news</title><description>Body</description>'
               b'<link>https://example.invalid/news</link><pubDate>Fri, 27 Nov 2026 11:00:00 GMT</pubDate>'
               b'<category>Hiring</category></item></channel></rss>')
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom</title>'
                b'<link rel="self" href="/not-the-post"/><link rel="alternate" href="/posts/2"/>'
                b'<updated>2026-11-28T22:45:00Z</updated><summary>Atom body</summary>'
                b'<category term="Company"/></entry></feed>')
        official = self.invoke('fetch-feed', '--url', FEED, '--company', COMPANY, '--source', 'official',
                               '--trust-level', 'official_notice', fetch=Mock(side_effect=[ALLOW, rss]))
        self.assertEqual(Path(official['raw_file']).read_bytes(), rss)
        self.invoke('fetch-feed', '--url', FEED, '--company', COMPANY, '--role-hint', '技术支持',
                    fetch=Mock(side_effect=[ALLOW, atom]))
        atom_row, rss_row = self.invoke('list', '--category', 'company_news')['items']
        self.assertEqual((rss_row['published_date'], rss_row['trust_level']), ('2026-11-27', 'official_notice'))
        self.assertEqual(rss_row['tags'], ['Hiring'])
        self.assertEqual((atom_row['published_date'], atom_row['source']), ('2026-11-28', 'rss'))
        self.assertEqual(atom_row['url'], 'https://feeds.example.invalid/posts/2')
        self.assertEqual(atom_row['tags'], ['Company'])
        self.assertEqual(atom_row['role_hint'], '技术支持')

    def test_robots_disallow_and_html_stop_before_fetching_feed(self):
        self.invoke('migrate')
        for robots in (b'User-agent: *\nDisallow: /company.xml\n', b'<html>Sign in</html>'):
            with self.subTest(robots=robots):
                fetch = Mock(return_value=robots)
                reply = self.invoke('fetch-feed', '--url', FEED, '--company', COMPANY,
                                    code=2, fetch=fetch)
                self.assertEqual(reply['status'], 'blocked')
                fetch.assert_called_once_with(ROBOTS)
        self.assertEqual(self.invoke('list')['count'], 0)

    def test_xml_rejects_internal_and_external_dtd_including_utf16(self):
        self.invoke('migrate')
        internal = '<!DOCTYPE rss [<!ENTITY payload "generated">]><rss><channel>&payload;</channel></rss>'
        external = '<!DOCTYPE rss SYSTEM "https://example.invalid/not-fetched"><rss><channel/></rss>'
        for raw in (internal.encode(), internal.encode('utf-16'), external.encode()):
            with self.subTest(raw=raw[:30]):
                fetch = Mock(side_effect=[ALLOW, raw])
                result = self.invoke('fetch-feed', '--url', FEED, '--company', COMPANY, code=2, fetch=fetch)
                self.assertIn('DTD', result['error'])
                self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.invoke('list')['count'], 0)
        self.assertEqual(list((self.discovery / 'discovery').glob('*/feed.xml')), [])

    def test_nonpublic_or_credentialed_feed_urls_do_not_fetch(self):
        for url in ('https://127.0.0.1/feed', 'https://alice:secret@example.invalid/feed',
                    'https://example.invalid/feed?token=dummy', 'http://example.invalid/feed'):
            with self.subTest(url=url):
                fetch = Mock()
                self.invoke('fetch-feed', '--url', url, code=2, fetch=fetch)
                fetch.assert_not_called()

    def test_summary_filters_and_markdown_is_literal_and_no_clobber(self):
        self.invoke('migrate')
        rows = [dict(JOB, category=category, title=category, url=f'https://example.invalid/{category}')
                for category in intel.SECTIONS]
        rows[0].update(body='<script>test</script> ![外部图片](https://example.invalid/track)')
        rows.extend([dict(JOB, role_hint='技术支持', url='https://example.invalid/support'),
                     dict(JOB, company='另一家公司', url='https://example.invalid/other')])
        self.ingest(rows)
        with patch.object(cs, 'connect', wraps=cs.connect) as connect:
            brief = self.invoke('summary', '--company', 'acme科技', '--role', '质量 控制')
            listed = self.invoke('list', '--company', COMPANY, '--role', '技术支持',
                                 '--category', 'interview', '--source', 'nowcoder')
            exported = self.invoke('export-md', '--company', COMPANY, '--role', '质量控制',
                                   '--output', 'cards/acme.md')
        self.assertTrue(all(call.kwargs['read_only'] for call in connect.call_args_list))
        self.assertEqual(brief['counts'], {category: 1 for category in intel.SECTIONS})
        self.assertEqual(listed['count'], 1)
        self.assertIn('待核实', brief['notice'])
        self.assertEqual(brief['items']['interview'][0]['trust_level'], 'unverified_community')
        path = Path(exported['output'])
        md = path.read_text(encoding='utf-8')
        positions = [md.index('## ' + heading) for heading in intel.SECTIONS.values()]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('待核实', md)
        self.assertIn('unverified\\_community', md)
        self.assertIn('原始链接 <https://example.invalid/review_negative>', md)
        self.assertIn('&lt;script&gt;', md)
        self.assertNotIn('![外部图片]', md)
        self.invoke('export-md', '--company', COMPANY, '--output', 'cards/acme.md', code=2)
        self.assertEqual(path.read_text(encoding='utf-8'), md)

    def test_atomic_export_refuses_a_target_created_after_validation(self):
        self.invoke('migrate')
        publish = intel.publish_new_file

        def race(path, payload):
            path.write_bytes(b'existing')
            publish(path, payload)

        with patch.object(intel, 'publish_new_file', side_effect=race):
            self.invoke('export-md', '--company', COMPANY, '--output', 'card.md', code=2)
        self.assertEqual((self.discovery / 'card.md').read_bytes(), b'existing')
        self.assertEqual(list(self.discovery.glob('.discovery-*.tmp')), [])

    def test_live_root_unc_and_reserved_paths_are_refused_before_io(self):
        live = self.roles['live_root']
        ledger = live / 'workflow.sqlite3'
        original = ledger.read_bytes()
        self.invoke('migrate', db=ledger, code=2)
        self.invoke('import', '--format', 'json', '--input', str(live / 'input.json'), code=2)
        self.invoke('import', '--format', 'json', '--stdin', '--snapshot-dir', str(live / 'snap'),
                    code=2, stdin=io.BytesIO(json_bytes(JOB)))
        fetch = Mock()
        self.invoke('fetch-feed', '--url', FEED, '--snapshot-dir', str(live / 'snap'), code=2, fetch=fetch)
        fetch.assert_not_called()
        self.invoke('export-md', '--company', COMPANY, '--output', str(live / 'card.md'), code=2)
        for path in (r'\\server\share\card.md', 'cards/NUL.md', 'AUX/card.md', 'cards/x.md:stream'):
            with self.subTest(path=path):
                self.invoke('export-md', '--company', COMPANY, '--output', path, code=2)
        self.assertEqual(ledger.read_bytes(), original)
        self.assertFalse((live / 'card.md').exists())
        self.assertFalse((self.discovery / 'discovery').exists())

    def test_invalid_input_reports_json_failure_on_stderr(self):
        reply = self.invoke('import', '--format', 'json', '--stdin', '--dry-run',
                            code=1, stdin=io.BytesIO(b'{'))
        self.assertEqual(reply['status'], 'failed')
        snapshots = list((self.discovery / 'discovery').glob('*/summary.json'))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(read(snapshots[0])['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
