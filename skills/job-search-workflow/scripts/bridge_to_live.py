# -*- coding: utf-8 -*-
"""Bridge promoted discovery jobs into the live ledger, one confirmed batch at a time.

Contract (public version):
- Discovery pipelines only ever write the discovery workspace; this script is
  the ONLY cross-database write entry.
- Requires --allow-live plus --note (verbatim human confirmation, >=8 chars).
- Data roles come from preferences.json via runtime_config (single validated
  load point, fail-closed). The source must be inside the discovery workspace
  and the target inside the live root; same-file / alias pairs are refused.
- Reads job_candidates rows with status='promoted' and a non-empty job_key.
- Existing live keys are skipped and reported; live records are never overwritten.
- G13: imported rows always get binding=NULL. Material paths validated in the
  discovery workspace are NOT valid live bindings; the live side must rebuild
  and re-bind before any delivery. Provenance (source copy db, per-key original
  binding sha256) is appended to bridge-log.json next to the copy database.
- Only the jobs table is touched; runs/attempts/delivery tables stay untouched.
- Both database files must already exist (no silent creation on typos).
- If the post-commit log write fails, the result degrades to a structured
  log_warning (committed_unlogged) instead of hiding the committed fact.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_config as rc  # noqa: E402

COLS = ('key', 'identity', 'body', 'jd_hash', 'first_seen', 'updated', 'assessment', 'binding')


def bridge(copy_db, note, allow_live=False, root=None):
    if not allow_live:
        raise rc.ConfigError('bridge writes to the live database require --allow-live')
    if not note or len(str(note).strip()) < 8:
        raise rc.ConfigError('bridge requires the verbatim confirmation note (>=8 chars)')
    roles = rc.load_roles(root)
    live_db = roles['live_root'] / 'workflow.sqlite3'
    copy_db, live_db = rc.guard_bridge_pair(copy_db, live_db, roles, allow_live)
    src = sqlite3.connect(copy_db.as_uri() + '?mode=ro', uri=True)
    src.row_factory = sqlite3.Row
    dst = sqlite3.connect(str(live_db))
    try:
        keys = [r['job_key'] for r in src.execute(
            "SELECT job_key FROM job_candidates WHERE status='promoted' AND job_key IS NOT NULL")]
        inserted, skipped, cleared = [], [], []
        with dst:
            dst.execute('BEGIN IMMEDIATE')
            for key in keys:
                if dst.execute('SELECT 1 FROM jobs WHERE key=?', (key,)).fetchone():
                    skipped.append(key)
                    continue
                row = src.execute('SELECT * FROM jobs WHERE key=?', (key,)).fetchone()
                if row is None:
                    raise rc.ConfigError('copy jobs row missing for promoted candidate: ' + key)
                values = dict((c, row[c]) for c in COLS)
                if row['binding'] is not None:
                    cleared.append({'key': key,
                                    'original_binding_sha256': hashlib.sha256(
                                        row['binding'].encode('utf-8')).hexdigest()})
                values['binding'] = None  # G13: never carry copy-side bindings into live
                dst.execute('INSERT INTO jobs (%s) VALUES (%s)' % (','.join(COLS), ','.join('?' * len(COLS))),
                            tuple(values[c] for c in COLS))
                inserted.append(key)
        log = copy_db.parent / 'bridge-log.json'
        result = {'inserted': inserted, 'skipped_existing': skipped,
                  'binding_cleared': cleared, 'log': str(log)}
        try:
            batches = json.loads(log.read_text(encoding='utf-8')) if log.is_file() else []
            batches.append({'stamp': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                            'note': str(note).strip(), 'source_copy_db': str(copy_db),
                            'inserted': inserted, 'skipped_existing': skipped,
                            'binding_cleared': cleared})
            log.write_text(json.dumps(batches, ensure_ascii=False, indent=1), encoding='utf-8')
        except (OSError, ValueError) as exc:
            result['log_warning'] = {'type': type(exc).__name__, 'committed_unlogged': True,
                                     'inserted': inserted}
        return result
    finally:
        src.close()
        dst.close()


def run(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', required=True, help='discovery copy database (inside discovery_root)')
    p.add_argument('--note', required=True, help='verbatim user confirmation for this batch (>=8 chars)')
    p.add_argument('--allow-live', action='store_true')
    p.add_argument('--root', type=Path, default=None,
                   help='configuration root holding preferences.json (default: JOB_SEARCH_DATA)')
    a = p.parse_args(argv)
    print(json.dumps(bridge(a.db, a.note, a.allow_live, a.root), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        run()
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)