# -*- coding: utf-8 -*-
"""发现管线与投递结果回路的离线测试。

覆盖：D9模式硬断言＋静态无发送路径扫描；重叠锁/陈旧锁/损坏锁（OS 句柄锁：
OS句柄锁保证存活持有者绝不被时间强夺，崩溃残留可接管，释放只动自己持有的句柄）；漏跑窗口如实记录不补跑；
超时/门禁失败留痕；连续失败≥3且跨度≥48h不可达→拦截→人工reset；成功清零；
空跑零额度wake_llm=false；新增合格候选才wake；正式根护栏；锁在失败路径也释放。
结果回路：双重核对防张冠李戴/只产建议/确认留痕/不重复确认；校准分级3/10阈值与
no_response stale区分；跟进10天/2次/只起草不发送/不新增断言；不建平行表与CSV。
"""
import ast
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import candidate_store as cs  # noqa: E402
from workflow import dumps, initialize, read, sha  # noqa: E402
import discovery_cron as cron  # noqa: E402
import runtime_config as rc  # noqa: E402
import outcomes as oc  # noqa: E402
import triage as tg  # noqa: E402

LONG_JD = '岗位职责：负责生物制品质量检验与方法学验证，维护HPLC等分析仪器；任职要求：硕士及以上，生物技术相关专业，熟悉细胞培养与无菌操作。' * 2
PREFS = {'profile': {'name': '测试', 'degree': '硕士在读', 'graduation': '2027-06'},
         'search': {'allowed_cities': ['苏州', '上海', '无锡', '佛山']}}
OK_SUMMARY = {'robots': {'status': 'no_directives_html'}, 'pages_fetched': 1, 'items_seen': 0,
              'ingest': {'inserted': 0, 'updated': 0}, 'sweep': [], 'snapshot_dir': 'fake'}


def entry(**over):
    e = {k: '' for k in cs.ENTRY_FIELDS}
    e.update(source='offerio', source_id='upcv_cron001', company='示例生物医药公司',
             title='2027届校园招聘质量工程师', city='苏州', jd_text=LONG_JD, degree='硕士',
             deadline=(date.today() + timedelta(days=30)).isoformat(), job_type='校招', content_kind='text',
             update_date='2026-11-15', apply_link='https://hr.example.com/apply/1')
    e.update(over)
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='p6-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / 'root'
        initialize(self.root)
        prefs_path = self.root / 'preferences.json'
        prefs = read(prefs_path)
        prefs.update(PREFS)
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding='utf-8')
        self.discovery = rc.load_roles(self.root)['discovery_root']
        self.db = self.discovery / 'candidates.sqlite3'
        cs.migrate(self.db, root=self.root)
        self.store = cs.CandidateStore(self.db, root=self.root)
        self.addCleanup(self.store.close)
        self.state_path = self.discovery / 'cron-state.json'
        self.lock_path = self.discovery / 'cron.lock'
        self.addCleanup(self._cleanup_held_locks)   # LIFO：先于rmtree释放本测试持有的句柄锁

    def _cleanup_held_locks(self):
        prefix = str(self.tmp.resolve())
        for key in list(cron._HELD_LOCKS):
            if key.startswith(prefix):
                cron.release_lock(Path(key), cron._HELD_LOCKS[key]['token'])

    def simulate_crash(self, lock_path):
        """模拟持有者进程崩溃：关闭句柄（OS自动释放锁）但不清理文件。"""
        held = cron._HELD_LOCKS.pop(str(Path(lock_path).resolve()))
        os.close(held['fd'])

    def argv(self, *extra):
        return ['--mode', 'discovery_only', '--db', str(self.db), '--root', str(self.root),
                '--max-pages', '1', *extra]

    def run_cron(self, runner, extra=(), clock=None):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cron.run(self.argv(*extra), runner=runner,
                            **({'clock': clock} if clock else {}))
        return code, json.loads(buf.getvalue())

    def seed_state(self, **over):
        state = {'consecutive_failures': 0, 'first_failure_at': None, 'last_failure_at': None,
                 'last_success_at': None, 'runs': 0, 'source_unreachable': False}
        state.update(over)
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        return state

    def age_candidates(self):
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute("UPDATE job_candidates SET first_seen='2026-11-17T00:00:00+08:00'")
        conn.close()


