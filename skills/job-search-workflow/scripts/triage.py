# -*- coding: utf-8 -*-
"""候选分诊（公开版）：硬闸门（零额度）→ 评估缓存 → 批量评分（可注入评分器）。

省额度设计：
1. 硬闸门纯规则判定（学历/城市/届别/截止日/实习单列），不调用任何模型；
   全部候选被闸门拦下时，评分器一次也不会被调用（零额度路径）。
2. 通过闸门的候选先查 job_evaluations 缓存（kind='triage'）：
   content_hash+profile_hash+policy_hash 一致、未失效、cache_until≥今天 才算命中；
   JD变化/个人条件变化/筛选规则变化自动使缓存失配，TTL默认30天。
3. 仅缓存未命中的候选进入评分，按≤10条一批调用注入的 scorer；
   scorer=None 且存在未命中时明确报错，不伪造评分。

缓存与共用语义：
- 缓存持久化统一带版本评估对象{schema_version,result,scores,rationale}，
  命中与首次评分返回同一结构；旧格式缓存（缺result结论）判失效重评，不从分数猜结论。
- 截止日解析用candidate_store.parse_deadline共用函数（与清扫/晋升/发送闸门同语义）。
- policy_hash绑定允许城市/学历规则/届别/短JD阈值，规则变更后旧缓存失配。

角色护栏：--db 必须位于 data_roles.discovery_root 内（cs.connect 单点核验，
配置缺失/冲突在打开连接前 fail-closed）；--root 为 preferences.json 所在数据根。

诚实约束：硬闸门只依据候选字段与preferences事实；无法解析的截止日/信息不足
的JD转人工（manual），不臆断通过或拒绝。分诊不改变候选状态，晋升另走promote。
"""
import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import candidate_store as cs  # noqa: E402
from workflow import Workflow, city_name, dumps, need, sha  # noqa: E402
from promote import pick_city  # noqa: E402

DEGREE_RANK = {'大专': 0, '本科': 1, '硕士': 2, '博士': 3}
TTL_DAYS = 30
BATCH_SIZE = 10
TRIAGE_SCHEMA_VERSION = 2      # 缓存评估对象版本；旧格式（纯scores）一律失效
GATE_RULES_VERSION = 1         # 硬门槛规则版本：规则语义变更时递增使旧缓存失配

parse_deadline = cs.parse_deadline   # 共用解析（保留模块级别名兼容既有调用）


def degree_rank(text):
    ranks = [rank for token, rank in DEGREE_RANK.items() if token in str(text)]
    return min(ranks) if ranks else None


def gate_policy_hash(allowed_cities, profile):
    """筛选规则版本指纹：允许城市/学历门槛规则/届别/短JD阈值变化→旧缓存失配。"""
    policy = {'allowed_cities': sorted(city_name(c) for c in allowed_cities),
              'degree_rank': DEGREE_RANK, 'graduation': str(profile.get('graduation') or '')[:4],
              'short_jd_chars': cs.SHORT_JD_CHARS, 'gate_rules_version': GATE_RULES_VERSION}
    return sha(dumps(policy).encode())


def hard_gates(row, profile, allowed_cities, today):
    """纯规则硬闸门。返回 result=fail/manual/pass + reasons/flags。"""
    reasons, flags = [], []
    # 学历：要求文本中出现的最低学历门槛 vs 本人学历
    req_rank = degree_rank(row.get('degree', ''))
    my_rank = degree_rank(profile.get('degree', ''))
    if req_rank is not None:
        if my_rank is None:
            flags.append('本人学历无法解析，须人工核对学历要求')
        elif my_rank < req_rank:
            reasons.append('学历要求高于本人学历：' + str(row.get('degree')))
    # 城市：多城市串须有允许范围命中（与promote同一判定，不另造规则）
    if pick_city(row.get('city', ''), allowed_cities) is None:
        reasons.append('城市不在允许范围：' + str(row.get('city')))
    # 届别：标题提取的届别与本人毕业年份不符即拦（空届别不臆断）
    batch = str(row.get('batch') or '').strip()
    my_batch = str(profile.get('graduation') or '2027')[:4]
    if batch and my_batch not in batch:
        reasons.append('届别不符：' + batch)
    # 截止日：过期即拦；无法解析转人工
    deadline = parse_deadline(row.get('deadline', ''))
    if deadline == 'unparsed':
        flags.append('截止日无法解析，须人工核对：' + str(row.get('deadline')))
    elif deadline is not None and deadline < today:
        reasons.append('已过截止日：' + str(row.get('deadline')))
    # 实习单列：当前找岗目标为校招正式岗，实习不与正式岗混算
    if str(row.get('job_type') or '') == '实习':
        reasons.append('实习岗位单列（internship_separate）')
    # JD信息不足转人工，不臆断
    if len(str(row.get('jd_text') or '').strip()) < cs.SHORT_JD_CHARS:
        flags.append('JD信息不足（<' + str(cs.SHORT_JD_CHARS) + '字），须人工核查')
    result = 'fail' if reasons else ('manual' if flags else 'pass')
    return {'result': result, 'reasons': reasons, 'flags': flags}


