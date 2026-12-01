# -*- coding: utf-8 -*-
"""发现库内的公司情报台账，仅接受人工资料和公开只读源。"""
import argparse
import csv
import html
import io
import ipaddress
import json
import re
import sys
import urllib.error
import xml.etree.ElementTree as ET
from contextlib import closing
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import candidate_store as cs
import runtime_config as rc
from adapters import date_from_timestamp
from scraper_common import (GateError, check_public_url, clean_text, fetch_public_bytes,
                            https_url, publish_new_file, snapshot_run)

SECTIONS = {
    'review_negative': '负面风险提醒',
    'review_positive': '正面亮点',
    'salary_report': '薪资参考',
    'interview': '面试经验',
    'company_news': '公司动态',
}
TRUST = ('unverified_community', 'public_news', 'official_notice')
COMMUNITY = {'xiaohongshu', 'nowcoder', 'zhihu', 'boss', 'kanzhun'}
SOURCE = re.compile(r'[a-z][a-z0-9_-]{0,39}')
NOTICE = '社区口碑、薪资分享与面经属于待核实外部观点，不替代企业官方公告与正式 JD。'
ALIASES = {
    'company': ('公司', '企业名称'),
    'role_hint': ('岗位', '岗位线索', '方向'),
    'category': ('分类', '类别'),
    'source': ('来源',),
    'trust_level': ('可信度',),
    'title': ('标题',),
    'body': ('正文', '内容'),
    'tags': ('标签',),
    'url': ('链接', '原始链接'),
    'published_date': ('日期', '发布时间'),
}
COLUMNS = {alias.casefold(): field for field, names in ALIASES.items() for alias in (field, *names)}
METADATA = tuple(field for field in ALIASES if field != 'body')
FEED_METADATA = ('company', 'role_hint', 'category', 'source', 'trust_level')
QUERY_SECRETS = {'access_token', 'api_key', 'apikey', 'authorization', 'cookie',
                 'password', 'session', 'sessionid', 'sig', 'signature', 'token'}

SCHEMA = f'''
CREATE TABLE IF NOT EXISTS company_intel (
 intel_key TEXT PRIMARY KEY,
 company TEXT NOT NULL,
 company_norm TEXT NOT NULL,
 role_hint TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL CHECK (category IN {tuple(SECTIONS)!r}),
 source TEXT NOT NULL,
 trust_level TEXT NOT NULL CHECK (trust_level IN {TRUST!r}),
 title TEXT NOT NULL DEFAULT '',
 body TEXT NOT NULL,
 tags TEXT NOT NULL DEFAULT '[]',
 url TEXT NOT NULL DEFAULT '',
 published_date TEXT NOT NULL DEFAULT '',
 raw TEXT NOT NULL,
 first_seen TEXT NOT NULL,
 last_seen TEXT NOT NULL
)
'''
INDEX = 'CREATE INDEX IF NOT EXISTS company_intel_company ON company_intel(company_norm, category)'
FIELDS = ('company', 'company_norm', 'role_hint', 'category', 'source', 'trust_level', 'title',
          'body', 'tags', 'url', 'published_date', 'raw')
UPSERT = (
    'INSERT INTO company_intel (intel_key, ' + ', '.join(FIELDS) + ', first_seen, last_seen) '
    'VALUES (' + ', '.join('?' for _ in range(len(FIELDS) + 3)) + ') '
    'ON CONFLICT(intel_key) DO UPDATE SET '
    + ', '.join(field + '=excluded.' + field for field in (*FIELDS, 'last_seen'))
)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise rc.ConfigError(message)


def _discovery_path(path, roles):
    path = rc.require_local_path(path)
    resolved = rc.require_local_path((roles['discovery_root'] / path).resolve())
    return rc.guard_discovery_target(resolved, roles)


def _workspace(db_path, root):
    roles = rc.load_roles(root, local_only=True)
    db_path = _discovery_path(db_path, roles)
    if not db_path.is_file():
        raise rc.ConfigError('发现库不存在，请先初始化')
    return db_path, roles


