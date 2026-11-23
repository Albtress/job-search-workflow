# -*- coding: utf-8 -*-
"""候选台账公开版测试：去重回归、中文键、扩展表、迁移回滚、真实并发、UTF-8、角色护栏。

全部不触网、全部临时数据。迁移夹具为 G9 合成旧schema库（虚构公司/岗位/关系有效），
不依赖任何真实账本副本。会话级角色根：config/discovery/live 三个互不嵌套的临时目录；
本模块所有临时库落在 discovery 工作区内，护栏逻辑本身不被 mock。
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import candidate_store as cs  # noqa: E402

_BASE = Path(tempfile.mkdtemp(prefix='jobwf-cs-tests-'))
DISC_ROOT = _BASE / 'discovery'
LIVE_ROOT = _BASE / 'live'
CS_ROOT = _BASE / 'config'
for _d in (DISC_ROOT, LIVE_ROOT, CS_ROOT):
    _d.mkdir()
(CS_ROOT / 'preferences.json').write_text(json.dumps(
    {'data_roles': {'live_root': str(LIVE_ROOT), 'discovery_root': str(DISC_ROOT)}},
    ensure_ascii=False), encoding='utf-8')
_OLD_TEMPDIR = tempfile.tempdir
RUNTIME_PY = sys.executable


def setUpModule():
    tempfile.tempdir = str(DISC_ROOT)


def tearDownModule():
    tempfile.tempdir = _OLD_TEMPDIR
    shutil.rmtree(_BASE, ignore_errors=True)


LEGACY_SCHEMA = '''
CREATE TABLE jobs (
 key TEXT PRIMARY KEY, identity TEXT NOT NULL, body TEXT NOT NULL,
 jd_hash TEXT NOT NULL, first_seen TEXT NOT NULL, updated TEXT NOT NULL,
 assessment TEXT, binding TEXT);
CREATE TABLE runs (
 id TEXT PRIMARY KEY, day TEXT NOT NULL, policy_hash TEXT NOT NULL,
 halted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE attempts (
 id INTEGER PRIMARY KEY, run TEXT NOT NULL, job TEXT NOT NULL,
 identity TEXT NOT NULL, action TEXT NOT NULL, day TEXT NOT NULL,
 state TEXT NOT NULL, context TEXT NOT NULL, evidence TEXT, created TEXT NOT NULL,
 FOREIGN KEY(run) REFERENCES runs(id), FOREIGN KEY(job) REFERENCES jobs(key));
CREATE TABLE delivery_plans (
 id TEXT PRIMARY KEY, job TEXT NOT NULL, identity TEXT NOT NULL, channel TEXT NOT NULL,
 payload TEXT NOT NULL, policy_hash TEXT NOT NULL, created TEXT NOT NULL, authorization TEXT);
CREATE TABLE delivery_attempts (
 id INTEGER PRIMARY KEY, plan TEXT NOT NULL UNIQUE, run TEXT NOT NULL,
 job TEXT NOT NULL, identity TEXT NOT NULL, day TEXT NOT NULL, state TEXT NOT NULL,
 created TEXT NOT NULL, result TEXT);
'''


def make_legacy_db(path, job_count=26):
    """G9 合成旧schema夹具：全部虚构数据，五张旧表关系有效（jobs←attempts→runs，
    delivery_plans←delivery_attempts），可重复调用（先清主文件与WAL/SHM旁路）。"""
    path = Path(path)
    for suffix in ('', '-wal', '-shm'):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    db = sqlite3.connect(path)
    try:
        db.executescript(LEGACY_SCHEMA)
        for i in range(job_count):
            key = 'employer_site:f%03d' % i
            identity = '示例公司%d|示例岗位%d|示例城市' % (i, i)
            body = json.dumps({'platform': 'employer_site', 'company': '示例公司%d' % i,
                               'role': '示例岗位%d' % i, 'city': '示例城市',
                               'source_url': 'https://employer.example.invalid/jobs/%d' % i,
                               'jd': '虚构岗位职责与任职要求正文。' * 6}, ensure_ascii=False)
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',
                       (key, identity, body, 'hash%03d' % i,
                        '2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00', None, None))
        db.execute("INSERT INTO runs VALUES('run0001','2026-01-01','policyhash',0)")
        db.execute("INSERT INTO runs VALUES('run0002','2026-01-02','policyhash',0)")
        for i, (run, state) in enumerate((('run0001', 'confirmed'), ('run0002', 'not_sent'))):
            db.execute('INSERT INTO attempts(run,job,identity,action,day,state,context,created) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       (run, 'employer_site:f%03d' % i, '示例公司%d|示例岗位%d|示例城市' % (i, i),
                        'start_chat', '2026-01-0%d' % (i + 1), state, '{}',
                        '2026-01-0%dT09:00:00+08:00' % (i + 1)))
        for i in range(3):
            plan = 'plan%04d' % i
            payload = json.dumps({'company': '示例公司%d' % i, 'role': '示例岗位%d' % i,
                                  'channel': 'email'}, ensure_ascii=False)
            db.execute('INSERT INTO delivery_plans VALUES(?,?,?,?,?,?,?,?)',
                       (plan, 'employer_site:f%03d' % i, '示例公司%d|示例岗位%d|示例城市' % (i, i),
                        'email', payload, 'policyhash', '2026-01-03T10:00:00+08:00', None))
            db.execute('INSERT INTO delivery_attempts(plan,run,job,identity,day,state,created,result) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       (plan, 'run0002', 'employer_site:f%03d' % i,
                        '示例公司%d|示例岗位%d|示例城市' % (i, i), '2026-01-03', 'smtp_accepted',
                        '2026-01-03T10:05:00+08:00', json.dumps({'status': 'smtp_accepted'})))
        db.commit()
    finally:
        db.close()
    return path
LONG_JD = '岗位职责：负责生产过程质量管控、异常排查与数据分析；任职要求：本科及以上，理工科背景，熟悉常用质量工具。' * 2


def entry(**over):
    base = dict(source='offerio', source_id='1001', company='示例电子股份有限公司',
                title='质量工程师', city='苏州', batch='2027校招',
                url='https://example.com/announce/1', apply_link='https://hr.example.com/apply/1',
                degree='本科', salary_raw='', deadline='2026-12-31', job_type='校招',
                jd_text=LONG_JD, update_date='2026-11-17')
    base.update(over)
    return base


def fresh_db(path):
    db = sqlite3.connect(path)
    db.executescript('CREATE TABLE jobs (key TEXT PRIMARY KEY, identity TEXT, body TEXT, jd_hash TEXT,'
                     'first_seen TEXT, updated TEXT, assessment TEXT, binding TEXT);'
                     "INSERT INTO jobs VALUES('official:t01','x','{}','h','t','t',NULL,NULL);")
    db.close()


class DedupTests(unittest.TestCase):
    def test_regression_same_url_two_titles_kept(self):
        """实测漏岗位案例1：同一公告URL下两个岗位必须都保留。"""
        entries = [entry(source_id=None, title='质量工程师'),
                   entry(source_id=None, title='工艺工程师')]
        selected, merged = cs.select(entries)
        self.assertEqual(len(selected), 2)
        self.assertEqual(merged, 0)
        self.assertEqual(len({r['candidate_key'] for r in selected}), 2)

    def test_regression_same_title_two_cities_kept(self):
        """实测漏岗位案例2：同公司同岗位名、不同城市必须都保留。"""
        entries = [entry(source_id=None, city='苏州'), entry(source_id=None, city='厦门')]
        selected, merged = cs.select(entries)
        self.assertEqual(len(selected), 2)
        self.assertEqual(merged, 0)

    def test_source_id_identity_merges_across_urls(self):
        entries = [entry(url='https://a.example.com/1'), entry(url='https://b.example.com/2')]
        selected, merged = cs.select(entries)
        self.assertEqual(len(selected), 1)
        self.assertEqual(merged, 1)
        self.assertEqual(selected[0]['dedup_kind'], 'id')

    def test_different_ids_same_fields_kept(self):
        entries = [entry(source_id='1001'), entry(source_id='1002')]
        selected, _ = cs.select(entries)
        self.assertEqual(len(selected), 2)

    def test_field_fallback_merges_true_duplicates(self):
        entries = [entry(source_id=None, url='https://a.example.com/x'),
                   entry(source_id=None, url='https://b.example.com/y')]
        selected, merged = cs.select(entries)
        self.assertEqual(len(selected), 1)
        self.assertEqual(merged, 1)
        self.assertEqual(selected[0]['dedup_kind'], 'fields')

    def test_batch_separates_recruitment_rounds(self):
        entries = [entry(source_id=None, batch='2027校招'), entry(source_id=None, batch='2026校招')]
        selected, _ = cs.select(entries)
        self.assertEqual(len(selected), 2)

    def test_merge_keeps_richest_jd_on_same_recency(self):
        short = entry(jd_text='短正文')
        long = entry(jd_text='完整正文' * 50, update_date='2026-11-18')
        selected, _ = cs.select([short, long])
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]['jd_text'], long['jd_text'])

    def test_merge_recency_beats_length(self):
        """评审P1-2：较长10月旧公告不得胜过11月新版（截止日等以新为准）。"""
        old = entry(jd_text='旧版完整正文' * 40, update_date='2026-10-01', deadline='2026-10-31')
        new = entry(jd_text='新版职责描述' * 20, update_date='2026-11-15', deadline='2026-12-31')
        selected, _ = cs.select([old, new])
        self.assertEqual(selected[0]['deadline'], '2026-12-31')
        self.assertEqual(selected[0]['jd_text'], new['jd_text'])

    def test_merge_completes_empty_fields(self):
        """评审D1-2：主条目缺失 apply_link/salary_raw 时从组内其余条目补齐。"""
        a = entry(apply_link='', salary_raw='')
        b = entry(apply_link='https://hr.example.com/apply/2', salary_raw='8-12K', update_date='2026-11-16')
        selected, _ = cs.select([a, b])
        self.assertEqual(selected[0]['apply_link'], 'https://hr.example.com/apply/2')
        self.assertEqual(selected[0]['salary_raw'], '8-12K')

    def test_chinese_key_deterministic_and_ascii(self):
        k1 = cs.candidate_key('offerio', None, '示例药研（北京）新药技术股份有限公司', '质量分析研究员', '北京', '2027校招')
        k2 = cs.candidate_key('offerio', None, '示例药研（北京）新药技术股份有限公司', '质量分析研究员', '北京', '2027校招')
        self.assertEqual(k1, k2)
        self.assertTrue(k1.isascii())
        self.assertTrue(k1.startswith('offerio:h'))
        k3 = cs.candidate_key('Offerio', None, '示例药研（北京）新药技术股份有限公司 ', '质量分析研究员', ' 北京', '2027校招')
        self.assertEqual(k1, k3)

    def test_nfkc_fullwidth_halfwidth_same_key(self):
        """评审D1-1：全角半角括号归一（NFKC）。"""
        k1 = cs.candidate_key('offerio', None, '示例药研（北京）', '研究员', '北京')
        k2 = cs.candidate_key('offerio', None, '示例药研(北京)', '研究员', '北京')
        self.assertEqual(k1, k2)

    def test_city_suffix_normalized_in_key(self):
        """评审D1-1：苏州市与苏州视为同一城市键。"""
        k1 = cs.candidate_key('offerio', None, '某公司', '研究员', '苏州市')
        k2 = cs.candidate_key('offerio', None, '某公司', '研究员', '苏州')
        self.assertEqual(k1, k2)

    def test_cross_source_hint_not_merge(self):
        entries = [entry(source='offerio', source_id='1'), entry(source='official', source_id='x9')]
        selected, merged = cs.select(entries)
        self.assertEqual(len(selected), 2)
        self.assertEqual(merged, 0)
        hinted = [r for r in selected if r.get('possible_duplicate_of')]
        self.assertEqual(len(hinted), 1)

    def test_cross_batch_cross_source_no_false_hint(self):
        """评审D1-2：跨源不同批次不得误标疑似重复。"""
        entries = [entry(source='offerio', source_id='1', batch='2027校招'),
                   entry(source='official', source_id='x9', batch='2026校招')]
        selected, _ = cs.select(entries)
        self.assertFalse(any(r.get('possible_duplicate_of') for r in selected))

    def test_source_id_zero_key_and_kind(self):
        """数字编号0是有效编号，不得落入字段去重。"""
        selected, _ = cs.select([entry(source_id=0)])
        self.assertEqual(selected[0]['candidate_key'], 'offerio:0')
        self.assertEqual(selected[0]['dedup_kind'], 'id')

    def test_null_fields_cleaned(self):
        """评审P2-6：null字段清洗为空串，不触发约束错误。"""
        selected, _ = cs.select([entry(salary_raw=None, deadline=None, degree=None)])
        self.assertEqual(selected[0]['salary_raw'], '')
        self.assertEqual(selected[0]['deadline'], '')

    def test_missing_required_field_rejected(self):
        with self.assertRaises(ValueError):
            cs.select([entry(company='')])
        with self.assertRaises(ValueError):
            cs.candidate_key('中文来源', None, '公司', '岗位', '城市')


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        fresh_db(self.db_path)
        cs.migrate(self.db_path, root=CS_ROOT)
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_ingest_upsert_and_content_change(self):
        out = self.store.ingest([entry()])
        self.assertEqual(out['inserted'], 1)
        rows = self.store.list()
        self.assertEqual(len(rows), 1)
        first_hash = rows[0]['content_hash']
        out = self.store.ingest([entry()])
        self.assertEqual(out['inserted'], 0)
        self.assertEqual(out['updated'], 1)
        self.assertEqual(len(self.store.list()), 1)
        self.store.ingest([entry(jd_text='新的职责描述' * 30)])
        row = self.store.list()[0]
        self.assertNotEqual(row['content_hash'], first_hash)

    def test_promoted_status_not_reset_by_reingest(self):
        self.store.ingest([entry()])
        key = self.store.list()[0]['candidate_key']
        with self.store.db:
            self.store.db.execute("UPDATE job_candidates SET status='promoted', job_key='official:t01' WHERE candidate_key=?", (key,))
        self.store.ingest([entry(jd_text='另一段职责描述' * 30)])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'promoted')
        self.assertEqual(row['job_key'], 'official:t01')

    def test_short_jd_and_image_need_manual_check(self):
        self.store.ingest([entry(source_id='s1', jd_text='详见海报'),
                           entry(source_id='s2', content_kind='image'),
                           entry(source_id='s3')])
        by_id = {r['source_id']: r['status'] for r in self.store.list()}
        self.assertEqual(by_id['s1'], 'needs_manual_check')
        self.assertEqual(by_id['s2'], 'needs_manual_check')
        self.assertEqual(by_id['s3'], 'new')

    def test_sweep_expires_only_open_candidates(self):
        self.store.ingest([entry(source_id='p1', deadline='2026-01-01'),
                           entry(source_id='p2', deadline='2027-12-31'),
                           entry(source_id='p3', deadline='2026-01-01')])
        with self.store.db:
            self.store.db.execute("UPDATE job_candidates SET status='promoted' WHERE source_id='p3'")
        out = self.store.sweep(today='2026-11-17')
        self.assertEqual(len(out['expired']), 1)
        by_id = {r['source_id']: r['status'] for r in self.store.list()}
        self.assertEqual(by_id['p1'], 'expired')
        self.assertEqual(by_id['p2'], 'new')
        self.assertEqual(by_id['p3'], 'promoted')

    def test_invalid_deadline_formats_not_swept(self):
        """真正无法解析的截止日不清扫（招满即止/不存在日期）；
        斜杠等可解析格式与硬筛/晋升/发送闸门共用parse_deadline同一语义，过期照常清扫。"""
        self.store.ingest([entry(source_id='d1', deadline='2026/01/01'),
                           entry(source_id='d2', deadline='招满即止'),
                           entry(source_id='d3', deadline='2026-02-30')])
        out = self.store.sweep(today='2026-11-17')
        self.assertEqual(out['expired'], ['offerio:d1'])   # 斜杠格式可解析，过期清扫
        by_id = {r['source_id']: r['status'] for r in self.store.list()}
        self.assertEqual(by_id['d2'], 'new')               # 无法解析不臆断清扫
        self.assertEqual(by_id['d3'], 'new')               # 不存在的日期不清扫

    def test_unreachable_requires_three_attempts_and_48h_span(self):
        self.store.ingest([entry()])
        key = self.store.list()[0]['candidate_key']
        t0 = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
        r1 = self.store.record_fetch_failure(key, 'timeout', at=t0.isoformat())
        r2 = self.store.record_fetch_failure(key, 'timeout', at=(t0 + timedelta(hours=1)).isoformat())
        r3 = self.store.record_fetch_failure(key, 'timeout', at=(t0 + timedelta(hours=2)).isoformat())
        self.assertNotEqual(r3['status'], 'unreachable')   # 3次但跨度不足48h
        r4 = self.store.record_fetch_failure(key, 'timeout', at=(t0 + timedelta(hours=49)).isoformat())
        self.assertEqual(r4['status'], 'unreachable')
        self.assertEqual(r1['attempts'], 1)
        self.assertEqual(r2['attempts'], 2)

    def test_naive_aware_timestamp_mix_no_typeerror(self):
        """评审D1-4：naive与aware时间戳混用不得抛TypeError。"""
        self.store.ingest([entry()])
        key = self.store.list()[0]['candidate_key']
        self.store.record_fetch_failure(key, 'e', at='2026-11-10T08:00:00')   # naive
        out = self.store.record_fetch_failure(key, 'e', at='2026-11-12T09:00:00+00:00')  # aware
        self.assertEqual(out['attempts'], 2)

    def test_wal_and_busy_timeout(self):
        self.assertEqual(self.store.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(self.store.db.execute('PRAGMA busy_timeout').fetchone()[0], 5000)

    def test_legacy_table_untouched_by_store_ops(self):
        before = cs.legacy_fingerprint(self.store.db)
        self.store.ingest([entry()])
        self.store.sweep(today='2026-11-17')
        self.assertEqual(cs.legacy_fingerprint(self.store.db), before)

    def test_source_id_zero_stored_consistently(self):
        """0编号落库为'0'且dedup_kind='id'。"""
        self.store.ingest([entry(source_id=0)])
        row = self.store.list()[0]
        self.assertEqual(row['source_id'], '0')
        self.assertEqual(row['dedup_kind'], 'id')
        self.assertEqual(row['candidate_key'], 'offerio:0')

    def test_null_fields_ingest_ok(self):
        """评审P2-6：salary_raw=null不得使整批事务回滚。"""
        out = self.store.ingest([entry(salary_raw=None, deadline=None, degree=None, apply_link=None)])
        self.assertEqual(out['inserted'], 1)
        row = self.store.list()[0]
        self.assertEqual(row['salary_raw'], '')
        self.assertEqual(row['deadline'], '')

    def test_placeholder_does_not_overwrite_complete_jd(self):
        """评审P1-2：新抓到的'详见附件'不得覆盖已有完整正文，但其他新字段照常更新。"""
        self.store.ingest([entry(update_date='2026-11-01')])
        self.store.ingest([entry(jd_text='详见附件', update_date='2026-11-16', deadline='2027-01-31')])
        row = self.store.list()[0]
        self.assertEqual(row['jd_text'], LONG_JD)
        self.assertEqual(row['deadline'], '2027-01-31')

    def test_recency_beats_length_across_ingests(self):
        """评审P1-2：分别导入时，11月新版（较短但完整）应更新10月长旧版。"""
        self.store.ingest([entry(jd_text='旧版完整正文' * 40, update_date='2026-10-01', deadline='2026-10-31')])
        new_jd = '新版职责描述' * 20
        self.store.ingest([entry(jd_text=new_jd, update_date='2026-11-15', deadline='2026-12-31')])
        row = self.store.list()[0]
        self.assertEqual(row['jd_text'], new_jd)
        self.assertEqual(row['deadline'], '2026-12-31')

    def test_empty_field_completion_across_ingests(self):
        self.store.ingest([entry(apply_link='https://hr.example.com/apply/1')])
        self.store.ingest([entry(apply_link=None, update_date='2026-11-18')])
        self.assertEqual(self.store.list()[0]['apply_link'], 'https://hr.example.com/apply/1')

    def test_content_hash_covers_city_batch_jobtype(self):
        """评审P1-3：城市/批次/岗位类型变化必须使内容指纹变化。"""
        self.store.ingest([entry()])
        base = self.store.list()[0]['content_hash']
        for change in ({'city': '北京'}, {'batch': '2026校招'}, {'job_type': '社招'}):
            self.store.ingest([entry(**change)])
            self.assertNotEqual(self.store.list()[0]['content_hash'], base, str(change))
            self.store.ingest([entry()])   # 还原

    def test_fetch_counter_reset_on_successful_ingest(self):
        """评审D1-3：成功抓回清零失败计数，防偶发失败累积误判。"""
        self.store.ingest([entry()])
        key = self.store.list()[0]['candidate_key']
        self.store.record_fetch_failure(key, 'timeout')
        self.store.record_fetch_failure(key, 'timeout')
        self.assertEqual(self.store.list()[0]['fetch_attempts'], 2)
        self.store.ingest([entry()])
        row = self.store.list()[0]
        self.assertEqual(row['fetch_attempts'], 0)
        self.assertIsNone(row['first_unreachable'])
        self.assertEqual(row['last_fetch_error'], '')

    def test_revive_expired_on_deadline_extension(self):
        """评审P2-5：企业延长截止日，expired候选复活进入筛选。"""
        self.store.ingest([entry(deadline='2026-11-01', update_date='2026-10-01')])
        self.store.sweep(today='2026-11-17')
        self.assertEqual(self.store.list()[0]['status'], 'expired')
        self.store.ingest([entry(deadline='2026-12-31', update_date='2026-11-16')])
        self.assertEqual(self.store.list()[0]['status'], 'new')

    def test_revive_unreachable_on_successful_fetch(self):
        """评审P2-5：不可达后重新抓取成功，恢复并清零计数。"""
        self.store.ingest([entry()])
        key = self.store.list()[0]['candidate_key']
        t0 = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
        for hours in (0, 1, 2, 49):
            self.store.record_fetch_failure(key, 'timeout', at=(t0 + timedelta(hours=hours)).isoformat())
        self.assertEqual(self.store.list()[0]['status'], 'unreachable')
        self.store.ingest([entry()])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'new')
        self.assertEqual(row['fetch_attempts'], 0)

    def test_cross_call_duplicate_hint_from_db(self):
        """评审D1-2：早晚分批入库，跨源疑似重复提示仍生效（查库而非仅内存）。"""
        self.store.ingest([entry(source='offerio', source_id='1')])
        first_key = self.store.list()[0]['candidate_key']
        self.store.ingest([entry(source='official', source_id='x9')])
        rows = {r['source']: r for r in self.store.list()}
        self.assertEqual(rows['official']['possible_duplicate_of'], first_key)

    def test_empty_ingest(self):
        out = self.store.ingest([])
        self.assertEqual(out, {'selected': 0, 'merged_duplicates': 0, 'inserted': 0, 'updated': 0})


class ConcurrencyTests(unittest.TestCase):
    """评审P1-4：WAL参数正确≠并发正确，这里做真实双/多连接并发验证。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        fresh_db(self.db_path)
        cs.migrate(self.db_path, root=CS_ROOT)
        store = cs.CandidateStore(self.db_path, root=CS_ROOT)
        store.ingest([entry()])
        self.key = store.list()[0]['candidate_key']
        store.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_concurrent_failure_counter_no_lost_update(self):
        threads_count, calls_each = 8, 5
        barrier = threading.Barrier(threads_count)
        errors = []

        def worker():
            store = cs.CandidateStore(self.db_path, root=CS_ROOT)
            try:
                barrier.wait(timeout=10)
                for _ in range(calls_each):
                    store.record_fetch_failure(self.key, 'timeout')
            except Exception as exc:
                errors.append(repr(exc))
            finally:
                store.close()

        threads = [threading.Thread(target=worker) for _ in range(threads_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        store = cs.CandidateStore(self.db_path, root=CS_ROOT)
        try:
            row = store.list()[0]
            self.assertEqual(row['fetch_attempts'], threads_count * calls_each)
        finally:
            store.close()

    def test_concurrent_ingest_same_key_single_row(self):
        barrier = threading.Barrier(4)
        errors = []

        def worker():
            store = cs.CandidateStore(self.db_path, root=CS_ROOT)
            try:
                barrier.wait(timeout=10)
                store.ingest([entry()])
            except Exception as exc:
                errors.append(repr(exc))
            finally:
                store.close()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        store = cs.CandidateStore(self.db_path, root=CS_ROOT)
        try:
            self.assertEqual(len(store.list()), 1)
        finally:
            store.close()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        make_legacy_db(self.db_path)   # G9合成旧schema夹具（虚构数据）

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrate_preserves_legacy_and_is_idempotent(self):
        db = cs.connect(self.db_path, root=CS_ROOT)
        before = cs.legacy_fingerprint(db)
        db.close()
        self.assertGreater(before.get('jobs', {}).get('rows', 0), 0)   # 合成夹具含26条虚构岗位
        out1 = cs.migrate(self.db_path, root=CS_ROOT)
        out2 = cs.migrate(self.db_path, root=CS_ROOT)
        self.assertTrue(out1['legacy_fingerprint_unchanged'])
        self.assertEqual(out1['legacy_rows'], {t: v['rows'] for t, v in before.items()})
        self.assertEqual(sorted(out2['ext_tables_present']), sorted(cs.EXT_TABLES))
        db = cs.connect(self.db_path, root=CS_ROOT)
        self.assertEqual(cs.legacy_fingerprint(db), before)
        db.close()
        self.assertEqual(out1['journal_mode'], 'wal')

    def test_rollback_drops_only_new_tables(self):
        db = cs.connect(self.db_path, root=CS_ROOT)
        before = cs.legacy_fingerprint(db)
        db.close()
        cs.migrate(self.db_path, root=CS_ROOT)
        store = cs.CandidateStore(self.db_path, root=CS_ROOT)
        store.ingest([entry()])
        store.close()
        out = cs.migrate(self.db_path, rollback=True, root=CS_ROOT)
        self.assertEqual(out['ext_tables_present'], [])
        db = cs.connect(self.db_path, root=CS_ROOT)
        self.assertEqual(cs.legacy_fingerprint(db), before)
        db.close()

    def test_live_db_path_refused(self):
        live_db = make_legacy_db(LIVE_ROOT / 'workflow.sqlite3')
        with self.assertRaises(ValueError):
            cs.migrate(live_db, root=CS_ROOT)

    def test_guard_covers_candidate_store_and_connect(self):
        """护栏在公共连接入口，CandidateStore/connect/migrate同样拒绝正式根目标。"""
        live_db = make_legacy_db(LIVE_ROOT / 'workflow.sqlite3')
        with self.assertRaises(ValueError):
            cs.CandidateStore(live_db, root=CS_ROOT)
        with self.assertRaises(ValueError):
            cs.connect(live_db, root=CS_ROOT)
        with self.assertRaises(ValueError):
            cs.migrate(live_db, root=CS_ROOT)
        cs.migrate(live_db, allow_live=True, root=CS_ROOT)   # 显式放行可用

    def test_hardlink_alias_of_live_db_refused(self):
        """discovery根内指向正式库文件的硬链接别名同样按正式库拒绝（samefile）。"""
        live_db = make_legacy_db(LIVE_ROOT / 'workflow.sqlite3')
        alias = Path(self.tmp.name) / 'alias.sqlite3'
        try:
            os.link(live_db, alias)
        except (OSError, NotImplementedError):
            self.skipTest('hardlink not permitted on this host')
        with self.assertRaises(ValueError):
            cs.connect(alias, root=CS_ROOT)

    def test_missing_roles_fail_closed_before_connection(self):
        cfg = Path(self.tmp.name) / 'cfg'
        cfg.mkdir()
        (cfg / 'preferences.json').write_text('{"data_roles": {}}', encoding='utf-8')
        with self.assertRaises(ValueError):
            cs.connect(self.db_path, root=cfg)

    def test_foreign_incompatible_table_atomic_rollback(self):
        """评审P2-7：不兼容表导致迁移失败时，不得留下部分新结构。"""
        path = Path(self.tmp.name) / 'foreign.sqlite3'
        fresh_db(path)
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE job_evaluations (foo TEXT)')
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            cs.migrate(path, root=CS_ROOT)
        db = cs.connect(path, root=CS_ROOT)
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('job_candidates', names)   # 整体回滚，无部分结构
        self.assertNotIn('job_outcomes', names)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)
        db.close()

    def test_old_version_columns_added_data_preserved(self):
        """评审P2-7：本台账旧版缺列→事务内ALTER补齐，已有数据保留。"""
        path = Path(self.tmp.name) / 'oldver.sqlite3'
        fresh_db(path)
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE job_candidates (candidate_key TEXT PRIMARY KEY, source TEXT,'
                   'company TEXT, title TEXT, city TEXT, content_hash TEXT, status TEXT,'
                   'raw TEXT, first_seen TEXT, last_seen TEXT)')
        db.execute("INSERT INTO job_candidates VALUES('offerio:old','offerio','公司','岗位','城市','h','new','{}','t','t')")
        db.commit()
        db.close()
        cs.migrate(path, root=CS_ROOT)
        db = cs.connect(path, root=CS_ROOT)
        names = {r[1] for r in db.execute('PRAGMA table_info(job_candidates)')}
        self.assertTrue({'update_date', 'fields_sig'} <= names)
        row = db.execute("SELECT * FROM job_candidates WHERE candidate_key='offerio:old'").fetchone()
        self.assertEqual(row['company'], '公司')
        self.assertEqual(row['fetch_attempts'], 0)   # 补列默认值非NULL
        db.close()

    def test_readonly_connection_queries_and_write_refused(self):
        """查询走只读连接；只读连接写入被拒。"""
        cs.migrate(self.db_path, root=CS_ROOT)
        store = cs.CandidateStore(self.db_path, root=CS_ROOT)
        store.ingest([entry()])
        store.close()
        ro = cs.connect(self.db_path, read_only=True, root=CS_ROOT)
        self.assertEqual(ro.execute('SELECT COUNT(*) FROM job_candidates').fetchone()[0], 1)
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("UPDATE job_candidates SET status='dismissed'")
        ro.close()

    def test_fingerprint_detects_content_tamper(self):
        """交接文档收窄：行数一致≠内容一致，指纹必须能发现内容篡改。"""
        db = cs.connect(self.db_path, root=CS_ROOT)
        before = cs.legacy_fingerprint(db)
        db.execute("UPDATE jobs SET body='{\"tampered\":true}' WHERE key=(SELECT key FROM jobs LIMIT 1)")
        db.commit()
        after = cs.legacy_fingerprint(db)
        self.assertEqual(before['jobs']['rows'], after['jobs']['rows'])
        self.assertNotEqual(before['jobs']['content_sha256'], after['jobs']['content_sha256'])
        db.close()

    def test_cli_utf8_output_with_chinese(self):
        cs.migrate(self.db_path, root=CS_ROOT)
        fixture = Path(self.tmp.name) / 'entries.json'
        fixture.write_text(json.dumps([entry()], ensure_ascii=False), encoding='utf-8')
        proc = subprocess.run([RUNTIME_PY, str(SCRIPTS / 'candidate_store.py'), '--root', str(CS_ROOT), '--db', str(self.db_path),
                               'ingest', '--file', str(fixture)],
                              capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        out = json.loads(proc.stdout.decode('utf-8'))
        self.assertEqual(out['inserted'], 1)
        proc = subprocess.run([RUNTIME_PY, str(SCRIPTS / 'candidate_store.py'), '--root', str(CS_ROOT), '--db', str(self.db_path), 'list'],
                              capture_output=True, timeout=60)
        rows = json.loads(proc.stdout.decode('utf-8'))
        self.assertEqual(rows[0]['company'], '示例电子股份有限公司')


class RecheckRegressionTests(unittest.TestCase):
    """候选归并、质量核查与数据库操作的回归用例。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        fresh_db(self.db_path)
        cs.migrate(self.db_path, root=CS_ROOT)
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ---- 来源日期与观测时间分离 ----

    def test_r1_undated_old_does_not_beat_dated_new(self):
        """无日期旧行不得凭观测时间压过有明确日期的新版。"""
        self.store.ingest([entry(update_date='', deadline='2020-01-01', jd_text='旧版无日期正文' * 30)])
        new_jd = '新版有日期正文' * 20
        self.store.ingest([entry(update_date='2026-11-17', deadline='2099-12-31', jd_text=new_jd)])
        row = self.store.list()[0]
        self.assertEqual(row['deadline'], '2099-12-31')
        self.assertEqual(row['jd_text'], new_jd)
        self.assertEqual(row['update_date'], '2026-11-17')

    def test_r1_dated_old_beats_undated_new_observation(self):
        """有日期旧行优先于无日期的新观测（后者仅补全空字段）。"""
        self.store.ingest([entry(update_date='2026-11-20', deadline='2026-12-31')])
        self.store.ingest([entry(update_date='', deadline='2020-01-01', jd_text='补充观测正文' * 20)])
        row = self.store.list()[0]
        self.assertEqual(row['deadline'], '2026-12-31')
        self.assertEqual(row['update_date'], '2026-11-20')
        self.assertEqual(row['jd_text'], LONG_JD)

    # ---- 查询全程只读 ----

    def _set_delete_mode(self):
        db = sqlite3.connect(self.db_path)   # 原生连接，避免写连接pragma把模式翻回WAL
        db.execute('PRAGMA journal_mode=DELETE')
        db.close()

    def _journal_mode(self):
        db = sqlite3.connect(self.db_path)
        try:
            return db.execute('PRAGMA journal_mode').fetchone()[0]
        finally:
            db.close()

    def test_r2_cli_list_stats_do_not_change_journal_mode(self):
        """真实CLI查询入口前后 journal_mode 不变（DELETE库不被翻成WAL）。"""
        self.store.ingest([entry()])
        self.store.close()
        self._set_delete_mode()
        for command in ('list', 'stats'):
            proc = subprocess.run([RUNTIME_PY, str(SCRIPTS / 'candidate_store.py'), '--root', str(CS_ROOT), '--db', str(self.db_path), command],
                                  capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(self._journal_mode(), 'delete')
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)   # 供 tearDown 关闭

    def test_r2_readonly_store_init_no_wal_flip(self):
        self.store.close()
        self._set_delete_mode()
        ro_store = cs.CandidateStore(self.db_path, read_only=True, root=CS_ROOT)
        try:
            self.assertEqual(ro_store.list(), [])
            self.assertEqual(ro_store.stats(), {})
            with self.assertRaises(sqlite3.OperationalError):
                ro_store.db.execute("UPDATE job_candidates SET status='dismissed'")
        finally:
            ro_store.close()
        self.assertEqual(self._journal_mode(), 'delete')
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)   # 供 tearDown 关闭

    # ---- 质量状态独立重算 + 冲突观测留痕 ----

    def test_r3_image_flag_triggers_manual_check_with_evidence(self):
        """同正文但标记image，必须转人工核查并留痕。"""
        self.store.ingest([entry()])
        self.assertEqual(self.store.list()[0]['status'], 'new')
        self.store.ingest([entry(content_kind='image')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'content_kind_changed')
        self.assertEqual(json.loads(row['conflict_raw'])['content_kind'], 'image')
        self.assertEqual(row['jd_text'], LONG_JD)

    def test_r3_image_to_text_also_flagged(self):
        self.store.ingest([entry(content_kind='image', jd_text='详见海报')])
        self.store.ingest([entry(content_kind='text', update_date='2026-11-18')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'content_kind_changed')
        self.assertEqual(json.loads(row['conflict_raw'])['content_kind'], 'text')

    def test_r3_short_closed_observation_retained(self):
        """'岗位已关闭'短观测不得静默丢弃——留痕+转人工核查。"""
        self.store.ingest([entry()])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['jd_text'], LONG_JD)   # 完整旧正文仍受保护

    def test_r3_clean_observation_resolves_flag(self):
        self.store.ingest([entry()])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        self.store.ingest([entry(update_date='2026-11-19')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'new')
        self.assertEqual(row['quality_flag'], '')
        self.assertIsNone(row['conflict_raw'])

    # ---- 主键/类型/重复键结构校验 ----

    def _create_candidates_table(self, db, pk=True, pk_type='TEXT'):
        cols = []
        for name, decl in cs.EXPECTED_COLUMNS['job_candidates'].items():
            if name == 'candidate_key':
                cols.append('candidate_key ' + pk_type + (' PRIMARY KEY' if pk else ''))
            else:
                cols.append(name + ' ' + decl)
        db.execute('CREATE TABLE job_candidates (' + ', '.join(cols) + ')')

    def test_r4_missing_pk_rejected_atomic(self):
        """列名齐全但无主键→拒绝迁移，且不留下部分新结构。"""
        path = Path(self.tmp.name) / 'nopk.sqlite3'
        fresh_db(path)
        db = sqlite3.connect(path)
        self._create_candidates_table(db, pk=False)
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            cs.migrate(path, root=CS_ROOT)
        db = cs.connect(path, root=CS_ROOT)
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('job_evaluations', names)
        self.assertNotIn('job_outcomes', names)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)
        db.close()

    def test_r4_wrong_pk_type_rejected(self):
        path = Path(self.tmp.name) / 'wrongpk.sqlite3'
        fresh_db(path)
        db = sqlite3.connect(path)
        self._create_candidates_table(db, pk=True, pk_type='INTEGER')
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            cs.migrate(path, root=CS_ROOT)

    def test_r4_duplicate_keys_rejected(self):
        path = Path(self.tmp.name) / 'dup.sqlite3'
        fresh_db(path)
        db = sqlite3.connect(path)
        self._create_candidates_table(db, pk=False)
        for _ in range(2):
            db.execute("INSERT INTO job_candidates(candidate_key,source,company,title,city) VALUES('offerio:x','offerio','公司','岗位','城市')")
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            cs.migrate(path, root=CS_ROOT)

    # ---- checkpoint 如实报告 + backup API ----

    def test_r5_checkpoint_busy_reported_and_backup_complete(self):
        """活动读快照下checkpoint未完成须如实报告；主文件冷拷贝缺数据，backup API完整。"""
        self.store.close()
        ro = cs.connect(self.db_path, read_only=True, root=CS_ROOT)
        ro.execute('BEGIN')
        ro.execute('SELECT * FROM jobs').fetchall()   # 钉住读快照
        writer = cs.CandidateStore(self.db_path, root=CS_ROOT)
        writer.ingest([entry()])
        out = cs.migrate(self.db_path, root=CS_ROOT)
        self.assertFalse(out['wal_checkpoint']['completed'])
        self.assertEqual(out['wal_checkpoint']['busy'], 1)
        cold = Path(self.tmp.name) / 'cold-copy.sqlite3'
        shutil.copy(self.db_path, cold)   # 只复制主文件（不安全冷备份）
        db = sqlite3.connect(cold)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM job_candidates').fetchone()[0], 0)
        db.close()
        backup = Path(self.tmp.name) / 'backup.sqlite3'
        cs.backup_database(self.db_path, backup, root=CS_ROOT)
        db = sqlite3.connect(backup)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM job_candidates').fetchone()[0], 1)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)
        db.close()
        writer.close()
        ro.close()
        out = cs.migrate(self.db_path, root=CS_ROOT)
        self.assertTrue(out['wal_checkpoint']['completed'])
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)   # 供 tearDown 关闭

    def test_r5_backup_refuses_overwrite(self):
        dst = Path(self.tmp.name) / 'exists.sqlite3'
        dst.write_bytes(b'x')
        with self.assertRaises(ValueError):
            cs.backup_database(self.db_path, dst, root=CS_ROOT)

    # ---- 云侧细节：policy_hash 列校验 ----

    def test_init_checks_policy_hash_column(self):
        self.store.close()
        db = cs.connect(self.db_path, root=CS_ROOT)
        db.execute('ALTER TABLE job_evaluations DROP COLUMN policy_hash')
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            cs.CandidateStore(self.db_path, root=CS_ROOT)
        cs.migrate(self.db_path, root=CS_ROOT)   # 补列后可用
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)


class V3RecheckRegressionTests(unittest.TestCase):
    """候选归并、质量核查与数据库操作的回归用例。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        fresh_db(self.db_path)
        cs.migrate(self.db_path, root=CS_ROOT)
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ---- 反例A：批内短正文冲突不得在合并阶段消失 ----

    def test_v301_batch_short_conflict_flagged(self):
        old = entry(update_date='2026-11-17')
        new = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([old, new])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertEqual(row['jd_text'], LONG_JD)   # 完整旧正文仍受保护

    def test_v301_batch_order_independent(self):
        old = entry(update_date='2026-11-17')
        new = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([new, old])   # 调整输入顺序
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['quality_date'], '2026-11-18')

    def test_v301_batch_matches_sequential_calls(self):
        """同样的源数据，分批方式不同不得改变核查结论。"""
        old = entry(update_date='2026-11-17')
        new = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([old])
        self.store.ingest([new])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')

    # ---- 反例B：较旧/同日重放与无日期观测不得解除较新核查标记 ----

    def _make_conflict(self):
        self.store.ingest([entry(update_date='2026-11-17')])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        row = self.store.list()[0]
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')

    def test_v301_old_replay_does_not_clear_newer_flag(self):
        self._make_conflict()
        self.store.ingest([entry(update_date='2026-11-17')])   # 重放步骤1的旧完整正文
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertEqual(row['update_date'], '2026-11-18')

    def test_v301_same_date_replay_does_not_clear_flag(self):
        self._make_conflict()
        self.store.ingest([entry(update_date='2026-11-18')])   # 同日完整正文重放
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')

    def test_v301_undated_clean_observation_does_not_clear_dated_flag(self):
        self._make_conflict()
        self.store.ingest([entry(update_date='')])   # 无可靠新旧依据→保留等待明确观测/人工
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')

    def test_v301_genuinely_newer_clean_observation_clears_flag(self):
        self._make_conflict()
        self.store.ingest([entry(update_date='2026-11-19')])   # 明确更新的完整干净观测
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'new')
        self.assertEqual(row['quality_flag'], '')
        self.assertIsNone(row['conflict_raw'])
        self.assertEqual(row['quality_date'], '')

    def test_v301_kind_flag_needs_explicit_kind_assertion_to_clear(self):
        """类型标记的解除要求显式声明content_kind；仅补全其他字段不足以解除。"""
        self.store.ingest([entry()])
        self.store.ingest([entry(content_kind='image', update_date='2026-11-18')])
        self.assertEqual(self.store.list()[0]['quality_flag'], 'content_kind_changed')
        self.store.ingest([entry(update_date='2026-11-19')])   # 完整正文但未声明kind
        row = self.store.list()[0]
        self.assertEqual(row['quality_flag'], 'content_kind_changed')
        self.assertEqual(row['status'], 'needs_manual_check')
        self.store.ingest([entry(content_kind='image', update_date='2026-11-20')])
        row = self.store.list()[0]
        self.assertEqual(row['quality_flag'], '')   # 显式声明与合并结果一致的kind→解除标记
        self.assertEqual(row['status'], 'needs_manual_check')   # image本身仍需人工核查

    # ---- 批内类型冲突：与跨调用一致，重放不重复触发 ----

    def test_v301_batch_kind_conflict_consistent_with_sequential(self):
        a = entry(content_kind='image', update_date='2026-11-17')
        b = entry(content_kind='text', update_date='2026-11-18')
        self.store.ingest([a, b])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'content_kind_changed')
        self.assertEqual(json.loads(row['conflict_raw'])['content_kind'], 'text')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.store.ingest([a, b])   # 整批重放：不得抹去标记，也不得改变结论
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'content_kind_changed')

    # ---- 来源日期严格校验 ----

    def test_v302_invalid_date_old_loses_cross_call(self):
        """'未知'不得作为高优先级日期压过合法新版。"""
        self.store.ingest([entry(update_date='未知', deadline='2020-01-01', jd_text='旧版非法日期正文' * 30)])
        new_jd = '新版合法日期正文' * 20
        self.store.ingest([entry(update_date='2026-11-18', deadline='2099-12-31', jd_text=new_jd)])
        row = self.store.list()[0]
        self.assertEqual(row['update_date'], '2026-11-18')
        self.assertEqual(row['deadline'], '2099-12-31')
        self.assertEqual(row['jd_text'], new_jd)

    def test_v302_invalid_date_old_loses_in_batch(self):
        old = entry(update_date='未知', deadline='2020-01-01', jd_text='旧版非法日期正文' * 30)
        new_jd = '新版合法日期正文' * 20
        new = entry(update_date='2026-11-18', deadline='2099-12-31', jd_text=new_jd)
        self.store.ingest([old, new])
        row = self.store.list()[0]
        self.assertEqual(row['update_date'], '2026-11-18')
        self.assertEqual(row['deadline'], '2099-12-31')
        self.assertEqual(row['jd_text'], new_jd)

    def test_v302_invalid_date_variants_all_rejected(self):
        for bad in ('未知', '招满即止', '2026-02-30', '2026/12/31', '20261118',
                    '2026-11-18T00:00', '2026-11-18 08:00', ''):
            self.assertEqual(cs._recency(entry(update_date=bad)), '', bad)
            self.assertIsNone(cs._valid_date(bad), bad)
        self.assertEqual(cs._recency(entry(update_date='2026-11-18')), '2026-11-18')
        self.assertEqual(cs._valid_date('2026-12-31').isoformat(), '2026-12-31')

    def test_v302_invalid_date_each_variant_loses_in_ingest(self):
        for bad in ('未知', '招满即止', '2026-02-30', '2026/12/31'):
            with self.subTest(bad=bad):
                tmp = tempfile.TemporaryDirectory()
                try:
                    db_path = Path(tmp.name) / 'workflow.sqlite3'
                    fresh_db(db_path)
                    cs.migrate(db_path, root=CS_ROOT)
                    store = cs.CandidateStore(db_path, root=CS_ROOT)
                    try:
                        store.ingest([entry(update_date=bad, deadline='2020-01-01',
                                            jd_text='旧版正文' * 30)])
                        store.ingest([entry(update_date='2026-11-18', deadline='2099-12-31',
                                            jd_text='新版正文' * 30)])
                        row = store.list()[0]
                        self.assertEqual(row['deadline'], '2099-12-31')
                        self.assertEqual(row['update_date'], '2026-11-18')
                    finally:
                        store.close()
                finally:
                    tmp.cleanup()

    def test_v302_invalid_date_raw_text_preserved(self):
        """非法来源原文保留展示，只是不参与日期排序。"""
        self.store.ingest([entry(update_date='招满即止')])
        self.assertEqual(self.store.list()[0]['update_date'], '招满即止')

    def test_v301_content_kind_survives_kindless_supplement(self):
        """自查修复：无content_kind的补充观测不得丢失raw中已有的image标记。"""
        self.store.ingest([entry(content_kind='image')])
        self.store.ingest([entry(update_date='2026-11-20', salary_raw='10-15K')])
        row = self.store.list()[0]
        self.assertEqual(json.loads(row['raw'])['content_kind'], 'image')
        self.assertEqual(row['salary_raw'], '10-15K')


