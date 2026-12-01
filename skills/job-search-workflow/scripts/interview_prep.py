# -*- coding: utf-8 -*-
"""只读汇总本机岗位、素材和公司情报，生成面试准备包。"""
import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

import candidate_store as cs
import company_intel as intel
import runtime_config as rc
from scraper_common import clean_text, publish_new_file
from workflow import file_sha, read, salary_raw_kind


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise rc.ConfigError(message)


def _discovery_path(path, roles):
    target = roles['discovery_root'] / rc.require_local_path(path)
    return rc.guard_discovery_target(rc.require_local_path(target.resolve()), roles)


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _object(value):
    if isinstance(value, str):
        value = json.loads(value) if value else {}
    return value if isinstance(value, dict) else {}


def _strings(values):
    if not isinstance(values, list):
        return []
    return [text for value in values if isinstance(value, str) and (text := clean_text(value))]


def _job_facts(key, body, jd_hash, *, candidate=False):
    title = body.get('title' if candidate else 'role')
    jd = body.get('jd_text' if candidate else 'jd')
    url = body.get('url' if candidate else 'source_url')
    return {'key': key, 'company': clean_text(body.get('company')), 'title': clean_text(title),
            'city': clean_text(body.get('city')), 'salary_raw': clean_text(body.get('salary_raw')),
            'deadline': clean_text(body.get('deadline_raw') or body.get('deadline')),
            'url': intel._normalized_url(clean_text(url)) or
                   intel._normalized_url(clean_text(body.get('apply_link'))),
            'jd_hash': jd_hash or '', 'hash_kind': 'content_hash' if candidate else 'jd_hash',
            'jd': clean_text(jd)}


def _resume(binding, prefs, root):
    path = binding.get('pdf')
    path = path if isinstance(path, str) and path.strip() else ''
    expected = clean_text(_object(binding.get('files')).get(path) or binding.get('pdf_sha256'))
    result = {'path': path, 'pdf_sha256': expected, 'current_sha256': '', 'status': 'unbound'}
    if not path:
        return result
    result['status'] = 'missing'
    resume_root = prefs.get('resume_root')
    if not isinstance(resume_root, str) or not resume_root.strip():
        return result
    try:
        base = rc.require_local_path((root / rc.require_local_path(resume_root)).resolve())
        pdf = rc.require_local_path((base / rc.require_local_path(path)).resolve())
        if pdf.suffix.lower() == '.pdf' and rc.within(pdf, base) and pdf.is_file():
            current = file_sha(pdf)
            result.update(current_sha256=current, status='verified' if current == expected else 'mismatch')
    except (rc.ConfigError, OSError):
        pass
    return result


def _evidence(prefs, root, assessment):
    ids = list(dict.fromkeys(_strings(assessment.get('source_ids'))))
    index = {}
    path = prefs.get('evidence_index')
    if ids and isinstance(path, str) and path.strip():
        try:
            target = rc.require_local_path((root / rc.require_local_path(path)).resolve())
            items = _object(read(target)).get('items')
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get('id'), str):
                        key = clean_text(item['id'])
                        index[key] = item if key not in index else {}
        except (rc.ConfigError, OSError, ValueError):
            pass
    verified, pending = [], []
    for key in ids:
        item = index.get(key, {})
        text = clean_text(item.get('text')) if isinstance(item.get('text'), str) else ''
        if item.get('usable') is True and text:
            verified.append({'id': key, 'text': text, 'source': clean_text(item.get('source'))})
        else:
            pending.append(key)
    result = {'verified': verified, 'pending_ids': pending}
    career = _object(assessment.get('career_assessment'))
    for field in ('gaps', 'unknowns', 'risks'):
        result[field] = list(dict.fromkeys(_strings(assessment.get(field)) + _strings(career.get(field))))
    requirements = assessment.get('hard_requirements')
    if isinstance(requirements, list):
        result['unknowns'] = list(dict.fromkeys(result['unknowns'] + [
            clean_text(req['requirement']) for req in requirements
            if isinstance(req, dict) and req.get('status') == 'unknown' and req.get('requirement')
        ]))
    return result


def _attempts(db, key):
    if not _has_table(db, 'delivery_attempts'):
        return []
    sql = ('SELECT a.created, a.state, p.channel FROM delivery_attempts a '
           'LEFT JOIN delivery_plans p ON p.id=a.plan WHERE a.job=? ORDER BY a.id'
           if _has_table(db, 'delivery_plans') else
           "SELECT created, state, '' AS channel FROM delivery_attempts WHERE job=? ORDER BY id")
    return [{'time': row['created'], 'channel': row['channel'] or '', 'status': row['state']}
            for row in db.execute(sql, (key,))]