def ok_runner(summary=None, side_effect=None):
    calls = []

    def runner(cmd, timeout):
        calls.append((cmd, timeout))
        if side_effect:
            side_effect()
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(summary or OK_SUMMARY).encode('utf-8'), stderr=b'')
    runner.calls = calls
    return runner


def fail_runner(returncode=1, stderr=b'fake failure', timeout=False):
    calls = []

    def runner(cmd, timeout_arg):
        calls.append(cmd)
        if timeout:
            raise subprocess.TimeoutExpired(cmd, timeout_arg)
        return types.SimpleNamespace(returncode=returncode, stdout=b'', stderr=stderr)
    runner.calls = calls
    return runner


class CronModeTests(Base):
    def test_mode_required_and_choices_reject_other(self):
        with self.assertRaises(SystemExit) as ctx:
            cron.run(['--db', str(self.db), '--root', str(self.root)])
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            cron.run(self.argv() + ['--mode', 'official_and_email'])
        self.assertEqual(ctx.exception.code, 2)

    def test_static_no_send_path_imports(self):
        tree = ast.parse((SCRIPTS / 'discovery_cron.py').read_text(encoding='utf-8'))
        forbidden = {'submissions', 'mail_transport', 'mail_sent_copy', 'mail_reader', 'web_executor'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split('.')[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [(node.module or '').split('.')[0]]
            else:
                continue
            self.assertFalse(set(names) & forbidden, '定时发现模块不得导入发送/凭据路径：' + str(names))
        source = (SCRIPTS / 'discovery_cron.py').read_text(encoding='utf-8')
        self.assertNotIn('Delivery(', source)
        self.assertNotIn('send_message(', source)


class CronLockTests(Base):
    def assert_lock_released(self):
        if cron.msvcrt is None:
            self.assertEqual(self.lock_path.read_bytes(), b'')
        else:
            self.assertFalse(self.lock_path.exists())
        fresh = cron.acquire_lock(self.lock_path, 1800)
        try:
            self.assertEqual(set(fresh), {'token'})
        finally:
            cron.release_lock(self.lock_path, fresh.get('token'))

    def test_live_holder_skips_without_running(self):
        """存活持有者=OS句柄锁；即使payload账龄远超阈值也不得强夺。"""
        note = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        runner = ok_runner()
        code, summary = self.run_cron(runner, clock=lambda: 100000.0)
        self.assertEqual(code, 3)
        self.assertEqual(summary['status'], 'skipped_overlap')
        self.assertEqual(runner.calls, [])
        self.assertTrue(self.lock_path.is_file())   # 他人的锁不释放
        current = json.loads(self.lock_path.read_text(encoding='utf-8'))
        self.assertEqual(current['token'], note['token'])
        cron.release_lock(self.lock_path, note['token'])

    def test_stale_lock_recovered_and_released(self):
        self.lock_path.write_text(json.dumps({'pid': 1, 'clock': 0.0}), encoding='utf-8')
        code, summary = self.run_cron(ok_runner(), clock=lambda: 100000.0)
        self.assertEqual(code, 0)
        self.assertTrue(summary['lock']['stale_lock_recovered'])
        self.assert_lock_released()

    def test_corrupt_lock_treated_stale_with_note(self):
        self.lock_path.write_text('{corrupt', encoding='utf-8')
        code, summary = self.run_cron(ok_runner(), clock=lambda: 100000.0)
        self.assertEqual(code, 0)
        self.assertTrue(summary['lock']['stale_lock_recovered'])
        self.assertTrue(summary['lock']['previous_lock'].get('corrupt'))

    def test_lock_released_on_failure(self):
        code, _ = self.run_cron(fail_runner(timeout=True))
        self.assertEqual(code, 1)
        self.assert_lock_released()

    def test_release_only_own_lock(self):
        """A崩溃后B接管残留锁；A迟到的释放（已不持有句柄）不得删除B的新锁。"""
        note_a = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        self.simulate_crash(self.lock_path)
        note_b = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100000.0)
        self.assertTrue(note_b['stale_lock_recovered'])
        self.assertEqual(note_b['previous_lock']['token'], note_a['token'])
        cron.release_lock(self.lock_path, note_a['token'])   # A迟到释放：无句柄→不动
        self.assertTrue(self.lock_path.is_file())            # B的锁仍在
        current = json.loads(self.lock_path.read_text(encoding='utf-8'))
        self.assertEqual(current['token'], note_b['token'])
        note_c = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100000.0)
        self.assertEqual(note_c['status'], 'skipped_overlap')   # B活跃期间C必须跳过
        cron.release_lock(self.lock_path, note_b['token'])   # B本人释放才删
        self.assert_lock_released()

    def test_release_without_token_never_deletes(self):
        note = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        cron.release_lock(self.lock_path, None)
        cron.release_lock(self.lock_path, 'wrong-token')
        self.assertTrue(self.lock_path.is_file())
        cron.release_lock(self.lock_path, note['token'])
        self.assert_lock_released()

    def test_live_holder_protected_even_when_stale_by_time(self):
        """账龄超时不再是接管依据——互斥由OS锁仲裁，存活持有者恒被保护。"""
        note_a = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        note_b = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100000.0)
        self.assertEqual(note_b['status'], 'skipped_overlap')
        self.assertNotIn('token', note_b)
        current = json.loads(self.lock_path.read_text(encoding='utf-8'))
        self.assertEqual(current['token'], note_a['token'])
        cron.release_lock(self.lock_path, note_a['token'])
        note_c = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100001.0)
        self.assertIn('token', note_c)   # A正常释放后C可获取
        cron.release_lock(self.lock_path, note_c['token'])

    def test_concurrent_takeover_single_winner(self):
        """残留陈旧锁的并发接管由OS锁仲裁——唯一胜者，其余跳过，无read-then-unlink窗口。"""
        self.lock_path.write_text(json.dumps({'pid': 1, 'clock': 0.0, 'token': 'old'}), encoding='utf-8')
        b = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100000.0)
        c = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 100000.0)
        self.assertTrue(b['stale_lock_recovered'])
        self.assertEqual(c['status'], 'skipped_overlap')
        current = json.loads(self.lock_path.read_text(encoding='utf-8'))
        self.assertEqual(current['token'], b['token'])
        cron.release_lock(self.lock_path, b['token'])

    def test_empty_leftover_file_treated_fresh(self):
        """释放后残留的空文件（POSIX不unlink）按新锁处理，不误报接管。"""
        self.lock_path.write_text('', encoding='utf-8')
        note = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        self.assertIn('token', note)
        self.assertNotIn('stale_lock_recovered', note)
        cron.release_lock(self.lock_path, note['token'])

    def test_acquire_write_error_releases_os_lock(self):
        """加OS锁成功后、写payload异常（磁盘满）须解锁并关句柄，
        否则泄漏句柄持锁到进程退出，后续运行恒被skipped_overlap。"""
        key = str(self.lock_path.resolve())
        with mock.patch.object(cron.os, 'write', side_effect=OSError('simulated disk full')):
            with self.assertRaises(OSError):
                cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)
        self.assertNotIn(key, cron._HELD_LOCKS)          # 未登记，无泄漏所有权
        note = cron.acquire_lock(self.lock_path, 1800, clock=lambda: 0.0)   # 锁已释放可再取
        self.assertIn('token', note)
        self.assertNotIn('status', note)                 # 非skipped_overlap
        cron.release_lock(self.lock_path, note['token'])


