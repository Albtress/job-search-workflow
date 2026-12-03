"""Build a deterministic ZIP from the text files named in MANIFEST."""
import argparse
import stat
from pathlib import Path, PurePosixPath
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / 'MANIFEST'
FIXED_TIMESTAMP = (2026, 1, 1, 0, 0, 0)
TEXT_SUFFIXES = {'.cjs', '.json', '.md', '.py', '.txt', '.yml'}
TEXT_NAMES = {'.gitattributes', '.gitignore', 'LICENSE', 'MANIFEST'}
RUNTIME_NAMES = {
    '.git', '.env', '.venv', '__pycache__', 'testenv', 'dev', 'data', 'private',
    'outbox', 'resumes', 'research', 'browser-profile', 'workflow-data',
    'preferences.json', 'mail-endpoint.json', 'evidence.json',
}
PREFERENCES_TEMPLATE = 'skills/job-search-workflow/assets/preferences.json'


def manifest_paths(root=ROOT):
    entries = (root / MANIFEST.name).read_text(encoding='utf-8').splitlines()
    paths = sorted(line.strip() for line in entries if line.strip() and not line.startswith('#'))
    if len(paths) != len({path.casefold() for path in paths}):
        raise ValueError('MANIFEST contains duplicate paths')
    if not TEXT_NAMES <= set(paths):
        raise ValueError('MANIFEST is missing required release files')

    for name in paths:
        path = PurePosixPath(name)
        if path.is_absolute() or path.as_posix() != name or '\\' in name or ':' in name or '..' in path.parts:
            raise ValueError('Invalid release path: ' + name)
        if name != PREFERENCES_TEMPLATE and RUNTIME_NAMES.intersection(p.lower() for p in path.parts):
            raise ValueError('Runtime path is forbidden: ' + name)
        if name not in TEXT_NAMES and path.suffix.lower() not in TEXT_SUFFIXES:
            raise ValueError('Only known text file types may be shipped: ' + name)
    return paths


def read_member(root, name):
    source = root / name
    if not source.is_file() or source.resolve() != source:
        raise ValueError('Missing file or linked member: ' + name)
    data = source.read_bytes()
    content = data.decode('utf-8')
    if any(ord(char) < 32 and char not in '\t\n\r' for char in content):
        raise ValueError('Binary data is forbidden: ' + name)
    return data.replace(b'\r\n', b'\n')


SKILL_PREFIX = 'skills/job-search-workflow/'
SKILL_ROOT_EXTRAS = ('LICENSE', 'DISCLAIMER.md')


def build(output, root=ROOT, *, skill_only=False):
    root = root.resolve()
    members = []
    for name in manifest_paths(root):
        if skill_only:
            if name.startswith(SKILL_PREFIX):
                arcname = name[len(SKILL_PREFIX):]
            elif name in SKILL_ROOT_EXTRAS:
                arcname = name
            else:
                continue
        else:
            arcname = name
        members.append((arcname, read_member(root, name)))
    with ZipFile(output, 'x', compression=ZIP_STORED) as archive:
        for arcname, data in members:
            info = ZipInfo(filename=arcname, date_time=FIXED_TIMESTAMP)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, data)
    return len(members)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='Path for a new ZIP archive')
    parser.add_argument('--skill-only', action='store_true',
                        help='Package only the installable skill directory with SKILL.md at ZIP root')
    args = parser.parse_args()
    try:
        count = build(args.output, skill_only=args.skill_only)
    except (ValueError, OSError) as exc:
        parser.exit(1, str(exc) + '\n')
    print(f'{count} files -> {args.output}')


if __name__ == '__main__':
    main()