def _outcomes(db, key):
    if not _has_table(db, 'job_outcomes'):
        return [], []
    rows = {row['id']: row for row in db.execute(
        'SELECT * FROM job_outcomes WHERE job_key=? ORDER BY id', (key,))}
    confirmed, pending = [], []
    for row in rows.values():
        is_confirmed = row['event_type'] == 'confirmed' and clean_text(row['confirmed_by'])
        is_pending = row['event_type'] == 'mail_suggestion' and not clean_text(row['confirmed_by'])
        if not (is_confirmed or is_pending):
            continue
        evidence = _object(row['evidence'])
        suggestion = _object(row['suggestion'])
        original = rows.get(evidence.get('from_suggestion'))
        excerpt = _object(original['evidence']) if original is not None else evidence
        mail = _object(original['suggestion']) if original is not None else suggestion
        event = {'status': (evidence.get('status') or suggestion.get('status') if is_confirmed
                            else suggestion.get('suggested_status')) or '',
                 'time': (row['confirmed_at'] if is_confirmed else row['created']) or '',
                 'notification_date': clean_text(excerpt.get('date') or mail.get('date')),
                 'confirmed_by': row['confirmed_by'] or '', 'origin': row['origin'],
                 'sender_domain': clean_text(suggestion.get('sender_domain') or mail.get('sender_domain')),
                 'subject': clean_text(excerpt.get('subject')), 'excerpt': clean_text(excerpt.get('key_sentence'))}
        (confirmed if is_confirmed else pending).append(event)
    return confirmed, pending


def _intel(db, company, role):
    if db is None:
        return 'not_requested', intel.company_brief(None, company, role)
    if not _has_table(db, 'company_intel'):
        return 'missing_table', intel.company_brief(None, company, role)
    return 'available', intel.company_brief(db, company, role)


def _line(value):
    return intel._md(clean_text(value) or '未记录')


def _markdown(pack):
    job = pack['job']
    lines = ['# ' + _line(job['company']) + ' · ' + _line(job['title']) + ' · 面试准备包', '',
             '## 岗位与 JD 事实', '', pack['notice'], '']
    for field, label in (('company', '公司'), ('title', '岗位'), ('city', '城市'),
                         ('salary_raw', '薪资原文'), ('deadline', '截止日'), ('jd_hash', 'JD 哈希')):
        lines.append('- ' + label + ' · ' + _line(job[field]))
    lines.extend(['- 链接 · ' + ('<' + job['url'] + '>' if job['url'] else '未记录'),
                  '- 哈希口径 · ' + _line(job['hash_kind']), '', '### JD 正文', ''])
    lines.extend('> ' + intel._md(part) for part in (job['jd'] or '未记录').splitlines())
    if 'resume' in pack:
        resume = pack['resume']
        messages = {'verified': '当前 PDF 与绑定哈希一致。', 'mismatch': '当前 PDF 哈希与绑定记录不一致，请核对。',
                    'missing': '绑定 PDF 缺失或无法读取，请核对。', 'unbound': '未绑定 PDF。'}
        lines.extend(['', '## 简历绑定与投递／结果记录', '', messages[resume['status']],
                      '- PDF · ' + _line(resume['path']), '- 绑定哈希 · ' + _line(resume['pdf_sha256'])])
        lines.extend(['', '### 投递尝试', ''])
        lines.extend(['- ' + ' · '.join(_line(row[field]) for field in ('time', 'channel', 'status'))
                      for row in pack['attempts']] or ['未记录。'])
        for group, title in (('confirmed_outcomes', '已确认事件'), ('pending_outcomes', '待人工确认')):
            lines.extend(['', '### ' + title, ''])
            for event in pack[group]:
                labels = ('time', 'status', 'origin', 'sender_domain', 'notification_date', 'confirmed_by')
                lines.append('- ' + ' · '.join(_line(event[field]) for field in labels))
                for field in ('subject', 'excerpt'):
                    if event[field]:
                        lines.append('  ' + _line(event[field]))
            if not pack[group]:
                lines.append('未记录。')
    evidence = pack['evidence']
    lines.extend(['', '## 本人已核实匹配证据与已知缺口', ''])
    lines.extend(['- ' + _line(item['id']) + ' · ' + _line(item['text']) + ' · 出处 ' + _line(item['source'])
                  for item in evidence['verified']] or ['未记录可展开的已核实素材。'])
    lines.extend('- 素材待核查 · ' + _line(key) for key in evidence['pending_ids'])
    for field, label in (('gaps', '缺口'), ('unknowns', '未知'), ('risks', '风险')):
        lines.extend('- ' + label + ' · ' + _line(item) for item in evidence[field])
    lines.extend(['', '## 公司口碑与面经参考', '', '情报状态 · ' + _line(pack['intel_status']), '',
                  *intel.brief_sections(pack['intel'], heading='###'), '## 待确认与反问清单', ''])
    lines.extend(['- ' + _line(item) for item in pack['questions']] or ['未记录待确认事项。'])
    return ('\n'.join(lines).rstrip() + '\n').encode('utf-8')


