# -*- coding: utf-8 -*-
"""纯 Python 发现管线，支持手动触发。

管线：按源抓取（各自子进程和超时）→去重入库/清扫→
硬门槛triage（纯Python，**不调用任何评分器/LLM**）→待审队列落盘。
wake_llm 判定：以"通过硬门槛且评估缓存未命中的待评分候选>0"为准
（复用triage.cache_hit同一缓存语义，含历史遗留未评分与JD/规则更新失配），
本轮新增统计（new_candidates/new_passed_hard）单列供观察；无待评分候选则静默零额度退出。
cron本身永不评分、永不投递、永不触碰凭据。

入口必须显式 --mode discovery_only，代码级拒绝其他模式；
本模块不导入 submissions/mail_transport/mail_sent_copy（有静态测试扫描源码）。

重复运行与失败恢复：
- 重叠锁：锁文件以O_CREAT|O_RDWR打开并加**OS句柄锁**
  （Windows msvcrt字节锁／POSIX flock），句柄由本进程持有至释放，进程崩溃随句柄关闭自动释放。
  加锁失败=存在存活持有者→退出码3跳过，**绝不按账龄强夺/删除存活持有者的锁**；
  加锁成功=无存活持有者（新文件或崩溃/已释放进程的残留），重写自身tokenpayload，
  有旧内容则记录stale_lock_recovered留痕。--lock-timeout仅用于报告旧锁账龄。
  释放=核对本进程持有的句柄与token→持锁期间清空payload→释放OS锁关闭句柄→
  Windows尽力unlink（已被他人重开加锁时系统拒删，不强删）；POSIX不unlink避免inode竞态。
- 漏跑：cron-state.json 按源记录 last_success_at；与 --expect-interval-hours 比较得出漏跑窗口，
  如实记录 missed_window_hours。抓取幂等＋id级去重，**不做追赶式补跑**（一轮覆盖当前态）。
- 超时与失败恢复：scraper子进程 timeout 捕获→本轮失败留痕；连续失败计数＋首末时间跨度，
  ≥3次且跨度≥48h→source_unreachable=true 停止抓取并报告（沿用candidate_store不可达口径），
  须人工核查后 --reset-failures 清零。成功即清零计数。

新增判定：ingest摘要只含计数，故以 first_seen>=本轮抓取开始时刻（本地秒级）识别新插入候选；
同秒边界保守（宁可下轮再计，不虚构新增）。

--root 指向配置目录。--db、锁、状态和运行产物均位于配置的 discovery_root。

退出码：0全部成功（含空跑）／2门禁或不可达拦截／3重叠跳过／1部分成功或其他失败。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve()
import candidate_store as cs
import runtime_config as rc
import source_registry as sources
from workflow import dumps, read, sha
import triage as tg

MODE = 'discovery_only'
UNREACHABLE_MAX_FAILURES = 3
UNREACHABLE_MIN_SPAN_HOURS = 48
DEFAULT_LOCK_TIMEOUT = 1800      # 秒；仅用于旧锁账龄报告（互斥由OS句柄锁保证，不按时间强夺）
DEFAULT_SCRAPER_TIMEOUT = 600    # 秒；子进程硬超时
DEFAULT_EXPECT_INTERVAL_HOURS = 24
FAILURE_DEFAULTS = {'consecutive_failures': 0, 'first_failure_at': None,
                    'last_failure_at': None, 'source_unreachable': False}
OFFERIO_STATE_FIELDS = (*FAILURE_DEFAULTS, 'last_success_at', 'reset_at')


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


# 互斥由系统持有、随句柄释放的OS锁保证（Windows msvcrt／POSIX flock），
# 不再依赖"读-比对-unlink"非原子协议。字节锁加在远超EOF的固定偏移，
# payload区域保持可读（供跳过方报告持有者信息），互斥语义不受影响。
try:
    import msvcrt
except ImportError:
    msvcrt = None
    import fcntl

_LOCK_OFFSET = 1 << 30
_HELD_LOCKS = {}   # 解析后路径 -> {'fd': int, 'token': str}；所有权=本进程持有的句柄


def _os_try_lock(fd):
    os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
    if msvcrt is not None:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _os_unlock(fd):
    os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
    if msvcrt is not None:
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


def acquire_lock(lock_path, lock_timeout, clock=time.time):
    """加OS锁失败=存活持有者→skipped_overlap（绝不按时间强夺）；
    加锁成功=无存活持有者，重写自身token（有旧payload则stale_lock_recovered留痕）。
    句柄保持打开至release_lock；进程崩溃OS自动释放锁。lock_timeout仅用于账龄报告。
    返回note dict：新锁{'token'}；跳过{'status':'skipped_overlap',...}；
    接管{'stale_lock_recovered','previous_lock','age_seconds','token'}。"""
    lock_path = Path(lock_path)
    key = str(lock_path.resolve())
    token = uuid.uuid4().hex
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    if not _os_try_lock(fd):
        try:
            existing = json.loads(lock_path.read_text(encoding='utf-8'))
            age = clock() - float(existing.get('clock', 0))
        except (ValueError, OSError, TypeError):
            age, existing = float('inf'), {'unreadable': True}
        os.close(fd)
        return {'status': 'skipped_overlap', 'lock_age_seconds': round(age, 1), 'lock': existing}
    try:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 1 << 20).decode('utf-8')
        except OSError:
            raw = ''
        if not raw.strip():
            existing, age, recovered = None, 0.0, False
        else:
            try:
                existing = json.loads(raw)
                age = clock() - float(existing.get('clock', 0))
            except (ValueError, TypeError):
                existing, age = {'corrupt': True}, float('inf')
            recovered = True
        payload = json.dumps({'pid': os.getpid(), 'started_at': now(), 'clock': clock(), 'token': token},
                             ensure_ascii=False).encode('utf-8')
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, len(payload))
        _HELD_LOCKS[key] = {'fd': fd, 'token': token}
    except BaseException:
        # 加OS锁成功后、登记完成前的任何异常（磁盘满/解码错误等）
        # 必须释放OS锁并关闭句柄，否则泄漏句柄会持锁到进程退出，后续运行恒被跳过。
        _HELD_LOCKS.pop(key, None)
        _os_unlock(fd)
        os.close(fd)
        raise
    if recovered:
        return {'stale_lock_recovered': True, 'previous_lock': existing,
                'age_seconds': round(age, 1), 'token': token}
    return {'token': token}


def release_lock(lock_path, token):
    """只释放自己持有的锁——所有权=本进程句柄＋token核对，不匹配一律不动。
    持锁期间先清空payload（后续获取者见空文件按新锁处理），再释放OS锁关闭句柄；
    Windows尽力unlink（他人已重开加锁时系统拒删，不强删）；POSIX不unlink避免inode竞态。"""
    if not token:
        return
    key = str(Path(lock_path).resolve())
    held = _HELD_LOCKS.get(key)
    if not held or held.get('token') != token:
        return
    fd = held['fd']
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
    except OSError:
        pass
    _os_unlock(fd)
    os.close(fd)
    _HELD_LOCKS.pop(key, None)
    if msvcrt is not None:
        try:
            Path(lock_path).unlink()
        except OSError:
            pass   # 已被他人接管（句柄打开系统拒删）或已不存在——均不强删


def load_state(path):
    path = Path(path)
    state = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    if 'sources' not in state:
        state['sources'] = {}
        if any(key in state for key in OFFERIO_STATE_FIELDS):
            old_keys = (*OFFERIO_STATE_FIELDS, 'runs', 'last_run_at', 'last_status')
            state['sources'][sources.DEFAULT_SOURCE] = {key: state[key] for key in old_keys if key in state}
    return state


def save_state(path, state):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.cron-state-', suffix='.tmp',
                                     delete=False, mode='w', encoding='utf-8') as file:
        temporary = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False, indent=1)
            file.close()
            os.replace(temporary, path)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


def scraper_command(args, source=sources.DEFAULT_SOURCE):
    command = [sys.executable, '-B', str(_HERE.with_name('source_registry.py')), '--source', source,
               '--db', str(args.db), '--root', str(args.root)]
    if source == sources.DEFAULT_SOURCE:
        for key in sources.OFFERIO_OPTIONS:
            value = getattr(args, key)
            if value is not None:
                command.extend(['--' + key.replace('_', '-'), str(value)])
    return command


def run_scrape(args, runner=None, source=sources.DEFAULT_SOURCE):
    """子进程运行scraper（真实网络入口在scraper内，含robots门禁/TLS/退避）。
    runner可注入用于离线测试；返回(summary, error)。"""
    command = scraper_command(args, source)
    run = runner or (lambda cmd, timeout: subprocess.run(cmd, capture_output=True, timeout=timeout))
    try:
        proc = run(command, args.scraper_timeout)
    except subprocess.TimeoutExpired:
        return None, {'type': 'scraper_timeout', 'timeout_seconds': args.scraper_timeout}
    except OSError as exc:
        return None, {'type': 'scraper_failed', 'detail': str(exc)}
    stdout = proc.stdout.decode('utf-8', 'replace')
    stderr = proc.stderr.decode('utf-8', 'replace')
    if proc.returncode == 2:
        return None, {'type': 'gate_blocked', 'detail': stderr.strip()[:500]}
    if proc.returncode != 0:
        return None, {'type': 'scraper_failed', 'returncode': proc.returncode, 'detail': stderr.strip()[:500]}
    try:
        summary = json.loads(stdout)
        if isinstance(summary, dict) and summary.get('source', source) == source:
            return summary, None
    except ValueError:
        pass
    return None, {'type': 'scraper_output_invalid'}


def run_one_source(args, runner, source, state):
    result = {}
    last_success = state.get('last_success_at')
    if last_success:
        try:
            last = datetime.fromisoformat(last_success)
            gap = (datetime.now(timezone.utc).astimezone() - last).total_seconds() / 3600
            result['hours_since_last_success'] = round(gap, 2)
            if gap > args.expect_interval_hours * 1.5:
                result['missed_window_hours'] = round(gap - args.expect_interval_hours, 2)
        except (ValueError, TypeError):
            result['last_success_unparsed'] = last_success
    if args.reset_failures:
        state.update(FAILURE_DEFAULTS, reset_at=now())
    if state['source_unreachable']:
        result.update(status='blocked', reason='source_unreachable',
                      detail='连续失败≥3次且跨度≥48h，须人工核查后 --reset-failures')
    else:
        scraped, error = run_scrape(args, runner=runner, source=source)
        if error:
            state['consecutive_failures'] += 1
            state['last_failure_at'] = now()
            state['first_failure_at'] = state['first_failure_at'] or state['last_failure_at']
            try:
                span = (datetime.fromisoformat(state['last_failure_at'])
                        - datetime.fromisoformat(state['first_failure_at'])).total_seconds() / 3600
            except (ValueError, TypeError):
                span = 0
            state['source_unreachable'] = (state['consecutive_failures'] >= UNREACHABLE_MAX_FAILURES
                                           and span >= UNREACHABLE_MIN_SPAN_HOURS)
            result.update(status='failed', error=error)
        else:
            state.update(FAILURE_DEFAULTS, last_success_at=now())
            fields = ('robots', 'pages_fetched', 'items_seen', 'entries_normalized',
                      'ingest', 'sweep', 'snapshot_dir')
            result.update(status='ok', scrape={key: scraped.get(key) for key in fields})
    state.update(runs=state.get('runs', 0) + 1, last_run_at=now(), last_status=result['status'])
    if result['status'] != 'ok':
        result.update(consecutive_failures=state['consecutive_failures'],
                      source_unreachable=state['source_unreachable'])
    return result


def hard_queue(db_path, root, today=None):
    """纯Python硬门槛（不评分、不写评估缓存——硬门槛廉价每轮重算，缓存留给批量评分）。
    同时用triage.cache_hit（同一缓存语义，不另造规则）识别"通过硬门槛但缓存未命中"
    的待评分候选——含历史遗留未评分与JD/个人条件/规则更新导致的失配。
    返回(队列, 统计, 待评分key列表)。新增候选判定在run内以first_seen>=抓取开始时刻独立查询。"""
    prefs = read(Path(root) / 'preferences.json')
    allowed = prefs.get('search', {}).get('allowed_cities', [])
    if not allowed:
        raise ValueError('preferences.search.allowed_cities 为空，cron不做无城市口径的筛选')
    profile = prefs.get('profile', {})
    today = today or datetime.now().date()
    today_iso = today.isoformat()
    profile_hash = sha(dumps(profile).encode())
    policy_hash = tg.gate_policy_hash(allowed, profile)
    conn = cs.connect(db_path, read_only=True, root=root)
    queue, pending, fail, manual, cache_hits = [], [], 0, 0, 0
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM job_candidates WHERE status IN ('new','needs_manual_check')")]
        for row in rows:
            gates = tg.hard_gates(row, profile, allowed, today)
            if gates['result'] == 'fail':
                fail += 1
                continue
            if gates['result'] == 'manual':
                manual += 1
            queue.append({'candidate_key': row['candidate_key'], 'company': row['company'],
                          'title': row['title'], 'city': row['city'], 'gates': gates})
            hit = tg.cache_hit(conn, row['candidate_key'], row['content_hash'],
                               profile_hash, policy_hash, today_iso)
            if hit is None:
                pending.append(row['candidate_key'])
            else:
                cache_hits += 1
    finally:
        conn.close()
    stats = {'open': len(rows), 'hard_fail': fail, 'hard_manual': manual, 'queue': len(queue),
             'cache_hits': cache_hits, 'pending_llm': len(pending)}
    return queue, stats, pending


def new_candidate_keys(db_path, since_iso, root=None):
    conn = cs.connect(db_path, read_only=True, root=root)
    try:
        return {r[0] for r in conn.execute(
            'SELECT candidate_key FROM job_candidates WHERE first_seen>=?', (since_iso,))}
    finally:
        conn.close()


def run(argv=None, runner=None, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', required=True, choices=[MODE],
                        help='硬断言：定时入口只允许discovery_only')
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True, help='配置目录（含 preferences.json）')
    parser.add_argument('--sources', help='逗号分隔的发现源，覆盖 preferences.json')
    parser.add_argument('--query')
    parser.add_argument('--job-type', choices=['', '校招', '实习'])
    parser.add_argument('--max-pages', type=int)
    parser.add_argument('--page-size', type=int)
    parser.add_argument('--lock-timeout', type=int, default=DEFAULT_LOCK_TIMEOUT)
    parser.add_argument('--scraper-timeout', type=int, default=DEFAULT_SCRAPER_TIMEOUT)
    parser.add_argument('--expect-interval-hours', type=float, default=DEFAULT_EXPECT_INTERVAL_HOURS)
    parser.add_argument('--reset-failures', action='store_true', help='人工核查后清零不可达计数')
    args = parser.parse_args(argv)
    # 代码级模式检查（argparse choices之外再验一次，防程序化调用绕过）
    if args.mode != MODE:
        raise ValueError('定时入口只允许 --mode discovery_only，拒绝启动：' + str(args.mode))
    limits = (args.max_pages, args.page_size, args.lock_timeout, args.scraper_timeout)
    if any(value is not None and value < 1 for value in limits):
        parser.error('页数/页大小/锁超时/抓取超时须为正数')

    args.root = args.root.resolve()
    roles = rc.load_roles(args.root)
    args.db = db_path = rc.guard_discovery_target(args.db.resolve(), roles)
    if not db_path.is_file():
        raise ValueError('发现库不存在，请先初始化并运行 migrate.py：' + str(db_path))
    state_path = rc.guard_discovery_target(db_path.parent / 'cron-state.json', roles)
    lock_path = rc.guard_discovery_target(db_path.parent / 'cron.lock', roles)
    discovery = rc.guard_discovery_target(db_path.parent / 'discovery', roles)

    selected_sources = sources.enabled_sources(args.root, args.sources)

    lock_note = acquire_lock(lock_path, args.lock_timeout, clock=clock)
    if lock_note.get('status') == 'skipped_overlap':
        print(json.dumps(lock_note, ensure_ascii=False))
        return 3
    lock_token = lock_note.get('token')   # 只释放自己的锁
    summary = {'mode': MODE, 'started_at': now(), 'db': str(db_path)}
    single_source = len(selected_sources) == 1
    if lock_note.get('stale_lock_recovered'):
        summary['lock'] = {k: v for k, v in lock_note.items() if k != 'token'}
    try:
        state = load_state(state_path)
        discovery.mkdir(parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix='cron-' + stamp() + '-', dir=discovery))
        scrape_started = datetime.now().astimezone().isoformat(timespec='seconds')
        results = {}
        for source in selected_sources:
            source_state = state['sources'].setdefault(source, {})
            for key, default in FAILURE_DEFAULTS.items():
                source_state.setdefault(key, default)
            results[source] = run_one_source(args, runner, source, source_state)
        summary['sources'] = results
        successful = sum(result['status'] == 'ok' for result in results.values())
        if single_source:
            source = selected_sources[0]
            summary.update(source=source, **results[source])
        elif successful == len(results):
            summary['status'] = 'ok'
        elif successful:
            summary['status'] = 'partial'
        else:
            summary['status'] = ('blocked' if all(result['status'] == 'blocked'
                                                  for result in results.values()) else 'failed')

        if successful == len(results):
            exit_code = 0
        elif successful or any(result.get('error', {}).get('type') not in (None, 'gate_blocked')
                               for result in results.values()):
            exit_code = 1
        else:
            exit_code = 2

        # 保留 Offerio 的旧版顶层字段，按源状态是调度依据。
        if sources.DEFAULT_SOURCE in state['sources']:
            offerio_state = state['sources'][sources.DEFAULT_SOURCE]
            for key in OFFERIO_STATE_FIELDS:
                if key != 'reset_at' or key in offerio_state:
                    state[key] = offerio_state.get(key)
        state.update(runs=state.get('runs', 0) + 1, last_run_at=now(), last_status=summary['status'])
        save_state(state_path, state)

        # 至少一个源成功时统一硬筛一次。
        if successful:
            queue, stats, pending = hard_queue(db_path, args.root)
            new_keys = new_candidate_keys(db_path, scrape_started, root=args.root)
            new_passed = [q for q in queue if q['candidate_key'] in new_keys]
            (run_dir / 'queue.json').write_text(json.dumps(queue, ensure_ascii=False, indent=1), encoding='utf-8')
            (run_dir / 'pending.json').write_text(json.dumps(pending, ensure_ascii=False, indent=1), encoding='utf-8')
            summary.update(triage=stats, new_candidates=len(new_keys), new_passed_hard=len(new_passed),
                           wake_llm=bool(pending), queue_file=str(run_dir / 'queue.json'),
                           pending_file=str(run_dir / 'pending.json'))
            if not pending:
                summary['quota_note'] = '空跑或无待评分候选（无新增合格或全部缓存命中）：零评分调用、零LLM额度'
        (run_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
        summary['summary_file'] = str(run_dir / 'summary.json')
    finally:
        release_lock(lock_path, lock_token)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return exit_code


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        return run()
    except rc.ConfigError as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
