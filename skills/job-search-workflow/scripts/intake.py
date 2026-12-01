# -*- coding: utf-8 -*-
"""离线导入人工采集的岗位，保留原始快照并去重写入发现库。"""
import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import candidate_store as cs
import runtime_config as rc
from adapters import date_from_timestamp, entry, filter_links, source_id_or_alias
from discovery_cron import hard_queue
from scraper_common import clean_text, snapshot_run

ALIASES = {
    'company': ('公司', '企业名称', '企业', 'company name'),
    'title': ('岗位', '岗位名称', '职位名称', '职位', 'job title'),
    'city': ('城市', '工作地点', '地点', 'location'),
    'batch': ('届别', '招聘批次'),
    'salary_raw': ('薪资', '月薪', 'salary'),
    'degree': ('学历', '学历要求'),
    'deadline': ('截止时间', '截止日期'),
    'job_type': ('岗位类型', '招聘类型'),
    'url': ('岗位链接', '官网链接', '链接'),
    'apply_link': ('投递链接', '网申链接', '投递邮箱'),
    'jd_text': ('岗位描述', '岗位职责', '任职要求', '职位描述', 'JD', 'description', 'requirements'),
    'source_id': ('岗位编号', '招聘编号', 'id'),
    'update_date': ('更新日期', '发布时间'),
    'content_kind': (),
}
COLUMNS = {name.casefold(): field for field, aliases in ALIASES.items() for name in (field, *aliases)}
METADATA = {field: 'salary' if field == 'salary_raw' else field.replace('_', '-')
            for field in ALIASES if field not in ('jd_text', 'content_kind')}