class CronRunTests(Base):
    def seed_cache(self, key, content_hash, result='skip'):
        """按triage缓存契约（R2带版本对象＋policy_hash）种一条有效缓存。"""
        profile = PREFS['profile']
        stored = json.dumps({'schema_version': tg.TRIAGE_SCHEMA_VERSION, 'result': result,
                             'scores': {'fit': 80}, 'rationale': '测试缓存'}, ensure_ascii=False)
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute(
                'INSERT INTO job_evaluations(candidate_key,job_key,kind,content_hash,profile_hash,'
                'policy_hash,scores,gates,rationale,assessed_at,cache_until,invalidated) '
                "VALUES(?,?,'triage',?,?,?,?,?,?,?,?,0)",
                (key, '', content_hash, sha(dumps(profile).encode()),
                 tg.gate_policy_hash(PREFS['search']['allowed_cities'], profile),
                 stored, '{}', '测试缓存', datetime.now().astimezone().isoformat(),
                 (date.today() + timedelta(days=30)).isoformat()))
        conn.close()

    def test_empty_run_zero_quota_no_wake(self):
        runner = ok_runner()
        code, summary = self.run_cron(runner)
        self.assertEqual(code, 0)
        self.assertEqual(summary['status'], 'ok')
        self.assertFalse(summary['wake_llm'])
        self.assertIn('零LLM额度', summary['quota_note'])
        self.assertEqual(summary['triage']['hard_fail'], 0)
        self.assertEqual(summary['triage']['pending_llm'], 0)
        self.assertTrue(Path(summary['queue_file']).is_file())
        conn = sqlite3.connect(self.db)
        n = conn.execute('SELECT COUNT(*) FROM job_evaluations').fetchone()[0]
        conn.close()
        self.assertEqual(n, 0)   # cron不写评估缓存、不评分

    def test_old_unscored_candidate_wakes_llm(self):
        """前轮中断遗留的未评分候选（非本轮新增）也须形成可见待办并唤醒。"""
        self.store.ingest([entry()])
        self.age_candidates()
        code, summary = self.run_cron(ok_runner())
        self.assertEqual(code, 0)
        self.assertTrue(summary['wake_llm'])
        self.assertEqual(summary['new_candidates'], 0)       # 新增统计与待办判定分离
        self.assertEqual(summary['triage']['pending_llm'], 1)
        pending = json.loads(Path(summary['pending_file']).read_text(encoding='utf-8'))
        self.assertEqual(len(pending), 1)

    def test_cached_candidate_no_rewake(self):
        """已评分且内容/画像/规则未变的候选不重复唤醒（缓存命中即已处理）。"""
        self.store.ingest([entry()])
        self.age_candidates()
        row = self.store.list()[0]
        self.seed_cache(row['candidate_key'], row['content_hash'])
        code, summary = self.run_cron(ok_runner())
        self.assertEqual(code, 0)
        self.assertFalse(summary['wake_llm'])
        self.assertEqual(summary['triage']['cache_hits'], 1)
        self.assertEqual(summary['triage']['pending_llm'], 0)
        self.assertIn('零LLM额度', summary['quota_note'])

    def test_updated_jd_rewakes(self):
        """JD更新使content_hash失配→重新进入待评分，即便不是本轮新增。"""
        self.store.ingest([entry()])
        self.age_candidates()
        row = self.store.list()[0]
        self.seed_cache(row['candidate_key'], row['content_hash'])
        self.store.ingest([entry(jd_text=LONG_JD + '新增职责：负责方法学转移与验证报告撰写。')])
        code, summary = self.run_cron(ok_runner())
        self.assertEqual(code, 0)
        self.assertTrue(summary['wake_llm'])
        self.assertEqual(summary['triage']['pending_llm'], 1)

    def test_new_passed_candidate_wakes_llm(self):
        runner = ok_runner(side_effect=lambda: self.store.ingest([entry()]))
        code, summary = self.run_cron(runner)
        self.assertEqual(code, 0)
        self.assertTrue(summary['wake_llm'])
        self.assertEqual(summary['new_passed_hard'], 1)

    def test_new_hard_fail_does_not_wake(self):
        runner = ok_runner(side_effect=lambda: self.store.ingest([entry(source_id='upcv_bj', city='北京')]))
        code, summary = self.run_cron(runner)
        self.assertEqual(code, 0)
        self.assertFalse(summary['wake_llm'])
        self.assertEqual(summary['triage']['hard_fail'], 1)

    def test_timeout_failure_recorded(self):
        code, summary = self.run_cron(fail_runner(timeout=True))
        self.assertEqual(code, 1)
        self.assertEqual(summary['error']['type'], 'scraper_timeout')
        state = json.loads(self.state_path.read_text(encoding='utf-8'))
        self.assertEqual(state['consecutive_failures'], 1)

    def test_gate_blocked_exit2(self):
        code, summary = self.run_cron(fail_runner(returncode=2, stderr=b'robots disallow'))
        self.assertEqual(code, 2)
        self.assertEqual(summary['error']['type'], 'gate_blocked')

    def test_success_resets_failure_count(self):
        self.seed_state(consecutive_failures=2, first_failure_at='2026-11-18T00:00:00+08:00',
                        last_failure_at='2026-11-18T01:00:00+08:00')
        code, summary = self.run_cron(ok_runner())
        self.assertEqual(code, 0)
        state = json.loads(self.state_path.read_text(encoding='utf-8'))
        self.assertEqual(state['consecutive_failures'], 0)
        self.assertFalse(state['source_unreachable'])

    def test_unreachable_after_three_failures_over_48h_then_reset(self):
        old = (datetime.now(timezone.utc).astimezone() - timedelta(days=3)).isoformat(timespec='seconds')
        self.seed_state(consecutive_failures=2, first_failure_at=old, last_failure_at=old)
        code, summary = self.run_cron(fail_runner())
        self.assertEqual(code, 1)
        self.assertTrue(summary['source_unreachable'])
        runner = ok_runner()
        code, summary = self.run_cron(runner)   # 不可达后拒绝抓取
        self.assertEqual(code, 2)
        self.assertEqual(summary['reason'], 'source_unreachable')
        self.assertEqual(runner.calls, [])
        code, summary = self.run_cron(ok_runner(), extra=('--reset-failures',))
        self.assertEqual(code, 0)
        self.assertEqual(summary['status'], 'ok')

    def test_three_failures_within_48h_not_unreachable(self):
        recent = (datetime.now(timezone.utc).astimezone() - timedelta(hours=1)).isoformat(timespec='seconds')
        self.seed_state(consecutive_failures=2, first_failure_at=recent, last_failure_at=recent)
        code, summary = self.run_cron(fail_runner())
        self.assertEqual(code, 1)
        self.assertFalse(summary['source_unreachable'])

    def test_missed_window_recorded_no_catchup(self):
        old = (datetime.now(timezone.utc).astimezone() - timedelta(hours=72)).isoformat(timespec='seconds')
        self.seed_state(last_success_at=old)
        runner = ok_runner()
        code, summary = self.run_cron(runner)
        self.assertEqual(code, 0)
        self.assertGreater(summary['missed_window_hours'], 40)
        self.assertEqual(len(runner.calls), 1)   # 幂等去重，一轮覆盖，不追赶补跑

    def test_refuses_non_discovery_db_before_lock_or_scrape(self):
        runner = ok_runner()
        for target in (self.root / 'workflow.sqlite3', self.tmp / 'outside.sqlite3'):
            with self.subTest(target=target), self.assertRaises(rc.ConfigError):
                cron.run(self.argv('--db', str(target)), runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertFalse(self.lock_path.exists())

    def test_missing_roles_rejected_before_lock_or_scrape(self):
        (self.root / 'preferences.json').write_text('{}', encoding='utf-8')
        runner = ok_runner()
        with self.assertRaises(rc.ConfigError):
            cron.run(self.argv(), runner=runner)
        self.assertFalse(self.lock_path.exists())
        self.assertEqual(runner.calls, [])

    def test_outputs_and_scraper_use_configured_root(self):
        runner = ok_runner()
        code, summary = self.run_cron(runner)
        self.assertEqual(code, 0)
        cmd, _ = runner.calls[0]
        self.assertEqual(Path(cmd[cmd.index('--root') + 1]), self.root.resolve())
        self.assertTrue(self.state_path.is_file())
        for key in ('queue_file', 'pending_file'):
            path = Path(summary[key])
            self.assertTrue(path.is_relative_to(self.discovery))
            self.assertTrue(path.is_file())


class OutcomesBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / 'app'
        initialize(self.root)
        self.db = rc.load_roles(self.root)['live_root'] / 'workflow.sqlite3'
        cs.migrate(self.db, root=self.root, allow_live=True)
        self.submitted = [
            {'job_key': 'offerio:x1', 'company': '示例生物医药公司', 'title': '质量工程师',
             'submitted_at': '2026-11-01T09:00:00+08:00', 'attempt_id': 1},
            {'job_key': 'offerio:x2', 'company': '另一家科技公司', 'title': '研发工程师',
             'submitted_at': '2026-11-02T09:00:00+08:00', 'attempt_id': 2}]

    def mail(self, **over):
        m = {'uid': '101', 'from': 'HR <hr@example.invalid>', 'subject': '关于您投递的岗位',
             'body': '示例生物医药公司质量工程师岗位：很遗憾，您未能进入下一轮。', 'date': '2026-11-18'}
        m.update(over)
        return m

    def confirmed_rows(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM job_outcomes ORDER BY id")]
        finally:
            conn.close()

    def insert_confirmed(self, job_key, status, days_ago=0, reference=None):
        reference = reference or datetime.now(timezone.utc).astimezone()
        at = (reference - timedelta(days=days_ago)).isoformat(timespec='seconds')
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute('INSERT INTO job_outcomes(job_key,event_type,origin,evidence,suggestion,confirmed_by,confirmed_at,created) '
                         'VALUES(?,?,?,?,?,?,?,?)',
                         (job_key, 'confirmed', 'manual', json.dumps({'status': status}), '', '测试确认人', at, at))
        conn.close()


class OutcomesMatchTests(OutcomesBase):
    def test_double_match_produces_suggestion_only(self):
        suggestions, ambiguous = oc.suggest(self.mail(), self.submitted)
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]['job_key'], 'offerio:x1')
        self.assertEqual(suggestions[0]['suggested_status'], 'rejected')
        self.assertEqual(suggestions[0]['sender_domain'], 'example.invalid')
        self.assertEqual(ambiguous, [])
        ids = oc.record_suggestions(self.db, suggestions, root=self.root)
        rows = self.confirmed_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_type'], 'mail_suggestion')
        self.assertIsNone(rows[0]['confirmed_by'])   # 建议未确认

    def test_generic_rejection_without_names_no_suggestion(self):
        suggestions, ambiguous = oc.suggest(self.mail(body='很遗憾，您未能进入下一轮。'), self.submitted)
        self.assertEqual(suggestions, [])
        self.assertEqual(ambiguous, [])

    def test_single_hit_is_ambiguous_not_suggestion(self):
        suggestions, ambiguous = oc.suggest(self.mail(body='示例生物医药公司通知：很遗憾未通过。'), self.submitted)
        self.assertEqual(suggestions, [])
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0]['hits'], ['company'])

    def test_interview_and_offer_categories(self):
        s, _ = oc.suggest(self.mail(body='示例生物医药公司质量工程师：邀请您参加面试。'), self.submitted)
        self.assertEqual(s[0]['suggested_status'], 'interview')
        s, _ = oc.suggest(self.mail(body='示例生物医药公司质量工程师：录用通知。'), self.submitted)
        self.assertEqual(s[0]['suggested_status'], 'offer')


