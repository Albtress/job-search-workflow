# -*- coding: utf-8 -*-
"""公开版离线测试：manifest成品绑定 + 薪资未公布常设授权例外 + 投递执行闸门。

- WorkflowTests：17项离线测试（bind以manifest为唯一标准；fixture构造外部PDF/DOCX
  成品＋核验记录，pypdf实际页数/正文核验）。
- SalaryExceptionTests：常设授权例外（execution.salary_unknown_authorization对象）
  的放行/边界/留痕/失效回归。
- ForkMergeTests：evidence_index显式配置、set_mode、例外授权评估变更失效、扩展表共存、
  冷启动发现库隔离、CLI冒烟。
- ReviewV1RegressionTests/ComprehensiveReviewV1Tests：执行边界配置新鲜度、共用闸门、
  计划依据绑定、薪资原文四分类、截止日共用解析、城市归一。
全部不触网：SMTP/IMAP为Fake，凭据为synthetic补丁，DPAPI文件 never 读取；
邮件端点确认为合成夹具（private/mail-endpoint.json），与prefs端点一致。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from workflow import Workflow, initialize, read, file_sha, dumps, sha, day  # noqa: E402
from submissions import Delivery  # noqa: E402
from report import records  # noqa: E402
from mail_sent_copy import save_sent_copy as real_save_sent_copy  # noqa: E402

AUTH = {'policy': '职责合适就先投，薪资面试再核实；未知薪资如实记录，不冒充达到城市门槛',
        'source': 'synthetic standing authorization for offline tests only',
        'date': '2026-11-18', 'note': 'synthetic'}


def pdf_fixture(path, pages=1, text='Synthetic resume evidence for isolated workflow tests only.'):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(('BT /F1 12 Tf 40 750 Td (' + text + ') Tj ET').encode('ascii'))
        page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)


class FakeSMTP:
    sends = 0
    fail_reply = False

    def __init__(self, *args, **kwargs): pass
    def login(self, *args): return (235, b'ok')
    def mail(self, *args): return (250, b'ok')
    def rcpt(self, *args): return (250, b'ok')
    def docmd(self, *args): return (354, b'go')
    def send(self, wire): type(self).sends += 1
    def getreply(self):
        if self.fail_reply: raise OSError('simulated disconnect after DATA')
        return (250, b'accepted')
    def quit(self): pass
    def close(self): pass


class FakeIMAP:
    messages = []
    appends = 0

    def __init__(self, *args, **kwargs): pass
    def login(self, *args): return ('OK', [])
    def select(self, *args, **kwargs): return ('OK', [str(len(self.messages)).encode()])
    def uid(self, command, *args):
        if command == 'SEARCH':
            if args[-1] == 'ALL': return ('OK', [b' '.join(str(n + 1).encode() for n in range(len(self.messages)))])
            return ('OK', [b''])  # Simulate QQ's false-negative HEADER search.
        if command == 'FETCH':
            ids = str(args[0]).split(',')
            return ('OK', [(('1 (UID ' + uid + ' BODY[] {1})').encode(), self.messages[int(uid) - 1]) for uid in ids])
        raise AssertionError(command)
    def append(self, mailbox, flags, date, raw):
        type(self).messages.append(raw); type(self).appends += 1; return ('OK', [b'appended'])
    def response(self, *args): return ('UIDVALIDITY', [b'1'])
    def logout(self): pass


class Base(unittest.TestCase):
    """合成数据根 + manifest绑定fixture（外部成品＋核验记录，哈希绑定当前JD）。"""

    def configure(self, config):
        config['profile'] = {'name': 'Synthetic Applicant', 'degree': '硕士', 'major': '示例专业'}
        config['search'].update(setup_confirmed=True, allowed_cities=['示例城市'],
                                salary_policy={'city_floors': {}, 'default_floor': 8000})
        config['execution'] = {'mode': 'official_and_email', 'max_per_run': 1, 'max_per_day': 3,
                               'max_runs_per_day': 3, 'assessment_max_age_hours': 24}
        config['resume_root'] = str(self.root / 'resumes')
        config['submission_channels'] = {'email': {
            'enabled': True, 'sender': 'applicant@example.invalid', 'host': 'smtp.qq.com', 'port': 465, 'timeout': 30,
            'imap': {'host': 'imap.qq.com', 'port': 993, 'enabled': False, 'sent_mailbox': 'Sent Messages', 'readonly': True}}}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'local-data'
        initialize(self.root)
        config = read(self.root / 'preferences.json')
        self.configure(config)
        self.write(self.root / 'preferences.json', config)
        # 合成端点确认夹具：与prefs一致，供prepare/reserve/execute的G3核验走真实代码路径。
        email = config['submission_channels']['email']
        private = self.root / 'private'
        private.mkdir(parents=True, exist_ok=True)
        self.write(private / 'mail-endpoint.json', {'confirmed': True,
            'smtp': {'host': email['host'], 'username': email['sender'], 'port': email['port']},
            'imap': {'host': email['imap']['host'], 'username': email['sender'], 'port': email['imap']['port']}})
        self.d = Delivery(self.root)
        index = self.d.w.evidence_index_path()
        index.parent.mkdir(parents=True, exist_ok=True)
        self.write(index, {'items': [{'id': 'S01', 'text': 'synthetic confirmed fact', 'usable': True}]})
        FakeSMTP.sends = 0
        FakeSMTP.fail_reply = False
        self.patches = [patch('mail_transport.load_secret', return_value='synthetic-not-a-real-secret'),
                        patch('mail_sent_copy.load_secret', return_value='synthetic-not-a-real-secret'),
                        patch('mail_transport.smtplib.SMTP_SSL', FakeSMTP),
                        patch('mail_sent_copy.save_sent_copy', return_value={'status': 'saved_verified', 'smtp_resent': False})]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.d.db.close()
        self.temp.cleanup()

    def write(self, path, value):
        Path(path).write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')

    def refresh_prefs(self):
        self.d.w.prefs = read(self.root / 'preferences.json')

    def job(self, external='sample', salary=True, unknown=False, unmet=False, company='Synthetic Company',
            role='示例研究岗位', city='示例城市', employment=None, career=True,
            platform='employer_site', source_url=None, deadline=None):
        body = {'platform': platform, 'external_id': external, 'company': company, 'role': role, 'city': city,
                'source_url': source_url or ('https://employer.example.invalid/jobs/' + external),
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.', 'role_family': '研究',
                'salary': {'currency': 'CNY', 'period': 'month', 'advertised_monthly_min': 9000, 'advertised_monthly_max': 11000} if salary else {}}
        if employment: body['employment_type'] = employment
        if deadline: body['deadline'] = deadline
        key = self.d.w.ingest([body])[0]['id']
        assessment = {'decision': 'recommend', 'fit_reason': '两项真实素材所覆盖的任务，虚构测试数据', 'greeting': '您好，示例申请',
                      'source_ids': ['S01'],
                      'hard_requirements': [{'requirement': '示例专业', 'status': 'unmet' if unmet else 'unknown' if unknown else 'met',
                                             'evidence': 'synthetic requirement evidence'}]}
        if career:
            assessment['career_assessment'] = {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium',
                                               'reason': 'synthetic match',
                                               'task_matches': [{'jd_task': x, 'evidence': 'synthetic fact', 'source_ids': ['S01']}
                                                                for x in ('实验方案', '报告整理')]}
        self.d.w.assess(key, assessment)
        # 公开版manifest绑定fixture：外部PDF（可选DOCX）＋核验记录，哈希绑定当前JD快照
        base = Path(self.d.w.prefs['resume_root'])
        work = base / 'manifests' / external
        work.mkdir(parents=True, exist_ok=True)
        pdf = work / (external + '.pdf')
        pdf_fixture(pdf, text='Synthetic resume evidence for ' + external + ' offline tests only.')
        docx = work / (external + '.docx')
        docx.write_bytes(b'Synthetic DOCX placeholder for ' + external.encode('ascii') + b' offline tests only.')
        manifest = {'company': company, 'role': role, 'jd_hash': self.d.w.job(key)['jd_hash'],
                    'pdf': str(pdf), 'docx': str(docx),
                    'verification': {'pages': 1, 'pdf_sha256': file_sha(pdf), 'docx_sha256': file_sha(docx),
                                     'text_complete': True, 'visual_reviewed': True, 'native_word_export': True}}
        self.write(work / 'manifest.json', manifest)
        self.d.w.bind(key, work / 'manifest.json')
        return key, body, work, pdf

    def plan(self, key):
        return self.d.prepare(key, 'email', {'recipient': 'recruiter@example.invalid',
                                             'recipient_source_url': 'https://employer.example.invalid/contact',
                                             'subject': 'Synthetic application',
                                             'body': 'Synthetic application for offline tests.', 'related_roles': []})['plan_id']


class WorkflowTests(Base):
    """17项离线测试的manifest绑定适配版（名称与保证一一对应）。"""

    def test_initialize_does_not_overwrite(self):
        before = (self.root / 'preferences.json').read_bytes()
        initialize(self.root)
        self.assertEqual(before, (self.root / 'preferences.json').read_bytes())

    def test_init_retry_after_discovery_directory_conflict(self):
        root = self.root.parent / 'retry'
        discovery = root.with_name('retry-discovery')
        discovery.write_text('synthetic path conflict', encoding='utf-8')
        with self.assertRaises(FileExistsError):
            initialize(root)
        saved = (root / 'preferences.json').read_bytes()
        discovery.unlink()
        initialize(root)
        self.assertEqual((root / 'preferences.json').read_bytes(), saved)
        import sqlite3
        from contextlib import closing
        uri = (discovery / 'candidates.sqlite3').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)

    def test_list_imported_job_without_execution_scope(self):
        key, _, _, _ = self.job()
        self.d.w.set_mode('discovery_only')
        row, = self.d.w.list(key)
        self.assertEqual(row['id'], key)
        self.assertIn('城市不在确认的执行范围', row['blockers'])
        self.assertIn('岗位方向不在确认的执行范围', row['blockers'])

    def test_no_authorization_no_external_send(self):
        key, _, _, _ = self.job(); plan = self.plan(key); run = self.d.open_run()
        with self.assertRaises(ValueError): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_real_transport_acceptance_record_and_csv(self):
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户明确授权本次虚构测试计划'); run = self.d.open_run()
        result = self.d.execute(plan, run['run_id'])
        self.assertEqual(result['status'], 'smtp_accepted'); self.assertEqual(FakeSMTP.sends, 1)
        self.assertEqual(records(self.root)[0]['公告薪资'], '9000–11000 CNY/month（公告区间）')
        self.assertTrue((self.root / 'applications.csv').exists())
        self.assertTrue((self.root / 'outbox' / plan / 'result.json').exists())

    def test_unknown_after_data_blocks_next_run_without_resend(self):
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该具体虚构计划，测试未知停止'); run = self.d.open_run()
        FakeSMTP.fail_reply = True
        self.assertEqual(self.d.execute(plan, run['run_id'])['status'], 'unknown')
        with self.assertRaises(ValueError): self.d.open_run()
        with self.assertRaises(ValueError): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 1)

    def test_copy_failure_preserves_accepted(self):
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权当前虚构测试计划'); run = self.d.open_run()
        with patch('mail_sent_copy.save_sent_copy', side_effect=OSError('synthetic archive failure')):
            result = self.d.execute(plan, run['run_id'])
        self.assertEqual(result['status'], 'smtp_accepted')
        self.assertEqual(result['sent_copy']['status'], 'copy_unconfirmed')
        self.assertEqual(FakeSMTP.sends, 1)

    def test_tampered_attachment_prevents_send(self):
        key, _, _, pdf = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该虚构测试计划'); run = self.d.open_run()
        with pdf.open('ab') as out: out.write(b'changed')
        with self.assertRaises(ValueError): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_review_requires_explicit_exception_and_keeps_unknown(self):
        key, _, _, _ = self.job(salary=False, unknown=True); plan = self.plan(key)
        self.d.authorize(plan, '用户授权申请但尚未同意待确认项例外'); run = self.d.open_run()
        with self.assertRaises(ValueError): self.d.execute(plan, run['run_id'])
        self.d.authorize(plan, '用户知晓薪资和资格未确认，授权本次询问并附简历', allow_review=True)
        self.assertEqual(self.d.execute(plan, run['run_id'])['status'], 'smtp_accepted')
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['hard_requirements'][0]['status'], 'unknown'); self.assertEqual(a['decision'], 'review')

    def test_unmet_cannot_receive_exception(self):
        key, _, _, _ = self.job(unmet=True); plan = self.plan(key)
        with self.assertRaises(ValueError):
            self.d.authorize(plan, '用户申请虚构测试例外但明确不符必须拦截', allow_review=True)

    def test_salary_change_invalidates_assessment_and_binding(self):
        key, body, _, _ = self.job()
        body['salary']['advertised_monthly_min'] = 5000
        self.d.w.ingest([body]); row = self.d.w.job(key)
        self.assertIsNone(row['assessment']); self.assertIsNone(row['binding'])

    def test_company_recipient_duplicate_and_run_quota(self):
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权第一个虚构申请'); run = self.d.open_run()
        self.d.execute(plan, run['run_id'])
        other, _, _, _ = self.job(external='second', company='Another Synthetic Company')
        p2 = self.plan(other); self.d.authorize(p2, '用户授权第二个虚构申请')
        with self.assertRaisesRegex(ValueError, 'max_per_run'): self.d.execute(p2, run['run_id'])
        duplicate, _, _, _ = self.job(external='third', role='另一示例岗位')
        p3 = self.plan(duplicate); self.d.authorize(p3, '用户授权同公司不同岗位的虚构测试')
        newrun = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '同公司同招聘邮箱'): self.d.execute(p3, newrun['run_id'])
        self.assertEqual(FakeSMTP.sends, 1)

    def test_daily_limit_across_different_companies(self):
        for n in range(3):
            key, _, _, _ = self.job(external='job' + str(n), company='Synthetic Company ' + str(n))
            plan = self.plan(key); self.d.authorize(plan, '用户授权当日虚构测试批次')
            run = self.d.open_run(); self.d.execute(plan, run['run_id'])
        with self.assertRaises(ValueError): self.d.open_run()
        self.assertEqual(FakeSMTP.sends, 3)

    def test_header_injection_rejected(self):
        key, _, _, _ = self.job()
        with self.assertRaises(ValueError):
            self.d.prepare(key, 'email', {'recipient': 'recruiter@example.invalid\r\nBcc: leak@example.invalid',
                                          'recipient_source_url': 'https://employer.example.invalid', 'subject': 'x', 'body': 'x'})

    def test_two_page_resume_rejected(self):
        # manifest自述仍为1页，实际PDF两页：bind以实际页数核验拒绝（不信任核验记录自述）。
        key, _, work, pdf = self.job()
        pdf_fixture(pdf, pages=2, text='Synthetic two page resume evidence for offline tests only.')
        manifest = read(work / 'manifest.json')
        manifest['verification']['pdf_sha256'] = file_sha(pdf)
        self.write(work / 'manifest.json', manifest)
        with self.assertRaises(ValueError): self.d.w.bind(key, work / 'manifest.json')

    def test_sent_copy_is_idempotent_even_with_broken_header_search(self):
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权虚构申请及本地已发送副本'); run = self.d.open_run()
        self.d.execute(plan, run['run_id'])
        config = read(self.root / 'preferences.json')
        config['submission_channels']['email']['imap']['enabled'] = True
        self.write(self.root / 'preferences.json', config)
        FakeIMAP.messages = []; FakeIMAP.appends = 0
        with patch('mail_sent_copy.imaplib.IMAP4_SSL', FakeIMAP):
            first = real_save_sent_copy(self.root, plan)
            second = real_save_sent_copy(self.root, plan)
        self.assertEqual(first['status'], 'saved_verified')
        self.assertEqual(second['status'], 'verified_existing')
        self.assertEqual(FakeIMAP.appends, 1)

    def test_archive_rejects_path_traversal(self):
        with self.assertRaises(ValueError): real_save_sent_copy(self.root, '../../outside')

    def test_unused_evidence_cannot_support_assessment(self):
        key, _, _, _ = self.job()
        a = json.loads(self.d.w.job(key)['assessment'])
        self.write(self.d.w.evidence_index_path(), {'items': [{'id': 'S01', 'usable': False}]})
        with self.assertRaisesRegex(ValueError, '未确认'): self.d.w.assess(key, a)

    def test_expired_posting_cannot_be_waived(self):
        key, body, work, _ = self.job(salary=False, unknown=True)
        a = json.loads(self.d.w.job(key)['assessment'])
        body['deadline'] = '2000-01-01'
        self.d.w.ingest([body])
        self.d.w.assess(key, a)
        manifest = read(work / 'manifest.json')
        manifest['jd_hash'] = self.d.w.job(key)['jd_hash']
        self.write(work / 'manifest.json', manifest)
        self.d.w.bind(key, work / 'manifest.json')
        plan = self.plan(key)
        with self.assertRaisesRegex(ValueError, '不能例外'):
            self.d.authorize(plan, '用户授权询问未知项但过期岗位仍应被拦截', allow_review=True)


class SalaryExceptionTests(Base):
    """常设授权例外。只覆盖"薪资未公布"，留痕可失效，不碰其余硬门槛。"""

    def configure(self, config):
        super().configure(config)
        config['execution']['salary_unknown_authorization'] = dict(AUTH)

    def set_auth(self, value):
        config = read(self.root / 'preferences.json')
        if value is None: config['execution'].pop('salary_unknown_authorization', None)
        else: config['execution']['salary_unknown_authorization'] = value
        self.write(self.root / 'preferences.json', config)
        self.refresh_prefs()

    def test_unpublished_salary_recommends_with_trace(self):
        key, _, _, _ = self.job(salary=False)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'recommend')
        self.assertEqual(a['salary_screen']['status'], 'unknown')
        exc = a['salary_exception']
        self.assertEqual(exc['policy'], AUTH['policy'])
        self.assertEqual(exc['source'], AUTH['source'])
        self.assertEqual(exc['date'], AUTH['date'])
        self.assertEqual(exc['job_key'], key)
        self.assertEqual(exc['authorization_sha256'], sha(dumps(AUTH).encode()))
        self.assertTrue(exc['recorded_at'].startswith(day()))
        self.assertEqual(self.d.screening_errors(self.d.w.job(key)), [])

    def test_exception_sends_without_allow_review_and_csv_visible(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该薪资未公布岗位的虚构测试计划')
        run = self.d.open_run()
        result = self.d.execute(plan, run['run_id'])
        self.assertEqual(result['status'], 'smtp_accepted'); self.assertEqual(FakeSMTP.sends, 1)
        payload = json.loads(self.d.plan(plan)['payload'])
        self.assertEqual(payload['salary_exception']['policy'], AUTH['policy'])
        row = records(self.root)[0]
        self.assertIn(AUTH['policy'], row['薪资例外依据'])
        self.assertIn(key, row['薪资例外依据'])
        csv_text = (self.root / 'applications.csv').read_text(encoding='utf-8-sig')
        self.assertIn('薪资例外依据', csv_text.splitlines()[0])
        self.assertIn(AUTH['policy'], csv_text)

    def test_authorization_absent_keeps_review_and_blocks(self):
        self.set_auth(None)
        key, _, _, _ = self.job(salary=False)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'review')
        self.assertNotIn('salary_exception', a)
        plan = self.plan(key)
        self.assertIn('工资门槛尚未确认', self.d.screening_errors(self.d.w.job(key)))
        self.d.authorize(plan, '用户授权但无常设薪资例外授权')
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_below_floor_not_covered(self):
        body = {'platform': 'employer_site', 'external_id': 'belowfloor', 'company': 'Synthetic Company', 'role': '示例低薪岗位',
                'city': '示例城市', 'source_url': 'https://employer.example.invalid/jobs/belowfloor',
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.',
                'salary': {'currency': 'CNY', 'period': 'month', 'advertised_monthly_min': 5000, 'advertised_monthly_max': 7000}}
        k = self.d.w.ingest([body])[0]['id']
        assessment = {'decision': 'recommend', 'fit_reason': '虚构测试', 'greeting': '您好', 'source_ids': ['S01'],
                      'hard_requirements': [{'requirement': '示例专业', 'status': 'met', 'evidence': 'synthetic'}],
                      'career_assessment': {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium', 'reason': 'synthetic',
                                            'task_matches': [{'jd_task': x, 'evidence': 'synthetic', 'source_ids': ['S01']} for x in ('实验方案', '报告整理')]}}
        out = self.d.w.assess(k, assessment)
        self.assertEqual(out['decision'], 'skip')
        self.assertEqual(out['salary_screen']['status'], 'below_floor')
        self.assertNotIn('salary_exception', out)

    def test_range_crosses_floor_not_covered(self):
        body = {'platform': 'employer_site', 'external_id': 'cross', 'company': 'Synthetic Company', 'role': '示例区间岗位',
                'city': '示例城市', 'source_url': 'https://employer.example.invalid/jobs/cross',
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.',
                'salary': {'currency': 'CNY', 'period': 'month', 'advertised_monthly_min': 7000, 'advertised_monthly_max': 9000}}
        k = self.d.w.ingest([body])[0]['id']
        assessment = {'decision': 'recommend', 'fit_reason': '虚构测试', 'greeting': '您好', 'source_ids': ['S01'],
                      'hard_requirements': [{'requirement': '示例专业', 'status': 'met', 'evidence': 'synthetic'}],
                      'career_assessment': {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium', 'reason': 'synthetic',
                                            'task_matches': [{'jd_task': x, 'evidence': 'synthetic', 'source_ids': ['S01']} for x in ('实验方案', '报告整理')]}}
        out = self.d.w.assess(k, assessment)
        self.assertEqual(out['salary_screen']['status'], 'range_crosses_floor')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)

    def test_unknown_hard_requirement_not_lifted(self):
        key, _, _, _ = self.job(salary=False, unknown=True)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'review')
        self.assertNotIn('salary_exception', a)

    def test_published_upper_bound_only_not_unpublished(self):
        body = {'platform': 'employer_site', 'external_id': 'upper', 'company': 'Synthetic Company', 'role': '示例仅上限岗位',
                'city': '示例城市', 'source_url': 'https://employer.example.invalid/jobs/upper',
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.',
                'salary': {'currency': 'CNY', 'period': 'month', 'advertised_monthly_max': 11000}}
        k = self.d.w.ingest([body])[0]['id']
        assessment = {'decision': 'recommend', 'fit_reason': '虚构测试', 'greeting': '您好', 'source_ids': ['S01'],
                      'hard_requirements': [{'requirement': '示例专业', 'status': 'met', 'evidence': 'synthetic'}],
                      'career_assessment': {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium', 'reason': 'synthetic',
                                            'task_matches': [{'jd_task': x, 'evidence': 'synthetic', 'source_ids': ['S01']} for x in ('实验方案', '报告整理')]}}
        out = self.d.w.assess(k, assessment)
        self.assertEqual(out['salary_screen']['status'], 'unknown')
        self.assertEqual(out['salary_screen']['observed_max'], 11000)
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)

    def test_noncomparable_period_not_covered(self):
        body = {'platform': 'employer_site', 'external_id': 'year', 'company': 'Synthetic Company', 'role': '示例年薪岗位',
                'city': '示例城市', 'source_url': 'https://employer.example.invalid/jobs/year',
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.',
                'salary': {'currency': 'CNY', 'period': 'year', 'advertised_monthly': 120000}}
        k = self.d.w.ingest([body])[0]['id']
        assessment = {'decision': 'recommend', 'fit_reason': '虚构测试', 'greeting': '您好', 'source_ids': ['S01'],
                      'hard_requirements': [{'requirement': '示例专业', 'status': 'met', 'evidence': 'synthetic'}],
                      'career_assessment': {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium', 'reason': 'synthetic',
                                            'task_matches': [{'jd_task': x, 'evidence': 'synthetic', 'source_ids': ['S01']} for x in ('实验方案', '报告整理')]}}
        out = self.d.w.assess(k, assessment)
        self.assertEqual(out['salary_screen']['status'], 'unknown')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)

    def test_authorization_change_invalidates_trace(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该薪资未公布岗位的虚构测试计划')
        changed = dict(AUTH, policy=AUTH['policy'] + '（已修订）')
        self.set_auth(changed)
        self.assertIn('工资门槛尚未确认', self.d.screening_errors(self.d.w.job(key)))
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_authorization_removal_invalidates_trace(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该薪资未公布岗位的虚构测试计划')
        self.set_auth(None)
        self.assertIn('工资门槛尚未确认', self.d.screening_errors(self.d.w.job(key)))
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_internship_not_covered(self):
        key, _, _, _ = self.job(salary=False, employment='internship')
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['salary_screen']['status'], 'internship_separate')
        self.assertEqual(a['decision'], 'review')
        self.assertNotIn('salary_exception', a)

    def test_blank_policy_treated_as_absent(self):
        self.set_auth(dict(AUTH, policy='   '))
        key, _, _, _ = self.job(salary=False)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'review')
        self.assertNotIn('salary_exception', a)

    def test_string_authorization_not_accepted(self):
        self.set_auth('职责合适就先投')
        key, _, _, _ = self.job(salary=False)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'review')
        self.assertNotIn('salary_exception', a)

    def test_allow_review_still_works_with_standing_authorization(self):
        key, _, _, _ = self.job(salary=False, unknown=True); plan = self.plan(key)
        self.d.authorize(plan, '用户知晓资格未确认，授权本次虚构询问并附简历', allow_review=True)
        run = self.d.open_run()
        self.assertEqual(self.d.execute(plan, run['run_id'])['status'], 'smtp_accepted')

    def test_outside_city_not_lifted(self):
        key, _, _, _ = self.job(salary=False, city='其他城市')
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'skip')
        self.assertEqual(a['scope_screen']['status'], 'outside')
        self.assertNotIn('salary_exception', a)

    def test_career_missing_not_lifted(self):
        key, _, _, _ = self.job(salary=False, career=False)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['decision'], 'review')
        self.assertIn('career_review_note', a)
        self.assertNotIn('salary_exception', a)


class ForkMergeTests(Base):
    """合并项与公开版冷启动/配置护栏。"""

    def test_evidence_index_explicit_key(self):
        custom = self.root / 'custom-index.json'
        self.write(custom, {'items': [{'id': 'S01', 'text': 'synthetic', 'usable': True}]})
        config = read(self.root / 'preferences.json')
        config['evidence_index'] = str(custom)
        self.write(self.root / 'preferences.json', config)
        self.refresh_prefs()
        self.assertEqual(self.d.w.evidence_index_path(), custom)
        key, _, _, _ = self.job()
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['source_index_sha256'], file_sha(custom))

    def test_evidence_index_must_be_explicit(self):
        # 公开版不内置任何生产线派生路径：缺失evidence_index配置即拒绝，不静默兜底。
        config = read(self.root / 'preferences.json')
        config.pop('evidence_index', None)
        self.write(self.root / 'preferences.json', config)
        self.refresh_prefs()
        with self.assertRaises(ValueError): self.d.w.evidence_index_path()
        with self.assertRaises(ValueError): self.job()

    def test_set_mode_atomic_and_gates(self):
        out = self.d.w.set_mode('discovery_only')
        self.assertEqual(out['mode'], 'discovery_only')
        self.assertEqual(read(self.root / 'preferences.json')['execution']['mode'], 'discovery_only')
        with self.assertRaises(ValueError): self.d.open_run()
        self.assertTrue(self.d.w.policy_errors())
        with self.assertRaises(ValueError): self.d.w.set_mode('invalid_mode')
        self.d.w.set_mode('official_and_email')
        self.assertTrue(self.d.open_run()['run_id'])

    def test_waiver_invalidated_by_reassessment(self):
        key, _, _, _ = self.job(salary=False, unknown=True); plan = self.plan(key)
        self.d.authorize(plan, '用户知晓薪资和资格未确认，授权本次虚构询问', allow_review=True)
        a = json.loads(self.d.w.job(key)['assessment'])
        a['greeting'] = '您好，修订后的示例申请'
        self.d.w.assess(key, a)
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '例外授权后的评估已变更'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_extension_tables_coexist(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'migrate.py'), '--db', str(self.root / 'workflow.sqlite3'),
                               '--root', str(self.root), '--allow-live'],
                              capture_output=True, text=True, encoding='utf-8',
                              env=dict(os.environ, PYTHONUTF8='1'))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.root / 'workflow.sqlite3')) as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'job_candidates', 'job_evaluations', 'job_outcomes'} <= names)
        key, _, _, _ = self.job(); plan = self.plan(key)
        self.d.authorize(plan, '用户授权扩展表共存虚构测试'); run = self.d.open_run()
        self.assertEqual(self.d.execute(plan, run['run_id'])['status'], 'smtp_accepted')

    def test_initialize_seeds_empty_discovery_ledger(self):
        # 冷启动隔离：initialize只播种空的发现库（同级非嵌套目录），绝不复制正式数据。
        key, _, _, _ = self.job()
        self.assertTrue(self.d.w.job(key)['assessment'])
        config = read(self.root / 'preferences.json')
        disc = Path(config['data_roles']['discovery_root'])
        self.assertEqual(disc.parent, self.root.parent.resolve())
        self.assertNotEqual(disc, self.root.resolve())
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(disc / 'candidates.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)

    def test_cli_mode_and_report_smoke(self):
        env = dict(os.environ, PYTHONUTF8='1')
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), '--root', str(self.root),
                               'mode', '--value', 'discovery_only'], capture_output=True, text=True, encoding='utf-8', env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['mode'], 'discovery_only')
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'submissions.py'), '--root', str(self.root),
                               'report', '--csv', str(self.root / 'cli.csv')], capture_output=True, text=True, encoding='utf-8', env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.root / 'cli.csv').exists())
        self.assertIn('薪资例外依据', (self.root / 'cli.csv').read_text(encoding='utf-8-sig').splitlines()[0])

    def test_cli_archive_invalid_plan(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'submissions.py'), '--root', str(self.root),
                               'archive', '--plan', '../../outside'], capture_output=True, text=True, encoding='utf-8',
                              env=dict(os.environ, PYTHONUTF8='1'))
        self.assertEqual(proc.returncode, 1)
        self.assertIn('invalid_plan_id', proc.stderr)


class ReviewV1RegressionTests(Base):
    """执行边界配置新鲜度、BOSS共用闸门、计划依据绑定。
    全部离线替身；BOSS仅本地reserve，不做任何真实UI操作。"""

    def configure(self, config):
        super().configure(config)
        config['execution']['salary_unknown_authorization'] = dict(AUTH)

    def disk_auth(self, value):
        config = read(self.root / 'preferences.json')
        if value is None: config['execution'].pop('salary_unknown_authorization', None)
        else: config['execution']['salary_unknown_authorization'] = value
        self.write(self.root / 'preferences.json', config)

    def boss_setup(self):
        config = read(self.root / 'preferences.json')
        auth = config['execution'].get('salary_unknown_authorization')
        config['execution'] = {'mode': 'official_and_email', 'platform': 'boss',
                               'automatic_requested': True, 'scope_confirmed': True,
                               'role_scope_mode': 'resume_based', 'allowed_cities': ['示例城市'],
                               'max_per_run': 1, 'max_per_day': 3, 'max_runs_per_day': 3,
                               'scope_source': 'synthetic regression scope',
                               'authorized_actions': ['start_chat', 'send_pdf'],
                               'assessment_max_age_hours': 24}
        if auth is not None: config['execution']['salary_unknown_authorization'] = auth
        self.write(self.root / 'preferences.json', config)
        self.refresh_prefs()

    def boss_job(self, external, deadline=None):
        return self.job(external=external, salary=False, platform='boss',
                        source_url='https://www.zhipin.com/job_detail/' + external + '.html', deadline=deadline)

    # ---- 执行边界自行识别磁盘配置变化，不依赖调用方刷新 ----

    def test_disk_revocation_without_refresh_blocks_execute(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该虚构计划用于配置新鲜度回归'); run = self.d.open_run()
        self.disk_auth(None)  # 只改磁盘，不调用refresh_prefs
        self.assertIn('salary_unknown_authorization', self.d.w.prefs['execution'])  # 缓存仍旧
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_disk_auth_change_without_refresh_blocks_execute(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该虚构计划用于授权变更回归'); run = self.d.open_run()
        self.disk_auth(dict(AUTH, policy='磁盘上修改后的合成授权口径'))
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_missing_prefs_stops_execute(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该虚构计划用于配置缺失回归'); run = self.d.open_run()
        (self.root / 'preferences.json').unlink()
        with self.assertRaises((ValueError, OSError)): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_corrupt_prefs_stops_execute(self):
        key, _, _, _ = self.job(salary=False); plan = self.plan(key)
        self.d.authorize(plan, '用户授权该虚构计划用于配置损坏回归'); run = self.d.open_run()
        (self.root / 'preferences.json').write_text('{broken json', encoding='utf-8')
        with self.assertRaises(ValueError): self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    # ---- P2（BOSS）：共用assess新行为下，BOSS入口同规则复核 ----

    def test_boss_revoked_auth_blocks_reserve_even_refreshed(self):
        self.boss_setup()
        key, _, _, _ = self.boss_job('bossrevoked')
        self.disk_auth(None); self.refresh_prefs()
        self.assertEqual(json.loads(self.d.w.job(key)['assessment'])['decision'], 'recommend')
        run = self.d.w.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.w.reserve(key, run['run_id'], 'start_chat')

    def test_boss_revoked_auth_blocks_reserve_without_refresh(self):
        self.boss_setup()
        key, _, _, _ = self.boss_job('bossrevoked2')
        self.disk_auth(None)  # 不刷新：reserve自行重读磁盘
        run = self.d.w.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.w.reserve(key, run['run_id'], 'start_chat')

    def test_boss_auth_change_blocks_reserve(self):
        self.boss_setup()
        key, _, _, _ = self.boss_job('bosschanged')
        self.disk_auth(dict(AUTH, policy='变更后的合成授权口径')); self.refresh_prefs()
        run = self.d.w.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'): self.d.w.reserve(key, run['run_id'], 'start_chat')

    def test_boss_expired_deadline_blocks_reserve(self):
        self.boss_setup()
        key, _, _, _ = self.boss_job('bossexpired', deadline='2000-01-01')
        self.assertEqual(json.loads(self.d.w.job(key)['assessment'])['decision'], 'recommend')
        run = self.d.w.open_run()
        with self.assertRaisesRegex(ValueError, '已超过招聘截止日期'): self.d.w.reserve(key, run['run_id'], 'start_chat')

    def test_boss_valid_exception_still_reserves(self):
        self.boss_setup()
        key, _, _, _ = self.boss_job('bossvalid')
        run = self.d.w.open_run()
        out = self.d.w.reserve(key, run['run_id'], 'start_chat')
        self.assertEqual(out['state'], 'pending')  # 闸门不过度拦截：有效常设例外仍可执行

    # ---- P2（计划依据绑定）：A计划在B下重评后拒发；重新准备B计划可发且CSV显示B ----

    def test_plan_basis_mismatch_rejected_then_reprepare_sends(self):
        key, _, _, _ = self.job(salary=False); old_plan = self.plan(key)
        self.d.authorize(old_plan, '用户授权授权A下的虚构计划'); run = self.d.open_run()
        auth_b = dict(AUTH, policy='新的合成授权口径B，必须保持审计对应')
        self.disk_auth(auth_b); self.refresh_prefs()
        a = json.loads(self.d.w.job(key)['assessment'])
        for field in ('salary_exception', 'salary_screen', 'scope_screen', 'jd_hash', 'assessed_at', 'profile_hash', 'source_index_sha256'):
            a.pop(field, None)
        self.d.w.assess(key, a)  # 在B下重评
        with self.assertRaisesRegex(ValueError, '计划薪资例外依据与当前有效依据不一致'): self.d.execute(old_plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)
        old_payload = json.loads(self.d.plan(old_plan)['payload'])
        self.assertEqual(old_payload['salary_exception']['policy'], AUTH['policy'])  # 不静默改写已签署计划
        new_plan = self.plan(key)
        self.d.authorize(new_plan, '用户授权授权B下重新准备的虚构计划')
        result = self.d.execute(new_plan, run['run_id'])
        self.assertEqual(result['status'], 'smtp_accepted')
        self.assertEqual(FakeSMTP.sends, 1)
        row = records(self.root)[0]
        self.assertIn(auth_b['policy'], row['薪资例外依据'])
        self.assertNotIn(AUTH['policy'], row['薪资例外依据'])

    # ---- 语义边界：撤销常设授权不撤销独立取得的逐计划review豁免 ----

    def test_standing_revocation_does_not_revoke_per_plan_waiver(self):
        key, _, _, _ = self.job(salary=True, unknown=True)  # review来自硬条件未知，薪资已公布达标
        plan = self.plan(key)
        self.d.authorize(plan, '用户知晓资格未确认，逐计划授权本次虚构询问', allow_review=True)
        self.disk_auth(None)  # 撤销常设授权（磁盘）
        run = self.d.open_run()
        self.assertEqual(self.d.execute(plan, run['run_id'])['status'], 'smtp_accepted')
        self.assertEqual(FakeSMTP.sends, 1)


class ComprehensiveReviewV1Tests(Base):
    """已公布未解析薪资不使用常设例外；截止日共用解析跨阶段一致；
    C4城市后缀归一。全部离线替身，零真实发送。"""

    def configure(self, config):
        super().configure(config)
        config['execution']['salary_unknown_authorization'] = dict(AUTH)

    def raw_job(self, external, **over):
        body = {'platform': 'employer_site', 'external_id': external, 'company': 'Synthetic Company',
                'role': '示例岗位', 'city': '示例城市', 'role_family': '研究',
                'source_url': 'https://employer.example.invalid/jobs/' + external,
                'jd': 'Synthetic full JD: experimental planning and scientific reporting.', 'salary': {}}
        body.update(over)
        return self.d.w.ingest([body])[0]['id'], body

    def recommend(self, key):
        return self.d.w.assess(key, {
            'decision': 'recommend', 'fit_reason': '虚构测试', 'greeting': '您好', 'source_ids': ['S01'],
            'hard_requirements': [{'requirement': '示例专业', 'status': 'met', 'evidence': 'synthetic'}],
            'career_assessment': {'relation': 'adjacent', 'chance_tier': 'try', 'confidence': 'medium',
                                  'reason': 'synthetic',
                                  'task_matches': [{'jd_task': x, 'evidence': 'synthetic', 'source_ids': ['S01']}
                                                   for x in ('实验方案', '报告整理')]}})

    # ---- 原文已公布金额未解析 ≠ 未公布 ----

    def test_published_unparsed_raw_not_exception_and_blocks_send(self):
        key, _, _, _ = self.job('pubunparsed', salary=False)   # 带完整绑定夹具
        body = json.loads(self.d.w.job(key)['body'])
        body['salary_raw'] = '5000元/月'   # SQL直注不重算jd_hash（绕过ingest）；重评绑定库内当前哈希
        with self.d.w.db:
            self.d.w.db.execute('UPDATE jobs SET body=? WHERE key=?', (dumps(body), key))
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'published_unparsed')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)
        self.assertIsNone(self.d.w.salary_exception_basis(body, out['salary_screen']))
        plan = self.plan(key)
        self.d.authorize(plan, '用户授权但原文已公布薪资未解析的虚构计划')
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'):
            self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_negotiable_raw_keeps_exception(self):
        key, _ = self.raw_job('negotiable', salary_raw='面议')
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'unknown')
        self.assertEqual(out['decision'], 'recommend')
        self.assertIn('salary_exception', out)

    def test_unknown_text_raw_not_exception(self):
        """未知描述文本≠未公布——无法正向确认就不使用，降级review。"""
        key, _ = self.raw_job('unknowntext', salary_raw='薪资具有行业竞争力')
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'unparsed_other')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)

    def test_chinese_amount_raw_blocks_send(self):
        """中文金额（五千元/月）也是已公布金额，不得使用例外投递。"""
        key, _, _, _ = self.job('cnamount', salary=False)
        body = json.loads(self.d.w.job(key)['body'])
        body['salary_raw'] = '五千元/月'
        with self.d.w.db:
            self.d.w.db.execute('UPDATE jobs SET body=? WHERE key=?', (dumps(body), key))
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'published_unparsed')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)
        plan = self.plan(key)
        self.d.authorize(plan, '用户授权但中文金额原文未解析的虚构计划')
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'):
            self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_mixed_amount_negotiable_blocks_send(self):
        """'五千/月，可面议'是金额＋面议混合，不是整字段确认的未公布——
        不得使用常设例外，全链路拦截（原反例：negotiable→recommend→smtp_accepted）。"""
        key, _, _, _ = self.job('mixnegotiable', salary=False)
        body = json.loads(self.d.w.job(key)['body'])
        body['salary_raw'] = '五千/月，可面议'
        with self.d.w.db:
            self.d.w.db.execute('UPDATE jobs SET body=? WHERE key=?', (dumps(body), key))
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'unparsed_other')
        self.assertEqual(out['decision'], 'review')
        self.assertNotIn('salary_exception', out)
        plan = self.plan(key)
        self.d.authorize(plan, '用户授权但金额面议混合原文未解析的虚构计划')
        run = self.d.open_run()
        with self.assertRaisesRegex(ValueError, '工资门槛尚未确认'):
            self.d.execute(plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)

    def test_salary_raw_change_invalidates_snapshot_and_old_plan(self):
        """只改salary_raw也使jd_hash变化→评估/绑定失效→旧逐计划授权不可执行；
        重评＋重绑＋新计划授权后才恢复。"""
        key, _, work, _ = self.job('v202raw', salary=False)
        body = json.loads(self.d.w.job(key)['body'])
        body['salary_raw'] = '5000元/月'
        with self.d.w.db:
            self.d.w.db.execute('UPDATE jobs SET body=? WHERE key=?', (dumps(body), key))
        out = self.recommend(key)
        self.assertEqual(out['decision'], 'review')
        old_plan = self.plan(key)
        self.d.authorize(old_plan, '探针虚构逐计划allow-review授权：合成岗位离线验证', allow_review=True)
        run = self.d.open_run()
        before = self.d.w.job(key)
        changed = json.loads(before['body'])
        changed['salary_raw'] = '3000元/月'
        self.d.w.ingest([changed])
        after = self.d.w.job(key)
        self.assertNotEqual(before['jd_hash'], after['jd_hash'])
        self.assertIsNone(after['assessment'])
        self.assertIsNone(after['binding'])
        with self.assertRaises(ValueError):
            self.d.execute(old_plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 0)
        # 恢复链：重评→重绑（manifest更新为新JD哈希）→新计划→新授权→可执行
        self.recommend(key)
        manifest = read(work / 'manifest.json')
        manifest['jd_hash'] = self.d.w.job(key)['jd_hash']
        self.write(work / 'manifest.json', manifest)
        self.d.w.bind(key, work / 'manifest.json')
        new_plan = self.plan(key)
        self.d.authorize(new_plan, '重新核对新原文后的虚构逐计划allow-review授权', allow_review=True)
        self.d.execute(new_plan, run['run_id'])
        self.assertEqual(FakeSMTP.sends, 1)

    def test_structured_parse_meets_floor_recommend(self):
        key, _ = self.raw_job('parsed', salary_raw='9-11K/月',
                              salary={'currency': 'CNY', 'period': 'month',
                                      'advertised_monthly_min': 9000, 'advertised_monthly_max': 11000})
        out = self.recommend(key)
        self.assertEqual(out['salary_screen']['status'], 'posted_meets_floor')
        self.assertEqual(out['decision'], 'recommend')

    def test_salary_raw_kind_classification(self):
        from workflow import salary_raw_kind
        self.assertEqual(salary_raw_kind(''), 'absent')
        self.assertEqual(salary_raw_kind(None), 'absent')
        self.assertEqual(salary_raw_kind('5000元/月'), 'published_unparsed')
        self.assertEqual(salary_raw_kind('8-10K·13薪'), 'published_unparsed')
        self.assertEqual(salary_raw_kind('五千元/月'), 'published_unparsed')   # 中文金额
        self.assertEqual(salary_raw_kind('月薪五千'), 'published_unparsed')
        self.assertEqual(salary_raw_kind('5000元/月，具体面议'), 'published_unparsed')  # 金额信号优先
        self.assertEqual(salary_raw_kind('面议'), 'negotiable')
        self.assertEqual(salary_raw_kind('未公开'), 'negotiable')
        self.assertEqual(salary_raw_kind('薪资面议'), 'negotiable')      # 受控整字段表达
        self.assertEqual(salary_raw_kind('薪资 面议'), 'negotiable')     # 去空白归一后恰为受控表达
        self.assertEqual(salary_raw_kind('具有竞争力'), 'unparsed_other')     # 未知文本待解析
        self.assertEqual(salary_raw_kind('五险一金'), 'unparsed_other')       # 非金额中文数字不误判
        self.assertEqual(salary_raw_kind('五千/月，可面议'), 'unparsed_other')   # 金额＋面议混合
        self.assertEqual(salary_raw_kind('工资五千，可面议'), 'unparsed_other')  # 无元/块/薪语境同样不放行
        self.assertEqual(salary_raw_kind('面议，待遇详谈'), 'unparsed_other')    # 混合面议表达≠整字段确认

    def test_salary_floor_change_fresh_at_assess_without_retriage(self):
        """薪资门槛不参与triage缓存哈希，也不入岗位快照；
        assess入口**主动**重读磁盘prefs（无任何辅助刷新）——门槛修改后同一长驻对象
        重评同一岗位立即生效，无须使评分缓存失效或重ingest（保护LLM额度）。"""
        key, _, _, _ = self.job('floorfresh')          # advertised 9000–11000，初始门槛8000
        row = self.d.w.job(key)
        first = json.loads(row['assessment'])
        self.assertEqual(first['salary_screen']['floor'], 8000)
        self.assertEqual(first['salary_screen']['status'], 'posted_meets_floor')
        self.assertEqual(first['decision'], 'recommend')
        config = read(self.root / 'preferences.json')
        config['search']['salary_policy']['default_floor'] = 10000
        self.write(self.root / 'preferences.json', config)
        out = self.recommend(key)                      # 不显式reload，assess入口自动重读
        self.assertEqual(out['salary_screen']['floor'], 10000)
        self.assertEqual(out['salary_screen']['status'], 'range_crosses_floor')
        self.assertEqual(out['decision'], 'review')    # 9000<10000<=11000，不能确认按达标金额录用
        self.assertEqual(self.d.w.job(key)['jd_hash'], row['jd_hash'])   # 岗位快照未变

    # ---- 截止日共用parse_deadline，硬筛/清扫/晋升/发送闸门同一语义 ----

    def test_deadline_error_shared_parser_formats(self):
        w = self.d.w
        self.assertIsNone(w.deadline_error({'deadline_raw': '2099/12/31'}))
        self.assertIsNone(w.deadline_error({'deadline': '2099年12月31日'}))
        self.assertIsNone(w.deadline_error({'deadline': '2099.12.31'}))
        self.assertEqual(w.deadline_error({'deadline_raw': '2000/01/01'}), '已超过招聘截止日期')
        self.assertEqual(w.deadline_error({'deadline': '招满即止'}), '招聘截止日期需核实')
        self.assertEqual(w.deadline_error({'deadline': '2099-12-31', 'deadline_raw': '2000/01/01'}),
                         '已超过招聘截止日期')   # raw原文优先于规范化字段

    def test_slash_deadline_end_to_end_consistent(self):
        from candidate_store import parse_deadline
        from datetime import date as d
        self.assertEqual(parse_deadline('2026/12/31'), d(2026, 12, 31))
        key, _, _, _ = self.job('slashexpired', deadline='2000/01/01')
        self.assertIn('已超过招聘截止日期', self.d.screening_errors(self.d.w.job(key)))
        key2, _, _, _ = self.job('slashfuture', deadline='2099/12/31')
        errors = self.d.screening_errors(self.d.w.job(key2))
        self.assertNotIn('招聘截止日期需核实', errors)
        self.assertNotIn('已超过招聘截止日期', errors)

    # ---- BOSS执行范围城市两侧归一（苏州市 vs 苏州） ----

    def test_city_suffix_normalized_boss_blockers(self):
        config = read(self.root / 'preferences.json')
        config['search']['allowed_cities'] = ['苏州']
        config['execution'].update(platform='boss', allowed_cities=['苏州'], role_scope_mode='resume_based',
                                   automatic_requested=True, scope_confirmed=True, scope_source='synthetic',
                                   authorized_actions=['start_chat', 'send_pdf'])
        self.write(self.root / 'preferences.json', config)
        self.refresh_prefs()
        key, _, _, _ = self.job('bosssuzhou', city='苏州市', platform='boss',
                                source_url='https://www.zhipin.com/job_detail/bosssuzhou.html')
        errors = self.d.w.blockers(self.d.w.job(key))
        self.assertNotIn('城市不在确认的执行范围', errors)
        a = json.loads(self.d.w.job(key)['assessment'])
        self.assertEqual(a['scope_screen']['status'], 'inside')


if __name__ == '__main__':
    unittest.main()