# -*- coding: utf-8 -*-
"""投递结果记录与校准建议。输入为本地 JSON。

- outcome事件写入既有 job_outcomes 表，不建平行CSV；归档复用outbox计划+JD快照。
- 回信分类双重核对：发件域名记录＋正文/标题中公司名与岗位名匹配，防noreply通用拒信
  张冠李戴；公司+独立岗位名双命中→建议，单命中或零命中→ambiguous仅提示人工。
  否定优先（"不予录用"/"未通过…面试"→rejected），肯定词被拒绝短语
  包含或紧随拒绝词视为被否定；多类别冲突→unknown转人工。岗位名==公司名或过短
  （<4字）不作独立证据。no_response等待期以最早submitted_at起算，缺失时回退
  confirmed_at并标注basis。
- **只产建议，状态变更经确认**：mail_suggestion事件无confirmed_by；confirm才写
  confirmed_by/confirmed_at。分类关键词命中≠事实，确认人负责核对原始邮件。
- 校准分级：N≥3已决→仅定性复盘提示；N≥10才生成定量调整**建议**（明确rejected与
  超30天no_response区分计数）；任何规则变更留版本与依据，**经用户确认才生效**——
  校准输出建议，现有配置由用户管理。
- 跟进分支：10天无音讯才起草、只起草不发送、最多2次、不超出已投材料的新断言
  （草稿为固定模板+岗位称呼，不含任何新事实）。

mail 输入（调用方提供本地 JSON）：
  {uid, from, subject, body, date}
submitted形状（来自delivery_attempts+jobs，调用方组装）：
  {job_key, company, title, submitted_at, attempt_id}
"""
import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import candidate_store as cs
import runtime_config as rc

DECIDED = ('rejected', 'interview', 'offer', 'withdrawn')
CONFIRMABLE = DECIDED + ('no_response',)
FOLLOWUP_MIN_DAYS = 10
FOLLOWUP_MAX = 2
QUALITATIVE_MIN = 3
QUANTITATIVE_MIN = 10
NO_RESPONSE_STALE_DAYS = 30

CATEGORY_KEYWORDS = (
    ('offer', ('录用', 'offer', '入职通知', '拟录用')),
    ('interview', ('面试', '面谈', 'interview', '测评邀请')),
    ('rejected', ('不予录用', '未通过', '不合适', '遗憾', '拒绝', 'reject', 'not moving forward',
                  'not be moving', 'other candidates', '未能进入')),
)
NEGATION_WINDOW = 12   # 拒绝词之后该窗口内的肯定关键词视为被否定（如"未通过本轮面试"）
MIN_INDEPENDENT_TITLE = 4   # 过短岗位名不作独立证据


def live_database(root, db_path=None):
    """Use the configured live ledger for results from real applications."""
    live_root = rc.load_roles(root)['live_root'].resolve()
    live_db = live_root / 'workflow.sqlite3'
    if live_db.resolve() != live_db or (db_path is not None and Path(db_path).resolve() != live_db):
        raise rc.ConfigError('投递结果须使用配置的正式账本：' + str(live_db))
    return live_db


def connect_outcomes(db_path, root, *, read_only=False):
    return cs.connect(live_database(root, db_path), root=root, allow_live=True, read_only=read_only)


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def norm(s):
    return re.sub(r'\s+', '', str(s or '')).casefold()


def sender_domain(mail_from):
    m = re.search(r'@([A-Za-z0-9.\-]+)', str(mail_from or ''))
    return m.group(1).lower() if m else ''


def classify_category(mail):
    """否定优先＋冲突转人工。
    - 拒绝词命中时：肯定关键词若被拒绝短语包含（如"录用"⊂"不予录用"）或落在
      拒绝词结束后的NEGATION_WINDOW窗口内（如"未通过本轮面试"），视为被否定；
      全部肯定命中都被否定→rejected；仍有独立肯定命中→冲突→unknown（人工）。
    - 无拒绝词但多类别同时命中（如"面试通过后发offer"）→unknown（人工）。
    分类只是建议，confirm仍须人核对原始邮件。"""
    text = norm(str(mail.get('subject', '')) + ' ' + str(mail.get('body', '')))
    hits = {}
    for category, words in CATEGORY_KEYWORDS:
        spans = [(m.start(), m.end()) for w in words
                 for m in re.finditer(re.escape(norm(w)), text)]
        if spans:
            hits[category] = spans
    if not hits:
        return 'unknown'
    if 'rejected' in hits:
        rej = hits['rejected']
        positives = [(s, e) for cat in ('offer', 'interview') for s, e in hits.get(cat, [])]

        def negated(s, e):
            return (any(rs <= s and e <= re_ for rs, re_ in rej)          # 被拒绝短语包含
                    or any(0 <= s - re_ <= NEGATION_WINDOW for rs, re_ in rej))  # 紧随拒绝词之后

        if all(negated(s, e) for s, e in positives):
            return 'rejected'
        return 'unknown'   # 否定与独立肯定并存，无法判定→人工
    if len(hits) > 1:
        return 'unknown'   # 多类别冲突→人工
    return next(iter(hits))


