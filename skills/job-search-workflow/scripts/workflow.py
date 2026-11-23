"""岗位队列与投递账本（公开版）。仅本地文件/SQLite操作，不联网、不发送。Python 3.10+。

数据根默认取 JOB_SEARCH_DATA 环境变量或 ~/.local/share/job-search-workflow（runtime_config）。
简历绑定走 manifest 外部成品模式：任何工具产出的 PDF（可选 DOCX）经文字核验＋实际目检后，
以哈希绑定到当前 JD 快照；不依赖特定简历生产线。bind 的 PDF 实质核验需要 pypdf。
发现/候选管线的角色隔离护栏见 runtime_config 与 candidate_store。
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

TZ = timezone(timedelta(hours=8))
# 截止日共用解析来自candidate_store（硬筛/清扫/晋升/发送闸门同一语义）。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from candidate_store import parse_deadline  # noqa: E402
import runtime_config as rc  # noqa: E402
DEFAULT_ROOT = rc.DEFAULT_ROOT
TEMPLATE = Path(__file__).resolve().parents[1] / 'assets/preferences.json'
ACTIONS = ('start_chat', 'send_pdf')


def now():
    return datetime.now(TZ).isoformat(timespec='seconds')


def day():
    return datetime.now(TZ).date().isoformat()


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def sha(value):
    return hashlib.sha256(value).hexdigest()


def file_sha(path):
    return sha(Path(path).read_bytes())


def norm(value):
    return re.sub(r'\s+', '', str(value)).casefold()


def city_name(value):
    value = str(value).strip()
    for prefix in ('江苏省', '浙江省', '安徽省', '广东省'):
        value = value.removeprefix(prefix)
    return value.removesuffix('市')


# 薪资原文分类采用**正向确认**边界——
# 只有"空原文"或"整字段归一后恰为受控的面议/未公布表达"才可能使用常设例外；
# 含金额（阿拉伯数字或中文数字金额）→published_unparsed；
# 其余无法判定的文本（含"金额＋面议"混合）→unparsed_other（待解析/人工核实），
# 绝不默认"没有金额"，也不以"包含一个面议词"作为通用放行条件。
SALARY_NEGOTIABLE_EXACT = ('面议', '薪资面议', '工资面议', '薪酬面议', '待遇面议',
                           '未公开', '未公布', '薪资未公开', '薪资未公布', '详谈', '面谈')
SALARY_CN_NUMERALS = '零〇一二三四五六七八九十百千万亿两'


def salary_raw_kind(raw):
    """absent=无原文；published_unparsed=含金额但未结构化解析（含中文金额）；
    negotiable=整字段去空白后**恰好等于**受控面议/未公布表达（按整字段匹配）；
    unparsed_other=其余文本（含金额＋面议混合，待解析，不使用）。"""
    text = str(raw or '').strip()
    if not text:
        return 'absent'
    has_amount = bool(re.search(r'\d', text)) or bool(
        re.search('[' + SALARY_CN_NUMERALS + ']', text) and re.search(r'[元块薪]|月薪', text))
    if has_amount:
        return 'published_unparsed'
    if re.sub(r'\s+', '', text) in SALARY_NEGOTIABLE_EXACT:
        return 'negotiable'
    return 'unparsed_other'


def need(test, message):
    if not test:
        raise ValueError(message)


def nonempty(obj, keys):
    for key in keys:
        need(isinstance(obj.get(key), str) and obj[key].strip(), '缺少非空字段：' + key)


def owned(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    need(path.is_relative_to(root) and path != root, '文件不在预期目录内：' + str(path))
    return path


SCHEMA = '''
CREATE TABLE IF NOT EXISTS jobs (
 key TEXT PRIMARY KEY, identity TEXT NOT NULL, body TEXT NOT NULL,
 jd_hash TEXT NOT NULL, first_seen TEXT NOT NULL, updated TEXT NOT NULL,
 assessment TEXT, binding TEXT);
CREATE INDEX IF NOT EXISTS job_identity ON jobs(identity);
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, day TEXT NOT NULL, policy_hash TEXT NOT NULL,
 halted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS attempts (
 id INTEGER PRIMARY KEY, run TEXT NOT NULL, job TEXT NOT NULL,
 identity TEXT NOT NULL, action TEXT NOT NULL, day TEXT NOT NULL,
 state TEXT NOT NULL, context TEXT NOT NULL, evidence TEXT, created TEXT NOT NULL,
 FOREIGN KEY(run) REFERENCES runs(id), FOREIGN KEY(job) REFERENCES jobs(key));
CREATE INDEX IF NOT EXISTS attempt_identity ON attempts(identity, action, state);
'''


def initialize(root):
    root.mkdir(parents=True, exist_ok=True)
    prefs = root / 'preferences.json'
    if not prefs.exists():
        config = read(TEMPLATE)
        config['resume_root'] = str((root / 'resumes').resolve())
        config['evidence_index'] = str((root / 'evidence.json').resolve())
        # 角色默认值：本根本身即正式账本根；发现工作区为同级兄弟目录（不得嵌套）。
        # 用户可在 preferences.json 中改声明；缺失/冲突时护栏一律 fail-closed。
        config['data_roles'] = {
            'live_root': str(root.resolve()),
            'discovery_root': str((root.parent / (root.name + '-discovery')).resolve())}
        with prefs.open('x', encoding='utf-8') as f:
            f.write(json.dumps(config, ensure_ascii=False, indent=2))
    roles = rc.load_roles(root)
    disc = roles['discovery_root']
    disc_db = rc.guard_discovery_target(disc / 'candidates.sqlite3', roles)
    if not (root / 'evidence.json').exists():
        (root / 'evidence.json').write_text('{"items": []}', encoding='utf-8')
    (root / 'resumes').mkdir(exist_ok=True)
    db = sqlite3.connect(root / 'workflow.sqlite3')
    try:
        db.executescript(SCHEMA)
    finally:
        db.close()
    # Recreate an empty discovery ledger if an earlier init stopped before seeding it.
    disc.mkdir(parents=True, exist_ok=True)
    cdb = sqlite3.connect(disc_db)
    try:
        cdb.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
    finally:
        cdb.close()
    return {'root': str(root.resolve()), 'preferences': str(prefs.resolve()), 'network_actions': 0}


class Workflow:
    def __init__(self, root, db=None):
        self.root = root
        self.prefs = read(root / 'preferences.json')
        # 允许传入共享连接（promote单事务晋升），缺省仍自开自管。
        self._own_db = db is None
        if db is None:
            db = sqlite3.connect(root / 'workflow.sqlite3', timeout=15)
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')

    def reload_prefs(self):
        """执行边界主动重读磁盘配置，以同一份新配置核验模式/渠道/策略/常设授权。
        配置缺失或损坏即停止，不依赖调用方手动刷新；长驻对象与跨进程修改均被覆盖。"""
        cfg = read(self.root / 'preferences.json')
        need(isinstance(cfg, dict) and all(k in cfg for k in ('profile', 'search', 'execution', 'submission_channels', 'resume_root', 'evidence_index')),
             '配置文件缺失或损坏，停止执行')
        self.prefs = cfg
        return cfg

    def job(self, key):
        row = self.db.execute('SELECT * FROM jobs WHERE key=?', (key,)).fetchone()
        need(row is not None, '未找到岗位：' + key)
        return dict(row)

    def ingest(self, entries):
        need(isinstance(entries, list), '导入文件必须是JSON数组')
        with self.db:
            return [self._ingest_entry(entry) for entry in entries]

    def _ingest_entry(self, entry):
        """单条导入，不开事务；事务边界由调用方保证
        （ingest整批一个事务；promote与候选状态更新共享同一事务）。"""
        nonempty(entry, ('platform', 'company', 'role', 'city', 'source_url', 'jd'))
        url = urlsplit(entry['source_url'])
        need(url.scheme in ('https', 'http') and url.hostname, '来源必须为完整网页URL')
        identity = '|'.join(norm(entry[k]) for k in ('company', 'role', 'city'))
        if entry['platform'] == 'boss':
            m = re.fullmatch(r'/job_detail/([A-Za-z0-9_~-]+)\.html', url.path)
            need(url.hostname in ('www.zhipin.com', 'zhipin.com') and m, 'BOSS须使用真实岗位详情链接')
            job_id = m[1]
            need(not entry.get('external_id') or entry['external_id'] == job_id, '岗位ID与链接不符')
            entry['external_id'] = job_id
        else:
            # University/government announcements often contain several positions.
            # Reuse prior keys, but never let their shared URL overwrite a different role.
            existing_id = None
            for previous in self.db.execute('SELECT body FROM jobs WHERE identity=?', (identity,)):
                previous = json.loads(previous[0])
                if previous['platform'] == entry['platform'] and previous['source_url'] == entry['source_url']:
                    existing_id = previous['external_id']
                    break
            entry['external_id'] = entry.get('external_id') or existing_id or sha((url.hostname + url.path + '?' + url.query + '|' + identity).encode())[:20]
        key = entry['platform'] + ':' + entry['external_id']
        # The entire target snapshot is bound, not just the JD text.
        # 快照纳入薪资/地点说明/截止日/用工类型，任一变化即使评估与绑定失效。
        # 凡参与评估/执行闸门/授权审阅的决策事实都须入快照——补salary_raw原文、
        # salary_parse解析留痕、deadline_raw原文与deadline_status三态；
        # 不含抓取时间等非业务元数据，避免无意义反复失效。
        snapshot = {k: entry.get(k) for k in ('company', 'role', 'city', 'jd', 'source_url', 'role_family',
                                              'salary', 'salary_raw', 'salary_parse', 'location_note',
                                              'deadline', 'deadline_raw', 'deadline_status', 'employment_type')}
        jd_hash = sha(dumps(snapshot).encode())
        old = self.db.execute('SELECT * FROM jobs WHERE key=?', (key,)).fetchone()
        if old:
            changed = old['jd_hash'] != jd_hash
            self.db.execute('UPDATE jobs SET identity=?,body=?,jd_hash=?,updated=?,assessment=?,binding=? WHERE key=?',
                            (identity, dumps(entry), jd_hash, now(), None if changed else old['assessment'],
                             None if changed else old['binding'], key))
        else:
            self.db.execute('INSERT INTO jobs(key,identity,body,jd_hash,first_seen,updated) VALUES(?,?,?,?,?,?)',
                            (key, identity, dumps(entry), jd_hash, now(), now()))
        duplicate = self.db.execute('SELECT key FROM jobs WHERE identity=? AND key<>?', (identity, key)).fetchall()
        return {'id': key, 'new': not bool(old), 'same_role_records': [r[0] for r in duplicate]}

    def assess(self, key, assessment):
        # 评估入口主动重读磁盘配置（与执行边界同源）——薪资门槛/城市白名单等
        # 以评估当时的最新prefs现算，长驻对象跨进程修改配置不会用到陈旧门槛。
        self.reload_prefs()
        row = self.job(key)
        nonempty(assessment, ('fit_reason', 'greeting'))
        need(assessment.get('decision') in ('recommend', 'review', 'skip'), 'decision须为recommend/review/skip')
        requirements = assessment.get('hard_requirements')
        need(isinstance(requirements, list) and requirements, '必须列明实际检查的硬条件')
        for requirement in requirements:
            nonempty(requirement, ('requirement', 'evidence'))
            need(requirement.get('status') in ('met', 'unknown', 'unmet'), '硬条件status无效')
        need(isinstance(assessment.get('source_ids'), list) and assessment['source_ids'], '缺少本人证据素材ID')
        index_path = self.evidence_index_path()
        index = read(index_path)
        # 仅已确认(usable)素材可作依据；未确认证据一律拒绝。
        valid = {item['id'] for item in index['items'] if item.get('usable', False)}
        need(all(s in valid for s in assessment['source_ids']), '存在未知或未确认的素材ID')
        statuses = {r['status'] for r in requirements}
        if 'unmet' in statuses:
            assessment['decision'] = 'skip'
        elif 'unknown' in statuses and assessment['decision'] == 'recommend':
            assessment['decision'] = 'review'
        body = json.loads(row['body'])
        # 允许城市两侧都做城市名归一（去省份前缀/市后缀），与筛选口径一致。
        allowed = [city_name(x) for x in self.prefs['search'].get('allowed_cities', [])]
        if allowed:
            city = city_name(body['city'])
            ambiguous_city = city in ('全国', '多地', '长三角', '珠三角') or any(x in city for x in ('/', '、', ','))
            assessment['scope_screen'] = {'city': city, 'status': 'inside' if city in allowed else 'unknown' if ambiguous_city else 'outside'}
            if assessment['scope_screen']['status'] == 'outside':
                assessment['decision'] = 'skip'
            elif assessment['scope_screen']['status'] == 'unknown' and assessment['decision'] == 'recommend':
                assessment['decision'] = 'review'
        assessment['salary_screen'] = self.salary_screen(body)
        if assessment['salary_screen']['status'] == 'below_floor':
            assessment['decision'] = 'skip'
        if assessment['decision'] == 'recommend':
            pay = assessment['salary_screen']['status']
            if pay == 'below_floor':
                assessment['decision'] = 'skip'
            elif pay in ('unknown', 'published_unparsed', 'unparsed_other', 'range_crosses_floor', 'internship_separate'):
                # 常设授权例外仅覆盖"薪资未公布"，且此时其余硬条件须已全部通过
                # （decision仍为recommend）。例外依据写入评估记录，供筛选/投递/CSV留痕。
                # published_unparsed与unparsed_other均不适用例外，降级review转人工。
                basis = self.salary_exception_basis(body, assessment['salary_screen']) if pay == 'unknown' else None
                if basis is not None:
                    assessment['salary_exception'] = dict(basis, job_key=key)
                else:
                    assessment['decision'] = 'review'
        career = assessment.get('career_assessment')
        if self.prefs['search'].get('require_career_assessment') and assessment['decision'] != 'skip':
            if not isinstance(career, dict):
                assessment['decision'] = 'review'
                assessment['career_review_note'] = '须补充核心职责、本人证据与成功机会的相对判断'
            else:
                nonempty(career, ('relation', 'chance_tier', 'confidence', 'reason'))
                need(career['relation'] in ('direct', 'adjacent', 'unrelated'), 'career relation无效')
                need(career['chance_tier'] in ('main', 'try', 'low'), 'chance_tier无效')
                need(career['confidence'] in ('high', 'medium', 'low'), 'career confidence无效')
                matches = career.get('task_matches', [])
                need(isinstance(matches, list), 'task_matches须为数组')
                for match in matches:
                    nonempty(match, ('jd_task', 'evidence'))
                    need(isinstance(match.get('source_ids'), list) and match['source_ids'] and all(x in valid for x in match['source_ids']), '任务对应的素材ID无效')
                if career['relation'] == 'unrelated' or career['chance_tier'] == 'low':
                    assessment['decision'] = 'skip'
                elif len({norm(m['jd_task']) for m in matches}) < 2 or career['confidence'] == 'low':
                    assessment['decision'] = 'review'
        # 薪资例外仅在全部闸门后最终decision仍为recommend时保留；被降级则移除痕迹。
        if assessment['decision'] != 'recommend':
            assessment.pop('salary_exception', None)
        assessment.update(jd_hash=row['jd_hash'], assessed_at=now(),
                          profile_hash=sha(dumps(self.prefs['profile']).encode()),
                          source_index_sha256=file_sha(index_path))
        with self.db:
            self.db.execute('UPDATE jobs SET assessment=? WHERE key=?', (dumps(assessment), key))
        return assessment

    def salary_screen(self, body):
        policy = self.prefs['search'].get('salary_policy')
        if not policy:
            return {'status': 'not_configured', 'floor': None}
        city = city_name(body['city'])
        floor = policy['city_floors'].get(city, policy['default_floor'])
        pay = body.get('salary') or {}
        result = {'city': city, 'floor': floor, 'currency': 'CNY', 'period': 'month',
                  'status': 'unknown', 'note': '未公布可比月薪，不能保证达到城市门槛'}
        if body.get('employment_type') == 'internship' or pay.get('period') == 'day':
            result.update(status='internship_separate', note='实习日薪/补贴单列，不与正式岗位月薪混算')
            return result
        if pay.get('period') not in (None, 'month') or pay.get('currency') not in (None, 'CNY'):
            result['note'] = '计薪周期或币种不可直接比较；不把年薪除12当固定月薪'
            return result
        fixed = pay.get('fixed_monthly')
        low = fixed if fixed is not None else pay.get('advertised_monthly_min', pay.get('advertised_monthly'))
        high = fixed if fixed is not None else pay.get('advertised_monthly_max', pay.get('advertised_monthly'))
        for number in (low, high):
            need(number is None or (type(number) in (int, float) and number >= 0), '薪资必须为非负数值或null')
        need(low is None or high is None or low <= high, '薪资区间上下限倒置')
        result.update(observed_min=low, observed_max=high)
        if low is None and high is None:
            kind = salary_raw_kind(body.get('salary_raw'))
            if kind == 'published_unparsed':
                # 原文已公布金额但未结构化解析——不是"未公布"，不得使用常设例外；
                # 保持待解析/待逐计划授权（review方向），不臆断数值也不放行。
                result.update(status='published_unparsed',
                              note='薪资原文含公布金额但未结构化解析；不适用未公布薪资常设例外，须解析留痕或逐计划授权')
                return result
            if kind == 'unparsed_other':
                # 未知文本≠未公布——无法正向确认"未公布"就不适用常设例外，转人工核实。
                result.update(status='unparsed_other',
                              note='薪资原文无法判定是否公布金额；不适用未公布薪资常设例外，须人工核实或解析留痕')
                return result
        if high is not None and high < floor:
            result.update(status='below_floor', note='公开可比月薪上限低于城市门槛')
        elif low is not None and low >= floor:
            result.update(status='fixed_meets_floor' if fixed is not None else 'posted_meets_floor',
                          note='固定月薪证据达到门槛' if fixed is not None else '公告月薪下限达到门槛；实际构成和录用工资仍需核实')
        elif low is not None and high is not None and low < floor <= high:
            result.update(status='range_crosses_floor', note='区间覆盖门槛，但不能确认会按达到门槛的金额录用')
        return result

    def evidence_index_path(self):
        """素材索引路径必须在 prefs 显式配置（公开版不内置任何生产线派生路径）。"""
        configured = self.prefs.get('evidence_index')
        need(isinstance(configured, str) and configured.strip(),
             'prefs须显式配置evidence_index（本人素材索引JSON路径）')
        return Path(configured)

    def salary_exception_basis(self, body, screen):
        """常设授权例外依据。仅当execution.salary_unknown_authorization为含非空policy的对象、
        薪资筛选为unknown且确属"未公布可比月薪"（无任何公开数值、周期币种可比、非实习）时返回依据dict；
        否则返回None。below_floor/range_crosses_floor/实习单列/不可比周期一律不适用。"""
        auth = self.prefs['execution'].get('salary_unknown_authorization')
        if not isinstance(auth, dict) or not (isinstance(auth.get('policy'), str) and auth['policy'].strip()):
            return None
        if screen.get('status') != 'unknown':
            return None
        pay = body.get('salary') or {}
        if body.get('employment_type') == 'internship' or pay.get('period') == 'day':
            return None
        if pay.get('period') not in (None, 'month') or pay.get('currency') not in (None, 'CNY'):
            return None
        if screen.get('observed_min') is not None or screen.get('observed_max') is not None:
            return None
        if salary_raw_kind(body.get('salary_raw')) not in ('absent', 'negotiable'):
            return None   # 只有空原文或明确面议/未公开才可能适用"未公布"常设例外
        return {'policy': auth['policy'], 'source': auth.get('source'), 'date': auth.get('date'),
                'authorization_sha256': sha(dumps(auth).encode()), 'recorded_at': now(),
                'scope': '仅薪资未公布；below_floor/range_crosses_floor/实习单列不适用'}

    def deadline_error(self, body):
        """截止日闸门，BOSS与官网/邮箱两个执行入口共用；过期不可被任何例外放行。
        改用与硬筛/清扫/晋升共用的parse_deadline（多格式同一语义），
        优先读deadline_raw原文；无法解析仍转人工核实，不静默放行。"""
        raw = body.get('deadline_raw')
        if raw is None:
            raw = body.get('deadline')
        if raw:
            parsed = parse_deadline(raw)
            if parsed == 'unparsed':
                return '招聘截止日期需核实'
            if parsed is not None and parsed < datetime.fromisoformat(now()).date():
                return '已超过招聘截止日期'
        return None

    def salary_gate_error(self, key, body, assessment):
        """薪资闸门，两个执行入口共用。常设例外须以当前配置重验
        （授权对象sha＋岗位键＋重算basis）；任一不满足即'工资门槛尚未确认'。"""
        screen = self.salary_screen(body)
        pay = screen['status']
        if pay in ('posted_meets_floor', 'fixed_meets_floor', 'not_configured'):
            return None
        exc = (assessment or {}).get('salary_exception')
        auth = self.prefs['execution'].get('salary_unknown_authorization')
        valid = (pay == 'unknown' and isinstance(exc, dict) and isinstance(auth, dict)
                 and exc.get('authorization_sha256') == sha(dumps(auth).encode())
                 and exc.get('job_key') == key
                 and self.salary_exception_basis(body, screen) is not None)
        return None if valid else '工资门槛尚未确认'

    def bind(self, key, manifest_path):
        """外部成品绑定（公开版）：manifest 声明公司/岗位/jd_hash/成品路径与核验记录。

        不依赖特定简历生产线：任何工具产出的 PDF（可选 DOCX）都须先通过
        文字核验＋实际目检，再以哈希绑定到当前 JD 快照；PDF 一页与可复制
        正文由代码实际读取核验（pypdf），不信任报告自述。
        """
        from pypdf import PdfReader
        row = self.job(key)
        body = json.loads(row['body'])
        base = Path(self.prefs['resume_root']).resolve()
        manifest_path = owned(manifest_path, base)
        manifest = read(manifest_path)
        need(manifest.get('company') == body['company'] and manifest.get('role') == body['role'], '简历公司或岗位不符')
        need(manifest.get('jd_hash') == row['jd_hash'], '简历不是当前JD版本')
        report = manifest.get('verification', {})
        need(report.get('visual_reviewed') is True and report.get('text_complete') is True, '须先完成文字核验和实际目检')
        pdf = owned(manifest['pdf'], base)
        need(pdf.suffix.lower() == '.pdf' and pdf.is_file(), '需要本地PDF成品')
        need(file_sha(pdf) == report.get('pdf_sha256'), 'PDF与检查记录不同')
        reader = PdfReader(pdf)
        need(len(reader.pages) == 1 and report.get('pages') == 1, '岗位简历必须一页（实际PDF页数核验）')
        need(len((reader.pages[0].extract_text() or '').strip()) >= 30, 'PDF须包含可复制的正文')
        binding = {'work_dir': str(manifest_path.parent), 'jd_hash': row['jd_hash'], 'bound_at': now(),
                   'pdf': str(pdf), 'files': {str(pdf): file_sha(pdf), str(manifest_path): file_sha(manifest_path)}}
        if manifest.get('docx'):
            docx = owned(manifest['docx'], base)
            need(docx.is_file() and docx.suffix.lower() == '.docx', 'DOCX成品不存在')
            need(report.get('native_word_export') is True, '提供Word成品时须确认原生Word导出')
            need(file_sha(docx) == report.get('docx_sha256'), 'Word与检查记录不同')
            binding['files'][str(docx)] = file_sha(docx)
        with self.db:
            self.db.execute('UPDATE jobs SET binding=? WHERE key=?', (dumps(binding), key))
        return binding

    def policy_errors(self):
        e = self.prefs['execution']
        if e.get('mode') == 'discovery_only':
            return ['当前仅启用企业官网/高校就业网/官方渠道找岗；自动投递尚未适配，禁止开执行轮次']
        errors = []
        for field in ('automatic_requested', 'scope_confirmed'):
            if e.get(field) is not True:
                errors.append('未确认自动执行' if field == 'automatic_requested' else '待确认首轮执行范围')
        mode = e.get('role_scope_mode', 'allowlist')
        if mode not in ('allowlist', 'resume_based'):
            errors.append('无效岗位方向匹配模式')
        fields = ('allowed_cities', 'allowed_role_families') if mode == 'allowlist' else ('allowed_cities',)
        for field in fields:
            if not isinstance(e.get(field), list) or not e[field] or not all(isinstance(s, str) and s.strip() for s in e[field]):
                errors.append('待确认' + field)
        for field in ('max_per_run', 'max_per_day'):
            if type(e.get(field)) is not int or e[field] <= 0:
                errors.append('待确认正整数' + field)
        if e.get('max_runs_per_day') is not None and (type(e['max_runs_per_day']) is not int or e['max_runs_per_day'] <= 0):
            errors.append('max_runs_per_day须为正整数')
        if not e.get('scope_source'):
            errors.append('缺少范围和配额的用户授权出处')
        if e.get('platform') != 'boss':
            errors.append('第一版仅支持BOSS执行')
        if not e.get('authorized_actions') or any(a not in ACTIONS for a in e['authorized_actions']):
            errors.append('无效执行动作')
        return errors

    def blockers(self, row):
        body = json.loads(row['body'])
        e = self.prefs['execution']
        errors = []
        if body['platform'] != 'boss':
            errors.append('非BOSS，仅发现/准备')
        # 与assess/screening/promote/triage同一city_name归一口径
        if city_name(body['city']) not in [city_name(c) for c in (e.get('allowed_cities') or [])]:
            errors.append('城市不在确认的执行范围')
        if e.get('role_scope_mode', 'allowlist') == 'resume_based':
            if not isinstance(body.get('role_family'), str) or not body['role_family'].strip():
                errors.append('须按JD实际职责归类并核对简历证据')
        elif body.get('role_family') not in (e.get('allowed_role_families') or []):
            errors.append('岗位方向不在确认的执行范围')
        a = json.loads(row['assessment']) if row['assessment'] else None
        if not a or a['decision'] != 'recommend' or a['jd_hash'] != row['jd_hash']:
            errors.append('未通过本轮岗位评估')
        elif a.get('profile_hash') != sha(dumps(self.prefs['profile']).encode()):
            errors.append('个人条件已变化，须重新评估')
        elif not self.evidence_index_path().is_file() or a.get('source_index_sha256') != file_sha(self.evidence_index_path()):
            errors.append('素材索引已变化，须重新核对依据')
        elif datetime.fromisoformat(now()) - datetime.fromisoformat(a['assessed_at']) > timedelta(hours=e['assessment_max_age_hours']):
            errors.append('评估已过期，须重看当前岗位')
        binding = json.loads(row['binding']) if row['binding'] else None
        if not binding or binding['jd_hash'] != row['jd_hash']:
            errors.append('未绑定当前JD已核验成品')
        else:
            for path, expected in binding['files'].items():
                if not Path(path).is_file() or file_sha(path) != expected:
                    errors.append('已绑定成品或检查记录发生变化')
                    break
        # 共用assess使薪资未知岗位可成recommend，BOSS入口必须与官网/邮箱
        # 同样复核截止日与常设薪资例外的当前有效性，不能依赖"BOSS默认未启用"。
        for gate in (self.deadline_error(body), self.salary_gate_error(row['key'], body, a)):
            if gate:
                errors.append(gate)
        attempts = self.db.execute('SELECT * FROM attempts WHERE identity=? OR job=?', (row['identity'], row['key'])).fetchall()
        if any(r['state'] in ('pending', 'unknown', 'blocked') for r in attempts):
            errors.append('存在待核实的发送，禁止重试')
        if any(r['action'] == 'send_pdf' and r['state'] == 'confirmed' for r in attempts):
            errors.append('该岗位已有附件发送记录')
        return errors

    def list(self, key=None):
        rows = [self.job(key)] if key else self.db.execute('SELECT * FROM jobs ORDER BY first_seen,key').fetchall()
        result = []
        for row in rows:
            body = json.loads(row['body'])
            attempts = [dict(a) for a in self.db.execute('SELECT id,action,state,created FROM attempts WHERE job=? ORDER BY id', (row['key'],))]
            item = {'id': row['key'], 'company': body['company'], 'role': body['role'], 'city': body['city'],
                    'url': body['source_url'], 'assessment': json.loads(row['assessment']) if row['assessment'] else None,
                    'binding': json.loads(row['binding']) if row['binding'] else None, 'attempts': attempts,
                    'blockers': self.blockers(row)}
            if key:
                item['job'] = body
            result.append(item)
        return result

    def plan(self):
        unresolved = [dict(r) for r in self.db.execute("SELECT id,job,action,state FROM attempts WHERE state IN ('pending','unknown','blocked')")]
        jobs = self.list()
        return {'mode': 'preview_only', 'network_actions': 0, 'policy_blockers': self.policy_errors(),
                'unresolved': unresolved, 'ready': [j for j in jobs if not j['blockers']], 'jobs': jobs}

    def open_run(self):
        self.reload_prefs()   # BOSS执行边界同样读取最新磁盘配置
        errors = self.policy_errors()
        need(not errors, '；'.join(errors))
        need(not self.plan()['unresolved'], '先只读核实未完成记录，不能新开执行轮次')
        run = uuid.uuid4().hex[:16]
        self.db.execute('BEGIN IMMEDIATE')
        try:
            limit = self.prefs['execution'].get('max_runs_per_day')
            if limit is not None:
                used = self.db.execute('SELECT COUNT(*) FROM runs WHERE day=?', (day(),)).fetchone()[0]
                need(used < limit, '已达到每日执行轮次上限max_runs_per_day')
            self.db.execute('INSERT INTO runs(id,day,policy_hash) VALUES(?,?,?)', (run, day(), sha(dumps(self.prefs).encode())))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return {'run_id': run, 'day': day(), 'max_per_run': self.prefs['execution']['max_per_run']}

    def reserve(self, key, run, action):
        need(action in ACTIONS, '无效动作')
        self.reload_prefs()   # reserve前重读磁盘，run指纹与闸门用同一份新配置
        self.db.execute('BEGIN IMMEDIATE')
        try:
            errors = self.policy_errors()
            need(not errors, '；'.join(errors))
            need(action in self.prefs['execution']['authorized_actions'], '该动作未授权')
            runrow = self.db.execute('SELECT * FROM runs WHERE id=?', (run,)).fetchone()
            need(runrow and not runrow['halted'] and runrow['day'] == day() and runrow['policy_hash'] == sha(dumps(self.prefs).encode()), 'run不存在、已停止、已跨日或配置已更改')
            need(not self.db.execute("SELECT 1 FROM attempts WHERE state IN ('pending','unknown','blocked') LIMIT 1").fetchone(), '存在未核实动作，停止整轮')
            row = self.job(key)
            errors = self.blockers(row)
            need(not errors, '；'.join(errors))
            body = json.loads(row['body'])
            previous = self.db.execute('SELECT * FROM attempts WHERE identity=? OR job=?', (row['identity'], key)).fetchall()
            need(not any(r['action'] == action for r in previous), '同岗位或跨来源重复动作；不自动重试')
            if action == 'send_pdf':
                need(any(r['job'] == key and r['action'] == 'start_chat' and r['state'] == 'confirmed' for r in previous), '须先确认当前岗位已沟通')
            # A follow-up attachment on a new day/run also occupies that day's/run's slot.
            for field, clause, value in (('max_per_run', 'run=?', run), ('max_per_day', 'day=?', day())):
                counted = self.db.execute('SELECT 1 FROM attempts WHERE identity=? AND ' + clause, (row['identity'], value)).fetchone()
                if not counted:
                    used = self.db.execute('SELECT COUNT(DISTINCT identity) FROM attempts WHERE ' + clause, (value,)).fetchone()[0]
                    need(used < self.prefs['execution'][field], '已达到' + field + '，不继续')
            binding = json.loads(row['binding'])
            context = {'id': key, 'company': body['company'], 'role': body['role'], 'city': body['city'],
                       'url': body['source_url'], 'jd_hash': row['jd_hash'], 'action': action,
                       'greeting': json.loads(row['assessment'])['greeting'], 'pdf': binding['pdf'],
                       'pdf_sha256': file_sha(binding['pdf'])}
            cur = self.db.execute('INSERT INTO attempts(run,job,identity,action,day,state,context,created) VALUES(?,?,?,?,?,?,?,?)',
                                  (run, key, row['identity'], action, day(), 'pending', dumps(context), now()))
            self.db.commit()
            return {'attempt_id': cur.lastrowid, 'state': 'pending', 'context': context,
                    'instruction': '已落盘，核对当前页面目标后仅执行一次对应UI动作，再观察并finish。'}
        except Exception:
            self.db.rollback()
            raise

    def finish(self, attempt, result, evidence):
        row = self.db.execute('SELECT * FROM attempts WHERE id=?', (attempt,)).fetchone()
        need(row is not None and row['state'] in ('pending', 'unknown', 'blocked'), '无可核实的pending记录')
        need(result in ('confirmed', 'not_sent', 'unknown', 'blocked'), '结果枚举无效')
        nonempty(evidence, ('target_id', 'action', 'observed_url', 'observation', 'tool_reference'))
        need(evidence['target_id'] == row['job'] and evidence['action'] == row['action'], '证据不属于该岗位/动作')
        need(evidence.get('kind') in ('ui', 'response'), '证据kind须为ui或已校准response')
        if result == 'confirmed':
            need(evidence.get('success_visible') is True, '确认成功须有该动作的实际成功证据')
            if row['action'] == 'send_pdf':
                context = json.loads(row['context'])
                need(evidence.get('attachment_name') == Path(context['pdf']).name, '附件名与预记成品不符')
        else:
            need(evidence.get('success_visible') is not True, '非成功结果与成功可见证据矛盾，请核对实际结果')
        evidence['recorded_at'] = now()
        with self.db:
            self.db.execute('UPDATE attempts SET state=?,evidence=? WHERE id=?', (result, dumps(evidence), attempt))
            if result != 'confirmed':
                self.db.execute('UPDATE runs SET halted=1 WHERE id=?', (row['run'],))
        return {'attempt_id': attempt, 'state': result,
                'meaning': ('已发起沟通' if row['action'] == 'start_chat' else '已发送附件') if result == 'confirmed' else '未确认成功',
                'stop': result in ('unknown', 'blocked', 'not_sent')}

    def doctor(self):
        """本地自检：不检测任何特定简历生产线文件；角色配置状态如实报告。"""
        try:
            rc.load_roles(self.root)
            roles_state = 'configured'
        except rc.ConfigError as exc:
            roles_state = str(exc)
        index = self.prefs.get('evidence_index')
        return {'python': sys.executable, 'root': str(self.root.resolve()),
                'mode': self.prefs['execution'].get('mode'),
                'setup_confirmed': self.prefs['search'].get('setup_confirmed', False),
                'evidence_exists': bool(isinstance(index, str) and index.strip() and Path(index).is_file()),
                'resume_root_exists': Path(self.prefs['resume_root']).is_dir(),
                'data_roles': roles_state,
                'windows_mail_supported': os.name == 'nt',
                'policy_blockers': self.policy_errors(),
                'browser_login': '未检测；须用当前浏览器工具只读核实',
                'network_actions': 0}

    def set_mode(self, value):
        """原子切换执行模式。模式不替代对具体计划的用户授权。"""
        need(value in ('discovery_only', 'official_and_email'), '模式无效')
        self.prefs['execution']['mode'] = value
        path = self.root / 'preferences.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.prefs, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(path)
        return {'mode': value, 'note': '模式不替代对具体计划的用户授权', 'external_actions': 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    subs = p.add_subparsers(dest='command', required=True)
    for cmd in ('init', 'doctor', 'plan', 'open-run'):
        subs.add_parser(cmd)
    s = subs.add_parser('import'); s.add_argument('--file', required=True)
    s = subs.add_parser('list'); s.add_argument('--id')
    s = subs.add_parser('assess'); s.add_argument('--id', required=True); s.add_argument('--file', required=True)
    s = subs.add_parser('bind'); s.add_argument('--id', required=True); s.add_argument('--manifest', required=True)
    s = subs.add_parser('mode'); s.add_argument('--value', choices=('discovery_only', 'official_and_email'), required=True)
    s = subs.add_parser('reserve')
    for field in ('id', 'run', 'action'):
        s.add_argument('--' + field, required=True)
    s = subs.add_parser('finish'); s.add_argument('--attempt', type=int, required=True)
    s.add_argument('--result', choices=('confirmed', 'not_sent', 'unknown', 'blocked'), required=True)
    s.add_argument('--file', required=True)
    a = p.parse_args()
    w = None
    try:
        if a.command == 'init':
            output = initialize(a.root)
        else:
            need((a.root / 'preferences.json').is_file() and (a.root / 'workflow.sqlite3').is_file(), '请先init；不会自动创建或覆盖用户配置')
            w = Workflow(a.root)
            if a.command == 'import': output = w.ingest(read(a.file))
            elif a.command == 'assess': output = w.assess(a.id, read(a.file))
            elif a.command == 'bind': output = w.bind(a.id, a.manifest)
            elif a.command == 'mode': output = w.set_mode(a.value)
            elif a.command == 'reserve': output = w.reserve(a.id, a.run, a.action)
            elif a.command == 'finish': output = w.finish(a.attempt, a.result, read(a.file))
            elif a.command == 'list': output = w.list(a.id)
            else: output = getattr(w, a.command.replace('-', '_'))()
        print(json.dumps(output, ensure_ascii=False, indent=2))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, ImportError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if w: w.db.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
