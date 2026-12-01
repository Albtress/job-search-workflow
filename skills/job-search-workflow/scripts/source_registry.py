"""Run registered discovery sources with guarded snapshots and optional ingestion."""
import argparse
import json
import sys
from pathlib import Path

import candidate_store as cs
import runtime_config as rc
from adapters import greenhouse_ats, json_feed, offerio
from scraper_common import GateError, fetch_public_bytes, snapshot_run

ADAPTERS = {adapter.SOURCE: adapter for adapter in (offerio, greenhouse_ats, json_feed)}
DEFAULT_SOURCE = offerio.SOURCE
OFFERIO_OPTIONS = ('query', 'job_type', 'max_pages', 'page_size')


def discovery_config(root):
    prefs = json.loads((Path(root) / 'preferences.json').read_text(encoding='utf-8-sig'))
    config = prefs.get('discovery', {})
    if not isinstance(config, dict) or not isinstance(config.get('source_options', {}), dict):
        raise rc.ConfigError('discovery 和 discovery.source_options 须为 JSON 对象')
    return config


def enabled_sources(root, cli_sources=None):
    config = discovery_config(root)
    sources = config.get('sources', [DEFAULT_SOURCE]) if cli_sources is None else cli_sources.split(',')
    if not isinstance(sources, list) or not sources or not all(isinstance(name, str) for name in sources):
        raise rc.ConfigError('发现源须为非空名称列表')
    sources = list(dict.fromkeys(name.strip() for name in sources))
    if any(name not in ADAPTERS for name in sources):
        raise rc.ConfigError('未知发现源。可用源：' + ', '.join(ADAPTERS))
    return sources


def run_source(source, root, *, db=None, snapshot_dir=None, overrides=None, fetch=None):
    """Return (entries, summary). With no db, collect and snapshot without ingestion."""
    adapter = ADAPTERS.get(source)
    if adapter is None:
        raise rc.ConfigError('未知发现源')
    roles = rc.load_roles(root)
    parent = roles['discovery_root']
    if db is not None:
        db = rc.guard_discovery_target(Path(db).resolve(), roles)
        if not db.is_file():
            raise rc.ConfigError('发现库不存在，请先初始化并运行 migrate.py')
        parent = db.parent
    parent = rc.guard_discovery_target(Path(snapshot_dir or parent / 'discovery').resolve(), roles)
    summary = {'source': source, 'robots': [], 'pages_fetched': 0, 'items_seen': 0,
               'entries_normalized': 0, 'item_errors': []}
    if db is not None:
        summary['db'] = str(db)
    with snapshot_run(parent, summary) as run_dir:
        options = discovery_config(root).get('source_options', {}).get(source, {})
        if not isinstance(options, dict):
            raise ValueError('源参数须为 JSON 对象')
        options = dict(options, **(overrides or {}))
        entries = adapter.crawl(fetch or fetch_public_bytes, options, run_dir, summary, roles)
        if any(row.keys() != set(cs.ENTRY_FIELDS) or row['source'] != source for row in entries):
            raise ValueError('适配器输出违反 ENTRY_FIELDS 契约')
        summary['entries_normalized'] = len(entries)
        if db is not None:
            store = cs.CandidateStore(db, root=root)
            try:
                summary['ingest'] = store.ingest(entries)
                summary['sweep'] = store.sweep()
                summary['stats'] = store.stats()
            finally:
                store.close()
    return entries, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, choices=ADAPTERS)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--query')
    parser.add_argument('--job-type')
    parser.add_argument('--max-pages', type=int)
    parser.add_argument('--page-size', type=int)
    args = parser.parse_args(argv)
    overrides = {key: getattr(args, key) for key in OFFERIO_OPTIONS if getattr(args, key) is not None}
    try:
        _, summary = run_source(args.source, args.root, db=args.db, overrides=overrides)
    except (GateError, rc.ConfigError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