def match_jobs(mail, submitted):
    """双重核对：公司名与**独立**岗位名都命中才给确定匹配。
    岗位名与公司名相同（norm后相等）或长度<MIN_INDEPENDENT_TITLE时不作独立证据，
    此时即便文本命中也只算公司单命中→ambiguous（防通用拒信张冠李戴）。"""
    text = norm(str(mail.get('subject', '')) + ' ' + str(mail.get('body', '')))
    matched, ambiguous = [], []
    for job in submitted:
        company, title = norm(job.get('company')), norm(job.get('title'))
        hits = []
        if company and company in text:
            hits.append('company')
        if title and title in text and title != company and len(title) >= MIN_INDEPENDENT_TITLE:
            hits.append('title')
        if len(hits) == 2:
            matched.append(job)
        elif hits:
            ambiguous.append({'job': job, 'hits': hits})
    return matched, ambiguous


def excerpt(mail, limit=160):
    body = re.sub(r'\s+', ' ', str(mail.get('body', ''))).strip()
    return {'subject': str(mail.get('subject', '')), 'key_sentence': body[:limit]}


def suggest(mail, submitted):
    """只产建议。返回suggestion dict列表（可能为空）＋ambiguous提示列表。"""
    category = classify_category(mail)
    matched, ambiguous = match_jobs(mail, submitted)
    domain = sender_domain(mail.get('from'))
    suggestions = []
    for job in matched:
        suggestions.append({
            'job_key': job['job_key'], 'attempt_id': job.get('attempt_id'),
            'suggested_status': category, 'sender_domain': domain,
            'evidence': excerpt(mail),
            'note': '关键词分类仅为建议；请核对原始邮件后confirm。发件域名已记录供双重核对。'})
    return suggestions, ambiguous


def record_suggestions(db_path, suggestions, origin='mock_mail', *, root=None):
    """建议落库：event_type=mail_suggestion，无确认人。同mail同岗去重由调用方uid留痕。"""
    if not suggestions:
        live_database(root, db_path)
        return []
    db = connect_outcomes(db_path, root)
    ids = []
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            for s in suggestions:
                cur = db.execute(
                    'INSERT INTO job_outcomes(job_key,event_type,origin,evidence,suggestion,created) '
                    'VALUES(?,?,?,?,?,?)',
                    (s['job_key'], 'mail_suggestion', origin,
                     json.dumps(s['evidence'], ensure_ascii=False),
                     json.dumps(s, ensure_ascii=False), now()))
                ids.append(cur.lastrowid)
    finally:
        db.close()
    return ids


def confirm(db_path, outcome_id, status, confirmed_by, *, root=None):
    """状态变更经确认：写新confirmed事件（不改写建议行，审计追加）。"""
    if status not in CONFIRMABLE:
        raise ValueError('status须为' + '/'.join(CONFIRMABLE))
    if not str(confirmed_by or '').strip():
        raise ValueError('须记录确认人')
    db = connect_outcomes(db_path, root)
    try:
        row = db.execute('SELECT * FROM job_outcomes WHERE id=?', (outcome_id,)).fetchone()
        if row is None:
            raise ValueError('未找到建议事件：' + str(outcome_id))
        if row['event_type'] != 'mail_suggestion':
            raise ValueError('只能确认mail_suggestion事件')
        if row['confirmed_by']:
            raise ValueError('该建议已确认，不重复确认')
        suggestion = json.loads(row['suggestion'])
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE job_outcomes SET confirmed_by=?,confirmed_at=? WHERE id=?',
                       (str(confirmed_by).strip(), now(), outcome_id))
            cur = db.execute(
                'INSERT INTO job_outcomes(job_key,event_type,origin,evidence,suggestion,confirmed_by,confirmed_at,created) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (row['job_key'], 'confirmed', 'manual',
                 json.dumps({'from_suggestion': outcome_id, 'status': status}, ensure_ascii=False),
                 json.dumps({'status': status, 'sender_domain': suggestion.get('sender_domain')}, ensure_ascii=False),
                 str(confirmed_by).strip(), now(), now()))
        return {'outcome_id': cur.lastrowid, 'job_key': row['job_key'], 'status': status}
    finally:
        db.close()


