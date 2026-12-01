# -*- coding: utf-8 -*-
"""Shared read-only HTTP, robots and snapshot helpers for discovery sources."""
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

UA = 'QoderJobSearch/0.1 (personal job-search workflow; low-frequency read-only)'
MAX_ATTEMPTS = 6
TIMEOUT = 30
ZERO_WIDTH = re.compile('[\u200b-\u200f\u2060\ufeff\xad]')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
UNRESERVED = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~'


class GateError(ValueError):
    """robots/护栏拦截：停止运行，退出码2。"""


def clean_text(value):
    """隐藏文本清洗：零宽字符与控制字符（保留换行/制表符），NFKC 不做（保留原文语义）。"""
    text = '' if value is None else str(value)
    text = ZERO_WIDTH.sub('', text)
    text = CONTROL.sub('', text)
    return text.strip()


def joined(value):
    """str|list 统一为文本；列表逐项清洗后换行连接。"""
    if isinstance(value, list):
        return '\n'.join(clean_text(v) for v in value if clean_text(v))
    return clean_text(value)


_SSL_CTX = None


def _new_ssl_context():
    """优先使用 certifi CA 束，无 certifi 时使用系统默认信任根。"""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _real_urlopen(req, timeout, *, gated=False, context=None):
    """真实网络入口，始终验证证书与主机名。"""
    global _SSL_CTX
    if context is None:
        if _SSL_CTX is None:
            _SSL_CTX = _new_ssl_context()
        context = _SSL_CTX
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise GateError('发现源必须验证 TLS 证书和主机名')
    https_url(req.full_url)
    if not gated:
        return urllib.request.urlopen(req, timeout=timeout, context=context)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _DiscoveryRedirect(robots=urllib.parse.urlsplit(req.full_url).path == '/robots.txt'))
    return opener.open(req, timeout=timeout)


def https_url(url):
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise GateError('发现源 HTTPS URL 无效') from None
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment
            or '\\' in url or any(ord(ch) <= 32 for ch in url)):
        raise GateError('发现源只允许无凭据、无片段的 HTTPS URL')
    return parsed


class _DiscoveryRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5
    max_repeats = 5

    def __init__(self, robots):
        self.robots = robots

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.robots:
            raise GateError('岗位接口发生重定向，停止并核对公开 URL')
        https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_public_bytes(url, *, sleep=time.sleep):
    """运行入口仅抓取已经过门禁的 HTTPS 目标，岗位请求遇到重定向即停。"""
    return fetch_bytes(url, urlopen=lambda req, timeout: _real_urlopen(req, timeout, gated=True),
                       sleep=sleep)


def fetch_bytes(url, urlopen=None, sleep=time.sleep,
                attempts=MAX_ATTEMPTS, timeout=TIMEOUT, *, ua=UA):
    """只读 GET，诚实 UA；429/5xx/网络错误指数退避，总尝试≤attempts；4xx(除429)不重试。"""
    if urlopen is None:
        urlopen = _real_urlopen
    if attempts < 1:
        raise ValueError('attempts 须为正数')
    req = urllib.request.Request(url, headers={'User-Agent': ua, 'Accept': 'application/json'})
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt == attempts:
                raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == attempts:
                raise
        sleep(min(2 ** (attempt - 1), 30))


def _ua_product_token(value):
    """RFC 9309 §2.2.1产品token：UA值按'/'或空白切分取首段并归一大小写。
    组匹配用token**相等**，不用任意子串包含——NotQoderJobSearch/QoderJobSearchBot
    等其他完整产品名不得因包含本产品名而被误当专属组。"""
    return re.split(r'[/\s]+', str(value).strip(), maxsplit=1)[0].lower()


def parse_robots(text, ua='qoderjobsearch'):
    """robots 解析（依据 RFC 9309 §2.1/§2.2.1/§2.2.3）：
    - 连续多个User-agent行属于**同一组**；规则行之后再次出现User-agent才开新组。
    - **先选适用组，再返回该组规则**（§2.2.1）：组内任一UA的产品token与本UA产品token
      相等（大小写归一，支持name/version形式）即为匹配专属组；存在匹配专属组时只遵循
      专属组（多个匹配专属组可合并），忽略'*'通用组——通用组的Allow不得覆盖专属组的
      Disallow；没有专属组时才回退到'*'组。旧"并集宁多拦"与"子串包含"口径均已废弃。"""
    groups, uas, rules, seen_rule = [], [], [], False
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or ':' not in line:
            continue
        key, _, value = line.partition(':')
        key, value = key.strip().lower(), value.strip()
        if key == 'user-agent':
            if seen_rule:          # 已有规则行→新组开始
                groups.append((uas, rules))
                uas, rules, seen_rule = [], [], False
            uas.append(value.lower())
        elif key in ('allow', 'disallow') and uas:
            rules.append((key, value))
            seen_rule = True
    if uas:
        groups.append((uas, rules))
    ua_token = _ua_product_token(ua)
    specific = [rules for grp, rules in groups if any(_ua_product_token(a) == ua_token for a in grp)]
    if specific:
        return [rule for rules in specific for rule in rules]
    return [rule for grp, rules in groups if '*' in grp for rule in rules]


