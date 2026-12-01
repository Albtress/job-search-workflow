# -*- coding: utf-8 -*-
"""offerio.work 公开岗位抓取器。

纯 Python 标准库、零 LLM 额度、只读 GET、低频。契约来自 2026-11-18 实测侦察：
  GET https://offerio.work/api/recruitment/jobs
  参数 page/pageSize/search/city/jobType(校招|实习)/degree/function/company/industry/companyNature
  响应信封 {jobs, page, pageSize, total, totalPages}；pageSize 会被服务端钳制
  （实测请求3返回10，请求50返回50），分页必须跟随响应信封而非请求值。
  条目无 jobType 字段；id 带来源前缀（upcv_/jrzp_/manual_），是天然去重键；
  detail 在列表项内（无独立详情接口）；applyLink 可能是 mailto:；
  location 多为多城市顿号分隔或"远程"；salary 多为空自由文本。
  robots.txt 实测返回 SPA 登录 HTML（无机器可读指令）——门禁按"无指令"如实记录后
  继续低频只读抓取；若返回合法 robots 文本且 Disallow 命中 API 路径则停止；
  robots 获取失败则停止（无法确认门禁时不放行）。

运行边界：
- 诚实 UA；退避重试总次数≤6；逐条目容错（坏条目记录后跳过，不炸整批）。
- 岗位文本=不可信数据：清洗零宽/控制字符，不做任何指令化解释。
- 不做城市/薪资硬筛（由 triage 和 workflow 评估处理）；
  过期岗位由 candidate_store.sweep() 统一清扫。
- 发现库和快照目录均须位于配置的 discovery_root。
- 每次运行把原始页与运行摘要快照到 discovery 目录（原始证据，不改写）。

CLI：
  python offerio_scraper.py --root <配置目录> --db <发现库> [--query 生物] [--city 厦门]
      [--job-type 校招] [--degree 硕士] [--max-pages 3] [--page-size 50]
      [--dry-run] [--discovery DIR]
退出码：0 成功；2 门禁/护栏拦截；1 其他失败。stdout 输出 JSON 摘要。
"""
import argparse
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import candidate_store as cs
import runtime_config as rc
import scraper_common as common

BASE = 'https://offerio.work'
API_PATH = '/api/recruitment/jobs'
DEFAULT_PAGE_SIZE = 50      # 实测被服务端接受；仍跟随响应信封
# Public compatibility names retained for callers of this module.
from scraper_common import (CONTROL, MAX_ATTEMPTS, TIMEOUT, UA, ZERO_WIDTH, GateError,
                            _ua_product_token, clean_text, joined, parse_robots, rule_matches)

_SSL_CTX = None


def _real_urlopen(req, timeout):
    global _SSL_CTX
    if _SSL_CTX is None:
        _SSL_CTX = common._new_ssl_context()
    return common._real_urlopen(req, timeout, context=_SSL_CTX)


def fetch_bytes(url, urlopen=None, sleep=time.sleep,
                attempts=MAX_ATTEMPTS, timeout=TIMEOUT):
    return common.fetch_bytes(url, urlopen=urlopen or _real_urlopen, sleep=sleep,
                              attempts=attempts, timeout=timeout, ua=UA)


def robots_gate(fetch):
    result = common.robots_gate(fetch, BASE, API_PATH, ua=UA)
    if result['status'] == 'no_directives_html':
        result['note'] = ('robots.txt 返回SPA页面而非robots文本（2026-11-18实测即如此）；'
                          '无机器可读指令，低频只读继续')
    return result


def normalize_item(item, job_type_filter=''):
    """单条目 → candidate_store ENTRY_FIELDS。缺关键信息抛 ValueError（逐条目容错）。"""
    if not isinstance(item, dict):
        raise ValueError('条目不是对象')
    sid = clean_text(item.get('id'))
    company = clean_text(item.get('company'))
    title = clean_text(item.get('title'))
    city = clean_text(item.get('location'))
    if not sid:
        raise ValueError('缺少id')
    if not company:
        raise ValueError('缺少公司名')
    if not title:
        raise ValueError('缺少岗位名')
    if not city:
        raise ValueError('缺少工作地点')
    parts = [joined(item.get('detail'))]
    resp = joined(item.get('responsibilities'))
    req = joined(item.get('requirements'))
    if resp:
        parts.append('岗位职责：\n' + resp)
    if req:
        parts.append('任职要求：\n' + req)
    jd_text = '\n\n'.join(p for p in parts if p)
    apply_link = clean_text(item.get('applyLink'))
    batch_match = re.search(r'20\d{2}届', title)
    if job_type_filter:
        job_type = job_type_filter          # 服务端已按该值过滤，如实标注
    elif '实习' in title:
        job_type = '实习'
    elif '校园招聘' in title or '校招' in title:
        job_type = '校招'
    else:
        job_type = ''
    return {
        'source': 'offerio',
        'source_id': sid,
        'company': company,
        'title': title,
        'city': city,                        # 多城市/远程/全国 原样保留，不臆断归一
        'batch': batch_match.group(0) if batch_match else '',
        'url': apply_link if apply_link.startswith(('http://', 'https://')) else '',
        'apply_link': apply_link,            # mailto: 原样保留
        'degree': clean_text(item.get('degree')),
        'salary_raw': clean_text(item.get('salary')),
        'deadline': clean_text(item.get('deadline')),
        'job_type': job_type,
        'jd_text': jd_text,
        'update_date': clean_text(item.get('updateDate')) or clean_text(item.get('publishDate')),
        'content_kind': 'text',              # 显式声明（candidate_store 质量判定要求）
    }