class OutcomesReviewV1Tests(OutcomesBase):
    """否定优先、冲突人工核对、岗位名独立性和投递日期计算。"""

    def test_negated_offer_is_rejected(self):
        mail = self.mail(subject='示例公司研发工程师：很遗憾，不予录用。', body='')
        self.assertEqual(oc.classify_category(mail), 'rejected')

    def test_negated_interview_is_rejected(self):
        mail = self.mail(subject='示例公司研发工程师：您未通过本轮面试。', body='')
        self.assertEqual(oc.classify_category(mail), 'rejected')

    def test_conflicting_categories_go_manual(self):
        self.assertEqual(oc.classify_category(self.mail(body='面试通过后发放offer。')), 'unknown')
        mail = self.mail(body='很遗憾您未能通过本轮筛选。经过综合考虑，我们想邀请您参加另一在招岗位的面谈。')
        self.assertEqual(oc.classify_category(mail), 'unknown')   # 独立肯定命中与否定并存→人工

    def test_plain_categories_unchanged(self):
        self.assertEqual(oc.classify_category(self.mail(body='录用通知。')), 'offer')
        self.assertEqual(oc.classify_category(self.mail(body='邀请您参加面试。')), 'interview')
        self.assertEqual(oc.classify_category(self.mail(body='感谢您的投递。')), 'unknown')

    def test_same_string_title_not_independent(self):
        submitted = [{'job_key': 'k1', 'company': '示例公司', 'title': '示例公司',
                      'submitted_at': '2026-11-01T09:00:00+08:00', 'attempt_id': 1}]
        mail = self.mail(subject='示例公司校园招聘结果',
                         body='您投递的示例公司研发工程师岗位流程已结束。')
        matched, ambiguous = oc.match_jobs(mail, submitted)
        self.assertEqual(matched, [])
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0]['hits'], ['company'])

    def test_short_title_not_independent(self):
        submitted = [{'job_key': 'k1', 'company': '示例生物医药公司', 'title': 'QC',
                      'submitted_at': '2026-11-01T09:00:00+08:00', 'attempt_id': 1}]
        mail = self.mail(body='示例生物医药公司QC岗位：很遗憾未通过。')
        matched, ambiguous = oc.match_jobs(mail, submitted)
        self.assertEqual(matched, [])
        self.assertEqual(ambiguous[0]['hits'], ['company'])

    def test_no_response_days_from_earliest_submit(self):
        """今天才确认no_response，但最早投递在59天前→仍计stale；多次投递取最早。"""
        oc.mark_no_response(self.db, 'offerio:x1', '示例确认人', root=self.root)
        submitted = self.submitted + [dict(self.submitted[0], submitted_at='2026-09-20T09:00:00+08:00', attempt_id=9)]
        out = oc.calibrate(self.db, submitted, today=date(2026, 11, 18), root=self.root)
        self.assertEqual(out['no_response_stale_count'], 1)

    def test_no_response_fallback_disclosed(self):
        """无投递时间记录→回退confirmed_at并在basis如实标注。"""
        reference = datetime(2026, 11, 18, tzinfo=timezone.utc)
        self.insert_confirmed('offerio:orphan', 'no_response', days_ago=40, reference=reference)
        out = oc.calibrate(self.db, self.submitted, today=reference.date(), root=self.root)
        self.assertEqual(out['no_response_stale_count'], 1)
        self.insert_confirmed('offerio:x2', 'no_response', reference=reference)
        out = oc.calibrate(self.db, self.submitted, today=reference.date(), root=self.root)
        self.assertEqual(out['no_response_stale_count'], 1)

    def test_stale_basis_fields(self):
        reference = datetime(2026, 11, 18, tzinfo=timezone.utc)
        self.insert_confirmed('offerio:stale', 'no_response', days_ago=40, reference=reference)
        # 无该岗投递记录→fallback；定量阈值未达，借decided补足后从basis取明细
        for i in range(10):
            self.insert_confirmed('offerio:j%d' % i, 'rejected', reference=reference)
        out = oc.calibrate(self.db, self.submitted, today=reference.date(), root=self.root)
        entry = out['quantitative']['basis']['stale_no_response'][0]
        self.assertEqual(entry['basis'], 'confirmed_at_fallback')
        self.assertIn('base', entry)


