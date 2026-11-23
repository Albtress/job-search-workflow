# -*- coding: utf-8 -*-
"""offerio 抓取器离线测试，使用替代 HTTP 客户端。"""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'job-search-workflow' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import candidate_store as cs
import offerio_scraper as osc
import runtime_config as rc
from workflow import initialize

LONG_DETAIL = '岗位职责：负责生物制品质量检验与方法学验证；任职要求：硕士及以上，生物技术相关专业，熟悉HPLC与细胞培养。' * 2


def item(**over):
    base = dict(id='jrzp_1001', company='示例生物医药股份有限公司', title='2027届校园招聘质量工程师',
                location='厦门、福州', detail=LONG_DETAIL, responsibilities=[], requirements=[],
                highlights='五险一金', category='质量', degree='硕士', salary='',
                deadline='2026-12-31', applyLink='https://hr.example.com/apply/1',
                publishDate='2026-11-01', updateDate='2026-11-15', source='今日招聘',
                department='', departmentIntro='', internType='')
    base.update(over)
    return base


def envelope(jobs, page=1, page_size=50, total=None, total_pages=None):
    return {'jobs': jobs, 'page': page, 'pageSize': page_size,
            'total': total if total is not None else len(jobs),
            'totalPages': total_pages if total_pages is not None else 1}


def make_fetch(pages, robots=b'<html><body>SPA login</body></html>', clamp=None, total_pages=None):
    """pages: {页码: [items]}；clamp: 服务端pageSize钳制值；记录全部请求URL。"""
    urls = []

    def fetch(url):
        urls.append(url)
        if url.endswith('/robots.txt'):
            if isinstance(robots, Exception):
                raise robots
            return robots
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        page = int(q['page'][0])
        size = int(q['pageSize'][0])
        if clamp:
            size = clamp
        jobs = pages.get(page, [])
        tp = total_pages if total_pages is not None else max(pages) if pages else 1
        return json.dumps(envelope(jobs, page=page, page_size=size,
                                   total=sum(len(v) for v in pages.values()), total_pages=tp),
                          ensure_ascii=False).encode('utf-8')
    return fetch, urls


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class NormalizeTests(unittest.TestCase):
    def test_full_item(self):
        e = osc.normalize_item(item())
        self.assertEqual(e['source'], 'offerio')
        self.assertEqual(e['source_id'], 'jrzp_1001')
        self.assertEqual(e['city'], '厦门、福州')            # 多城市原样保留
        self.assertEqual(e['batch'], '2027届')
        self.assertEqual(e['job_type'], '校招')              # 标题推断
        self.assertEqual(e['url'], 'https://hr.example.com/apply/1')
        self.assertEqual(e['update_date'], '2026-11-15')
        self.assertEqual(e['content_kind'], 'text')
        self.assertIn('质量检验', e['jd_text'])

    def test_mailto_and_empty_salary(self):
        e = osc.normalize_item(item(applyLink='mailto:hr@example.com', salary=''))
        self.assertEqual(e['apply_link'], 'mailto:hr@example.com')
        self.assertEqual(e['url'], '')                       # mailto不是网页url
        self.assertEqual(e['salary_raw'], '')                # 空如实保留，不臆造

    def test_remote_location_kept(self):
        self.assertEqual(osc.normalize_item(item(location='远程'))['city'], '远程')

    def test_update_date_fallback_publish(self):
        e = osc.normalize_item(item(updateDate=''))
        self.assertEqual(e['update_date'], '2026-11-01')
        e2 = osc.normalize_item(item(updateDate='', publishDate=''))
        self.assertEqual(e2['update_date'], '')

    def test_list_fields_joined(self):
        e = osc.normalize_item(item(detail='短', responsibilities=['负责A', '负责B'],
                                    requirements=['硕士', '生物相关专业']))
        self.assertIn('岗位职责：\n负责A\n负责B', e['jd_text'])
        self.assertIn('任职要求：\n硕士\n生物相关专业', e['jd_text'])

    def test_hidden_chars_cleaned(self):
        e = osc.normalize_item(item(company='示例\u200b公司\x00', detail='正文\ufeff内容'))
        self.assertEqual(e['company'], '示例公司')
        self.assertNotIn('\ufeff', e['jd_text'])

    def test_missing_key_fields_raise(self):
        for field in ('id', 'company', 'title', 'location'):
            with self.assertRaises(ValueError, msg=field):
                osc.normalize_item(item(**{field: ''}))
        with self.assertRaises(ValueError):
            osc.normalize_item('不是对象')

    def test_job_type_filter_and_intern_inference(self):
        self.assertEqual(osc.normalize_item(item(), '实习')['job_type'], '实习')   # 服务端过滤值优先
        self.assertEqual(osc.normalize_item(item(title='研发实习生'))['job_type'], '实习')
        self.assertEqual(osc.normalize_item(item(title='社会招聘专员'))['job_type'], '')


class FetchRetryTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

    def urlopen_sequence(self, outcomes):
        seq = iter(outcomes)

        def urlopen(req, timeout=None):
            self.assertEqual(req.get_header('User-agent'), osc.UA)   # 诚实UA
            out = next(seq)
            if isinstance(out, Exception):
                raise out
            return FakeResponse(out)
        return urlopen

    def http_error(self, code):
        return urllib.error.HTTPError('https://x', code, 'err', None, None)

    def test_500_then_success(self):
        fake = self.urlopen_sequence([self.http_error(500), self.http_error(503), b'ok'])
        out = osc.fetch_bytes('https://x', urlopen=fake, sleep=self.sleeps.append)
        self.assertEqual(out, b'ok')
        self.assertEqual(self.sleeps, [1, 2])

    def test_429_retried(self):
        fake = self.urlopen_sequence([self.http_error(429), b'ok'])
        self.assertEqual(osc.fetch_bytes('https://x', urlopen=fake, sleep=self.sleeps.append), b'ok')

    def test_404_not_retried(self):
        fake = self.urlopen_sequence([self.http_error(404), b'should-not-reach'])
        with self.assertRaises(urllib.error.HTTPError):
            osc.fetch_bytes('https://x', urlopen=fake, sleep=self.sleeps.append)
        self.assertEqual(self.sleeps, [])

    def test_attempts_capped_at_six(self):
        fake = self.urlopen_sequence([self.http_error(500)] * 7)
        with self.assertRaises(urllib.error.HTTPError):
            osc.fetch_bytes('https://x', urlopen=fake, sleep=self.sleeps.append)
        self.assertEqual(len(self.sleeps), 5)                # 6次尝试，5次退避

    def test_network_error_retried(self):
        fake = self.urlopen_sequence([urllib.error.URLError('dns'), b'ok'])
        self.assertEqual(osc.fetch_bytes('https://x', urlopen=fake, sleep=self.sleeps.append), b'ok')

    def test_default_urlopen_keeps_full_verification(self):
        """真实网络入口必须全强度校验（certifi或系统默认），绝不关闭。"""
        from unittest import mock
        captured = {}

        def fake(req, timeout=None, context=None):
            captured['ctx'] = context
            return FakeResponse(b'ok')
        saved = osc._SSL_CTX
        osc._SSL_CTX = None
        try:
            with mock.patch.object(osc.urllib.request, 'urlopen', fake):
                osc.fetch_bytes('https://x', sleep=self.sleeps.append)
        finally:
            osc._SSL_CTX = saved
        ctx = captured['ctx']
        self.assertIsNotNone(ctx)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, osc.ssl.CERT_REQUIRED)


