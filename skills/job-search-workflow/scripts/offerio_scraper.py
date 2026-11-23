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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import candidate_store as cs
import runtime_config as rc

BASE = 'https://offerio.work'
API_PATH = '/api/recruitment/jobs'
UA = 'QoderJobSearch/0.1 (personal job-search workflow; low-frequency read-only)'
MAX_ATTEMPTS = 6
TIMEOUT = 30
DEFAULT_PAGE_SIZE = 50      # 实测被服务端接受；仍跟随响应信封
ZERO_WIDTH = re.compile('[\u200b-\u200f\u2060\ufeff\xad]')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


class GateError(ValueError):
    """robots/护栏拦截：停止运行，退出码2。"""


def clean_text(value):
    """隐藏文本清洗：零宽字符与控制字符（保留换行/制表符），NFKC 不做（保留原文语义）。"""
    text = '' if value is None else str(value)
    text = ZERO_WIDTH.sub('', text)
    text = CONTROL.sub('', text)
    return text.strip()


def joined(value):
    """str|list 统一为文本；列表逐项清洗后换行连接。"""
    if isinstance(value, list):
        return '\n'.join(clean_text(v) for v in value if clean_text(v))
    return clean_text(value)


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


_SSL_CTX = None


def _real_urlopen(req, timeout):
    """真实网络入口：始终全强度证书校验。优先 certifi 最新CA束（本机运行时默认
    OpenSSL路径指向不存在的Git cert.pem，会导致链校验误报过期——2026-11-18实测，
    站点证书本身有效）；无certifi回退系统默认。绝不关闭校验。"""
    global _SSL_CTX
    if _SSL_CTX is None:
        try:
            import certifi
            _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            _SSL_CTX = ssl.create_default_context()
    return urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX)


def fetch_bytes(url, urlopen=None, sleep=time.sleep,
                attempts=MAX_ATTEMPTS, timeout=TIMEOUT):
    """只读 GET，诚实 UA；429/5xx/网络错误指数退避，总尝试≤attempts；4xx(除429)不重试。"""
    if urlopen is None:
        urlopen = _real_urlopen
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
    last = None
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last = exc
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt == attempts:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt == attempts:
                raise
        sleep(min(2 ** (attempt - 1), 30))
    raise last                                  # 理论不可达


def _ua_product_token(value):
    """RFC 9309 §2.2.1产品token：UA值按'/'或空白切分取首段并归一大小写。
    组匹配用token**相等**，不用任意子串包含——NotQoderJobSearch/QoderJobSearchBot
    等其他完整产品名不得因包含本产品名而被误当专属组。"""
    return re.split(r'[/\s]+', str(value).strip(), maxsplit=1)[0].lower()


def parse_robots(text, ua='qoderjobsearch'):
    """robots 解析（依据 RFC 9309 §2.1/§2.2.1/§2.2.3）：
    - 连续多个User-agent行属于**同一组**；规则行之后再次出现User-agent才开新组。
    - **先选适用组，再返回该组规则**（§2.2.1）：组内任一UA的产品token与本UA产品token
      相等（大小写归一，支持name/version形式）即为匹配专属组；存在匹配专属组时只遵循
      专属组（多个匹配专属组可合并），忽略'*'通用组——通用组的Allow不得覆盖专属组的
      Disallow；没有专属组时才回退到'*'组。旧"并集宁多拦"与"子串包含"口径均已废弃。"""
    groups, uas, rules, seen_rule = [], [], [], False
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or ':' not in line:
            continue
        key, _, value = line.partition(':')
        key, value = key.strip().lower(), value.strip()
        if key == 'user-agent':
            if seen_rule:          # 已有规则行→新组开始
                groups.append((uas, rules))
                uas, rules, seen_rule = [], [], False
            uas.append(value.lower())
        elif key in ('allow', 'disallow') and uas:
            rules.append((key, value))
            seen_rule = True
    if uas:
        groups.append((uas, rules))
    ua_token = _ua_product_token(ua)
    specific = [rules for grp, rules in groups if any(_ua_product_token(a) == ua_token for a in grp)]
    if specific:
        return [rule for rules in specific for rule in rules]
    return [rule for grp, rules in groups if '*' in grp for rule in rules]