class OutcomesConfirmTests(OutcomesBase):
    def test_refuses_outcomes_in_discovery_ledger(self):
        discovery = rc.load_roles(self.root)['discovery_root'] / 'candidates.sqlite3'
        cs.migrate(discovery, root=self.root)
        with self.assertRaises(rc.ConfigError):
            oc.mark_no_response(discovery, 'offerio:x1', '示例确认人', root=self.root)
        self.assertEqual(self.confirmed_rows(), [])
        conn = cs.connect(discovery, root=self.root, read_only=True)
        try:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_outcomes').fetchone()[0], 0)
        finally:
            conn.close()

    def test_confirm_writes_audit_and_blocks_double(self):
        suggestions, _ = oc.suggest(self.mail(), self.submitted)
        sid = oc.record_suggestions(self.db, suggestions, root=self.root)[0]
        result = oc.confirm(self.db, sid, 'rejected', '示例确认人', root=self.root)
        self.assertEqual(result['status'], 'rejected')
        rows = self.confirmed_rows()
        self.assertEqual(rows[0]['confirmed_by'], '示例确认人')   # 建议行留确认痕
        self.assertEqual(rows[1]['event_type'], 'confirmed')  # 追加确认事件
        self.assertIsNotNone(rows[1]['confirmed_at'])
        with self.assertRaises(ValueError):
            oc.confirm(self.db, sid, 'rejected', '示例确认人', root=self.root)

    def test_confirm_validates_status_and_confirmer(self):
        suggestions, _ = oc.suggest(self.mail(), self.submitted)
        sid = oc.record_suggestions(self.db, suggestions, root=self.root)[0]
        with self.assertRaises(ValueError):
            oc.confirm(self.db, sid, 'hired', '示例确认人', root=self.root)
        with self.assertRaises(ValueError):
            oc.confirm(self.db, sid, 'rejected', '  ', root=self.root)
        with self.assertRaises(ValueError):
            oc.confirm(self.db, 99999, 'rejected', '示例确认人', root=self.root)

    def test_no_response_is_manual_time_fact(self):
        result = oc.mark_no_response(self.db, 'offerio:x1', '示例确认人', root=self.root)
        self.assertEqual(result['status'], 'no_response')
        rows = self.confirmed_rows()
        self.assertEqual(rows[0]['event_type'], 'confirmed')
        self.assertEqual(json.loads(rows[0]['evidence'])['status'], 'no_response')


