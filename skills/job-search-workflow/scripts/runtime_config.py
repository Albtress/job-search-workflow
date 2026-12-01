# -*- coding: utf-8 -*-
"""Data-root roles and confirmed mail endpoints: single load/validate point (P1-2).

Role-isolation semantics (public contract):
- Automated discovery / triage pipelines may only write inside the configured
  discovery workspace; the live root and everything under it are reserved for
  the corresponding live entries.
- Cross-database writes happen only through the bridge entry, which requires
  an explicit allow flag plus a human confirmation note.
- Fail-closed: missing / empty / conflicting role configuration raises before
  any database is created or any network action happens. Guards are enforced
  inside this module, not left to caller-supplied ad-hoc arguments.

Path comparison defeats: raw subpaths, case differences (Windows), ``.``/``..``
normalization, symlinks / junctions (realpath) and hardlinks / same-file aliases
(os.path.samefile when both exist).

Mail endpoint confirmation is stored SEPARATELY from business configuration
(job content / model output never feeds it). One account credential serves
SMTP and IMAP; it is bound to the username plus both confirmed hosts recorded
at save time, checked per protocol. A changed endpoint requires re-confirmation
and re-saved credentials before any read or send.
"""
import json
import os
from pathlib import Path, PureWindowsPath

DEFAULT_ROOT = Path(os.environ.get('JOB_SEARCH_DATA') or Path.home() / '.local/share/job-search-workflow')


class ConfigError(ValueError):
    """Fail-closed configuration / guard violation."""


def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def same_path(a, b):
    """True when two paths denote the same location (case/normalization/links)."""
    a, b = Path(a), Path(b)
    ra = os.path.normcase(os.path.realpath(str(a)))
    rb = os.path.normcase(os.path.realpath(str(b)))
    if ra == rb:
        return True
    if a.exists() and b.exists():
        try:
            return os.path.samefile(str(a), str(b))
        except OSError:
            return False
    return False


def within(path, root):
    """True when path equals root or resolves to a location inside root."""
    path, root = Path(path), Path(root)
    if same_path(path, root):
        return True
    rp = os.path.normcase(os.path.realpath(str(path)))
    rr = os.path.normcase(os.path.realpath(str(root)))
    return rp.startswith(os.path.join(rr, ""))


def require_local_path(value):
    """Reject UNC paths and Windows device or alternate-stream names before resolving."""
    path = Path(value)
    windows = PureWindowsPath(value)
    if (str(value).startswith(('\\\\', '//')) or windows.anchor.startswith('\\\\')
            or any(PureWindowsPath(part).is_reserved() or ':' in part
                   for part in windows.parts if part != windows.anchor)):
        raise ConfigError('只允许本机普通文件路径，禁止 UNC 或 Windows 保留名称')
    return path


def load_roles(root=None, *, local_only=False):
    """Load and validate data_roles from preferences.json. Fail-closed.

    Returns {'live_root': Path, 'discovery_root': Path}. Both must be declared,
    non-empty, distinct, and neither nested inside the other.
    """
    root = Path(root) if root is not None else DEFAULT_ROOT
    if local_only:
        root = require_local_path(require_local_path(root).resolve())
    prefs_path = root / 'preferences.json'
    if local_only:
        prefs_path = require_local_path(prefs_path.resolve())
    if not prefs_path.is_file():
        raise ConfigError('missing preferences.json; configure data_roles before any run: ' + str(root))
    roles = (_read_json(prefs_path).get('data_roles') or {})
    live, disc = roles.get('live_root'), roles.get('discovery_root')
    if not isinstance(live, str) or not live.strip():
        raise ConfigError('data_roles.live_root not declared; discovery guard would be unsafe (fail-closed)')
    if not isinstance(disc, str) or not disc.strip():
        raise ConfigError('data_roles.discovery_root not declared; discovery guard would be unsafe (fail-closed)')
    live, disc = Path(live.strip()), Path(disc.strip())
    if local_only:
        live = require_local_path(require_local_path(live).resolve())
        disc = require_local_path(require_local_path(disc).resolve())
    if same_path(live, disc):
        raise ConfigError('data_roles.live_root and discovery_root must be distinct locations')
    if within(live, disc) or within(disc, live):
        raise ConfigError('data_roles roots must not be nested inside each other')
    return {'live_root': live, 'discovery_root': disc}


def is_live_target(path, roles):
    """Recognize the live workspace and aliases of its primary ledger."""
    live_root = roles['live_root']
    return within(path, live_root) or same_path(path, live_root / 'workflow.sqlite3')


def guard_discovery_target(path, roles):
    """Only permit paths inside the configured discovery workspace."""
    path = Path(path)
    if is_live_target(path, roles):
        raise ConfigError('discovery pipeline refused a path in the live role: ' + str(path))
    if not within(path, roles['discovery_root']):
        raise ConfigError('候选台账或发现产物必须位于data_roles.discovery_root内：' + str(path))
    return path