def _normalized_path(value):
    encoded = urllib.parse.quote(value, safe=":/?[]@!$&'()*+,;=~%")
    def decode_unreserved(match):
        char = chr(int(match[0][1:], 16))
        return char if char in UNRESERVED else match[0].upper()
    return re.sub(r'%[0-9a-fA-F]{2}', decode_unreserved, encoded)


def rule_matches(value, path):
    """RFC 9309 §2.2.3 路径模式：'*'匹配任意序列（含空），结尾'$'锚定路径结束，
    其余字符按字面（大小写敏感）；规则从路径起点前缀匹配。空值不匹配任何路径。"""
    if not value:
        return False
    anchored = value.endswith('$')
    body = _normalized_path(value[:-1] if anchored else value)
    pattern = '.*'.join(re.escape(part) for part in body.split('*'))
    target = _normalized_path(path).replace('*', '%2A').replace('$', '%24')
    return re.match(pattern + (r'\Z' if anchored else ''), target) is not None


def robots_gate(fetch, base_url, check_path, ua=UA):
    """检查目标路径及可选查询串。HTML 单独报告，由调用者决定是否拒绝。
    命中判定用rule_matches（支持*/$）；多条命中取**最长规则**，同长度Allow优先
    （RFC 9309最具体规则优先的通行实现），不再用裸startswith。"""
    try:
        raw = fetch(base_url.rstrip('/') + '/robots.txt')
    except Exception as exc:
        raise GateError('robots.txt 获取失败，无法确认门禁，停止：' + str(exc)) from exc
    text = raw.decode('utf-8-sig', errors='replace')
    if text.lstrip()[:1] == '<' or '<html' in text[:500].lower():
        return {'status': 'no_directives_html',
                'note': 'robots.txt 返回 HTML，无机器可读指令'}
    rules = parse_robots(text, ua=ua)   # 按实际请求 UA 的产品 token 选组
    matched = [(key, value, len(_normalized_path(value))) for key, value in rules
               if check_path != '/robots.txt' and rule_matches(value, check_path)]
    if matched:
        longest = max(length for _, _, length in matched)
        top = {key for key, _, length in matched if length == longest}
        if 'disallow' in top and 'allow' not in top:
            hit = next(value for key, value, length in matched if key == 'disallow' and length == longest)
            raise GateError('robots.txt Disallow 命中 ' + check_path + '（规则：' + hit + '），停止')
    return {'status': 'ok', 'rules_applied': len(rules)}


def check_public_url(fetch, url, robots_cache):
    """同一轮共享每个 origin 的 robots 响应，逐个检查实际请求目标。"""
    parsed = https_url(url)
    if parsed.path == '/robots.txt':
        raise GateError('岗位数据 URL 不得指向 robots.txt')
    base = parsed.scheme + '://' + parsed.netloc
    target = parsed.path or '/'
    if parsed.query:
        target += '?' + parsed.query

    def fetch_robots(robots_url):
        if robots_url not in robots_cache:
            robots_cache[robots_url] = fetch(robots_url)
        return robots_cache[robots_url]

    return robots_gate(fetch_robots, base, target)


@contextmanager
def snapshot_run(parent, summary):
    """调用者先验证 parent 在 discovery_root 内。即使抓取失败也写入运行摘要。"""
    started = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    parent.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix=summary['source'] + '-' + started + '-', dir=parent))
    summary.update(started_at=started, snapshot_dir=str(run_dir))
    try:
        yield run_dir
    except Exception as exc:
        summary.update(status='blocked' if isinstance(exc, GateError) else 'failed',
                       error_type=type(exc).__name__)
        raise
    else:
        summary['status'] = 'ok'
    finally:
        (run_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                             encoding='utf-8')


def publish_new_file(path, payload):
    """Atomically publish bytes without overwriting an existing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.discovery-', suffix='.tmp',
                                     delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(payload)
            file.close()
            if os.name == 'nt':
                temporary.rename(path)
            else:
                os.link(temporary, path)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)