class OutcomesCalibrationTests(OutcomesBase):
    def test_tiers_3_qualitative_10_quantitative(self):
        for i in range(2):
            self.insert_confirmed('offerio:j%d' % i, 'rejected')
        out = oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertIsNone(out['qualitative'])
        self.assertIsNone(out['quantitative'])
        self.insert_confirmed('offerio:j2', 'rejected')
        out = oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertIsNotNone(out['qualitative'])
        self.assertIsNone(out['quantitative'])
        for i in range(3, 10):
            self.insert_confirmed('offerio:j%d' % i, 'interview' if i % 2 else 'rejected')
        out = oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertIsNotNone(out['quantitative'])
        self.assertEqual(out['quantitative']['basis']['decided'], 10)
        self.assertIn('经用户确认', out['rule_change_note'])

    def test_stale_no_response_counted_separately(self):
        for i in range(3):
            self.insert_confirmed('offerio:j%d' % i, 'rejected')
        self.insert_confirmed('offerio:stale', 'no_response', days_ago=40)
        self.insert_confirmed('offerio:fresh', 'no_response', days_ago=5)
        out = oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertEqual(out['decided_count'], 3)   # no_response不算已决
        self.assertEqual(out['no_response_stale_count'], 1)
        self.assertIsNone(out['quantitative'])      # 未达定量阈值
        for i in range(3, 10):
            self.insert_confirmed('offerio:k%d' % i, 'rejected')
        out = oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertEqual(out['quantitative']['basis']['stale_no_response'][0]['job_key'], 'offerio:stale')

    def test_calibration_does_not_touch_prefs(self):
        before = (self.root / 'preferences.json').read_bytes()
        for i in range(12):
            self.insert_confirmed('offerio:j%d' % i, 'rejected')
        oc.calibrate(self.db, self.submitted, root=self.root)
        self.assertEqual((self.root / 'preferences.json').read_bytes(), before)