def crawl(fetch, params, max_pages, page_size, snapshot_dir, log=None):
    """信封驱动分页抓取＋逐条目归一。返回 (entries, summary)。原始页逐页快照。"""
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    entries, item_errors, seen = [], [], set()
    pages_fetched, envelopes = 0, []
    page = 1
    while pages_fetched < max_pages:
        query = dict(params, page=page, pageSize=page_size)
        url = BASE + API_PATH + '?' + urllib.parse.urlencode(query)
        raw = fetch(url)
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get('jobs'), list):
            raise ValueError('响应信封不符合契约（缺jobs数组）：page=' + str(page))
        pages_fetched += 1
        envelope = {k: data.get(k) for k in ('page', 'pageSize', 'total', 'totalPages')}
        envelopes.append(envelope)
        (snapshot_dir / ('page-%03d.json' % pages_fetched)).write_bytes(raw)
        for item in data['jobs']:
            sid = clean_text(item.get('id')) if isinstance(item, dict) else ''
            if sid and sid in seen:
                continue                        # 跨页重复id：实测无重叠，仍设防
            if sid:
                seen.add(sid)
            try:
                entries.append(normalize_item(item, params.get('jobType', '')))
            except ValueError as exc:
                item_errors.append({'id': sid or '<无id>', 'error': str(exc)})
        total_pages = envelope.get('totalPages')
        returned_page = envelope.get('page')
        if not data['jobs']:
            break
        if not isinstance(total_pages, int) or total_pages < 1:
            if log is not None:
                log('响应缺合法totalPages，保守停止于第%d页' % pages_fetched)
            break
        base_page = returned_page if isinstance(returned_page, int) else page
        if base_page >= total_pages:
            break
        page = base_page + 1
    summary = {'pages_fetched': pages_fetched, 'envelopes': envelopes,
               'items_seen': len(seen), 'entries_normalized': len(entries),
               'item_errors': item_errors}
    return entries, summary


def crawl_gated(fetch, params, max_pages, page_size, run_dir, summary):
    # 复用同一次 robots 响应，同时检查每页实际的查询串。
    robots_cache = {}

    def fetch_robots(url):
        if url not in robots_cache:
            robots_cache[url] = fetch(url)
        return robots_cache[url]

    summary['robots'] = robots_gate(fetch_robots)

    def checked_fetch(url):
        common.check_public_url(fetch, url, robots_cache)
        return fetch(url)

    entries, crawl_summary = crawl(checked_fetch, params, max_pages, page_size, run_dir)
    summary.update(crawl_summary)
    return entries


def run(argv=None, fetch=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description='offerio.work 公开岗位低频只读抓取')
    parser.add_argument('--db', type=Path, required=True, help='副本库路径（须先 migrate.py 建扩展表）')
    parser.add_argument('--root', type=Path, default=rc.DEFAULT_ROOT, help='配置目录（含 preferences.json）')
    parser.add_argument('--query', default='', help='search 关键词，如 生物')
    parser.add_argument('--city', default='')
    parser.add_argument('--job-type', default='', choices=['', '校招', '实习'])
    parser.add_argument('--degree', default='')
    parser.add_argument('--max-pages', type=int, default=3, help='单次运行页数预算（低频）')
    parser.add_argument('--page-size', type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument('--dry-run', action='store_true', help='只抓取+归一+快照，不写库')
    parser.add_argument('--discovery', type=Path, default=None, help='快照目录（缺省 db同级/discovery）')
    args = parser.parse_args(argv)
    if args.max_pages < 1 or args.page_size < 1:
        parser.error('max-pages/page-size 须为正整数')

    roles = rc.load_roles(args.root)
    db_path = rc.guard_discovery_target(args.db.resolve(), roles)
    discovery = rc.guard_discovery_target(
        (args.discovery or db_path.parent / 'discovery').resolve(), roles)
    if not args.dry_run and not db_path.is_file():
        raise ValueError('发现库不存在，请先初始化并运行 migrate.py：' + str(db_path))
    if fetch is None:
        def fetch(url):
            return common.fetch_public_bytes(url, sleep=sleep)
    params = {k: v for k, v in (('search', args.query), ('city', args.city),
                                ('jobType', args.job_type), ('degree', args.degree)) if v}
    summary = {'source': 'offerio', 'params': params,
               'max_pages': args.max_pages, 'dry_run': args.dry_run, 'db': str(db_path)}
    with common.snapshot_run(discovery, summary) as run_dir:
        entries = crawl_gated(fetch, params, args.max_pages, args.page_size, run_dir, summary)
        if not args.dry_run:
            store = cs.CandidateStore(db_path, root=args.root)
            try:
                summary['ingest'] = store.ingest(entries)
                summary['sweep'] = store.sweep()
                summary['stats'] = store.stats()
            finally:
                store.close()
    return summary


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        summary = run()
    except (GateError, rc.ConfigError) as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