def guard_bridge_pair(copy_db, live_db, roles, allow_live):
    """Bridge: copy must live in the discovery workspace, target in the live root.

    Requires explicit allow_live; refuses same-file pairs and cross-role paths.
    """
    if not allow_live:
        raise ConfigError('bridge writes to the live database require an explicit allow flag')
    copy_db, live_db = Path(copy_db), Path(live_db)
    if not within(copy_db, roles['discovery_root']):
        raise ConfigError('bridge source must be inside the discovery workspace: ' + str(copy_db))
    if not within(live_db, roles['live_root']):
        raise ConfigError('bridge target must be inside the live root: ' + str(live_db))
    if same_path(copy_db, live_db):
        raise ConfigError('bridge source and target must not be the same file')
    if not copy_db.is_file():
        raise ConfigError('bridge source database does not exist: ' + str(copy_db))
    if not live_db.is_file():
        raise ConfigError('bridge target database does not exist (refusing to create silently): ' + str(live_db))
    return copy_db, live_db


def load_mail_confirmation(root=None):
    """User-confirmed mail endpoints, stored apart from business configuration.

    File: <root>/private/mail-endpoint.json, written only by an interactive
    confirmation step. Missing/invalid -> fail-closed for any mail operation.
    """
    root = Path(root) if root is not None else DEFAULT_ROOT
    path = root / 'private' / 'mail-endpoint.json'
    if not path.is_file():
        raise ConfigError('mail endpoint not confirmed; run the interactive mail setup first')
    conf = _read_json(path)
    if conf.get('confirmed') is not True:
        raise ConfigError('mail endpoint confirmation flag missing or false')
    for section in ('smtp', 'imap'):
        entry = conf.get(section) or {}
        host, user, port = entry.get('host'), entry.get('username'), entry.get('port')
        if not isinstance(host, str) or not host.strip():
            raise ConfigError('confirmed mail endpoint missing host: ' + section)
        if not isinstance(user, str) or not user.strip():
            raise ConfigError('confirmed mail endpoint missing username: ' + section)
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ConfigError('confirmed mail endpoint invalid port: ' + section)
    return conf


def imap_endpoint(root, account):
    """Resolve the confirmed IMAP endpoint and check business-config consistency.

    Single point shared by inbox reading and Sent-copy writing. Port 993
    (implicit TLS) is a code-level requirement, not a configuration option.
    """
    imap = account.get('imap', {})
    if not imap.get('enabled', False):
        raise ConfigError('imap_not_enabled')
    confirmed = load_mail_confirmation(root)['imap']
    if confirmed['port'] != 993:
        raise ConfigError('implicit_tls_imap_port_993_required')
    if account.get('sender') != confirmed['username']:
        raise ConfigError('sender_differs_from_confirmed_endpoint')
    if imap.get('host') and imap['host'] != confirmed['host']:
        raise ConfigError('prefs_imap_host_differs_from_confirmed')
    return confirmed


def check_plan_endpoint(plan_transport, root):
    """A prepared plan's SMTP transport must still match the confirmed endpoint.

    Inherits the existing host/port/sender plan binding and extends it to the
    user-confirmed configuration: after an endpoint change, old plans are
    refused until re-prepared and re-authorized.
    """
    smtp = load_mail_confirmation(root)['smtp']
    expected = {'host': smtp['host'], 'port': smtp['port'], 'sender': smtp['username']}
    if plan_transport != expected:
        raise ConfigError('mail endpoint changed since plan preparation; re-prepare and re-authorize')
    return True


def check_credential_binding(secret_path, host, username, protocol='smtp'):
    """Credentials are usable only for the confirmed endpoint pair recorded at save time.

    One account credential serves both SMTP and IMAP; the binding metadata sits
    next to the DPAPI blob (<name>.endpoint.json), records the username plus
    both confirmed hosts, and is written by the interactive setup, never by job
    content or model output. The host is checked per protocol.
    """
    if protocol not in ('smtp', 'imap'):
        raise ConfigError('unknown mail protocol for credential binding: ' + str(protocol))
    secret_path = Path(secret_path)
    meta_path = secret_path.with_suffix(secret_path.suffix + '.endpoint.json')
    if not meta_path.is_file():
        raise ConfigError('credential has no endpoint binding; re-run mail setup: ' + str(secret_path))
    meta = _read_json(meta_path)
    if meta.get('username') != username or meta.get(protocol + '_host') != host:
        raise ConfigError('credential endpoint binding does not match the confirmed configuration; '
                          'endpoint changes require re-confirmation and re-saved credentials')
    return True