SOURCE_LABEL = re.compile(r'manual_[a-z0-9][a-z0-9_]{0,31}')
EMAIL = re.compile(r'[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise rc.ConfigError(message)


def _discovery_path(path, roles):
    target = roles['discovery_root'] / path
    if target.anchor.startswith(('\\\\', '//')) or target.is_reserved():
        raise rc.ConfigError('人工导入只接受本机普通文件路径')
    return rc.guard_discovery_target(target.resolve(), roles)


def _columns(path):
    if path is None:
        return COLUMNS
    try:
        custom = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise rc.ConfigError('无法读取 --column-map，须提供 UTF-8 JSON 字典') from exc
    if not isinstance(custom, dict):
        raise rc.ConfigError('--column-map 须为列名到候选字段的 JSON 字典')
    columns = dict(COLUMNS)
    for label, field in custom.items():
        name = clean_text(label).casefold()
        if not name or not isinstance(field, str) or field not in ALIASES:
            raise rc.ConfigError('--column-map 的列名须非空，映射值须为候选字段名')
        columns[name] = field
    return columns


def _csv_items(text, columns):
    reader = csv.reader(io.StringIO(text, newline=''), strict=True)
    header = next(reader, [])
    if not header:
        raise ValueError('CSV 缺少表头')
    fields = [columns.get(clean_text(name).casefold()) for name in header]
    for row_number, values in enumerate(reader, start=2):
        if not any(clean_text(value) for value in values):
            continue
        row, descriptions = {}, []
        for field, value in zip(fields, values):
            if field and clean_text(value):
                if field == 'jd_text':
                    descriptions.append(value)
                else:
                    row.setdefault(field, value)
        row['jd_text'] = descriptions
        yield row_number, row


def _text_item(text, metadata):
    fields = {}
    parts = re.split(r'\r?\n[ \t]*\r?\n', text, maxsplit=1)
    if len(parts) == 2:
        header, body = parts
        for line in header.splitlines():
            match = re.fullmatch(r'([^:：]+)[:：](.*)', line)
            field = COLUMNS.get(clean_text(match[1]).casefold()) if match else None
            if field not in METADATA:
                fields.clear()
                break
            fields[field] = match[2]
        if fields:
            text = body
    fields.update(metadata)
    return dict(fields, jd_text=text)


def _items(fmt, text, columns, metadata):
    if fmt == 'csv':
        return _csv_items(text, columns)
    if fmt == 'text':
        return [(1, _text_item(text, metadata))]
    rows = json.loads(text)
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise ValueError('JSON 须为岗位对象或数组')
    return enumerate(rows, start=1)


def _normalize(item, source):
    if not isinstance(item, dict):
        raise ValueError('条目不是对象')
    row = entry(source, dict(item, source_id=source_id_or_alias(item)), require_source_id=False)
    for field in ('update_date', 'deadline'):
        row[field] = date_from_timestamp(row[field])
    if EMAIL.fullmatch(row['apply_link']):
        row['apply_link'] = 'mailto:' + row['apply_link']
    filter_links(row)
    for value in row.values():
        value.encode('utf-8')
    return row


def _export_feed(path, entries):
    """发布完整文件，已有目标始终保留。"""
    payload = (json.dumps(entries, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.intake-', suffix='.tmp',
                                     delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(payload)
            file.close()
            if os.name == 'nt':
                temporary.rename(path)  # Windows rename refuses an existing target.
            else:
                os.link(temporary, path)
        except FileExistsError as exc:
            raise rc.ConfigError('--export-feed 须使用尚不存在的文件路径') from exc
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


def run(argv=None, stdin=None):
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--format', required=True, choices=('csv', 'json', 'text'))
    parser.add_argument('--source-label', required=True, help='manual_ 开头的来源名')
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument('--input', type=Path)
    origin.add_argument('--stdin', action='store_true')
    parser.add_argument('--column-map', type=Path)
    parser.add_argument('--snapshot-dir', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--run-triage', action='store_true')
    parser.add_argument('--export-feed', type=Path)
    for field, option in METADATA.items():
        parser.add_argument('--' + option, dest=field)
    args = parser.parse_args(argv)
    source = args.source_label.strip().lower()
    if not SOURCE_LABEL.fullmatch(source):
        raise rc.ConfigError('--source-label 须使用 manual_ 开头的 ASCII 来源名')
    metadata = {field: getattr(args, field) for field in METADATA if getattr(args, field) is not None}
    if (metadata and args.format != 'text') or (args.column_map is not None and args.format != 'csv'):
        raise rc.ConfigError('显式岗位字段只用于 text，--column-map 只用于 csv')

    roles = rc.load_roles(args.root)
    db = _discovery_path(args.db, roles)
    parent = _discovery_path(args.snapshot_dir or db.parent / 'discovery', roles)
    input_path = _discovery_path(args.input, roles) if args.input is not None else None
    map_path = _discovery_path(args.column_map, roles) if args.column_map is not None else None
    export = _discovery_path(args.export_feed, roles) if args.export_feed is not None else None
    if not args.dry_run and not db.is_file():
        raise rc.ConfigError('发现库不存在，请先初始化并运行 migrate.py')
    if parent.exists() and not parent.is_dir():
        raise rc.ConfigError('--snapshot-dir 须为目录路径')
    if any(path is not None and rc.same_path(path, db) for path in (input_path, map_path, export)):
        raise rc.ConfigError('输入、映射和导出路径须与发现库不同')
    if export is not None and export.exists():
        raise rc.ConfigError('--export-feed 须使用尚不存在的文件路径')
    columns = _columns(map_path)

    summary = {'source': source, 'format': args.format, 'db': str(db), 'dry_run': args.dry_run,
               'officially_verified': False, 'items_seen': 0, 'entries_normalized': 0, 'item_errors': []}
    with snapshot_run(parent, summary) as run_dir:
        if input_path is not None:
            raw = input_path.read_bytes()
        else:
            stream = sys.stdin if stdin is None else stdin
            raw = getattr(stream, 'buffer', stream).read()
            if isinstance(raw, str):
                raw = raw.encode('utf-8')
        raw_path = run_dir / ('input.' + {'text': 'txt'}.get(args.format, args.format))
        raw_path.write_bytes(raw)
        summary['raw_file'] = str(raw_path)

        entries = []
        for number, item in _items(args.format, raw.decode('utf-8-sig'), columns, metadata):
            summary['items_seen'] += 1
            try:
                entries.append(_normalize(item, source))
            except ValueError as exc:
                summary['item_errors'].append({'row': number, 'error': str(exc)})
        summary['entries_normalized'] = len(entries)

        if export is not None:
            _export_feed(export, entries)
            summary['export_feed'] = str(export)
        if not args.dry_run:
            store = cs.CandidateStore(db, root=args.root)
            try:
                summary['ingest'] = store.ingest(entries)
                summary['sweep'] = store.sweep()
                summary['stats'] = store.stats()
            finally:
                store.close()
            if args.run_triage:
                _, summary['triage'], _ = hard_queue(db, args.root)
    return summary


def main(argv=None):
    try:
        summary = run(argv)
    except rc.ConfigError as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
