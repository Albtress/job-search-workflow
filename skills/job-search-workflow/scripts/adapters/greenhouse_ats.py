"""Greenhouse's public Job Board API, one read-only listing per configured board."""
import html
import re
from datetime import datetime
from functools import partial
from html.parser import HTMLParser

from adapters import entry, public_json, read_items
from scraper_common import clean_text

SOURCE = 'greenhouse_ats'
BASE = 'https://boards-api.greenhouse.io'


class _Description(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden.add(tag)
        if tag in {'p', 'div', 'br', 'li', 'h1', 'h2', 'h3', 'h4'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        self.hidden.discard(tag)
        if tag in {'p', 'div', 'li', 'h1', 'h2', 'h3', 'h4'}:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _date_from_timestamp(value):
    if not isinstance(value, str) or 'T' not in value:
        return value
    # Python 3.10 requires an explicit offset for UTC.
    timestamp = value[:-1] + '+00:00' if value.endswith('Z') else value
    try:
        return datetime.fromisoformat(timestamp).date().isoformat()
    except ValueError:
        return value


def normalize_item(item, *, board, company):
    if not isinstance(item, dict):
        raise ValueError('条目不是对象')
    job_id = item.get('id')
    if type(job_id) is not int or job_id < 1:
        raise ValueError('缺少有效的 Greenhouse 岗位编号')
    place = item.get('location')
    link = clean_text(item['absolute_url']) if isinstance(item.get('absolute_url'), str) else ''
    if not link.startswith('https://'):
        raise ValueError('缺少公开岗位链接')
    parser = _Description()
    if isinstance(item.get('content'), str):
        try:
            parser.feed(html.unescape(item['content']))
            parser.close()
        except AssertionError:
            raise ValueError('岗位正文包含无效 HTML') from None
    jd = '\n'.join(line.strip() for line in ''.join(parser.parts).splitlines() if line.strip())
    updated = item.get('updated_at') or item.get('first_published')
    return entry(SOURCE, {
        'source_id': f'{board}:{job_id}', 'company': company, 'title': item.get('title'),
        'city': place.get('name') if isinstance(place, dict) else '', 'url': link, 'apply_link': link,
        'jd_text': jd, 'update_date': _date_from_timestamp(updated),
        'deadline': _date_from_timestamp(item.get('application_deadline')),
    })


def crawl(fetch, options, run_dir, summary, roles):
    companies = options.get('companies')
    if options.keys() != {'companies'} or not isinstance(companies, list) or not companies:
        raise ValueError('greenhouse_ats.companies 须为非空列表')
    boards = {}
    for company in companies:
        if not isinstance(company, dict) or company.keys() != {'board', 'company'}:
            raise ValueError('Greenhouse 公司须配置 board 和 company')
        board, name = company['board'], company['company']
        if (not isinstance(board, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', board)
                or board.casefold() in boards or not isinstance(name, str) or not clean_text(name)):
            raise ValueError('Greenhouse board 须唯一且合法，company 须非空')
        boards[board.casefold()] = clean_text(name)

    entries, robots_cache = [], {}
    for board, company in boards.items():
        url = f'{BASE}/v1/boards/{board}/jobs?content=true'
        raw, data = public_json(fetch, url, robots_cache, summary)
        items = data.get('jobs') if isinstance(data, dict) else None
        entries.extend(read_items(raw, items, partial(normalize_item, board=board, company=company),
                                  run_dir, summary))
    return entries