def mark_no_response(db_path, job_key, confirmed_by, asof=None, *, root=None):
    """no_response是时间事实不是回信分类：由人确认记录（区分明确rejected）。"""
    if not str(confirmed_by or '').strip():
        raise ValueError('须记录确认人')
    db = connect_outcomes(db_path, root)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute(
                'INSERT INTO job_outcomes(job_key,event_type,origin,evidence,suggestion,confirmed_by,confirmed_at,created) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (job_key, 'confirmed', 'manual',
                 json.dumps({'status': 'no_response', 'asof': asof or now()}, ensure_ascii=False),
                 json.dumps({'status': 'no_response'}, ensure_ascii=False),
                 str(confirmed_by).strip(), now(), now()))
        return {'outcome_id': cur.lastrowid, 'job_key': job_key, 'status': 'no_response'}
    finally:
        db.close()


def confirmed_events(db_path, *, root=None):
    db = connect_outcomes(db_path, root, read_only=True)
    try:
        return [dict(r) for r in db.execute(
            "SELECT * FROM job_outcomes WHERE event_type='confirmed' AND confirmed_by IS NOT NULL "
            "ORDER BY id")]
    finally:
        db.close()


def calibrate(db_path, submitted, today=None, *, root=None):
    """分级校准：只产提示/建议文本，绝不改规则。返回dict（qualitative/quantitative/counts）。
    no_response等待期以该岗位**最早一次submitted_at**起算（多次投递取最早，
    口径保守）；submitted缺该岗投递时间时回退confirmed_at并在basis中如实标注。"""
    today = today or datetime.now().date()
    events = confirmed_events(db_path, root=root)
    latest = {}
    for e in events:
        status = json.loads(e['evidence']).get('status')
        if status in CONFIRMABLE:
            latest[e['job_key']] = {'status': status, 'at': e['confirmed_at']}
    decided = {k: v for k, v in latest.items() if v['status'] in DECIDED}
    submitted_at = {}
    for job in submitted or []:
        key, at = job.get('job_key'), str(job.get('submitted_at') or '')
        if key and at and (key not in submitted_at or at < submitted_at[key]):
            submitted_at[key] = at   # ISO同格式字符串比较即时间先后；取最早一次投递
    stale_no_response = []
    for k, v in latest.items():
        if v['status'] != 'no_response':
            continue
        base, basis = submitted_at.get(k), 'submitted_at'
        if not base:
            base, basis = v['at'], 'confirmed_at_fallback'
        try:
            days = (today - datetime.fromisoformat(base).date()).days
        except ValueError:
            continue
        if days >= NO_RESPONSE_STALE_DAYS:
            stale_no_response.append({'job_key': k, 'days': days, 'base': base[:10], 'basis': basis})
    out = {'decided_count': len(decided), 'no_response_stale_count': len(stale_no_response),
           'qualitative': None, 'quantitative': None,
           'no_response_base_note': '等待期以最早submitted_at起算；无投递时间记录时回退confirmed_at（basis标注）',
           'rule_change_note': '任何影响评分的规则变更须留版本与依据，经用户确认才生效；本输出仅为建议'}
    if len(decided) >= QUALITATIVE_MIN:
        rejected = [k for k, v in decided.items() if v['status'] == 'rejected']
        out['qualitative'] = ('已决结果%d项（其中明确拒绝%d项）。建议人工复盘：拒绝是否集中于某类岗位/关键词/'
                              '城市，再决定是否调整筛选口径。' % (len(decided), len(rejected)))
    if len(decided) >= QUANTITATIVE_MIN:
        by_status = {}
        for v in decided.values():
            by_status[v['status']] = by_status.get(v['status'], 0) + 1
        out['quantitative'] = {
            'basis': {'decided': len(decided), 'by_status': by_status,
                      'stale_no_response': stale_no_response,
                      'threshold': QUANTITATIVE_MIN, 'stale_days': NO_RESPONSE_STALE_DAYS},
            'draft': '样本已达定量阈值。可考虑复盘评分权重与城市薪资底线；明确rejected与超%d天no_response已区分计数。'
                     '调整草案须另附版本与依据，经用户确认后才写入prefs。' % NO_RESPONSE_STALE_DAYS}
    return out


