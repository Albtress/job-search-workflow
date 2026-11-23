"""候选岗位台账（发现工作区）：三张扩展表 + 重设计去重 + 纯Python清扫。

设计：
- 只新增 job_candidates / job_evaluations / job_outcomes 三张表，逻辑键关联既有 jobs，
  不修改任何旧表；回滚 = drop 新表。
- 去重身份：来源+招聘编号 优先；无编号回退 公司+岗位+城市+招聘批次。URL 仅辅助，不参与身份。
- 键归一：NFKC（全角半角统一）+去空白+casefold；城市键去掉末尾"市"。中文展示字段原样保留。
- 同键合并：按更新时间从旧到新逐字段叠加（新值非空覆盖），短placeholder正文不覆盖完整正文；
  区分"信息新旧"与"字段完整度"，不单凭长度选整条。
- 内容指纹含 城市/批次/岗位类型 等影响资格判断的字段；评估表另存筛选规则版本 policy_hash。
- 并发：写操作 BEGIN IMMEDIATE 串行化；失败计数用 SQL 原子递增，杜绝读-改-写丢失更新；
  查询走只读连接；WAL 只在写连接设置。
- 状态机：成功 re-ingest 清零抓取计数；expired 延期、unreachable 恢复可达可复活；
  promoted/dismissed 等人工状态不被自动重置。
- 迁移：显式事务内逐条建表（不用 executescript），结构校验+旧版补列，失败整体回滚；
  旧表以 行数+内容哈希+结构哈希 指纹比对；角色护栏在公共连接入口（runtime_config，
  normcase+realpath+samefile，defeats 大小写/规范化/软硬链接别名）。

质量规则与运行边界：
- 来源更新日期与观测时间分离：有明确 update_date 的记录永远优先于无日期兜底记录；
- 查询全程只读：CandidateStore(read_only=True) 与 CLI list/stats 从初始化起不开写连接；
- 质量状态独立重算：content_kind 变化、短正文冲突 → needs_manual_check，
  冲突观测原文存 conflict_raw、原因存 quality_flag，不静默丢弃；干净新观测可解除标记；
- 结构校验含主键/类型/重复键：无法安全补列修复的结构拒绝迁移并整体回滚；
- wal_checkpoint 结果如实报告（busy/completed）；新增 backup_database()（backup API 热备份）；
- 初始化补校验 job_evaluations.policy_hash 列。

质量规则与运行边界：
- 质量判定批内/跨调用一致：select 批内合并收集被丢弃的短正文与类型冲突观测
  传递给 ingest，新插入与更新共用 quality_judge；核查标记绑定触发观测日期
  （quality_date 列），解除须有合法来源日期且严格更新的完整正文证据（类型标记
  还须显式声明 content_kind）；较旧/同日重放与无日期观测不得抹去较新核查证据；
- 来源日期严格校验：_recency/_valid_date 只接受合法 YYYY-MM-DD（fullmatch，
  不做前缀截取）；'未知'/'招满即止'/2026-02-30 等走无合法日期分支，原文仍保留。

质量规则与运行边界：
- 核查日期保护：已有未解决标记时，新触发冲突必须具有严格更新的日期依据
  才替换标记/证据/quality_date；较旧、同日或无可靠依据的触发保留原标记、原证据
  与原核查日期——旧冲突不得把核查日期改早，进而被介于两者之间的旧正文间接解除；
- 同日顺序无关：select 传递批内全部原始观测与 jd_text/content_kind 来源观测
  （_MergeMeta），quality_judge 直接考察原始集合判定短正文冲突（短观测依据不早于
  保留正文来源即冲突，同日保守转人工），不再依赖"哪些观测恰好在覆盖时被丢弃"。
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_config as rc  # noqa: E402

EXT_TABLES = ('job_candidates', 'job_evaluations', 'job_outcomes')
LEGACY_TABLES = ('jobs', 'runs', 'attempts', 'delivery_plans', 'delivery_attempts')
UNREACHABLE_MAX_ATTEMPTS = 3
UNREACHABLE_MIN_SPAN = timedelta(hours=48)
SHORT_JD_CHARS = 80          # 正文低于该长度视为信息不足，转人工核查
OPEN_STATUSES = ('new', 'needs_manual_check')

# 入口文本字段：None/数字统一清洗为字符串，避免 NOT NULL 约束炸掉整批事务
TEXT_FIELDS = ('company', 'title', 'city', 'batch', 'url', 'apply_link', 'degree',
               'salary_raw', 'deadline', 'job_type', 'jd_text', 'update_date', 'content_kind')
ENTRY_FIELDS = TEXT_FIELDS + ('source', 'source_id')

EXT_SCHEMA = '''
CREATE TABLE IF NOT EXISTS job_candidates (
 candidate_key TEXT PRIMARY KEY,
 source TEXT NOT NULL,
 source_id TEXT,
 dedup_kind TEXT NOT NULL,
 company TEXT NOT NULL, title TEXT NOT NULL, city TEXT NOT NULL,
 batch TEXT NOT NULL DEFAULT '',
 url TEXT NOT NULL DEFAULT '',
 apply_link TEXT NOT NULL DEFAULT '',
 degree TEXT NOT NULL DEFAULT '', salary_raw TEXT NOT NULL DEFAULT '',
 deadline TEXT NOT NULL DEFAULT '', job_type TEXT NOT NULL DEFAULT '',
 jd_text TEXT NOT NULL DEFAULT '',
 update_date TEXT NOT NULL DEFAULT '',
 content_hash TEXT NOT NULL,
 fields_sig TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'new',
 job_key TEXT,
 fetch_attempts INTEGER NOT NULL DEFAULT 0,
 first_unreachable TEXT, last_fetch_error TEXT NOT NULL DEFAULT '',
 possible_duplicate_of TEXT,
 quality_flag TEXT NOT NULL DEFAULT '',
 quality_date TEXT NOT NULL DEFAULT '',
 conflict_raw TEXT,
 raw TEXT NOT NULL,
 first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS candidate_status ON job_candidates(status);
CREATE INDEX IF NOT EXISTS candidate_fields ON job_candidates(source, company, title, city, batch);
CREATE INDEX IF NOT EXISTS candidate_fields_sig ON job_candidates(fields_sig);
CREATE INDEX IF NOT EXISTS candidate_job_key ON job_candidates(job_key);
CREATE TABLE IF NOT EXISTS job_evaluations (
 id INTEGER PRIMARY KEY,
 candidate_key TEXT NOT NULL,
 job_key TEXT,
 kind TEXT NOT NULL,
 content_hash TEXT NOT NULL,
 profile_hash TEXT NOT NULL,
 policy_hash TEXT NOT NULL DEFAULT '',
 source_index_sha256 TEXT NOT NULL DEFAULT '',
 scores TEXT NOT NULL,
 gates TEXT NOT NULL,
 rationale TEXT NOT NULL DEFAULT '',
 assessed_at TEXT NOT NULL,
 cache_until TEXT NOT NULL,
 invalidated INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS evaluation_candidate ON job_evaluations(candidate_key, kind);
CREATE TABLE IF NOT EXISTS job_outcomes (
 id INTEGER PRIMARY KEY,
 job_key TEXT,
 candidate_key TEXT,
 event_type TEXT NOT NULL,
 origin TEXT NOT NULL DEFAULT 'manual',
 evidence TEXT NOT NULL,
 suggestion TEXT NOT NULL DEFAULT '',
 confirmed_by TEXT,
 confirmed_at TEXT,
 created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS outcome_job ON job_outcomes(job_key);
'''

# 结构校验与旧版补列依据（ALTER 声明带安全默认值，旧行补列后不为NULL）
EXPECTED_COLUMNS = {
    'job_candidates': {
        'candidate_key': 'TEXT', 'source': "TEXT NOT NULL DEFAULT ''", 'source_id': 'TEXT',
        'dedup_kind': "TEXT NOT NULL DEFAULT 'fields'",
        'company': "TEXT NOT NULL DEFAULT ''", 'title': "TEXT NOT NULL DEFAULT ''",
        'city': "TEXT NOT NULL DEFAULT ''", 'batch': "TEXT NOT NULL DEFAULT ''",
        'url': "TEXT NOT NULL DEFAULT ''", 'apply_link': "TEXT NOT NULL DEFAULT ''",
        'degree': "TEXT NOT NULL DEFAULT ''", 'salary_raw': "TEXT NOT NULL DEFAULT ''",
        'deadline': "TEXT NOT NULL DEFAULT ''", 'job_type': "TEXT NOT NULL DEFAULT ''",
        'jd_text': "TEXT NOT NULL DEFAULT ''",
        'update_date': "TEXT NOT NULL DEFAULT ''", 'content_hash': "TEXT NOT NULL DEFAULT ''",
        'fields_sig': "TEXT NOT NULL DEFAULT ''", 'status': "TEXT NOT NULL DEFAULT 'new'",
        'job_key': 'TEXT',
        'fetch_attempts': 'INTEGER NOT NULL DEFAULT 0', 'first_unreachable': 'TEXT',
        'last_fetch_error': "TEXT NOT NULL DEFAULT ''",
        'possible_duplicate_of': 'TEXT', 'quality_flag': "TEXT NOT NULL DEFAULT ''",
        'quality_date': "TEXT NOT NULL DEFAULT ''",
        'conflict_raw': 'TEXT', 'raw': "TEXT NOT NULL DEFAULT ''",
        'first_seen': "TEXT NOT NULL DEFAULT ''", 'last_seen': "TEXT NOT NULL DEFAULT ''"},
    'job_evaluations': {
        'id': 'INTEGER', 'candidate_key': "TEXT NOT NULL DEFAULT ''", 'job_key': 'TEXT',
        'kind': "TEXT NOT NULL DEFAULT ''",
        'content_hash': "TEXT NOT NULL DEFAULT ''", 'profile_hash': "TEXT NOT NULL DEFAULT ''",
        'policy_hash': "TEXT NOT NULL DEFAULT ''", 'source_index_sha256': "TEXT NOT NULL DEFAULT ''",
        'scores': "TEXT NOT NULL DEFAULT ''", 'gates': "TEXT NOT NULL DEFAULT ''",
        'rationale': "TEXT NOT NULL DEFAULT ''",
        'assessed_at': "TEXT NOT NULL DEFAULT ''", 'cache_until': "TEXT NOT NULL DEFAULT ''",
        'invalidated': 'INTEGER NOT NULL DEFAULT 0'},
    'job_outcomes': {
        'id': 'INTEGER', 'job_key': 'TEXT', 'candidate_key': 'TEXT',
        'event_type': "TEXT NOT NULL DEFAULT ''",
        'origin': "TEXT NOT NULL DEFAULT 'manual'", 'evidence': "TEXT NOT NULL DEFAULT ''",
        'suggestion': "TEXT NOT NULL DEFAULT ''",
        'confirmed_by': 'TEXT', 'confirmed_at': 'TEXT', 'created': "TEXT NOT NULL DEFAULT ''"},
}
TABLE_MARKERS = {'job_candidates': 'candidate_key', 'job_evaluations': 'candidate_key',
                 'job_outcomes': 'event_type'}


def _force_utf8_output():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _parse_ts(value):
    """ISO时间戳解析；naive 一律按本机时区补齐，避免 aware/naive 相减 TypeError。"""
    ts = datetime.fromisoformat(str(value))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return ts


def norm(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value))).casefold()


def norm_city(value):
    text = norm(value)
    return text[:-1] if text.endswith('市') and len(text) > 1 else text


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def need(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return '' if value is None else str(value)


def _clean_id(value):
    """编号清洗：None→''；数字0是有效编号'0'，不能用 `or ''` 判断。"""
    return '' if value is None else str(value).strip()


def clean_entry(entry):
    out = dict(entry)
    for field in TEXT_FIELDS:
        if field in out:
            out[field] = _text(out[field])
    out['source'] = _text(out.get('source'))
    out['source_id'] = _clean_id(out.get('source_id'))
    return out


def candidate_key(source, source_id, company, title, city, batch=''):
    """确定性去重键：来源+编号优先；无编号回退 公司+岗位+城市+批次。URL不参与。"""
    src = norm(source)
    need(src and re.fullmatch(r'[a-z0-9_\-]+', src), '来源名须为ASCII标识：' + str(source))
    for label, value in (('company', company), ('title', title), ('city', city)):
        need(str(value).strip(), '缺少非空字段：' + label)
    sid = _clean_id(source_id)
    if sid:
        return src + ':' + sid
    basis = '|'.join((norm(company), norm(title), norm_city(city), norm(batch)))
    return src + ':h' + sha(basis)[:12]


def fields_tuple(entry):
    return (norm(entry.get('company', '')), norm(entry.get('title', '')),
            norm_city(entry.get('city', '')), norm(entry.get('batch', '')))


def fields_sig(entry):
    return sha('|'.join(fields_tuple(entry)))


def content_hash(entry):
    """影响评估的内容指纹：JD/薪资/截止/学历/城市/批次/岗位类型变化都使旧评估失效。"""
    parts = [norm(entry.get(k, '')) for k in
             ('title', 'jd_text', 'salary_raw', 'deadline', 'degree', 'city', 'batch', 'job_type')]
    return sha('|'.join(parts))


def _source_date(entry):
    """来源更新日期严格校验——只接受合法 YYYY-MM-DD。

    空值、非标文本（'未知'/'招满即止'）、不存在的日期（2026-02-30）、
    带时间前缀等一律返回 ''，走"无合法日期"分支；原文仍保留在 update_date 字段。
    不接受截取前10字符的宽松解析。
    """
    text = str(entry.get('update_date') or '').strip()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return ''
    try:
        date.fromisoformat(text)
    except ValueError:
        return ''
    return text


def _recency(entry):
    return _source_date(entry)


class _MergeMeta:
    """合并过程关键来源观测记录。质量判定直接考察原始观测集合，
    不依赖"哪些观测恰好在逐字段覆盖时被丢弃"。
    kind_first/kind_supplier=批内首个/最终非空 content_kind 的来源；
    jd_supplier=最终保留 jd_text 的来源观测。"""

    def __init__(self):
        self.kind_first = None
        self.kind_supplier = None
        self.jd_supplier = None


def merge_entries(items, recency=None, meta=None):
    """按更新时间从旧到新逐字段叠加：新值非空覆盖旧值（空字段自动补全）。

    jd_text 例外：新值短于 SHORT_JD_CHARS 且旧值完整时，视为placeholder不覆盖。
    同键合并与 ingest 新旧合并共用此函数，区分"信息新旧"与"字段完整度"。
    传入 _MergeMeta 时记录 jd_text/content_kind 的来源观测，供质量判定按
    原始观测集合与新旧依据判断冲突（同日顺序无关、旧冲突不得改早核查日期）。
    """
    key = recency or _recency
    out = {}
    for item in sorted(items, key=key):
        for field, value in item.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if field == 'jd_text':
                current = str(out.get('jd_text', ''))
                if len(str(value).strip()) < SHORT_JD_CHARS and len(current.strip()) >= SHORT_JD_CHARS:
                    continue
                if meta is not None:
                    meta.jd_supplier = item
            if field == 'content_kind' and meta is not None:
                if meta.kind_first is None:
                    meta.kind_first = item
                meta.kind_supplier = item
            out[field] = value
    return out


def select(entries):
    """去重选择：同键按字段合并，跨源同(公司,岗位,城市,批次)仅提示不合并。

    返回 (selected, merged_count)。回归保障：同URL多岗位、同名岗不同城市均保留。
    """
    need(isinstance(entries, list), '输入必须是JSON数组')
    groups = {}
    for entry in entries:
        need(isinstance(entry, dict), '条目必须是对象')
        cleaned = clean_entry(entry)
        key = candidate_key(cleaned.get('source', ''), cleaned.get('source_id'),
                            cleaned.get('company', ''), cleaned.get('title', ''),
                            cleaned.get('city', ''), cleaned.get('batch', ''))
        groups.setdefault(key, []).append(cleaned)
    selected, merged = [], 0
    by_fields = {}
    for key, items in groups.items():
        merged += len(items) - 1
        meta = _MergeMeta()
        row = merge_entries(items, recency=lambda e: (1 if _recency(e) else 0, _recency(e)),
                            meta=meta)
        for field in ENTRY_FIELDS:
            row.setdefault(field, '')   # 清洗后的空值也保证字段齐全，输出结构稳定
        row['candidate_key'] = key
        row['dedup_kind'] = 'id' if _clean_id(row.get('source_id')) else 'fields'
        # 批内全部原始观测与关键来源观测随主条目传递给 ingest（私有键，
        # 不落库）。冲突判定考察原始集合，不依赖"哪些观测恰好在覆盖时被丢弃"，
        # 同日完整/短正文任意输入顺序结论一致。
        row['_observations'] = items
        row['_kind_first'] = meta.kind_first
        row['_kind_supplier'] = meta.kind_supplier
        row['_jd_supplier'] = meta.jd_supplier
        sig = fields_sig(row)
        if sig in by_fields and by_fields[sig] != key:
            row['possible_duplicate_of'] = by_fields[sig]   # 跨源疑似重复：仅提示
        else:
            by_fields.setdefault(sig, key)
        selected.append(row)
    return selected, merged


def initial_status(entry):
    if str(entry.get('content_kind', '')).lower() == 'image':
        return 'needs_manual_check'
    if len(str(entry.get('jd_text', '')).strip()) < SHORT_JD_CHARS:
        return 'needs_manual_check'
    return 'new'


def quality_judge(merged_row, incoming, batch_observations, kind_supplier, jd_supplier,
                  prior_kind, base_status, old_flag, old_quality_date, old_conflict_raw, today):
    """统一质量判定——新插入与更新、批内与跨调用共用同一规则。

    触发（转 needs_manual_check 并留痕触发观测）：
    ①短正文冲突：本次输入（批内合并后）短而保留正文完整；或批内**原始观测集合**中
       任一短观测的新旧依据不早于保留正文的来源观测（同日无法确定先后→按保守约定
       视为冲突；严格更旧的短观测属正常被新完整正文覆盖，不算冲突）。判定不依赖
       逐字段覆盖时"恰好被丢弃"的观测；
    ②内容类型变化：比较基准（更新=库内旧raw的kind；新插入=批内首个非空kind）
       与合并后kind不同。
    触发时的核查日期保护：已有未解决标记时，新触发必须具有**严格更新**的
    日期依据才替换标记/证据/quality_date；较旧、同日或无可靠新旧依据的触发一律
    保留原标记、原证据与原核查日期，旧冲突不得把核查日期改早。
    解除（仅开放状态且已有标记时）：要求本次输入是有效的新证据——有合法来源日期且
    严格晚于 quality_date、正文完整；类型标记还要求本次显式声明 content_kind。
    较旧/同日重放、无日期观测一律不得抹去较新核查证据；缺少可靠新旧依据时保留
    标记，等待明确新观测或人工处理。
    人工状态（promoted/dismissed）与未复活 expired 不自动改状态（已披露取舍）。
    返回 (status, quality_flag, conflict_raw, quality_date)。
    """
    kept_jd = str(merged_row.get('jd_text', '')).strip()
    merged_kind = str(merged_row.get('content_kind', '')).strip().lower()
    recency_key = lambda e: (1 if _recency(e) else 0, _recency(e) or today)
    short_obs = []
    if 0 < len(str(incoming.get('jd_text', '')).strip()) < SHORT_JD_CHARS <= len(kept_jd):
        short_obs.append(incoming)   # 跨调用：本次输入短而库内保留正文完整
    if jd_supplier is not None:
        for obs in batch_observations or []:
            # 考察原始观测集合；同日（依据相等）保守视为冲突
            if (0 < len(str(obs.get('jd_text', '')).strip()) < SHORT_JD_CHARS <= len(kept_jd)
                    and recency_key(obs) >= recency_key(jd_supplier)):
                short_obs.append(obs)
    kind_changed = prior_kind != merged_kind
    trigger, flag = None, ''
    if kind_changed:
        trigger, flag = (kind_supplier or incoming), 'content_kind_changed'
    if short_obs:
        newest_short = max(short_obs, key=recency_key)
        if trigger is None or recency_key(newest_short) > recency_key(trigger):
            trigger, flag = newest_short, 'short_jd_conflict'
    if trigger is not None:
        if base_status in OPEN_STATUSES:
            if old_flag:
                # 已有未解决标记时，较旧/同日/无可靠依据的新触发不得
                # 降低核查日期依据或覆盖较新证据
                old_key = (1, old_quality_date) if old_quality_date else (0, '')
                if recency_key(trigger) <= old_key:
                    return (base_status, old_flag, old_conflict_raw, old_quality_date)
            evidence = {k: trigger.get(k, '') for k in ENTRY_FIELDS}
            return ('needs_manual_check', flag,
                    json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                    _recency(trigger) or today)
        return (base_status, '', None, '')
    if base_status in OPEN_STATUSES and old_flag:
        incoming_date = _recency(incoming)
        complete = len(str(incoming.get('jd_text', '')).strip()) >= SHORT_JD_CHARS
        kind_asserted = bool(str(incoming.get('content_kind', '')).strip())
        newer = bool(incoming_date) and (not old_quality_date or incoming_date > old_quality_date)
        kind_ok = old_flag != 'content_kind_changed' or kind_asserted
        if complete and newer and kind_ok:
            return (initial_status(merged_row), '', None, '')
        return (base_status, old_flag, old_conflict_raw, old_quality_date)
    if base_status in OPEN_STATUSES:
        return (initial_status(merged_row), '', None, '')
    return (base_status, '', None, '')


def _valid_date(text):
    """严格 YYYY-MM-DD；与 _source_date 同一约定，不做前缀截取。"""
    text = str(text).strip()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# 截止日共用解析（硬筛/清扫/晋升/发送前检查同一语义，不各自截取）。
DEADLINE_FORMATS = ('%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%Y年%m月%d日')


def parse_deadline(text):
    """返回 date=可解析；None=空（无截止日）；'unparsed'=有文本但无法解析（转人工）。"""
    text = str(text or '').strip()
    if not text:
        return None
    for fmt in DEADLINE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return 'unparsed'


def _guard_target(db_path, allow_live, root=None):
    """角色护栏（P1-2）：所有连接入口共用，判定集中在 runtime_config。

    发现/候选管线只允许 discovery_root 内的数据库；正式根内目标须显式
    allow_live（用户确认后的正式入口）。data_roles 缺失/冲突时在打开任何
    连接之前 fail-closed。路径比较 defeats 大小写/规范化/软硬链接别名。
    """
    roles = rc.load_roles(root)
    path = Path(db_path)
    if rc.is_live_target(path, roles):
        need(allow_live, '拒绝直接操作正式库；发现/候选管线只允许discovery工作区'
                         '（确需操作正式库须显式allow_live并经用户确认）')
        return path
    return rc.guard_discovery_target(path, roles)


def connect(db_path, allow_live=False, read_only=False, root=None):
    db_path = Path(db_path).resolve()
    _guard_target(db_path, allow_live, root)   # 角色护栏先于存在性检查：误导目标一律按角色错误拒绝
    need(db_path.is_file(), '数据库不存在：' + str(db_path))
    if read_only:
        db = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=5)
    else:
        db = sqlite3.connect(db_path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if not read_only:
            db.execute('PRAGMA journal_mode=WAL')   # WAL为持久属性；只读连接不设置，避免加锁副本报错
        db.execute('PRAGMA busy_timeout=5000')
        db.execute('PRAGMA foreign_keys=ON')
    except Exception:
        db.close()
        raise
    return db


def legacy_fingerprint(db):
    """旧表指纹：行数+全量内容哈希+结构哈希。行数相同但内容被改也能发现。"""
    out = {}
    for table in LEGACY_TABLES:
        schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not schema:
            continue
        digest, count = hashlib.sha256(), 0
        for row in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid'):
            digest.update(json.dumps(list(row), ensure_ascii=False, default=str).encode('utf-8'))
            count += 1
        out[table] = {'rows': count, 'content_sha256': digest.hexdigest(),
                      'schema_sha256': sha(schema[0] or '')}
    return out


def _ensure_structure(db):
    """事务内结构校验：外来不兼容表→报错整体回滚；本台账旧版缺列→ALTER补齐。

    不只核对列名——候选表主键必须为 TEXT candidate_key，评估/结果表主键必须为
    INTEGER id；主键缺失/类型错误/重复键数据无法用补列安全修复，一律拒绝迁移。
    """
    for table, columns in EXPECTED_COLUMNS.items():
        info = db.execute('PRAGMA table_info(' + table + ')').fetchall()
        if not info:
            raise ValueError('扩展表创建失败：' + table)
        by_name = {row[1]: row for row in info}
        need(TABLE_MARKERS[table] in by_name, '表结构与本台账不兼容（非本系统所建）：' + table)
        pk = [name for name, row in by_name.items() if row[5]]
        if table == 'job_candidates':
            need(pk == ['candidate_key'] and by_name['candidate_key'][2].upper() == 'TEXT',
                 '候选表主键必须为TEXT candidate_key，结构不兼容拒绝迁移：' + table)
            dup = db.execute('SELECT candidate_key FROM job_candidates GROUP BY candidate_key '
                             'HAVING COUNT(*)>1 LIMIT 1').fetchone()
            need(dup is None, '候选表存在重复键数据，拒绝迁移：' + table)
        else:
            need(pk == ['id'] and by_name['id'][2].upper() == 'INTEGER',
                 '表主键必须为INTEGER id，结构不兼容拒绝迁移：' + table)
        for column, declaration in columns.items():
            if column not in by_name:
                db.execute('ALTER TABLE ' + table + ' ADD COLUMN ' + column + ' ' + declaration)


def migrate(db_path, rollback=False, allow_live=False, root=None):
    db_path = Path(db_path).resolve()
    _guard_target(db_path, allow_live, root)
    db = connect(db_path, allow_live=allow_live, root=root)
    try:
        before = legacy_fingerprint(db)
        # 显式事务内逐条执行DDL（executescript会隐式提交，破坏原子性）；失败整体回滚
        db.execute('BEGIN IMMEDIATE')
        try:
            if rollback:
                for table in EXT_TABLES:
                    db.execute('DROP TABLE IF EXISTS ' + table)
            else:
                statements = [s.strip() for s in EXT_SCHEMA.split(';') if s.strip()]
                # 先建表→结构校验/旧版补列→再建索引（旧版缺列时索引依赖补列后的结构）
                for statement in (s for s in statements if s.upper().startswith('CREATE TABLE')):
                    db.execute(statement)
                _ensure_structure(db)
                for statement in (s for s in statements if s.upper().startswith('CREATE INDEX')):
                    db.execute(statement)
            db.execute('COMMIT')
        except Exception:
            db.execute('ROLLBACK')
            raise
        after = legacy_fingerprint(db)
        need(before == after, '旧表结构或内容发生变化，迁移异常')
        # checkpoint 结果如实报告。busy=1 表示有活动读快照，WAL 未清空，
        # 此时主库文件不自足——冷备份须用 backup_database()（backup API）或关闭全部连接后重试。
        cp = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        checkpoint = {'busy': cp[0], 'wal_frames': cp[1], 'checkpointed_frames': cp[2],
                      'completed': cp[0] == 0}
        present = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?)", EXT_TABLES)]
        return {'db': str(db_path), 'action': 'rollback' if rollback else 'migrate',
                'legacy_fingerprint_unchanged': before == after,
                'legacy_rows': {t: v['rows'] for t, v in after.items()},
                'ext_tables_present': sorted(present),
                'wal_checkpoint': checkpoint,
                'journal_mode': db.execute('PRAGMA journal_mode').fetchone()[0]}
    finally:
        db.close()


def backup_database(src_path, dst_path, allow_live=False, root=None):
    """在线热备份（SQLite backup API）：即使 WAL 未清空也能得到完整一致副本。

    只复制主 .sqlite3 文件的冷备份在有活动连接/WAL 未回写时可能缺数据，禁止依赖。
    源库走同一角色护栏；未经 allow_live 时备份目标不得落入正式根。
    """
    src_path, dst_path = Path(src_path).resolve(), Path(dst_path).resolve()
    _guard_target(src_path, allow_live, root)
    if not allow_live:
        need(not rc.is_live_target(dst_path, rc.load_roles(root)),
             '备份目标不得位于正式根：' + str(dst_path))
    need(not dst_path.exists(), '备份目标已存在，拒绝覆盖：' + str(dst_path))
    need(not rc.same_path(src_path, dst_path), '备份目标与源库不得为同一文件')
    src = connect(src_path, allow_live=allow_live, read_only=True, root=root)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return {'src': str(src_path), 'dst': str(dst_path), 'method': 'sqlite3_backup_api'}


class CandidateStore:
    def __init__(self, db_path, allow_live=False, read_only=False, root=None):
        self.db_path = Path(db_path).resolve()
        self.allow_live = allow_live
        self.read_only = read_only
        self.root = root
        # 只读构造从初始化起就不打开写连接、不改 journal_mode
        self.db = connect(self.db_path, allow_live=allow_live, read_only=read_only, root=root)
        try:
            for table in EXT_TABLES:
                info = self.db.execute('PRAGMA table_info(' + table + ')').fetchall()
                names = {row[1] for row in info}
                need(info and TABLE_MARKERS[table] in names, '扩展表缺失或不兼容，请先运行 migrate.py：' + table)
            candidate_cols = {r[1] for r in self.db.execute('PRAGMA table_info(job_candidates)')}
            need({'update_date', 'fields_sig', 'quality_flag', 'quality_date'} <= candidate_cols,
                 '候选表为旧版结构，请先运行 migrate.py 补列')
            evaluation_cols = {r[1] for r in self.db.execute('PRAGMA table_info(job_evaluations)')}
            need('policy_hash' in evaluation_cols, '评估表缺 policy_hash 列，请先运行 migrate.py 补列')
        except Exception:
            # 校验失败必须关闭已打开的连接，否则 Windows 下文件句柄泄漏导致库被占用
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def _ro(self):
        return connect(self.db_path, allow_live=self.allow_live, read_only=True, root=self.root)

    def _query_db(self):
        return self.db if self.read_only else self._ro()

    def _close_query(self, db):
        if not self.read_only:
            db.close()

    def _db_hint(self, key, sig):
        row = self.db.execute(
            'SELECT candidate_key FROM job_candidates WHERE fields_sig=? AND candidate_key!=? LIMIT 1',
            (sig, key)).fetchone()
        return row[0] if row else None

    def ingest(self, entries):
        selected, merged = select(entries)
        inserted = updated = 0
        stamp = now()
        today = datetime.now().date().isoformat()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')   # 整批写事务串行化，防并发读-改-写竞争
            for row in selected:
                key = row['candidate_key']
                old = self.db.execute('SELECT * FROM job_candidates WHERE candidate_key=?', (key,)).fetchone()
                incoming = {k: row.get(k, '') for k in ENTRY_FIELDS}
                # 质量判定考察批内全部原始观测，而非仅"被丢弃"的观测
                batch_observations = row.get('_observations', [incoming])
                if old is None:
                    merged_row = dict(incoming)
                    base_status = initial_status(merged_row)
                    # 新插入：类型比较基准=批内首个非空kind（保证批内与跨调用一致）
                    first = row.get('_kind_first') or {}
                    prior_kind = str(first.get('content_kind', '')).strip().lower()
                    jd_supplier = row.get('_jd_supplier')
                    old_flag, old_qdate, old_conflict = '', '', None
                else:
                    old_entry = {k: old[k] for k in ENTRY_FIELDS if k in old.keys()}
                    # content_kind 无独立列（存于raw）：从旧raw回填，防止合并时丢失
                    old_raw = json.loads(old['raw'])
                    old_entry['content_kind'] = str(old_raw.get('content_kind', ''))
                    # 来源更新日期与观测时间分离——有明确 update_date 的记录永远优先于
                    # 无日期兜底记录；仅双方均无日期时才按观测时间（旧行last_seen/新条目当天）排序。
                    db_meta = _MergeMeta()
                    merged_all = merge_entries(
                        [old_entry, incoming],
                        recency=lambda e: (1 if _recency(e) else 0,
                                           _recency(e) or (str(old['last_seen'])[:10] if e is old_entry else today)),
                        meta=db_meta)
                    merged_row = {k: merged_all.get(k, '') for k in ENTRY_FIELDS}
                    base_status = old['status']
                    if base_status == 'unreachable':
                        base_status = initial_status(merged_row)   # 成功抓回=恢复可达，复活
                    elif base_status == 'expired':
                        deadline = parse_deadline(merged_row.get('deadline', ''))
                        if isinstance(deadline, date) and deadline.isoformat() >= today:
                            base_status = initial_status(merged_row)   # 企业延期，复活
                    prior_kind = str(json.loads(old['raw']).get('content_kind', '')).strip().lower()
                    # 保留正文的实际来源（库内旧观测或本次批内合并结果），供短冲突新旧比较
                    jd_supplier = db_meta.jd_supplier
                    old_flag, old_qdate, old_conflict = old['quality_flag'], old['quality_date'], old['conflict_raw']
                # 统一质量判定（原始观测集合参与；标记绑定触发
                # 观测日期；较旧冲突不得改早核查日期；较旧/同日重放与无日期观测
                # 不得解除较新核查标记）
                status, quality_flag, conflict_raw, quality_date = quality_judge(
                    merged_row, incoming, batch_observations, row.get('_kind_supplier'), jd_supplier,
                    prior_kind, base_status, old_flag, old_qdate, old_conflict, today)
                # 成功入库即证明可达：清零抓取失败计数（防偶发失败累积误判）
                attempts, first, last_error = 0, None, ''
                chash = content_hash(merged_row)
                sig = fields_sig(merged_row)
                hint = row.get('possible_duplicate_of') or self._db_hint(key, sig)
                raw = json.dumps(merged_row, ensure_ascii=False, sort_keys=True)
                if old is None:
                    self.db.execute(
                        'INSERT INTO job_candidates(candidate_key,source,source_id,dedup_kind,company,title,city,batch,'
                        'url,apply_link,degree,salary_raw,deadline,job_type,jd_text,update_date,content_hash,fields_sig,'
                        'status,possible_duplicate_of,quality_flag,quality_date,conflict_raw,raw,first_seen,last_seen) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (key, norm(merged_row.get('source', '')), _clean_id(merged_row.get('source_id')) or None,
                         row['dedup_kind'], merged_row.get('company', ''), merged_row.get('title', ''),
                         merged_row.get('city', ''), merged_row.get('batch', ''), merged_row.get('url', ''),
                         merged_row.get('apply_link', ''), merged_row.get('degree', ''), merged_row.get('salary_raw', ''),
                         merged_row.get('deadline', ''), merged_row.get('job_type', ''), merged_row.get('jd_text', ''),
                         merged_row.get('update_date', ''), chash, sig, status, hint, quality_flag, quality_date,
                         conflict_raw, raw, stamp, stamp))
                    inserted += 1
                else:
                    self.db.execute(
                        'UPDATE job_candidates SET company=?,title=?,city=?,batch=?,url=?,apply_link=?,degree=?,'
                        'salary_raw=?,deadline=?,job_type=?,jd_text=?,update_date=?,content_hash=?,fields_sig=?,status=?,'
                        'possible_duplicate_of=?,quality_flag=?,quality_date=?,conflict_raw=?,raw=?,last_seen=?,fetch_attempts=?,'
                        'first_unreachable=?,last_fetch_error=? WHERE candidate_key=?',
                        (merged_row.get('company', ''), merged_row.get('title', ''), merged_row.get('city', ''),
                         merged_row.get('batch', ''), merged_row.get('url', ''), merged_row.get('apply_link', ''),
                         merged_row.get('degree', ''), merged_row.get('salary_raw', ''), merged_row.get('deadline', ''),
                         merged_row.get('job_type', ''), merged_row.get('jd_text', ''), merged_row.get('update_date', ''),
                         chash, sig, status, hint, quality_flag, quality_date, conflict_raw, raw, stamp, attempts, first,
                         last_error, key))
                    updated += 1
        return {'selected': len(selected), 'merged_duplicates': merged,
                'inserted': inserted, 'updated': updated}

    def list(self, status=None):
        db = self._query_db()   # 查询走只读连接
        try:
            if status:
                rows = db.execute('SELECT * FROM job_candidates WHERE status=? ORDER BY last_seen DESC', (status,))
            else:
                rows = db.execute('SELECT * FROM job_candidates ORDER BY last_seen DESC')
            return [dict(r) for r in rows]
        finally:
            self._close_query(db)

    def sweep(self, today=None):
        """截止日清扫：过期只改 new/needs_manual_check，不动已推进状态。纯本地。"""
        today = today or datetime.now().date().isoformat()
        changed = []
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            for row in self.db.execute(
                    "SELECT candidate_key,deadline FROM job_candidates WHERE status IN ('new','needs_manual_check')"):
                deadline = parse_deadline(row['deadline'])   # 与硬筛/晋升/发送闸门同一解析
                if isinstance(deadline, date) and deadline.isoformat() < today:
                    self.db.execute("UPDATE job_candidates SET status='expired' WHERE candidate_key=?",
                                    (row['candidate_key'],))
                    changed.append(row['candidate_key'])
        return {'expired': changed, 'today': today}

    def record_fetch_failure(self, key, error, at=None):
        """不可达判定：累计≥3次且首末跨度≥48小时才标 unreachable。

        计数用 SQL 原子递增（fetch_attempts=fetch_attempts+1），整个读-判-写在
        BEGIN IMMEDIATE 写事务内完成，杜绝双连接并发丢失更新。
        """
        at = at or now()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            cur = self.db.execute(
                'UPDATE job_candidates SET fetch_attempts=fetch_attempts+1,'
                'first_unreachable=COALESCE(first_unreachable,?),last_fetch_error=? WHERE candidate_key=?',
                (at, str(error)[:500], key))
            need(cur.rowcount == 1, '候选不存在：' + key)
            row = self.db.execute('SELECT * FROM job_candidates WHERE candidate_key=?', (key,)).fetchone()
            span = _parse_ts(at) - _parse_ts(row['first_unreachable'])
            if row['fetch_attempts'] >= UNREACHABLE_MAX_ATTEMPTS and span >= UNREACHABLE_MIN_SPAN \
                    and row['status'] in OPEN_STATUSES:
                self.db.execute("UPDATE job_candidates SET status='unreachable' WHERE candidate_key=?", (key,))
                return {'key': key, 'attempts': row['fetch_attempts'], 'status': 'unreachable'}
            return {'key': key, 'attempts': row['fetch_attempts'], 'status': row['status']}

    def stats(self):
        db = self._query_db()
        try:
            return dict(db.execute('SELECT status,COUNT(*) FROM job_candidates GROUP BY status').fetchall())
        finally:
            self._close_query(db)


def main():
    _force_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--root', type=Path, default=None,
                        help='数据根（读取preferences.json的data_roles；缺省取runtime_config.DEFAULT_ROOT）')
    parser.add_argument('--allow-live', action='store_true', help='操作正式库（仅用户确认切换后）')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('ingest'); p.add_argument('--file', type=Path, required=True)
    p = sub.add_parser('list'); p.add_argument('--status')
    sub.add_parser('sweep')
    sub.add_parser('stats')
    args = parser.parse_args()
    store = None
    try:
        store = CandidateStore(args.db, allow_live=args.allow_live,
                               read_only=args.command in ('list', 'stats'), root=args.root)
        if args.command == 'ingest':
            out = store.ingest(json.loads(args.file.read_text(encoding='utf-8')))
        elif args.command == 'list':
            out = store.list(args.status)
        elif args.command == 'sweep':
            out = store.sweep()
        else:
            out = store.stats()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == '__main__':
    raise SystemExit(main())