def migrate(db_path, *, root=None, rollback=False):
    """Create or drop only the company intelligence table and its index."""
    db_path, _ = _workspace(db_path, root)
    with closing(cs.connect(db_path, root=root)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if rollback:
            db.execute('DROP TABLE IF EXISTS company_intel')
        else:
            db.execute(SCHEMA)
            columns = {row['name']: row for row in db.execute('PRAGMA table_info(company_intel)')}
            keys = [(row['name'], row['type'].upper()) for row in columns.values() if row['pk']]
            if set(columns) != {'intel_key', *FIELDS, 'first_seen', 'last_seen'} or keys != [('intel_key', 'TEXT')]:
                raise rc.ConfigError('既有 company_intel 表结构不兼容')
            db.execute(INDEX)
    return {'status': 'ok', 'db': str(db_path), 'action': 'rollback' if rollback else 'migrate'}


def _text(value, field):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(field + ' 须为文本')
    result = clean_text(value)
    try:
        result.encode('utf-8')
    except UnicodeError:
        raise ValueError(field + ' 包含无效 Unicode') from None
    return result


def _tags(value):
    if isinstance(value, str):
        value = _text(value, 'tags')
        value = json.loads(value) if value.startswith('[') else re.split(r'[,，、;；]', value)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('tags 须为字符串数组或分隔文本')
    return list(dict.fromkeys(tag for tag in (_text(v, 'tags') for v in value) if tag))


def _has_url_credentials(parts):
    return (parts.username is not None or parts.password is not None
            or any(key.casefold() in QUERY_SECRETS for key, _ in parse_qsl(parts.query, keep_blank_values=True)))


def _normalized_url(value):
    if not value or re.search(r'[\s<>"\\\x00-\x1f\x7f]', value):
        return ''
    try:
        parts = urlsplit(value)
        if parts.scheme not in ('http', 'https') or not parts.hostname or _has_url_credentials(parts):
            return ''
        host = parts.hostname.encode('idna').decode('ascii').lower()
        if ':' in host:
            host = '[' + host + ']'
        port = parts.port
        if port is not None and port != (443 if parts.scheme == 'https' else 80):
            host += ':' + str(port)
        return urlunsplit((parts.scheme, host, parts.path or '/', parts.query, ''))
    except (ValueError, UnicodeError):
        return ''


def normalize_item(item, overrides=None, *, default_category=''):
    if not isinstance(item, dict):
        raise ValueError('条目须为对象')
    fields = dict(item, **(overrides or {}))
    fields.setdefault('category', default_category)
    row = {field: _text(fields.get(field), field) for field in ALIASES if field != 'tags'}
    row['company_norm'] = cs.norm(row['company'])
    if not row['company_norm'] or not row['body']:
        raise ValueError('缺少公司或正文')
    row['source'] = row['source'].lower()
    if not SOURCE.fullmatch(row['source']):
        raise ValueError('source 须为 ASCII 来源名')
    if row['category'] not in SECTIONS:
        raise ValueError('category 不在允许的分类中')
    row['trust_level'] = row['trust_level'] or 'unverified_community'
    if row['trust_level'] not in TRUST:
        raise ValueError('trust_level 不在允许的等级中')
    if row['source'] in COMMUNITY and row['trust_level'] != 'unverified_community':
        raise ValueError('社区来源只能标注为 unverified_community')
    row['url'] = _normalized_url(row['url'])
    row['published_date'] = date_from_timestamp(row['published_date'])
    row['tags'] = json.dumps(_tags(fields.get('tags')), ensure_ascii=False)
    row['raw'] = json.dumps(item, ensure_ascii=True)
    if row['url']:
        basis = row['url']
    else:
        digest = cs.sha(row['title'] + '\x00' + row['body'])[:12]
        basis = ':'.join((row['company_norm'], row['category'], digest))
    row['intel_key'] = row['source'] + ':' + basis
    return row


def _ingest(db_path, root, rows):
    inserted = updated = 0
    stamp = cs.now()
    with closing(cs.connect(db_path, root=root)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for row in rows:
            key = row['intel_key']
            existing = db.execute('SELECT 1 FROM company_intel WHERE intel_key=?', (key,)).fetchone()
            db.execute(UPSERT, (key, *(row[field] for field in FIELDS), stamp, stamp))
            if existing:
                updated += 1
            else:
                inserted += 1
    return {'inserted': inserted, 'updated': updated}


def _metadata(args, fields=METADATA):
    return {field: getattr(args, field) for field in fields
            if getattr(args, field, None) is not None}


def _plain_item(text):
    fields = {}
    parts = re.split(r'\r?\n[ \t]*\r?\n', text, maxsplit=1)
    if len(parts) == 2:
        for line in parts[0].splitlines():
            match = re.fullmatch(r'([^:：]+)[:：](.*)', line)
            field = COLUMNS.get(clean_text(match[1]).casefold()) if match else None
            if field not in METADATA:
                fields.clear()
                break
            fields[field] = match[2].strip()
        if fields:
            text = parts[1]
    return dict(fields, body=text)


def _csv_items(text):
    reader = csv.reader(io.StringIO(text, newline=''), strict=True)
    header = next(reader, [])
    if not header:
        raise ValueError('CSV 缺少表头')
    fields = [COLUMNS.get(clean_text(field).casefold()) for field in header]
    for number, values in enumerate(reader, start=2):
        if any(clean_text(value) for value in values):
            yield number, {field: value for field, value in zip(fields, values) if field}


def _json_items(text, *, allow_object):
    items = json.loads(text)
    if isinstance(items, dict) and allow_object:
        items = [items]
    if not isinstance(items, list):
        raise ValueError('JSON 输入须包含情报数组')
    return enumerate(items, start=1)


def _collect(items, normalize, summary):
    rows = []
    for number, item in items:
        summary['items_seen'] += 1
        try:
            rows.append(normalize(item))
        except rc.ConfigError:
            raise
        except ValueError as exc:
            summary['item_errors'].append({'row': number, 'error': str(exc)})
    summary['entries_normalized'] = len(rows)
    return rows


class _FeedTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise GateError('公开 XML feed 禁止 DTD 和实体声明')


def _tag(node):
    return node.tag.rsplit('}', 1)[-1]


def _xml_text(node, *names):
    for name in names:
        for child in node:
            if _tag(child) == name:
                text = ''.join(child.itertext()).strip()
                if text:
                    return text
    return ''


def _xml_link(node, feed_url):
    for child in node:
        if _tag(child) == 'link' and child.get('rel', 'alternate') == 'alternate':
            link = (child.get('href') or child.text or '').strip()
            if link:
                try:
                    return urljoin(feed_url, link)
                except ValueError:
                    return ''
    return ''


def _xml_items(raw, feed_url):
    root = ET.fromstring(raw, parser=ET.XMLParser(target=_FeedTreeBuilder()))
    kind = _tag(root)
    if kind == 'rss':
        channels = [node for node in root if _tag(node) == 'channel']
        if len(channels) != 1:
            raise ValueError('RSS 缺少标准 channel')
        nodes = (node for node in channels[0] if _tag(node) == 'item')
    elif kind == 'RDF':
        nodes = (node for node in root if _tag(node) == 'item')
    elif kind == 'feed':
        nodes = (node for node in root if _tag(node) == 'entry')
    else:
        raise GateError('响应不是公开 RSS 或 Atom feed')
    for number, node in enumerate(nodes, start=1):
        published = _xml_text(node, 'published', 'pubDate', 'updated', 'date')
        if kind != 'feed' and published:
            try:
                published = parsedate_to_datetime(published).date().isoformat()
            except (TypeError, ValueError):
                pass
        yield number, {
            'title': _xml_text(node, 'title'), 'body': _xml_text(node, 'description', 'summary', 'encoded', 'content'),
            'published_date': published, 'url': _xml_link(node, feed_url),
            'tags': [child.get('term') or ''.join(child.itertext()) for child in node if _tag(child) == 'category'],
        }


def _feed_url(url):
    parts = https_url(url)
    if _has_url_credentials(parts):
        raise GateError('公开 feed URL 不允许携带凭据参数')
    host = parts.hostname.rstrip('.').lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if '.' not in host or host.endswith(('.local', '.localhost')):
            raise GateError('公开 feed 须使用公网 HTTPS 地址') from None
    else:
        if not address.is_global:
            raise GateError('公开 feed 须使用公网 HTTPS 地址')


def _feed_trust_level(source, explicit_trust):
    if source in COMMUNITY:
        if explicit_trust not in (None, 'unverified_community'):
            raise rc.ConfigError('社区 feed 只能标注为 unverified_community')
        return 'unverified_community'
    return explicit_trust or 'public_news'


def _normalize_feed_item(item, *, overrides, default_source):
    if not isinstance(item, dict):
        raise ValueError('条目须为对象')
    source = overrides.get('source')
    if source is None:
        source = _text(item.get('source'), 'source').lower() or default_source
    trust = _feed_trust_level(source, overrides.get('trust_level'))
    fields = dict(overrides, source=source, trust_level=trust)
    return normalize_item(item, fields, default_category='company_news')


def _import(args, db_path, roles, stdin):
    input_path = _discovery_path(args.input, roles) if args.input is not None else None
    parent = _discovery_path(args.snapshot_dir or roles['discovery_root'] / 'discovery', roles)
    if input_path is not None and rc.same_path(input_path, db_path):
        raise rc.ConfigError('输入文件不能是发现库')
    overrides = _metadata(args)
    if overrides and args.format != 'text':
        raise rc.ConfigError('显式情报字段只用于 text 导入')
    summary = {'source': 'company_intel', 'action': 'import', 'format': args.format,
               'dry_run': args.dry_run, 'items_seen': 0, 'item_errors': []}
    with snapshot_run(parent, summary) as run_dir:
        if input_path is None:
            stream = sys.stdin if stdin is None else stdin
            raw = getattr(stream, 'buffer', stream).read()
            if isinstance(raw, str):
                raw = raw.encode('utf-8')
        else:
            raw = input_path.read_bytes()
        path = run_dir / ('input.' + {'text': 'txt'}.get(args.format, args.format))
        path.write_bytes(raw)
        summary['raw_file'] = str(path)
        text = raw.decode('utf-8-sig')
        if args.format == 'csv':
            items = _csv_items(text)
        elif args.format == 'text':
            items = [(1, _plain_item(text))]
        else:
            items = _json_items(text, allow_object=True)
        rows = _collect(items, partial(normalize_item, overrides=overrides), summary)
        if not args.dry_run:
            summary['ingest'] = _ingest(db_path, args.root, rows)
    return summary


def _fetch_feed(args, db_path, roles, fetch):
    parent = _discovery_path(args.snapshot_dir or roles['discovery_root'] / 'discovery', roles)
    _feed_url(args.url)
    overrides = _metadata(args, FEED_METADATA)
    if 'source' in overrides:
        source = clean_text(overrides['source']).lower()
        if not SOURCE.fullmatch(source):
            raise rc.ConfigError('--source 须为 ASCII 来源名')
        overrides['source'] = source
        _feed_trust_level(source, overrides.get('trust_level'))
    summary = {'source': 'company_intel', 'action': 'fetch-feed', 'feed_url': args.url,
               'dry_run': args.dry_run, 'items_seen': 0, 'item_errors': []}
    with snapshot_run(parent, summary) as run_dir:
        gate = check_public_url(fetch, args.url, {})
        summary['robots'] = gate
        if gate['status'] != 'ok':
            raise GateError('公开 feed 的 robots.txt 无法核实为规则文本')
        try:
            raw = fetch(args.url)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 407):
                raise GateError('公开 feed 返回访问限制，停止') from exc
            raise
        prefix = raw.removeprefix(b'\xef\xbb\xbf').lstrip()
        is_json = prefix.startswith((b'[', b'{'))
        if not is_json and not clean_text(args.company):
            raise rc.ConfigError('RSS/Atom 拉取须通过 --company 指定公司')
        if is_json:
            items = _json_items(raw.decode('utf-8-sig'), allow_object=False)
        else:
            items = list(_xml_items(raw, args.url))
        path = run_dir / ('feed.json' if is_json else 'feed.xml')
        path.write_bytes(raw)
        summary['raw_file'] = str(path)
        normalize = partial(_normalize_feed_item, overrides=overrides,
                            default_source='other' if is_json else 'rss')
        rows = _collect(items, normalize, summary)
        if not args.dry_run:
            summary['ingest'] = _ingest(db_path, args.root, rows)
    return summary


def _query_intel(db, company='', role='', category=None, source=None):
    filters, parameters = [], []
    for field, value in (('company_norm', cs.norm(company or '')), ('category', category),
                         ('source', (source or '').strip().lower())):
        if value:
            filters.append(field + '=?')
            parameters.append(value)
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''
    sql = ('SELECT * FROM company_intel' + where
           + ' ORDER BY published_date DESC, last_seen DESC, intel_key')
    role = cs.norm(role or '')
    rows = [dict(row) for row in db.execute(sql, parameters) if role in cs.norm(row['role_hint'])]
    for row in rows:
        row['tags'] = json.loads(row['tags'])
    return rows


def _brief(company, role, rows):
    groups = {category: [] for category in SECTIONS}
    for row in rows:
        excerpt = ' '.join(row['body'].split())
        if len(excerpt) > 240:
            excerpt = excerpt[:240].rstrip() + '…'
        item = {key: row[key] for key in ('title', 'role_hint', 'tags', 'source', 'published_date',
                                          'trust_level', 'url')}
        item['body_excerpt'] = excerpt
        groups[row['category']].append(item)
    return {'status': 'ok', 'company': company, 'company_norm': cs.norm(company),
            'role': role or '', 'notice': NOTICE, 'items': groups,
            'counts': {key: len(items) for key, items in groups.items()}}


def company_brief(db, company, role=''):
    rows = _query_intel(db, company, role) if db is not None and cs.norm(company) else []
    return _brief(company, role, rows)


def _md(value):
    flat = ' '.join(value.split())
    return re.sub(r'([\\\x60*_{}\[\]()#+!.|~=-])', r'\\\1', html.escape(flat, quote=False))


def brief_sections(brief, heading='##'):
    lines = [brief['notice'], '']
    if brief['role']:
        lines.extend(['岗位线索 · ' + _md(brief['role']), ''])
    for category, title in SECTIONS.items():
        lines.extend([heading + ' ' + title, ''])
        for item in brief['items'][category]:
            lines.append('- **' + _md(item['title'] or '（无标题）') + '**')
            labels = [item['source'], item['published_date'] or '日期未注明', item['trust_level']]
            if item['role_hint']:
                labels.append(item['role_hint'])
            labels.extend(item['tags'])
            lines.append('  ' + ' · '.join(_md(label) for label in labels))
            lines.append('  ' + _md(item['body_excerpt']))
            link = _normalized_url(item['url'])
            lines.append('  原始链接 <' + link + '>' if link else '  原始链接未提供')
            lines.append('')
        if not brief['items'][category]:
            lines.extend(['暂无条目。', ''])
    return lines


def _write_brief(path, brief):
    lines = ['# ' + _md(brief['company']) + ' · 投前背调与面经', '', *brief_sections(brief)]
    try:
        publish_new_file(path, ('\n'.join(lines).rstrip() + '\n').encode('utf-8'))
    except FileExistsError as exc:
        raise rc.ConfigError('Markdown 导出路径已存在') from exc


def _parser():
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--db', required=True, type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    migration = commands.add_parser('migrate')
    migration.add_argument('--rollback', action='store_true')
    importer = commands.add_parser('import')
    importer.add_argument('--format', required=True, choices=('json', 'csv', 'text'))
    origin = importer.add_mutually_exclusive_group(required=True)
    origin.add_argument('--input', type=Path)
    origin.add_argument('--stdin', action='store_true')
    importer.add_argument('--dry-run', action='store_true')
    feed = commands.add_parser('fetch-feed')
    feed.add_argument('--url', required=True)
    feed.add_argument('--dry-run', action='store_true')
    for command in (importer, feed):
        command.add_argument('--snapshot-dir', type=Path)
        for field in FEED_METADATA if command is feed else METADATA:
            options = {'choices': SECTIONS} if field == 'category' else {}
            if field == 'trust_level':
                options = {'choices': TRUST}
            command.add_argument('--' + field.replace('_', '-'), **options)
    listing = commands.add_parser('list')
    listing.add_argument('--category', choices=SECTIONS)
    listing.add_argument('--source')
    summarizer = commands.add_parser('summary')
    exporter = commands.add_parser('export-md')
    exporter.add_argument('--output', required=True, type=Path)
    for command in (listing, summarizer, exporter):
        command.add_argument('--company', required=command is not listing, type=clean_text)
        command.add_argument('--role', type=clean_text)
    return parser


def run(argv=None, *, fetch=None, stdin=None):
    args = _parser().parse_args(argv)
    if args.command == 'migrate':
        return migrate(args.db, root=args.root, rollback=args.rollback)
    db_path, roles = _workspace(args.db, args.root)
    if args.command == 'import':
        return _import(args, db_path, roles, stdin)
    if args.command == 'fetch-feed':
        return _fetch_feed(args, db_path, roles, fetch_public_bytes if fetch is None else fetch)
    if args.command != 'list' and not cs.norm(args.company):
        raise rc.ConfigError('--company 须为非空公司名')
    output = _discovery_path(args.output, roles) if args.command == 'export-md' else None
    if output is not None and output.exists():
        raise rc.ConfigError('Markdown 导出路径已存在')
    with closing(cs.connect(db_path, root=args.root, read_only=True)) as db:
        rows = _query_intel(db, args.company, args.role, getattr(args, 'category', None),
                            getattr(args, 'source', None))
    if args.command == 'list':
        return {'status': 'ok', 'count': len(rows), 'items': rows}
    brief = _brief(args.company, args.role, rows)
    if output is not None:
        _write_brief(output, brief)
        return {'status': 'ok', 'output': str(output), 'counts': brief['counts']}
    return brief


def main(argv=None, *, fetch=None, stdin=None):
    try:
        summary = run(argv, fetch=fetch, stdin=stdin)
    except (rc.ConfigError, GateError) as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