def followup_draft(job, days_since_submit, prior_followups, materials_note):
    """10天无音讯才起草；只起草不发送；最多2次；不含超出已投材料的新断言。"""
    if days_since_submit < FOLLOWUP_MIN_DAYS:
        raise ValueError('未满%d天无音讯不起草跟进' % FOLLOWUP_MIN_DAYS)
    if prior_followups >= FOLLOWUP_MAX:
        raise ValueError('跟进起草已达上限%d次' % FOLLOWUP_MAX)
    if not str(materials_note or '').strip():
        raise ValueError('须引用已投材料口径（不新增断言）')
    return {
        'job_key': job['job_key'], 'status': 'draft_only', 'send': False,
        'subject': '关于%s岗位投递的跟进咨询' % job.get('title', ''),
        'body': ('您好：我于%d天前投递了贵公司%s岗位（简历与求职信以当时提交材料为准：%s）。'
                 '想咨询目前流程进展，如需补充材料请告知。谢谢！'
                 % (days_since_submit, job.get('title', ''), materials_note)),
        'guards': {'min_days': FOLLOWUP_MIN_DAYS, 'max_drafts': FOLLOWUP_MAX,
                   'no_new_claims': True, 'draft_only': True}}


def record_followup(db_path, draft, confirmed_by, *, root=None):
    if not str(confirmed_by or '').strip():
        raise ValueError('须记录起草确认人')
    db = connect_outcomes(db_path, root)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute(
                'INSERT INTO job_outcomes(job_key,event_type,origin,evidence,suggestion,confirmed_by,confirmed_at,created) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (draft['job_key'], 'followup_draft', 'manual',
                 json.dumps(draft, ensure_ascii=False), '', str(confirmed_by).strip(), now(), now()))
        return {'outcome_id': cur.lastrowid, 'status': 'draft_only'}
    finally:
        db.close()


def followup_count(db_path, job_key, *, root=None):
    db = connect_outcomes(db_path, root, read_only=True)
    try:
        return db.execute("SELECT COUNT(*) FROM job_outcomes WHERE job_key=? AND event_type='followup_draft'",
                          (job_key,)).fetchone()[0]
    finally:
        db.close()


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, default=rc.DEFAULT_ROOT, help='配置目录（含 preferences.json）')
    p.add_argument('--db', type=Path, help='正式库路径，缺省使用 data_roles.live_root/workflow.sqlite3')
    s = p.add_subparsers(dest='command', required=True)
    q = s.add_parser('suggest'); q.add_argument('--mail', type=Path, required=True); q.add_argument('--submitted', type=Path, required=True)
    q = s.add_parser('confirm'); q.add_argument('--outcome', type=int, required=True); q.add_argument('--status', required=True); q.add_argument('--by', required=True)
    q = s.add_parser('no-response'); q.add_argument('--job', required=True); q.add_argument('--by', required=True)
    q = s.add_parser('calibrate'); q.add_argument('--submitted', type=Path, required=True)
    q = s.add_parser('followup'); q.add_argument('--job', type=Path, required=True); q.add_argument('--days', type=int, required=True); q.add_argument('--materials', required=True); q.add_argument('--by', required=True)
    a = p.parse_args()
    try:
        a.db = live_database(a.root, a.db)
        if a.command == 'suggest':
            mail = json.loads(a.mail.read_text(encoding='utf-8-sig'))
            submitted = json.loads(a.submitted.read_text(encoding='utf-8-sig'))
            suggestions, ambiguous = suggest(mail, submitted)
            ids = record_suggestions(a.db, suggestions, root=a.root)
            result = {'suggestion_ids': ids, 'suggestions': suggestions, 'ambiguous': ambiguous}
        elif a.command == 'confirm':
            result = confirm(a.db, a.outcome, a.status, a.by, root=a.root)
        elif a.command == 'no-response':
            result = mark_no_response(a.db, a.job, a.by, root=a.root)
        elif a.command == 'calibrate':
            result = calibrate(a.db, json.loads(a.submitted.read_text(encoding='utf-8-sig')), root=a.root)
        else:
            job = json.loads(a.job.read_text(encoding='utf-8-sig'))
            draft = followup_draft(job, a.days, followup_count(a.db, job['job_key'], root=a.root), a.materials)
            result = dict(draft, **record_followup(a.db, draft, a.by, root=a.root))
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())