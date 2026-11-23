# -*- coding: utf-8 -*-
"""候选晋升（公开版）：offerio候选池 → jobs主表，单事务原子完成。

设计约束：
- 共享连接：cs.connect + Workflow(root, db=conn)，晋升写入与候选状态更新在
  同一个 BEGIN IMMEDIATE 事务内；中途任何失败整体回滚，不留半晋升状态。
- 角色护栏：--db 必须位于 data_roles.discovery_root 内（cs.connect 单点核验，
  配置缺失/冲突在打开连接前 fail-closed）；--root 为 preferences.json 所在数据根。
- 城市诚实：多城市地点串必须从中选出**一个**命中允许范围的真实城市；
  无命中则拒绝晋升（不伪造城市、不写"未知"）；location_note保留原始全串。
- source_url：apply_link/url为http(s)时沿用，否则回退offerio真实发现页
  https://offerio.work/jobs.html（mailto投递链接不是岗位来源页）。
- 只晋升开放状态（new/needs_manual_check）；promoted/dismissed/expired/
  unreachable等人工或系统终态不自动重置。
- 晋升键恒等：platform='offerio'+external_id=source_id ⇒ jobs键==candidate_key。
- 薪资不臆造：无结构化覆盖时salary={}，但salary_raw原文随body留痕，
  下游salary_screen按原文分类——含公布金额未解析→published_unparsed，不走常设例外；
  显式结构化覆盖必须附salary_parse留痕（raw_quote出自原文＋parsed_by解析人）。
- 截止日：deadline_raw保留原文，deadline为共用parse_deadline的规范ISO，
  deadline_status=parsed/unparsed/absent；发送前闸门与硬筛同一语义。
"""
import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_store as cs  # noqa: E402
from workflow import Workflow, city_name, need  # noqa: E402

DISCOVERY_URL = 'https://offerio.work/jobs.html'
SPLIT = re.compile(r'[、，,/\-]+')


def split_locations(raw):
    return [part.strip() for part in SPLIT.split(str(raw)) if part.strip()]


def pick_city(raw, allowed_cities):
    """从多城市串中选第一个命中允许范围的城市；无命中返回None。"""
    allowed = [city_name(x) for x in allowed_cities]
    for part in split_locations(raw):
        if city_name(part) in allowed:
            return part
    return None


def promotion_entry(row, allowed_cities, role_family, salary=None, salary_parse=None):
    need(row.get('source') == 'offerio', '本入口只晋升offerio候选：' + str(row.get('source')))
    need(str(row.get('source_id') or '').strip(), '候选缺少source_id，无法形成稳定晋升键')
    need(str(row.get('jd_text') or '').strip(), '候选JD为空，不能晋升（先人工补全）')
    need(salary is None or isinstance(salary, dict), 'salary覆盖须为结构化对象（人工/助手解析salary_raw并留痕）')
    if salary is not None:
        # 结构化覆盖必须附解析留痕——原句出自salary_raw、记录解析人，不用缺省空对象抹平差异
        need(isinstance(salary_parse, dict), '结构化薪资覆盖须附salary_parse留痕（raw_quote/parsed_by）')
        quote = str(salary_parse.get('raw_quote') or '').strip()
        parsed_by = str(salary_parse.get('parsed_by') or '').strip()
        need(quote and parsed_by, 'salary_parse须含非空raw_quote与parsed_by')
        raw_norm = re.sub(r'\s+', '', str(row.get('salary_raw') or ''))
        need(re.sub(r'\s+', '', quote) in raw_norm, 'salary_parse.raw_quote须出自salary_raw原文：' + quote)
    city = pick_city(row['city'], allowed_cities)
    need(city is not None, '地点无允许城市命中，须人工确定单一城市后再晋升：' + str(row['city']))
    apply_link = str(row.get('apply_link') or '')
    url = str(row.get('url') or '')
    source_url = next((u for u in (apply_link, url) if u.startswith(('http://', 'https://'))), DISCOVERY_URL)
    deadline_raw = str(row.get('deadline') or '')
    parsed = cs.parse_deadline(deadline_raw)
    entry = {
        'platform': 'offerio',
        'external_id': row['source_id'],
        'company': row['company'],
        'role': row['title'],
        'city': city,
        'location_note': row['city'],
        'source_url': source_url,
        'jd': row['jd_text'],
        'role_family': role_family,
        # 缺省salary={}；原文是否已公布由下游salary_screen按salary_raw分类，
        # 含金额未解析→published_unparsed，不适用常设例外。
        'salary': {} if salary is None else salary,
        'salary_raw': row.get('salary_raw', ''),
        'deadline': parsed.isoformat() if isinstance(parsed, date) else '',
        'deadline_raw': deadline_raw,
        'deadline_status': 'parsed' if isinstance(parsed, date) else ('unparsed' if parsed == 'unparsed' else 'absent'),
        'employment_type': 'internship' if row.get('job_type') == '实习' else '',
    }
    if salary is not None:
        entry['salary_parse'] = dict(salary_parse, city=city)
    return entry


def promote(db_path, root, selections):
    need(isinstance(selections, list) and selections, 'selections须为非空数组')
    conn = cs.connect(db_path, root=root)   # 角色护栏单点：discovery内才放行，配置缺失先于连接拒绝
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        need('job_candidates' in tables and 'jobs' in tables, '数据库缺少jobs/job_candidates表，请先迁移')
        w = Workflow(root, db=conn)
        allowed = w.prefs['search'].get('allowed_cities', [])
        need(allowed, '未配置允许城市，无法诚实选定晋升城市')
        results = []
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for sel in selections:
                need(isinstance(sel, dict), 'selection须为对象')
                key = sel.get('candidate_key')
                role_family = str(sel.get('role_family') or '').strip()
                need(key and role_family, '每条selection须含candidate_key与role_family')
                row = conn.execute('SELECT * FROM job_candidates WHERE candidate_key=?', (key,)).fetchone()
                need(row is not None, '未找到候选：' + str(key))
                need(row['status'] in cs.OPEN_STATUSES,
                     '只晋升开放状态（new/needs_manual_check），当前：' + row['status'])
                entry = promotion_entry(dict(row), allowed, role_family, sel.get('salary'), sel.get('salary_parse'))
                ing = w._ingest_entry(entry)
                need(ing['id'] == key, '晋升键与候选键不一致：' + ing['id'] + ' != ' + key)
                conn.execute("UPDATE job_candidates SET status='promoted', job_key=? WHERE candidate_key=?",
                             (ing['id'], key))
                results.append({'candidate_key': key, 'job_key': ing['id'], 'new': ing['new'],
                                'city': entry['city'], 'location_note': entry['location_note'],
                                'source_url': entry['source_url'], 'role_family': role_family,
                                'same_role_records': ing['same_role_records']})
        return results
    finally:
        conn.close()


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='发现工作区数据库（须位于data_roles.discovery_root内）')
    parser.add_argument('--root', required=True, help='工作流数据根（preferences.json所在）')
    parser.add_argument('--selections', required=True,
                        help='JSON数组文件：[{candidate_key, role_family, 可选salary结构化覆盖+salary_parse留痕}]')
    args = parser.parse_args(argv)
    selections = json.loads(Path(args.selections).read_text(encoding='utf-8-sig'))
    results = promote(args.db, Path(args.root), selections)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return results


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        run()
    except (ValueError, OSError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)