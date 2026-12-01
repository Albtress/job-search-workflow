"""Built-in discovery adapters.

Each declares SOURCE and implements crawl(fetch, options, run_dir, summary, roles).
The registry guards paths, supplies the HTTPS fetcher, and owns ingestion.
"""
import json

import candidate_store as cs
from scraper_common import GateError, check_public_url, clean_text, joined


def public_json(fetch, url, robots_cache, summary):
    gate = check_public_url(fetch, url, robots_cache)
    summary['robots'].append(gate)
    if gate['status'] != 'ok':
        raise GateError('岗位数据的 robots.txt 无法核实为规则文本')
    raw = fetch(url)
    try:
        return raw, json.loads(raw)
    except (ValueError, UnicodeError):
        raise GateError('公开岗位接口未返回 JSON，停止') from None


def read_items(raw, items, normalize, run_dir, summary):
    if not isinstance(items, list):
        raise ValueError('公开响应缺少岗位数组')
    summary['pages_fetched'] += 1
    (run_dir / ('page-%03d.json' % summary['pages_fetched'])).write_bytes(raw)
    entries = []
    for row, item in enumerate(items, start=1):
        try:
            entries.append(normalize(item))
        except ValueError as exc:
            summary['item_errors'].append({
                'page': summary['pages_fetched'], 'row': row, 'error': str(exc)})
    summary['items_seen'] += len(items)
    return entries


def entry(source, fields):
    if not isinstance(fields, dict):
        raise ValueError('条目不是对象')
    result = {}
    for field in cs.ENTRY_FIELDS:
        value = fields.get(field)
        if field == 'jd_text' and isinstance(value, list):
            value = joined([line for line in value if isinstance(line, str)])
        if isinstance(value, str) or type(value) is int:
            result[field] = clean_text(value)
        else:
            result[field] = ''
    result['source'] = source
    for field in ('source_id', 'company', 'title', 'city'):
        if not result[field]:
            raise ValueError('缺少有效的 ' + field)
    result['content_kind'] = result['content_kind'] or 'text'
    return result