class RobotsGateTests(unittest.TestCase):
    def test_disallow_api_blocks(self):
        fetch, urls = make_fetch({}, robots=b'User-agent: *\nDisallow: /api\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)
        self.assertEqual(len(urls), 1)                       # 未发出任何岗位请求

    def test_disallow_root_but_allow_api_passes(self):
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /\nAllow: /api/recruitment\n')
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')

    def test_unrelated_disallow_passes(self):
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /admin\n')
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')

    def test_html_robots_recorded_and_proceeds(self):
        fetch, _ = make_fetch({})                            # 缺省即SPA HTML（实测形状）
        out = osc.robots_gate(fetch)
        self.assertEqual(out['status'], 'no_directives_html')

    def test_robots_failure_blocks(self):
        fetch, _ = make_fetch({}, robots=urllib.error.URLError('down'))
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_multi_ua_group_rules_apply(self):
        """同组连续多UA行，规则对组内每个UA生效，不得丢给最后一个UA。"""
        fetch, urls = make_fetch({}, robots=b'User-agent: QoderJobSearch\nUser-agent: OtherCrawler\nDisallow: /api/\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)
        self.assertEqual(len(urls), 1)   # 门禁拦截后未发出任何岗位请求

    def test_wildcard_disallow_blocks(self):
        """'*'按RFC 9309通配匹配，不再当普通字符。"""
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /api/*\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_end_anchor_exact_match(self):
        """结尾'$'锚定精确路径。"""
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /api$\n')
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')   # 不命中更长的API路径
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /api/recruitment/jobs$\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_longest_rule_wins_and_tie_allow(self):
        """最长规则优先；同长度Allow/Disallow并存时Allow优先。"""
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /api/recruitment/jobs\nAllow: /api/recruitment/jobs\n')
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nAllow: /api\nDisallow: /api/recruitment\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)   # 更长的Disallow胜过更短的Allow

    def test_new_group_after_rules(self):
        """规则行之后再出现User-agent开新组，两组规则各自归属。"""
        fetch, _ = make_fetch({}, robots=b'User-agent: *\nDisallow: /admin\nUser-agent: QoderJobSearch\nDisallow: /api/\n')
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_irrelevant_group_rules_not_applied(self):
        fetch, _ = make_fetch({}, robots=b'User-agent: SomeOtherBot\nDisallow: /api/\n')
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')

    # ---- 先选适用组再匹配（RFC 9309 §2.2.1），废弃旧"并集宁多拦"口径 ----

    def test_specific_disallow_not_overridden_by_generic_allow(self):
        """专属组Disallow /api/时，通用组更长的Allow不得混入覆盖专属禁令。"""
        text = 'User-agent: QoderJobSearch\nDisallow: /api/\n\nUser-agent: *\nAllow: /api/recruitment/jobs\n'
        self.assertEqual(osc.parse_robots(text), [('disallow', '/api/')])   # 通用组规则不参与
        fetch, _ = make_fetch({}, robots=text.encode())
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_specific_allow_not_overridden_by_generic_disallow(self):
        """专属组给出Allow时，通用组的Disallow同样不参与——专属组存在即完整取代通用组。"""
        text = 'User-agent: QoderJobSearch\nAllow: /api/recruitment/jobs\n\nUser-agent: *\nDisallow: /\n'
        self.assertEqual(osc.parse_robots(text), [('allow', '/api/recruitment/jobs')])
        fetch, _ = make_fetch({}, robots=text.encode())
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')

    def test_generic_group_fallback_when_no_specific(self):
        """无匹配专属组时才回退'*'通用组；其他UA的专属组始终不参与。"""
        text = 'User-agent: SomeOtherBot\nDisallow: /admin\n\nUser-agent: *\nDisallow: /api/\n'
        self.assertEqual(osc.parse_robots(text), [('disallow', '/api/')])
        fetch, _ = make_fetch({}, robots=text.encode())
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_multiple_specific_groups_merged_then_longest_rule(self):
        """多个匹配同一产品UA的专属组可合并，合并后仍按最长规则/同长Allow优先判定。"""
        text = ('User-agent: QoderJobSearch\nDisallow: /api/\n\n'
                'User-agent: qoderjobsearch/1.0\nAllow: /api/recruitment/jobs\n\n'
                'User-agent: *\nDisallow: /\n')
        rules = osc.parse_robots(text)
        self.assertEqual(rules, [('disallow', '/api/'), ('allow', '/api/recruitment/jobs')])
        fetch, _ = make_fetch({}, robots=text.encode())
        self.assertEqual(osc.robots_gate(fetch)['status'], 'ok')   # 合并组内更长Allow胜出
        text2 = ('User-agent: QoderJobSearch\nAllow: /api\n\n'
                 'User-agent: QoderJobSearch\nDisallow: /api/recruitment\n')
        fetch, _ = make_fetch({}, robots=text2.encode())
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)   # 合并组内更长Disallow胜出

    # ---- 专属组按产品token相等匹配，不用任意子串包含 ----

    def test_other_product_containing_our_name_not_specific(self):
        """NotQoderJobSearch包含本产品名但是另一个完整产品——其Allow不得被误当专属组，
        无本产品专属组时回退通用组禁令。"""
        text = 'User-agent: NotQoderJobSearch\nAllow: /\n\nUser-agent: *\nDisallow: /api/\n'
        self.assertEqual(osc.parse_robots(text), [('disallow', '/api/')])
        fetch, _ = make_fetch({}, robots=text.encode())
        with self.assertRaises(osc.GateError):
            osc.robots_gate(fetch)

    def test_prefix_suffix_product_names_not_specific(self):
        """相似前缀/后缀产品名（QoderJobSearchBot/MyQoderJobSearch）同样不匹配。"""
        for bot in ('QoderJobSearchBot', 'MyQoderJobSearch'):
            text = 'User-agent: %s\nAllow: /\n\nUser-agent: *\nDisallow: /api/\n' % bot
            self.assertEqual(osc.parse_robots(text), [('disallow', '/api/')], bot)
            fetch, _ = make_fetch({}, robots=text.encode())
            with self.assertRaises(osc.GateError):
                osc.robots_gate(fetch)

    def test_case_and_version_variants_match_by_token(self):
        """大小写变体与name/version形式按产品token归一后相等→专属组生效。"""
        for bot in ('QODERJOBSEARCH', 'qoderjobsearch/2.0', 'QoderJobSearch/0.1 (comment)'):
            text = ('User-agent: %s\nDisallow: /api/\n\n'
                    'User-agent: *\nAllow: /api/recruitment/jobs\n' % bot)
            self.assertEqual(osc.parse_robots(text), [('disallow', '/api/')], bot)
            fetch, _ = make_fetch({}, robots=text.encode())
            with self.assertRaises(osc.GateError):
                osc.robots_gate(fetch)   # 专属Disallow不被通用长Allow覆盖


class RuleMatchTests(unittest.TestCase):
    """RFC 9309 §2.2.3 路径模式匹配单元契约。"""

    def test_wildcard_and_prefix(self):
        self.assertTrue(osc.rule_matches('/api/*', '/api/recruitment/jobs'))
        self.assertTrue(osc.rule_matches('/api/*/jobs', '/api/recruitment/jobs'))
        self.assertTrue(osc.rule_matches('/api/*/jobs', '/api/recruitment/jobs/extra'))  # 前缀语义
        self.assertFalse(osc.rule_matches('/api/*/jobs$', '/api/recruitment/jobs/extra'))

    def test_empty_anchor_case(self):
        self.assertFalse(osc.rule_matches('', '/api/x'))   # 空Disallow=不禁止任何路径
        self.assertTrue(osc.rule_matches('/api$', '/api'))
        self.assertFalse(osc.rule_matches('/api$', '/api/x'))
        self.assertFalse(osc.rule_matches('/API/', '/api/x'))   # 大小写敏感

    def test_regex_metacharacters_are_literal(self):
        """除'*'与尾'$'外，'?'、'.'、'+'、'('等正则元字符必须按字面匹配
        （实现已按'*'分段re.escape，本测试固化该契约防回归）。"""
        self.assertTrue(osc.rule_matches('/index.php', '/index.php'))
        self.assertFalse(osc.rule_matches('/index.php', '/indexXphp'))   # '.'不是通配符
        self.assertTrue(osc.rule_matches('/*?sort=', '/api/jobs?sort=x'))
        self.assertFalse(osc.rule_matches('/*?sort=', '/api/jobsXsort=x'))   # '?'不是量词
        self.assertTrue(osc.rule_matches('/a+b', '/a+b'))
        self.assertFalse(osc.rule_matches('/a+b', '/aab'))
        self.assertTrue(osc.rule_matches('/(x)', '/(x)'))
        self.assertFalse(osc.rule_matches('/(x)', '/x'))


class CrawlTests(unittest.TestCase):
    def test_envelope_pagination_follows_response(self):
        # 请求pageSize=3被服务端钳制为10；totalPages=3；必须按响应信封翻页
        pages = {1: [item(id='a%d' % i) for i in range(10)],
                 2: [item(id='b%d' % i) for i in range(10)],
                 3: [item(id='c%d' % i) for i in range(5)]}
        fetch, urls = make_fetch(pages, clamp=10, total_pages=3)
        with tempfile.TemporaryDirectory() as tmp:
            entries, summary = osc.crawl(fetch, {}, max_pages=9, page_size=3, snapshot_dir=Path(tmp))
        self.assertEqual(summary['pages_fetched'], 3)
        self.assertEqual(len(entries), 25)
        self.assertEqual([e['page'] for e in summary['envelopes']], [1, 2, 3])
        self.assertTrue(all(e['pageSize'] == 10 for e in summary['envelopes']))
        self.assertIn('page=2', urls[1])
        self.assertIn('page=3', urls[2])

    def test_max_pages_budget(self):
        pages = {p: [item(id='x%d' % p)] for p in range(1, 11)}
        fetch, urls = make_fetch(pages, total_pages=10)
        with tempfile.TemporaryDirectory() as tmp:
            _, summary = osc.crawl(fetch, {}, max_pages=2, page_size=50, snapshot_dir=Path(tmp))
        self.assertEqual(summary['pages_fetched'], 2)
        self.assertEqual(len(urls), 2)

    def test_cross_page_duplicate_id_skipped(self):
        pages = {1: [item(id='dup'), item(id='u1')], 2: [item(id='dup'), item(id='u2')]}
        fetch, _ = make_fetch(pages, total_pages=2)
        with tempfile.TemporaryDirectory() as tmp:
            entries, summary = osc.crawl(fetch, {}, max_pages=5, page_size=50, snapshot_dir=Path(tmp))
        self.assertEqual(len(entries), 3)
        self.assertEqual(summary['items_seen'], 3)

    def test_bad_item_tolerated(self):
        pages = {1: [item(title=''), item(id='good'), '不是对象']}
        fetch, _ = make_fetch(pages)
        with tempfile.TemporaryDirectory() as tmp:
            entries, summary = osc.crawl(fetch, {}, max_pages=1, page_size=50, snapshot_dir=Path(tmp))
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(summary['item_errors']), 2)

    def test_empty_jobs_stops(self):
        fetch, urls = make_fetch({1: []}, total_pages=5)
        with tempfile.TemporaryDirectory() as tmp:
            entries, summary = osc.crawl(fetch, {}, max_pages=5, page_size=50, snapshot_dir=Path(tmp))
        self.assertEqual(entries, [])
        self.assertEqual(len(urls), 1)

    def test_missing_totalpages_stops_conservatively(self):
        def fetch(url):
            if url.endswith('/robots.txt'):
                return b'<html>x</html>'
            return json.dumps({'jobs': [item()], 'page': 1, 'pageSize': 50, 'total': 999}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            _, summary = osc.crawl(fetch, {}, max_pages=5, page_size=50, snapshot_dir=Path(tmp))
        self.assertEqual(summary['pages_fetched'], 1)

    def test_raw_page_snapshot_written(self):
        pages = {1: [item()]}
        fetch, _ = make_fetch(pages)
        with tempfile.TemporaryDirectory() as tmp:
            osc.crawl(fetch, {}, max_pages=1, page_size=50, snapshot_dir=Path(tmp))
            raw = json.loads((Path(tmp) / 'page-001.json').read_text(encoding='utf-8'))
        self.assertEqual(raw['jobs'][0]['id'], 'jrzp_1001')   # 原始证据未改写


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'app'
        initialize(self.root)
        self.discovery = rc.load_roles(self.root)['discovery_root']
        self.db = self.discovery / 'candidates.sqlite3'
        self.args = ['--root', str(self.root), '--db', str(self.db)]
        cs.migrate(self.db, root=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_ingests_and_sweeps(self):
        pages = {1: [item(), item(id='jrzp_2002', deadline='2000-01-01')]}
        fetch, _ = make_fetch(pages)
        s = osc.run(self.args, fetch=fetch)
        self.assertEqual(s['ingest']['inserted'], 2)
        self.assertEqual(len(s['sweep']['expired']), 1)        # 过期岗位由store统一清扫
        self.assertEqual(s['stats'].get('expired'), 1)
        self.assertTrue((Path(s['snapshot_dir']) / 'summary.json').is_file())
        store = cs.CandidateStore(self.db, root=self.root)
        try:
            keys = {r['candidate_key'] for r in store.list()}
        finally:
            store.close()
        self.assertIn('offerio:jrzp_1001', keys)               # 来源前缀id为去重键

    def test_second_run_updates_not_duplicates(self):
        fetch, _ = make_fetch({1: [item()]})
        osc.run(self.args, fetch=fetch)
        s2 = osc.run(self.args, fetch=fetch)
        self.assertEqual(s2['ingest']['inserted'], 0)
        self.assertEqual(s2['ingest']['updated'], 1)

    def test_dry_run_writes_no_db(self):
        fetch, _ = make_fetch({1: [item()]})
        s = osc.run(self.args + ['--dry-run'], fetch=fetch)
        self.assertNotIn('ingest', s)
        store = cs.CandidateStore(self.db, root=self.root)
        try:
            self.assertEqual(store.list(), [])
        finally:
            store.close()

    def test_dry_run_without_db_file(self):
        fetch, _ = make_fetch({1: [item()]})
        s = osc.run(['--root', str(self.root), '--db', str(self.discovery / 'missing.sqlite3'), '--dry-run'], fetch=fetch)
        self.assertEqual(s['entries_normalized'], 1)
        self.assertFalse((self.discovery / 'missing.sqlite3').exists())

    def test_missing_db_non_dry_run_errors(self):
        fetch, _ = make_fetch({1: [item()]})
        with self.assertRaises(ValueError):
            osc.run(['--root', str(self.root), '--db', str(self.discovery / 'missing.sqlite3')], fetch=fetch)

    def test_guard_rejects_non_discovery_dbs_before_fetch(self):
        fetch, urls = make_fetch({1: []})
        for target in (self.root / 'workflow.sqlite3', self.root / 'sub' / 'x.sqlite3',
                       self.root.parent / 'outside.sqlite3'):
            with self.subTest(target=target), self.assertRaises(rc.ConfigError):
                osc.run(['--root', str(self.root), '--db', str(target), '--dry-run'], fetch=fetch)
        self.assertEqual(urls, [])

    def test_guard_rejects_non_discovery_snapshot_dirs_before_fetch(self):
        fetch, urls = make_fetch({1: []})
        for target in (self.root / 'snapshots', self.root.parent / 'snapshots'):
            with self.subTest(target=target), self.assertRaises(rc.ConfigError):
                osc.run(self.args + ['--dry-run', '--discovery', str(target)], fetch=fetch)
            self.assertFalse(target.exists())
        self.assertEqual(urls, [])

    def test_params_passed_to_api(self):
        fetch, urls = make_fetch({1: []})
        osc.run(self.args + ['--query', '生物', '--job-type', '校招',
                 '--city', '厦门', '--degree', '硕士', '--dry-run'], fetch=fetch)
        api_urls = [u for u in urls if 'recruitment/jobs' in u]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(api_urls[0]).query)
        self.assertEqual(q['search'], ['生物'])
        self.assertEqual(q['jobType'], ['校招'])
        self.assertEqual(q['city'], ['厦门'])
        self.assertEqual(q['degree'], ['硕士'])

    def test_job_type_filter_stamped_on_entries(self):
        fetch, _ = make_fetch({1: [item(title='研发工程师')]})
        s = osc.run(self.args + ['--job-type', '实习', '--dry-run'], fetch=fetch)
        self.assertEqual(s['entries_normalized'], 1)
        # 归一后的job_type在入库路径验证：直接检查normalize
        self.assertEqual(osc.normalize_item(item(title='研发工程师'), '实习')['job_type'], '实习')


if __name__ == '__main__':
    unittest.main()