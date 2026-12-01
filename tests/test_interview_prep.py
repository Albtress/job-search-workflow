# -*- coding: utf-8 -*-
"""Offline end-to-end checks for the read-only interview preparation tool."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import candidate_store as cs
import company_intel as intel
import interview_prep as prep
import outcomes
import runtime_config as rc
from submissions import SCHEMA as DELIVERY_SCHEMA
from test_workflow import pdf_fixture
from workflow import Workflow, file_sha, initialize, read


class InterviewPrepTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'config'
        initialize(self.root)
        self.roles = rc.load_roles(self.root)
        self.live = self.roles['live_root'] / 'workflow.sqlite3'
        self.discovery = self.roles['discovery_root']
        self.disc = self.discovery / 'candidates.sqlite3'
        cs.migrate(self.disc, root=self.root)

    def invoke(self, *args, code=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = prep.main(['--root', str(self.root), *args])
        self.assertEqual(result, code, output.getvalue() + error.getvalue())
        self.assertEqual((error if code == 0 else output).getvalue(), '')
        return json.loads((output if code == 0 else error).getvalue())

    def write(self, path, content):
        path.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')

    def seed_live(self):
        cs.migrate(self.live, root=self.root, allow_live=True)
        with closing(Workflow(self.root).db) as db:
            work = Workflow(self.root, db=db)
            entries = [{'platform': 'official', 'external_id': 'demo', 'company': 'ＡＣＭＥ科技',
                        'role': '质量控制', 'city': '上海', 'jd': '真实 JD\n<script>JD</script>\n![](https://evil.invalid/jd)',
                        'source_url': 'https://careers.example.invalid/job', 'salary_raw': '面议'}]
            key = work.ingest(entries)[0]['id']
            evidence_index = work.evidence_index_path()
            items = [{'id': 'S01', 'usable': True, 'text': '已核实的质检经历', 'source': '实验记录'},
                     {'id': 'S02', 'usable': True, 'text': '不应展示的素材'},
                     {'id': 'S03', 'usable': True, 'text': '已经移除的素材'}]
            self.write(evidence_index, {'items': items})
            work.assess(key, {'decision': 'review', 'fit_reason': '现有素材', 'greeting': '示例',
                              'source_ids': ['S01', 'S02', 'S03'],
                              'hard_requirements': [{'requirement': '轮班频率', 'evidence': '待查',
                                                     'status': 'unknown'}],
                              'gaps': ['缺少行业经验'], 'risks': ['上岗时间需核对']})
            self.write(evidence_index, {'items': [items[0], dict(items[1], usable=False)]})
            folder = Path(work.prefs['resume_root'])
            folder.mkdir(parents=True, exist_ok=True)
            pdf = folder / 'resume.pdf'
            pdf_fixture(pdf)
            manifest = folder / 'manifest.json'
            self.write(manifest, {'company': entries[0]['company'], 'role': entries[0]['role'],
                                  'jd_hash': work.job(key)['jd_hash'], 'pdf': str(pdf),
                                  'verification': {'visual_reviewed': True, 'text_complete': True,
                                                   'pdf_sha256': file_sha(pdf), 'pages': 1}})
            work.bind(key, manifest)
            db.executescript(DELIVERY_SCHEMA)
            with db:
                db.execute('INSERT INTO delivery_plans VALUES (?,?,?,?,?,?,?,?)',
                           ('plan', key, 'identity', 'email', '{}', 'hash', '2026-11-01', None))
                db.execute('INSERT INTO delivery_attempts VALUES (?,?,?,?,?,?,?,?,?)',
                           (1, 'plan', 'run', key, 'identity', '2026-11-01', 'smtp_accepted', '2026-11-01', None))
        suggestion = {'job_key': key, 'suggested_status': 'interview', 'sender_domain': 'hr.example.invalid',
                      'evidence': {'subject': '<script>邮件</script>', 'key_sentence': '![](https://evil.invalid/mail)',
                                   'date': '2026-11-26'}}
        ids = outcomes.record_suggestions(self.live, [suggestion, dict(suggestion, suggested_status='rejected')],
                                          root=self.root)
        outcomes.confirm(self.live, ids[0], 'interview', '本人已确认', root=self.root)
        return key, pdf

    def test_live_read_only_complete_pack_pdf_and_literal_markup(self):
        key, pdf = self.seed_live()
        intel.migrate(self.disc, root=self.root)
        rows = [{'company': 'acme科技', 'role_hint': '质量 控制', 'category': 'review_negative',
                 'source': 'nowcoder', 'title': '匿名反馈', 'body': '<script>社区</script> ![](https://evil.invalid/intel)',
                 'url': 'https://example.invalid/post', 'published_date': '2026-11-22'}]
        intel.run(['--root', str(self.root), '--db', str(self.disc), 'import', '--format', 'json', '--stdin'],
                  stdin=io.StringIO(json.dumps(rows)))
        before = [path.read_bytes() for path in (self.live, self.disc)]
        args = ('--job-id', key, '--discovery-db', self.disc.name, '--role', '质量控制')
        with (patch.object(cs, 'connect', wraps=cs.connect) as connection,
              patch('urllib.request.urlopen', side_effect=AssertionError('no network')) as network):
            pack = self.invoke(*args, '--output', 'prep/card.md')
        self.assertEqual([call.args[0] for call in connection.call_args_list], [self.live, self.disc])
        self.assertTrue(all(call.kwargs['read_only'] is True for call in connection.call_args_list))
        network.assert_not_called()
        self.assertEqual([path.read_bytes() for path in (self.live, self.disc)], before)
        self.assertEqual(pack['resume']['status'], 'verified')
        self.assertEqual(pack['resume']['pdf_sha256'], file_sha(pdf))
        self.assertEqual(pack['attempts'], [{'time': '2026-11-01', 'channel': 'email', 'status': 'smtp_accepted'}])
        self.assertEqual([row['status'] for row in pack['confirmed_outcomes']], ['interview'])
        self.assertEqual(pack['confirmed_outcomes'][0]['notification_date'], '2026-11-26')
        self.assertEqual([row['status'] for row in pack['pending_outcomes']], ['rejected'])
        self.assertEqual([item['id'] for item in pack['evidence']['verified']], ['S01'])
        self.assertEqual(pack['evidence']['pending_ids'], ['S02', 'S03'])
        self.assertEqual(pack['intel_status'], 'available')
        self.assertIn('轮班频率', pack['questions'])
        path = Path(pack['output'])
        rendered = path.read_text(encoding='utf-8')
        for text in ('&lt;script&gt;', '已核实的质检经历', '实验记录', '待人工确认',
                     '缺少行业经验', '上岗时间需核对', '匿名反馈', '待核实', '<https://example.invalid/post>'):
            self.assertIn(text, rendered)
        for unsafe in ('<script>', '![](', '不应展示的素材', '已经移除的素材'):
            self.assertNotIn(unsafe, rendered)
        self.invoke(*args, '--output', 'prep/card.md', code=2)
        self.assertEqual(path.read_text(encoding='utf-8'), rendered)
        pdf_fixture(pdf, text='Modified synthetic resume text used only for checking hash mismatch.')
        changed = self.invoke('--job-id', key, '--output', 'prep/changed.md')
        self.assertEqual(changed['resume']['status'], 'mismatch')
        self.assertEqual(changed['intel_status'], 'not_requested')
        self.assertIn('哈希与绑定记录不一致', Path(changed['output']).read_text(encoding='utf-8'))
        pdf.rename(pdf.with_name('moved.pdf'))
        self.assertEqual(self.invoke('--job-id', key)['resume']['status'], 'missing')

    def test_candidate_without_company_intel_and_missing_target(self):
        record = {'source': 'manual_official', 'source_id': 'sample', 'company': '示例公司',
                  'title': '候选岗位', 'city': '上海', 'jd_text': '岗位描述', 'url': 'javascript:alert(1)'}
        with closing(cs.CandidateStore(self.disc, root=self.root)) as store:
            store.ingest([record])
        args = ('--candidate-key', 'manual_official:sample', '--discovery-db', self.disc.name)
        before = self.disc.read_bytes()
        with patch.object(cs, 'connect', wraps=cs.connect) as connection:
            pack = self.invoke(*args)
        connection.assert_called_once_with(self.disc, root=self.root.resolve(), read_only=True)
        self.assertEqual(self.disc.read_bytes(), before)
        self.assertEqual(pack['intel_status'], 'missing_table')
        self.assertIn('尚未正式投递', pack['notice'])
        self.assertEqual(pack['job']['hash_kind'], 'content_hash')
        self.assertEqual(pack['job']['url'], '')
        self.assertNotIn('resume', pack)
        self.assertNotIn('output', pack)
        self.invoke('--candidate-key', 'none', '--discovery-db', self.disc.name, code=1)
        self.invoke('--candidate-key', 'none', code=2)

    def test_output_and_discovery_path_guards_before_connecting(self):
        for path in (str(self.roles['live_root'] / 'card.md'), r'\\server\share\card.md',
                     'cards/NUL.md', 'AUX/card.md', 'cards/x.md:stream'):
            with self.subTest(path=path), patch.object(cs, 'connect') as connection:
                self.invoke('--job-id', 'any', '--output', path, code=2)
                connection.assert_not_called()
        self.invoke('--job-id', 'any', '--discovery-db', str(self.live), code=2)

    def test_atomic_export_refuses_racing_target(self):
        key, _ = self.seed_live()
        publish = prep.publish_new_file

        def race(path, payload):
            path.write_bytes(b'existing')
            publish(path, payload)

        with patch.object(prep, 'publish_new_file', side_effect=race):
            self.invoke('--job-id', key, '--output', 'card.md', code=2)
        self.assertEqual((self.discovery / 'card.md').read_bytes(), b'existing')
