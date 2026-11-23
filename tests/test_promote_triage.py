# -*- coding: utf-8 -*-
"""公开版 promote/triage 离线测试：全部临时角色根，不触网、不调用真实模型。

覆盖：晋升键恒等/城市诚实/来源URL回退/单事务原子回滚/终态不重置/正式库与跨根护栏；
硬闸门各规则/零额度路径（评分器零调用）/缓存命中与三类失配（内容/个人条件/TTL）/
批量≤10/无评分器不伪造/manual候选带旗标评分。
会话夹具：config/discovery/live 三个互不嵌套临时目录；prefs在config根并显式声明
data_roles，候选库在discovery内；护栏逻辑本身不被mock。
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import candidate_store as cs  # noqa: E402
from workflow import SCHEMA, dumps, initialize, read, sha  # noqa: E402
import promote as pm  # noqa: E402
import triage as tg  # noqa: E402

LONG_JD = '岗位职责：负责生物制品质量检验与方法学验证，维护HPLC等分析仪器；任职要求：硕士及以上，生物技术相关专业，熟悉细胞培养与无菌操作。' * 2


class RecordingScorer:
    """确定性评分桩（mock，零真实额度）；记录每批长度。"""

    def __init__(self, result='recommend'):
        self.batches = []
        self.result = result

    def __call__(self, rows):
        self.batches.append(len(rows))
        return [{'result': self.result, 'scores': {'fit': 80},
                 'rationale': '演练确定性评分（mock，零真实额度）'} for _ in rows]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='jobwf-pt-tests-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # 三个互不嵌套的角色根：config（prefs）/discovery（候选库）/live（正式根）
        self.root = self.tmp / 'config'
        self.disc = self.tmp / 'discovery'
        self.live = self.tmp / 'live'
        self.disc.mkdir()
        self.live.mkdir()
        initialize(self.root)
        prefs = read(self.root / 'preferences.json')
        # 合成测试配置（公开模板为空，夹具显式声明；与HardGateTests城市口径一致）
        prefs['profile'].update(degree='硕士在读', graduation='2027-06')
        prefs['search']['allowed_cities'] = ['上海', '苏州']
        prefs['data_roles'] = {'live_root': str(self.live), 'discovery_root': str(self.disc)}
        (self.root / 'preferences.json').write_text(json.dumps(prefs, ensure_ascii=False), encoding='utf-8')
        self.db = self.disc / 'candidates.sqlite3'
        # 冷启动播种（与initialize同语义）：先建空账本再迁移；connect拒绝静默创建空库
        seed = sqlite3.connect(self.db)
        seed.executescript(SCHEMA)
        seed.close()
        cs.migrate(self.db, root=self.root)
        self.store = cs.CandidateStore(self.db, root=self.root)
        self.addCleanup(self.store.close)
        self.today = date(2026, 11, 18)

    def add_candidate(self, **over):
        entry = {k: '' for k in cs.ENTRY_FIELDS}
        entry.update(source='offerio', source_id='upcv_test001', company='示例生物医药公司',
                     title='2027届校园招聘质量工程师', city='苏州', jd_text=LONG_JD,
                     degree='硕士', deadline='2026-12-31', job_type='校招', content_kind='text',
                     update_date='2026-11-15', apply_link='https://hr.example.com/apply/1')
        entry.update(over)
        self.store.ingest([entry])
        row = self.store.db.execute('SELECT candidate_key FROM job_candidates WHERE source_id IS ?',
                                    (entry['source_id'] or None,)).fetchone()
        return row['candidate_key']

    def sql(self, query, params=()):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def set_status(self, key, status):
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute('UPDATE job_candidates SET status=? WHERE candidate_key=?', (status, key))
        finally:
            conn.close()


class PromoteTests(Base):
    def test_key_identity_and_body_honesty(self):
        key = self.add_candidate()
        results = pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertEqual(results[0]['job_key'], key)
        cand = self.sql('SELECT * FROM job_candidates WHERE candidate_key=?', (key,))[0]
        self.assertEqual(cand['status'], 'promoted')
        self.assertEqual(cand['job_key'], key)
        body = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key,))[0]['body'])
        self.assertEqual(body['city'], '苏州')
        self.assertEqual(body['location_note'], '苏州')
        self.assertEqual(body['salary'], {})
        self.assertEqual(body['source_url'], 'https://hr.example.com/apply/1')
        self.assertEqual(body['role_family'], '分析检测/QC')

    def test_multi_city_picks_allowed_preserves_raw(self):
        key = self.add_candidate(city='厦门、苏州、福州')
        results = pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertEqual(results[0]['city'], '苏州')
        self.assertEqual(results[0]['location_note'], '厦门、苏州、福州')
        body = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key,))[0]['body'])
        self.assertEqual(body['city'], '苏州')

    def test_no_allowed_city_rejected_without_write(self):
        key = self.add_candidate(city='北京、天津')
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertIn('人工确定单一城市', str(ctx.exception))
        self.assertEqual(self.sql('SELECT status FROM job_candidates')[0]['status'], 'new')
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM jobs')[0]['c'], 0)

    def test_mailto_falls_back_to_discovery_url(self):
        key = self.add_candidate(apply_link='mailto:hr@example.com', url='')
        results = pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertEqual(results[0]['source_url'], pm.DISCOVERY_URL)

    def test_atomic_rollback_mid_batch(self):
        good = self.add_candidate(source_id='upcv_good01')
        bad = self.add_candidate(source_id='upcv_bad002', title='2027届校园招聘研发工程师')
        self.set_status(bad, 'dismissed')
        with self.assertRaises(ValueError):
            pm.promote(self.db, self.root, [{'candidate_key': good, 'role_family': '分析检测/QC'},
                                            {'candidate_key': bad, 'role_family': '分子及试剂研发'}])
        # 第一条也不得留下半晋升状态
        self.assertEqual(self.sql('SELECT status FROM job_candidates WHERE candidate_key=?', (good,))[0]['status'], 'new')
        self.assertIsNone(self.sql('SELECT job_key FROM job_candidates WHERE candidate_key=?', (good,))[0]['job_key'])
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM jobs')[0]['c'], 0)

    def test_terminal_statuses_not_reset(self):
        for status in ('promoted', 'dismissed', 'expired', 'unreachable'):
            key = self.add_candidate(source_id='upcv_' + status)
            self.set_status(key, status)
            with self.assertRaises(ValueError):
                pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
            self.assertEqual(self.sql('SELECT status FROM job_candidates WHERE candidate_key=?', (key,))[0]['status'], status)

    def test_empty_jd_rejected(self):
        key = self.add_candidate(jd_text='')
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertIn('JD为空', str(ctx.exception))

    def test_missing_source_id_rejected(self):
        key = self.add_candidate(source_id='')
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        self.assertIn('source_id', str(ctx.exception))

    def test_salary_raw_and_internship_passthrough(self):
        key = self.add_candidate(salary_raw='8-10K·13薪', job_type='实习')
        pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        body = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key,))[0]['body'])
        self.assertEqual(body['salary_raw'], '8-10K·13薪')
        self.assertEqual(body['salary'], {})
        self.assertEqual(body['employment_type'], 'internship')

    def test_explicit_structured_salary_override(self):
        key = self.add_candidate(salary_raw='5-10K/月+项目奖金')
        pay = {'advertised_monthly_min': 5000, 'advertised_monthly_max': 10000,
               'period': 'month', 'currency': 'CNY'}
        parse = {'raw_quote': '5-10K/月', 'parsed_by': '测试解析人'}
        pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分子及试剂研发',
                                         'salary': pay, 'salary_parse': parse}])
        body = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key,))[0]['body'])
        self.assertEqual(body['salary'], pay)
        self.assertEqual(body['salary_raw'], '5-10K/月+项目奖金')
        self.assertEqual(body['salary_parse']['raw_quote'], '5-10K/月')   # 解析留痕随晋升入库
        self.assertEqual(body['salary_parse']['parsed_by'], '测试解析人')
        with self.assertRaises(ValueError):
            pm.promotion_entry({'source': 'offerio', 'source_id': 'x', 'jd_text': LONG_JD,
                                'city': '苏州', 'company': 'c', 'title': 't'}, ['苏州'], 'rf', salary='5-10K')

    def test_salary_override_requires_provenance(self):
        """结构化覆盖必须附salary_parse留痕；raw_quote须出自salary_raw原文。"""
        key = self.add_candidate(salary_raw='5-10K/月+项目奖金')
        pay = {'advertised_monthly_min': 5000, 'advertised_monthly_max': 10000,
               'period': 'month', 'currency': 'CNY'}
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分子及试剂研发', 'salary': pay}])
        self.assertIn('salary_parse', str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分子及试剂研发',
                                             'salary': pay, 'salary_parse': {'raw_quote': '8-12K', 'parsed_by': 'x'}}])
        self.assertIn('原文', str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分子及试剂研发',
                                             'salary': pay, 'salary_parse': {'raw_quote': '5-10K/月', 'parsed_by': ' '}}])
        self.assertIn('parsed_by', str(ctx.exception))
        self.assertEqual(self.sql('SELECT status FROM job_candidates WHERE candidate_key=?', (key,))[0]['status'], 'new')

    def test_deadline_normalization_and_raw_trace(self):
        """晋升截止日走共用parse_deadline；原文留痕＋三态状态。"""
        key = self.add_candidate(source_id='upcv_dl1', deadline='2026/12/31')
        pm.promote(self.db, self.root, [{'candidate_key': key, 'role_family': '分析检测/QC'}])
        body = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key,))[0]['body'])
        self.assertEqual(body['deadline'], '2026-12-31')
        self.assertEqual(body['deadline_raw'], '2026/12/31')
        self.assertEqual(body['deadline_status'], 'parsed')
        key2 = self.add_candidate(source_id='upcv_dl2', deadline='招满即止')
        pm.promote(self.db, self.root, [{'candidate_key': key2, 'role_family': '分析检测/QC'}])
        body2 = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key2,))[0]['body'])
        self.assertEqual(body2['deadline'], '')
        self.assertEqual(body2['deadline_raw'], '招满即止')
        self.assertEqual(body2['deadline_status'], 'unparsed')
        key3 = self.add_candidate(source_id='upcv_dl3', deadline='')
        pm.promote(self.db, self.root, [{'candidate_key': key3, 'role_family': '分析检测/QC'}])
        body3 = json.loads(self.sql('SELECT body FROM jobs WHERE key=?', (key3,))[0]['body'])
        self.assertEqual(body3['deadline_status'], 'absent')

    def test_live_db_guard(self):
        with self.assertRaises(ValueError) as ctx:
            pm.promote(self.live / 'workflow.sqlite3', self.root, [{'candidate_key': 'x', 'role_family': 'y'}])
        self.assertIn('正式库', str(ctx.exception))

    def test_cross_root_db_refused(self):
        # 跨根误导：别的根声明的discovery库，对本根配置而言不在允许范围内，同样拒绝。
        foreign = self.tmp / 'foreign'
        foreign_disc = foreign / 'discovery'
        foreign_live = self.tmp / 'foreign-live'
        foreign_disc.mkdir(parents=True)
        foreign_live.mkdir()
        initialize(foreign)
        fprefs = read(foreign / 'preferences.json')
        fprefs['data_roles'] = {'live_root': str(foreign_live), 'discovery_root': str(foreign_disc)}
        (foreign / 'preferences.json').write_text(json.dumps(fprefs, ensure_ascii=False), encoding='utf-8')
        foreign_db = foreign_disc / 'candidates.sqlite3'
        seed = sqlite3.connect(foreign_db)
        seed.executescript(SCHEMA)
        seed.close()
        cs.migrate(foreign_db, root=foreign)
        with self.assertRaises(ValueError) as ctx:
            pm.promote(foreign_db, self.root, [{'candidate_key': 'x', 'role_family': 'y'}])
        self.assertIn('discovery_root', str(ctx.exception))
        with self.assertRaises(ValueError):
            tg.batch_triage(foreign_db, self.root, scorer=RecordingScorer(), today=self.today)


class HardGateTests(Base):
    def gate(self, **over):
        row = {k: '' for k in cs.ENTRY_FIELDS}
        row.update(company='示例公司', title='2027届质量工程师', city='苏州', jd_text=LONG_JD,
                   degree='硕士', deadline='2026-12-31', job_type='校招', batch='2027届')
        row.update(over)
        profile = {'degree': '硕士在读', 'graduation': '2027-06'}
        return tg.hard_gates(row, profile, ['上海', '苏州', '南京'], self.today)

    def test_degree_gate(self):
        self.assertEqual(self.gate(degree='博士')['result'], 'fail')
        self.assertEqual(self.gate(degree='硕士及以上')['result'], 'pass')
        self.assertEqual(self.gate(degree='本科及以上')['result'], 'pass')
        self.assertEqual(self.gate(degree='')['result'], 'pass')
        self.assertEqual(self.gate(degree='学历不限')['result'], 'pass')

    def test_city_gate(self):
        self.assertEqual(self.gate(city='北京')['result'], 'fail')
        self.assertEqual(self.gate(city='厦门、苏州')['result'], 'pass')
        self.assertEqual(self.gate(city='远程')['result'], 'fail')

    def test_deadline_gate(self):
        self.assertEqual(self.gate(deadline='2026-11-01')['result'], 'fail')
        self.assertEqual(self.gate(deadline='2026/12/31')['result'], 'pass')
        g = self.gate(deadline='尽快投递')
        self.assertEqual(g['result'], 'manual')
        self.assertTrue(any('截止日无法解析' in f for f in g['flags']))
        self.assertEqual(self.gate(deadline='')['result'], 'pass')

    def test_batch_and_internship_gates(self):
        self.assertEqual(self.gate(batch='2026届')['result'], 'fail')
        self.assertEqual(self.gate(batch='')['result'], 'pass')
        g = self.gate(job_type='实习')
        self.assertEqual(g['result'], 'fail')
        self.assertTrue(any('internship_separate' in r for r in g['reasons']))

    def test_short_jd_manual(self):
        g = self.gate(jd_text='详情见官网')
        self.assertEqual(g['result'], 'manual')
        self.assertTrue(any('JD信息不足' in f for f in g['flags']))


class BatchTriageTests(Base):
    def test_zero_quota_scorer_never_called(self):
        self.add_candidate(source_id='upcv_zq01', degree='博士')
        self.add_candidate(source_id='upcv_zq02', degree='博士', title='2027届研发工程师')

        def forbidden(rows):
            raise AssertionError('零额度路径不得调用评分器')

        summary = tg.batch_triage(self.db, self.root, scorer=forbidden, today=self.today)
        self.assertEqual(summary['hard_fail'], 2)
        self.assertEqual(summary['scored'], 0)
        self.assertEqual(summary['scorer_batches'], 0)

    def test_cache_hit_and_invalidation(self):
        key = self.add_candidate()
        scorer = RecordingScorer()
        first = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(first['scored'], 1)
        second = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(second['cache_hits'], 1)
        self.assertEqual(second['scored'], 0)
        self.assertEqual(scorer.batches, [1])
        # 内容变化 → 缓存失配
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute("UPDATE job_candidates SET content_hash='changed' WHERE candidate_key=?", (key,))
        conn.close()
        third = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(third['scored'], 1)
        # 个人条件变化 → 缓存失配
        prefs_path = self.root / 'preferences.json'
        prefs = json.loads(prefs_path.read_text(encoding='utf-8'))
        prefs['profile']['english'] = 'CET-6'
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding='utf-8')
        fourth = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(fourth['scored'], 1)
        # TTL过期 → 缓存失配（cache_until=2026-12-18）
        fifth = tg.batch_triage(self.db, self.root, scorer=scorer, today='2026-12-19')
        self.assertEqual(fifth['scored'], 1)
        self.assertEqual(fifth['cache_hits'], 0)

    def test_batch_size_limit(self):
        for i in range(25):
            self.add_candidate(source_id='upcv_b%02d' % i, title='2027届校园招聘质量工程师%02d' % i)
        scorer = RecordingScorer()
        summary = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(summary['scored'], 25)
        self.assertEqual(summary['scorer_batches'], 3)
        self.assertEqual(scorer.batches, [10, 10, 5])
        self.assertTrue(all(n <= 10 for n in scorer.batches))

    def test_no_scorer_with_pending_errors_no_fake_scores(self):
        self.add_candidate()
        with self.assertRaises(ValueError) as ctx:
            tg.batch_triage(self.db, self.root, scorer=None, today=self.today)
        self.assertIn('不伪造评分', str(ctx.exception))
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM job_evaluations')[0]['c'], 0)

    def test_manual_candidate_scored_with_flags(self):
        self.add_candidate(jd_text='详情见官网')
        scorer = RecordingScorer(result='review')
        summary = tg.batch_triage(self.db, self.root, scorer=scorer, today=self.today)
        self.assertEqual(summary['hard_manual'], 1)
        self.assertEqual(summary['scored'], 1)
        entry = summary['results'][0]
        self.assertEqual(entry['result'], 'review')
        self.assertTrue(any('JD信息不足' in f for f in entry['gates']['flags']))
        cached = self.sql("SELECT gates FROM job_evaluations WHERE kind='triage'")[0]
        self.assertIn('JD信息不足', cached['gates'])

    def test_dismissed_candidates_not_triaged(self):
        key = self.add_candidate()
        self.set_status(key, 'dismissed')
        summary = tg.batch_triage(self.db, self.root, scorer=RecordingScorer(), today=self.today)
        self.assertEqual(summary['total'], 0)

    def test_verdict_roundtrip_all_results(self):
        """recommend/review/skip首次评分与缓存命中返回同一完整结构。"""
        for verdict in ('recommend', 'review', 'skip'):
            key = self.add_candidate(source_id='upcv_rt_' + verdict,
                                     title='2027届校园招聘%s工程师' % verdict)
            first = tg.batch_triage(self.db, self.root, keys=[key],
                                    scorer=RecordingScorer(result=verdict), today=self.today)
            second = tg.batch_triage(self.db, self.root, keys=[key],
                                     scorer=RecordingScorer(result='recommend'), today=self.today)
            e1, e2 = first['results'][0], second['results'][0]
            self.assertEqual(e1['stage'], 'scored')
            self.assertEqual(e2['stage'], 'cache')
            self.assertEqual(e2['result'], verdict)   # 缓存还原真实结论，不从分数猜
            for field in ('result', 'scores', 'rationale'):
                self.assertEqual(e1[field], e2[field])

    def test_old_format_cache_invalidated_not_guessed(self):
        """旧格式缓存（纯scores无结论）判失效重评；哈希全匹配也不得从分数猜结论。"""
        key = self.add_candidate()
        row = self.sql('SELECT * FROM job_candidates WHERE candidate_key=?', (key,))[0]
        prefs = json.loads((self.root / 'preferences.json').read_text(encoding='utf-8'))
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute(
                'INSERT INTO job_evaluations(candidate_key,job_key,kind,content_hash,profile_hash,'
                'policy_hash,scores,gates,rationale,assessed_at,cache_until,invalidated) '
                "VALUES(?,?,'triage',?,?,?,?,?,?,?,?,0)",
                (key, '', row['content_hash'], sha(dumps(prefs['profile']).encode()),
                 tg.gate_policy_hash(prefs['search']['allowed_cities'], prefs['profile']),
                 json.dumps({'fit': 80}), '{}', '', '2026-11-18T00:00:00+08:00',
                 (self.today + timedelta(days=30)).isoformat()))
        conn.close()
        summary = tg.batch_triage(self.db, self.root, scorer=RecordingScorer(result='skip'), today=self.today)
        self.assertEqual(summary['cache_hits'], 0)
        self.assertEqual(summary['scored'], 1)
        self.assertEqual(summary['results'][0]['result'], 'skip')

    def test_policy_hash_invalidation_on_rule_change(self):
        """允许城市等筛选规则变更→policy_hash失配→旧缓存重评。"""
        self.add_candidate()
        tg.batch_triage(self.db, self.root, scorer=RecordingScorer(), today=self.today)
        prefs_path = self.root / 'preferences.json'
        prefs = json.loads(prefs_path.read_text(encoding='utf-8'))
        prefs['search']['allowed_cities'].append('南京')
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding='utf-8')
        second = tg.batch_triage(self.db, self.root, scorer=RecordingScorer(result='skip'), today=self.today)
        self.assertEqual(second['cache_hits'], 0)
        self.assertEqual(second['scored'], 1)


if __name__ == '__main__':
    unittest.main()