class V4RecheckRegressionTests(unittest.TestCase):
    """候选归并、质量核查与数据库操作的回归用例。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'workflow.sqlite3'
        fresh_db(self.db_path)
        cs.migrate(self.db_path, root=CS_ROOT)
        self.store = cs.CandidateStore(self.db_path, root=CS_ROOT)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _fresh_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / 'workflow.sqlite3'
        fresh_db(db_path)
        cs.migrate(db_path, root=CS_ROOT)
        store = cs.CandidateStore(db_path, root=CS_ROOT)
        self.addCleanup(store.close)
        return store

    # ---- 旧冲突不得把核查日期改早，进而被旧正文间接解除 ----

    def _v401_sequence(self):
        """完整11-15 → 关闭11-18 → 重放旧关闭提示11-16。"""
        self.store.ingest([entry(update_date='2026-11-15')])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.store.ingest([entry(jd_text='旧关闭提示', update_date='2026-11-16')])
        return self.store.list()[0]

    def test_v401_older_conflict_keeps_newer_date_and_evidence(self):
        row = self._v401_sequence()
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')   # 不得被改早为11-16
        self.assertIn('岗位已关闭', row['conflict_raw'])        # 较新证据保持
        self.assertNotIn('旧关闭提示', row['conflict_raw'])
        self.assertEqual(row['update_date'], '2026-11-18')

    def test_v401_intermediate_complete_cannot_clear(self):
        self._v401_sequence()
        self.store.ingest([entry(update_date='2026-11-17')])   # 介于11-16与11-18之间
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')   # 仍不能解除
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertIn('岗位已关闭', row['conflict_raw'])

    def test_v401_genuinely_newer_complete_clears_after_older_conflict(self):
        self._v401_sequence()
        self.store.ingest([entry(update_date='2026-11-19')])   # 确实晚于较新冲突
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'new')                  # 按既定规则解除
        self.assertEqual(row['quality_flag'], '')
        self.assertIsNone(row['conflict_raw'])
        self.assertEqual(row['quality_date'], '')

    def test_v401_same_date_conflict_keeps_original_evidence(self):
        self.store.ingest([entry(update_date='2026-11-15')])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        self.store.ingest([entry(jd_text='同日另一关闭提示', update_date='2026-11-18')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertIn('岗位已关闭', row['conflict_raw'])        # 同日不凭排序便利替换证据
        self.assertNotIn('同日另一关闭提示', row['conflict_raw'])

    def test_v401_undated_conflict_keeps_dated_flag(self):
        self.store.ingest([entry(update_date='2026-11-15')])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        self.store.ingest([entry(jd_text='无日期关闭提示', update_date='')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertIn('岗位已关闭', row['conflict_raw'])

    def test_v401_strictly_newer_conflict_updates_evidence(self):
        self.store.ingest([entry(update_date='2026-11-15')])
        self.store.ingest([entry(jd_text='岗位已关闭', update_date='2026-11-18')])
        self.store.ingest([entry(jd_text='更新的关闭提示', update_date='2026-11-19')])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_date'], '2026-11-19')     # 严格更新的冲突可更新依据
        self.assertIn('更新的关闭提示', row['conflict_raw'])

    # ---- 同日完整/短正文批内结论与输入顺序无关 ----

    def test_v402_same_day_complete_then_short_flagged(self):
        a = entry(update_date='2026-11-18')
        b = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([a, b])
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['jd_text'], LONG_JD)

    def test_v402_same_day_short_then_complete_flagged(self):
        a = entry(update_date='2026-11-18')
        b = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([b, a])   # 短观测先出现：不得被正常覆盖后静默判new
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')
        self.assertIn('岗位已关闭', row['conflict_raw'])
        self.assertEqual(row['jd_text'], LONG_JD)

    def test_v402_same_day_both_orders_identical(self):
        """两个空库分别导入两种排列：状态/标记/日期/留痕完全一致。"""
        a = entry(update_date='2026-11-18')
        b = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        s1, s2 = self._fresh_store(), self._fresh_store()
        s1.ingest([a, b])
        s2.ingest([b, a])
        r1, r2 = s1.list()[0], s2.list()[0]
        for field in ('status', 'quality_flag', 'quality_date', 'conflict_raw', 'jd_text', 'update_date'):
            self.assertEqual(r1[field], r2[field], field)
        self.assertEqual(r1['status'], 'needs_manual_check')

    def test_v402_same_day_batch_matches_sequential_calls(self):
        a = entry(update_date='2026-11-18')
        b = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([b, a])
        batch = self.store.list()[0]
        seq_store = self._fresh_store()
        seq_store.ingest([a])
        seq_store.ingest([b])
        seq = seq_store.list()[0]
        for field in ('status', 'quality_flag', 'quality_date'):
            self.assertEqual(batch[field], seq[field], field)

    def test_v402_same_day_flag_not_cleared_by_same_day_complete_replay(self):
        a = entry(update_date='2026-11-18')
        b = entry(jd_text='岗位已关闭', update_date='2026-11-18')
        self.store.ingest([b, a])
        self.store.ingest([a])   # 同日干净观测不能解除标记
        row = self.store.list()[0]
        self.assertEqual(row['status'], 'needs_manual_check')
        self.assertEqual(row['quality_flag'], 'short_jd_conflict')
        self.assertEqual(row['quality_date'], '2026-11-18')

    def test_v402_older_short_newer_complete_is_legitimate_upgrade(self):
        """严格更旧的短观测被新完整正文覆盖属正常更新，不算冲突；两种顺序一致。"""
        old_short = entry(jd_text='岗位已关闭', update_date='2026-11-16')
        new_full = entry(update_date='2026-11-18')
        for items in ([old_short, new_full], [new_full, old_short]):
            store = self._fresh_store()
            store.ingest(items)
            row = store.list()[0]
            self.assertEqual(row['status'], 'new')
            self.assertEqual(row['quality_flag'], '')
            self.assertEqual(row['jd_text'], LONG_JD)
            self.assertEqual(row['update_date'], '2026-11-18')

    def test_v402_same_day_kind_both_orders_flagged(self):
        a = entry(content_kind='image', update_date='2026-11-18')
        b = entry(content_kind='text', update_date='2026-11-18')
        for items in ([a, b], [b, a]):
            store = self._fresh_store()
            store.ingest(items)
            row = store.list()[0]
            self.assertEqual(row['status'], 'needs_manual_check')
            self.assertEqual(row['quality_flag'], 'content_kind_changed')
            self.assertEqual(row['quality_date'], '2026-11-18')


if __name__ == '__main__':
    unittest.main(verbosity=2)