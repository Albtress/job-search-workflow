"""迁移脚本：在既有 workflow.sqlite3 上只增三张扩展表；--rollback 只删新表。

安全边界：
- 角色护栏（runtime_config.data_roles）：默认只允许 discovery 工作区内的库；
  正式根内目标须 --allow-live（用户明确确认后使用）；配置缺失/冲突 fail-closed。
- 前后比对旧表行数+内容+结构指纹，任何旧数据变化即报错。
- 幂等：重复 migrate 不产生副作用。
"""
import argparse
import json
import sys
from pathlib import Path

from candidate_store import _force_utf8_output, migrate


def main():
    _force_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--root', type=Path, default=None,
                        help='数据根（读取preferences.json的data_roles；缺省取runtime_config.DEFAULT_ROOT）')
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('--allow-live', action='store_true',
                        help='操作正式库（仅在用户明确确认切换后使用）')
    args = parser.parse_args()
    try:
        out = migrate(args.db, rollback=args.rollback, allow_live=args.allow_live, root=args.root)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())