class OutcomesFollowupTests(OutcomesBase):
    def test_guards_days_limit_and_materials(self):
        job = self.submitted[0]
        with self.assertRaises(ValueError):
            oc.followup_draft(job, 9, 0, '以已投简历为准')
        with self.assertRaises(ValueError):
            oc.followup_draft(job, 12, 2, '以已投简历为准')
        with self.assertRaises(ValueError):
            oc.followup_draft(job, 12, 0, '  ')

    def test_draft_only_no_send_and_count_limit(self):
        job = self.submitted[0]
        draft = oc.followup_draft(job, 12, 0, '以已投简历与求职信为准')
        self.assertFalse(draft['send'])
        self.assertEqual(draft['status'], 'draft_only')
        self.assertTrue(draft['guards']['no_new_claims'])
        oc.record_followup(self.db, draft, '示例确认人', root=self.root)
        self.assertEqual(oc.followup_count(self.db, job['job_key'], root=self.root), 1)
        draft2 = oc.followup_draft(job, 20, 1, '以已投简历与求职信为准')
        oc.record_followup(self.db, draft2, '示例确认人', root=self.root)
        with self.assertRaises(ValueError):
            oc.followup_draft(job, 30, oc.followup_count(self.db, job['job_key'], root=self.root), '以已投简历为准')

    def test_no_parallel_tables_or_csv(self):
        suggestions, _ = oc.suggest(self.mail(), self.submitted)
        oc.record_suggestions(self.db, suggestions, root=self.root)
        conn = sqlite3.connect(self.db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        allowed = {'jobs', 'runs', 'attempts', 'delivery_plans', 'delivery_attempts',
                   'job_candidates', 'job_evaluations', 'job_outcomes', 'sqlite_sequence'}
        self.assertTrue(tables <= allowed, tables - allowed)
        self.assertEqual(list(self.tmp.rglob('*.csv')), [])


if __name__ == '__main__':
    unittest.main()
