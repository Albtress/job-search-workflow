"""Import a public jobs-only JSON array from HTTPS or the discovery workspace."""
import json
import re
from functools import partial
from pathlib import Path

import runtime_config as rc
from adapters import entry, public_json, read_items
from scraper_common import clean_text, https_url

SOURCE = 'json_feed'


def normalize_item(item, *, feed):
    if not isinstance(item, dict):
        raise ValueError('条目不是对象')
    source_id = item.get('source_id')
    if not (isinstance(source_id, str) or type(source_id) is int) or not clean_text(source_id):
        source_id = item.get('id')
    result = entry(SOURCE, dict(item, source_id=source_id))
    result['source_id'] = feed + ':' + result['source_id']
    if not result['url'].lower().startswith(('http://', 'https://')):
        result['url'] = ''
    if not result['apply_link'].lower().startswith(('http://', 'https://', 'mailto:')):
        result['apply_link'] = ''
    return result


def crawl(fetch, options, run_dir, summary, roles):
    feeds = options.get('feeds')
    if options.keys() != {'feeds'} or not isinstance(feeds, list) or not feeds:
        raise ValueError('json_feed.feeds 须为非空列表')
    targets = {}
    for feed in feeds:
        if not isinstance(feed, dict) or feed.keys() not in ({'name', 'path'}, {'name', 'url'}):
            raise ValueError('每个 JSON feed 须配置 name 及 path 或 url')
        name = feed['name']
        if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', name) or name in targets:
            raise ValueError('JSON feed name 须唯一且合法')
        if 'path' in feed:
            if not isinstance(feed['path'], str) or not feed['path'].strip():
                raise ValueError('JSON feed path 须为非空字符串')
            path = (roles['discovery_root'] / Path(feed['path'])).resolve()
            targets[name] = rc.guard_discovery_target(path, roles)
        else:
            url = feed['url']
            if not isinstance(url, str):
                raise ValueError('JSON feed url 须为 HTTPS URL')
            https_url(url)
            targets[name] = url

    entries, robots_cache = [], {}
    for name, target in targets.items():
        if isinstance(target, Path):
            raw = target.read_bytes()
            data = json.loads(raw)
        else:
            raw, data = public_json(fetch, target, robots_cache, summary)
        entries.extend(read_items(raw, data, partial(normalize_item, feed=name), run_dir, summary))
    return entries