def cache_hit(conn, key, content_hash, profile_hash, policy_hash, today):
    """命中返回(带版本评估对象, cache_until)；任一失配或旧格式缺结论→None（重评）。
    公开供发现管线待处理判定复用，缓存语义只此一处，不另造规则。"""
    row = conn.execute("SELECT * FROM job_evaluations WHERE candidate_key=? AND kind='triage' "
                       'AND invalidated=0 ORDER BY id DESC LIMIT 1', (key,)).fetchone()
    if row is None:
        return None
    if row['content_hash'] != content_hash or row['profile_hash'] != profile_hash:
        return None
    if row['policy_hash'] != policy_hash:
        return None
    if row['cache_until'] < today:
        return None
    try:
        cached = json.loads(row['scores'])
    except ValueError:
        return None
    if not isinstance(cached, dict) or cached.get('schema_version') != TRIAGE_SCHEMA_VERSION \
            or cached.get('result') not in ('recommend', 'review', 'skip'):
        return None   # 旧格式缓存没有结论：判失效重评，不能从分数猜结论
    return cached, row['cache_until']


def batch_triage(db_path, root, keys=None, scorer=None, today=None,
                 ttl_days=TTL_DAYS, batch_size=BATCH_SIZE):
    need(batch_size >= 1, 'batch_size须≥1')
    today = today or date.today()
    if isinstance(today, str):
        today = date.fromisoformat(today)
    today_iso = today.isoformat()
    conn = cs.connect(db_path, root=root)   # 角色护栏单点：discovery内才放行，配置缺失先于连接拒绝
    try:
        w = Workflow(root, db=conn)
        profile = w.prefs['profile']
        allowed = w.prefs['search'].get('allowed_cities', [])
        profile_hash = sha(dumps(profile).encode())
        policy_hash = gate_policy_hash(allowed, profile)
        sql = "SELECT * FROM job_candidates WHERE status IN ('new','needs_manual_check')"
        params = []
        if keys:
            need(isinstance(keys, list), 'keys须为数组')
            sql += ' AND candidate_key IN (%s)' % ','.join('?' * len(keys))
            params = list(keys)
        rows = [dict(r) for r in conn.execute(sql + ' ORDER BY last_seen DESC', params)]
        results, pending = [], []
        cache_hits = 0
        for row in rows:
            gates = hard_gates(row, profile, allowed, today)
            entry = {'candidate_key': row['candidate_key'], 'company': row['company'],
                     'title': row['title'], 'gates': gates}
            if gates['result'] == 'fail':
                entry['stage'] = 'hard_gate'
                results.append(entry)
                continue
            hit = cache_hit(conn, row['candidate_key'], row['content_hash'], profile_hash,
                            policy_hash, today_iso)
            if hit is not None:
                cached, cache_until = hit
                cache_hits += 1
                # 命中与首次评分返回同一结构（result字符串+scores+rationale）
                entry.update(stage='cache', result=cached['result'], scores=cached.get('scores', {}),
                             rationale=cached.get('rationale', ''), cache_until=cache_until)
                results.append(entry)
                continue
            entry['stage'] = 'scored'
            pending.append((row, gates, entry))
        scored = batches = 0
        if pending:
            need(scorer is not None,
                 '存在缓存未命中候选但未提供评分器；零额度模式只覆盖硬闸门与缓存，不伪造评分')
            cache_until = (today + timedelta(days=ttl_days)).isoformat()
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                for start in range(0, len(pending), batch_size):
                    chunk = pending[start:start + batch_size]
                    verdicts = scorer([row for row, _, _ in chunk])
                    need(isinstance(verdicts, list) and len(verdicts) == len(chunk),
                         '评分器返回须与批次等长')
                    batches += 1
                    for (row, gates, entry), verdict in zip(chunk, verdicts):
                        need(isinstance(verdict, dict) and verdict.get('result') in ('recommend', 'review', 'skip'),
                             '评分结果须为recommend/review/skip')
                        scores = verdict.get('scores', {})
                        rationale = str(verdict.get('rationale') or '')
                        # 持久化统一带版本评估对象（结论+分数+理由），命中可完整还原
                        stored = dumps({'schema_version': TRIAGE_SCHEMA_VERSION,
                                        'result': verdict['result'], 'scores': scores,
                                        'rationale': rationale})
                        conn.execute(
                            'INSERT INTO job_evaluations(candidate_key,job_key,kind,content_hash,profile_hash,'
                            'policy_hash,scores,gates,rationale,assessed_at,cache_until,invalidated) '
                            "VALUES(?,?,'triage',?,?,?,?,?,?,?,?,0)",
                            (row['candidate_key'], row['job_key'], row['content_hash'], profile_hash,
                             policy_hash, stored, dumps(gates), rationale,
                             datetime.now().astimezone().isoformat(), cache_until))
                        entry.update(result=verdict['result'], scores=scores, rationale=rationale,
                                     cache_until=cache_until)
                        results.append(entry)
                        scored += 1
        return {'today': today_iso, 'total': len(rows),
                'hard_fail': sum(1 for r in results if r['gates']['result'] == 'fail'),
                'hard_manual': sum(1 for r in results if r['gates']['result'] == 'manual'),
                'cache_hits': cache_hits, 'scored': scored, 'scorer_batches': batches,
                'results': results}
    finally:
        conn.close()


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--root', required=True)
    parser.add_argument('--keys-file', help='可选：candidate_key数组JSON文件')
    parser.add_argument('--today', help='可选：YYYY-MM-DD（演练用受控日期）')
    args = parser.parse_args(argv)
    keys = json.loads(Path(args.keys_file).read_text(encoding='utf-8-sig')) if args.keys_file else None
    summary = batch_triage(args.db, Path(args.root), keys=keys, today=args.today)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        run()
    except (ValueError, OSError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)