def run(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--job-id')
    target.add_argument('--candidate-key')
    parser.add_argument('--discovery-db', type=Path)
    parser.add_argument('--role', default='')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.candidate_key is not None and args.discovery_db is None:
        raise rc.ConfigError('--candidate-key 须指定 --discovery-db')
    root = rc.require_local_path(rc.require_local_path(args.root).resolve())
    roles = rc.load_roles(root, local_only=True)
    disc = _discovery_path(args.discovery_db, roles) if args.discovery_db is not None else None
    if disc is not None and not disc.is_file():
        raise rc.ConfigError('发现库不存在')
    output = _discovery_path(args.output, roles) if args.output is not None else None
    if output is not None and output.exists():
        raise rc.ConfigError('Markdown 导出路径已存在')

    pack = {'status': 'ok'}
    role = clean_text(args.role)
    if args.job_id is not None:
        live = rc.require_local_path((roles['live_root'] / 'workflow.sqlite3').resolve())
        if not rc.within(live, roles['live_root']):
            raise rc.ConfigError('正式账本须位于 live_root 内')
        with closing(cs.connect(live, root=root, allow_live=True, read_only=True)) as db:
            row = db.execute('SELECT * FROM jobs WHERE key=?', (args.job_id,)).fetchone()
            if row is None:
                raise ValueError('未找到正式岗位')
            job = _job_facts(args.job_id, _object(row['body']), row['jd_hash'])
            assessment, binding = _object(row['assessment']), _object(row['binding'])
            pack['attempts'] = _attempts(db, args.job_id)
            pack['confirmed_outcomes'], pack['pending_outcomes'] = _outcomes(db, args.job_id)
        prefs = read(rc.require_local_path((root / 'preferences.json').resolve()))
        pack.update(mode='job', notice='来源为正式账本岗位。', resume=_resume(binding, prefs, root),
                    evidence=_evidence(prefs, root, assessment))
        if disc is None:
            status, brief = _intel(None, job['company'], role)
        else:
            with closing(cs.connect(disc, root=root, read_only=True)) as db:
                status, brief = _intel(db, job['company'], role)
    else:
        with closing(cs.connect(disc, root=root, read_only=True)) as db:
            row = db.execute('SELECT * FROM job_candidates WHERE candidate_key=?', (args.candidate_key,)).fetchone()
            if row is None:
                raise ValueError('未找到发现库候选')
            job = _job_facts(args.candidate_key, dict(row), row['content_hash'], candidate=True)
            status, brief = _intel(db, job['company'], role)
        notice = ('来源为发现库候选，已关联正式岗位，投递状态待查。' if row['job_key'] else
                  '来源为发现库候选，尚未正式投递。')
        pack.update(mode='candidate', notice=notice, evidence=_evidence({}, root, {}))
    evidence = pack['evidence']
    questions = list(evidence['unknowns'])
    if salary_raw_kind(job['salary_raw']) in ('absent', 'negotiable'):
        questions.append('确认薪资范围与口径')
    for field, question in (('deadline', '确认招聘截止日'), ('city', '确认实际工作地点')):
        if not job[field]:
            questions.append(question)
    for item in brief['items']['review_negative']:
        questions.append('核实外部反馈 · ' + (item['title'] or item['body_excerpt']) + '（待核实）')
    pack.update(job=job, intel_status=status, intel=brief, questions=list(dict.fromkeys(questions)),
                counts={'verified_evidence': len(evidence['verified']), 'pending_evidence': len(evidence['pending_ids']),
                        'attempts': len(pack.get('attempts', [])), 'confirmed_outcomes': len(pack.get('confirmed_outcomes', [])),
                        'pending_outcomes': len(pack.get('pending_outcomes', [])), 'intel': brief['counts']})
    pack['counts']['questions'] = len(pack['questions'])
    if output is not None:
        try:
            publish_new_file(output, _markdown(pack))
        except FileExistsError as exc:
            raise rc.ConfigError('Markdown 导出路径已存在') from exc
        pack['output'] = str(output)
    return pack


def main(argv=None):
    try:
        result = run(argv)
    except rc.ConfigError as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