def rule_matches(value, path):
    """RFC 9309 §2.2.3 路径模式：'*'匹配任意序列（含空），结尾'$'锚定路径结束，
    其余字符按字面（大小写敏感）；规则从路径起点前缀匹配。空值不匹配任何路径。"""
    if not value:
        return False
    anchored = value.endswith('$')
    body = value[:-1] if anchored else value
    pattern = '.*'.join(re.escape(part) for part in body.split('*'))
    return re.match(pattern + (r'\Z' if anchored else ''), path) is not None


def robots_gate(fetch):
    """门禁：合法robots且Disallow命中API→GateError；HTML/无指令→记录后继续；获取失败→GateError。
    命中判定用rule_matches（支持*/$）；多条命中取**最长规则**，同长度Allow优先
    （RFC 9309最具体规则优先的通行实现），不再用裸startswith。"""
    try:
        raw = fetch(BASE + '/robots.txt')
    except Exception as exc:
        raise GateError('robots.txt 获取失败，无法确认门禁，停止：' + str(exc))
    text = raw.decode('utf-8', errors='replace')
    if text.lstrip()[:1] == '<' or '<html' in text[:500].lower():
        return {'status': 'no_directives_html',
                'note': 'robots.txt 返回SPA页面而非robots文本（2026-11-18实测即如此）；无机器可读指令，低频只读继续'}
    rules = parse_robots(text, ua=UA)   # 按实际请求 UA 的产品 token 选组
    matched = [(key, value) for key, value in rules if rule_matches(value, API_PATH)]
    if matched:
        longest = max(len(value) for _, value in matched)
        top = {key for key, value in matched if len(value) == longest}
        if 'disallow' in top and 'allow' not in top:
            hit = next(value for key, value in matched if key == 'disallow' and len(value) == longest)
            raise GateError('robots.txt Disallow 命中 ' + API_PATH + '（规则：' + hit + '），停止')
    return {'status': 'ok', 'rules_applied': len(rules)}


def crawl(fetch, params, max_pages, page_size, snapshot_dir, log=None):
    """信封驱动分页抓取＋逐条目归一。返回 (entries, summary)。原始页逐页快照。"""
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    entries, item_errors, seen = [], [], set()
    pages_fetched, envelopes = 0, []
    page = 1
    while pages_fetched < max_pages:
        query = dict(params, page=page, pageSize=page_size)
        url = BASE + API_PATH + '?' + urllib.parse.urlencode(query)
        data = json.loads(fetch(url))
        if not isinstance(data, dict) or not isinstance(data.get('jobs'), list):
            raise ValueError('响应信封不符合契约（缺jobs数组）：page=' + str(page))
        pages_fetched += 1
        envelope = {k: data.get(k) for k in ('page', 'pageSize', 'total', 'totalPages')}
        envelopes.append(envelope)
        (snapshot_dir / ('page-%03d.json' % pages_fetched)).write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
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
            return fetch_bytes(url, sleep=sleep)
    params = {k: v for k, v in (('search', args.query), ('city', args.city),
                                ('jobType', args.job_type), ('degree', args.degree)) if v}
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')

    summary = {'source': 'offerio', 'started_at': stamp, 'params': params,
               'max_pages': args.max_pages, 'dry_run': args.dry_run, 'db': str(db_path)}
    robots = robots_gate(fetch)
    summary['robots'] = robots
    discovery.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix='offerio-' + stamp + '-', dir=discovery))
    entries, crawl_summary = crawl(fetch, params, args.max_pages, args.page_size, run_dir)
    summary.update(crawl_summary)
    if not args.dry_run:
        store = cs.CandidateStore(db_path, root=args.root)
        try:
            summary['ingest'] = store.ingest(entries)
            summary['sweep'] = store.sweep()
            summary['stats'] = store.stats()
        finally:
            store.close()
    (run_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
    summary['snapshot_dir'] = str(run_dir)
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