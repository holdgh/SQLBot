# Phase 0 评测跑批：直调 LLMService，三层断言（plan/SQL/执行），输出 markdown 报告
# 运行：backend/.venv/Scripts/python.exe backend/tests/evals/run_evals.py [--id T001 ...] [--repeat N] [--dry] [--out FILE]
# 判定口径：assert=plan_sql|sql|exec|clarify|fallback|no_plan；sql_keys 支持 "A|B" 任一匹配。
import argparse
import asyncio
import io
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from sqlalchemy import text as sa_text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlmodel import (  # noqa: E402  LLMService 依赖 SQLModel Session（session.exec API）
    Session,
)

import main  # noqa: F401,E402  按生产顺序初始化
from apps.chat.models.chat_model import (  # noqa: E402
    ChatFinishStep,
    ChatQuestion,
    OperationEnum,
)
from apps.chat.task.llm import LLMService  # noqa: E402
from apps.system.schemas.system_schema import UserInfoDTO  # noqa: E402
from common.core.config import settings  # noqa: E402
from common.core.db import engine  # noqa: E402

SessionLocal = sessionmaker(bind=engine, class_=Session)
CASES_FILE = Path(__file__).with_name('cases.jsonl')


def load_cases(only_ids=None):
    cases = []
    with open(CASES_FILE, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            c = json.loads(line)
            if only_ids and c['id'] not in only_ids:
                continue
            cases.append(c)
    return cases


def load_user(session) -> UserInfoDTO:
    row = session.execute(sa_text(
        "select id, name, email, account, oid from sys_user order by id limit 1")).mappings().first()
    if not row:
        raise RuntimeError('sys_user 为空，无法构造评测用户')
    data = dict(row)
    data.setdefault('language', 'zh-CN')
    return UserInfoDTO.model_validate(data)


def get_or_create_eval_chat(session, oid=1, datasource_id=1) -> int:
    # 问题23 方案A（2026-11-11）：chat 按数据源隔离复用，跨源题（T043/T044 ds2）不串会话
    row = session.execute(sa_text(
        "select id from chat where brief = 'phase0-eval' and chat_type='chat' "
        "and datasource = :ds order by id limit 1"), {'ds': datasource_id}).scalar()
    if row:
        return int(row)
    session.execute(sa_text(
        "insert into chat (oid, brief, chat_type, datasource, engine_type, origin, create_by, create_time) "
        "values (:oid, 'phase0-eval', 'chat', :ds, 'mysql', 0, (select min(id) from sys_user), now())"),
        {'oid': oid, 'ds': datasource_id})
    session.commit()
    return int(session.execute(sa_text("select max(id) from chat")).scalar())


async def run_one(session, user, chat_id, question, datasource_id, finish_step):
    """跑一题：返回 (record_id, error_str, duration)。"""
    q = ChatQuestion(chat_id=chat_id, question=question, datasource_id=datasource_id)
    svc = await LLMService.create(session, user, q, None, embedding=False)
    svc.init_record(session=session)
    rec_id = svc.get_record().id
    t0 = time.time()
    err = None
    try:
        for _ in svc.run_task(in_chat=False, stream=False, finish_step=finish_step):
            pass
    except Exception as e:  # noqa: BLE001
        err = f'{type(e).__name__}: {e}'
    return rec_id, err, time.time() - t0


def fetch_evidence(record_id):
    """从 DB 取 record 结果 + op16 plan + op17 route + op19 摘要（独立 session 避免事务快照）。"""
    s = SessionLocal()
    try:
        rec = s.execute(sa_text(
            "select question, sql, error, finish, "
            "left(coalesce(sql_exec_result,''),400) as sql_exec_result, "
            "coalesce(data,'') as data "  # P1-3 真值比对数据源（执行结果 JSON，字段/行）
            "from chat_record where id = :i"), {'i': record_id}).mappings().first()
        plan, plan_status = None, 'absent'
        route, route_reason = None, None
        calc_snip = None
        rows = s.execute(sa_text(
            "select operate, messages from chat_log where pid = :i order by id"),
            {'i': record_id}).fetchall()
        for op, fm in rows:
            if op == OperationEnum.QUERY_PLAN.value and fm:
                for part in fm if isinstance(fm, list) else [fm]:
                    if isinstance(part, dict) and part.get('type') == 'ai':
                        try:
                            payload = json.loads(part.get('content') or '{}')
                        except Exception:  # noqa: BLE001
                            continue
                        plan_status = payload.get('status', 'unknown')
                        plan = payload.get('plan')
            elif op == OperationEnum.DSL_COMPILE.value and fm:
                for part in fm if isinstance(fm, list) else [fm]:
                    if isinstance(part, dict) and part.get('type') == 'ai':
                        try:
                            meta = json.loads(part.get('content') or '{}')
                        except Exception:  # noqa: BLE001
                            continue
                        if isinstance(meta, dict):
                            route = meta.get('route', route)
                            route_reason = meta.get('reason', route_reason)
            elif op == OperationEnum.CALC_ENGINE.value and fm:
                calc_snip = json.dumps(fm, ensure_ascii=False)[:400]
        exec_data = None
        if rec and rec['data']:
            try:
                exec_data = json.loads(rec['data'])
            except Exception:  # noqa: BLE001
                exec_data = None
        return {
            'sql': (rec['sql'] or '') if rec else '',
            'error': (rec['error'] or '') if rec else '',
            'exec_res': (rec['sql_exec_result'] or '') if rec else '',
            'exec_data': exec_data,
            'plan': plan,
            'plan_status': plan_status,
            'route': route,
            'route_reason': route_reason,
            'calc': calc_snip,
        }
    finally:
        s.close()


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _num(v):
    """尝试解析为数值（评测归一）：数值直返；'394.58%'→3.9458；'0'→0；日期/文本→None。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    pct = s.endswith('%')
    try:
        f = float(s[:-1].strip() if pct else s)
    except ValueError:
        return None
    return f / 100 if pct else f


def _val_eq(got, want, tol=None) -> bool:
    """单值比对（真值断言不绑定输出表示）：两边可归一为数值时按数值容差（默认 1e-6；百分比串与小数互通），
    否则按字符串精确；None 显式相等。"""
    if got is None or want is None:
        return got is None and want is None
    gw, ww = _num(got), _num(want)
    if gw is not None and ww is not None:
        return abs(gw - ww) <= (float(tol) if tol is not None else 1e-6)
    if gw is not None or ww is not None:
        return False
    return str(got) == str(want)


def _norm_values(exec_row):
    """执行行 → 值列表（不依赖列名/列序：真值断言不对齐输出字段名）。"""
    return list(exec_row.values()) if isinstance(exec_row, dict) else []


def _row_contains(exec_values, want_vals, tol=None):
    """多重集包含：want_vals 每个值都能在执行行值中匹配到一个未使用的值（数值容差）。多出的辅助列不影响。"""
    pool = list(exec_values)
    missing = []
    for w in want_vals:
        for i, g in enumerate(pool):
            if _val_eq(g, w, tol):
                pool.pop(i)
                break
        else:
            missing.append(w)
    return (not missing), missing


def judge_expected(expected, exec_data):
    """P1-3 阶段A 真值断言（拍板 2026-11-23 形态 c；2026-11-23 二次拍板：不绑定输出字段名/列序）。

    kind=rows  行内容断言：行数相等；每行按**值集合包含**匹配（列名/列序无关），row_order=true 时行序敏感（排名/趋势）；
    kind=key   大表/趋势关键点：row_count + first_row/last_row 值集合包含；
    kind=manual 人工核（报告标注，不拦判定）。
    数据缺失一律 False（fail-closed）。
    """
    kind = expected.get('kind')
    if kind == 'manual':
        return None, ['truth=manual(需人工核)']
    # P1-3 T027：一题多解——options 中任一命中即通过（如「东南亚占比」A/B/C 三种口径）
    if kind == 'any':
        opts = expected.get('options') or []
        if not opts:
            return False, ['truth:expected.options missing']
        fails = []
        for i, opt in enumerate(opts):
            t, n = judge_expected(opt, exec_data)
            if t is True:
                return True, [f'truth=any(option#{i}✓)'] + n
            fails.append(f'opt#{i}:' + ';'.join(n))
        return False, ['truth:any(none match)'] + [x[:160] for x in fails]
    if not exec_data:
        return False, ['truth:no exec data']
    rows = exec_data.get('data') or []
    tol = expected.get('tolerance')
    if kind == 'rows':
        want_rows = expected.get('rows')
        if not isinstance(want_rows, list):
            return False, ['truth:expected.rows missing']
        if len(rows) != len(want_rows):
            return False, [f'truth:row_count={len(rows)} want {len(want_rows)}']
        if expected.get('row_order'):
            for i, (got, want) in enumerate(zip(rows, want_rows, strict=False)):
                ok, miss = _row_contains(_norm_values(got), want, tol)
                if not ok:
                    return False, [f'truth:row{i} missing {miss}']
        else:
            pool = list(rows)
            for want in want_rows:
                for i, got in enumerate(pool):
                    ok, _ = _row_contains(_norm_values(got), want, tol)
                    if ok:
                        pool.pop(i)
                        break
                else:
                    return False, [f'truth:no row matches {want}']
        return True, [f'truth=rows({len(want_rows)}行✓)']
    if kind == 'key':
        rc = expected.get('row_count')
        if rc is not None and len(rows) != int(rc):
            return False, [f'truth:row_count={len(rows)} want {rc}']
        if rows:
            for label, want_key, got in (('first', 'first_row', rows[0]), ('last', 'last_row', rows[-1])):
                want = expected.get(want_key)
                if want is not None:
                    ok, miss = _row_contains(_norm_values(got), want, tol)
                    if not ok:
                        return False, [f'truth:{label}_row missing {miss}']
        return True, ['truth=key ✓']
    return False, [f'truth:unknown kind={kind!r}']


def judge(case, ev, runtime_err):
    """返回 (passed, layers dict, notes list)。layers 值: True/False/None(不适用)。"""
    exp = case.get('expect') or {}
    assert_kind = case['assert']
    plan, sql = ev['plan'], ev['sql']
    layers = {'plan': None, 'sql': None, 'exec': None, 'clarify': None, 'fallback': None}
    notes = []

    _hard_kw = ('Traceback', 'Error code', 'insufficient balance', 'Internal Server')
    hard_err = bool(ev['error']) and any(k in ev['error'] for k in _hard_kw)
    exec_ok = (not runtime_err) and (not hard_err)
    layers['exec'] = exec_ok
    if runtime_err:
        notes.append(f'runtime:{runtime_err[:160]}')
    if ev['error']:
        notes.append(f'record.error:{ev["error"][:160]}')

    if plan:
        if exp.get('query_type') and plan.get('query_type') != exp['query_type']:
            layers['plan'] = False
            notes.append(f"query_type={plan.get('query_type')} want={exp['query_type']}")
        elif exp.get('calculation') and exp['calculation'] != 'none':
            got = (plan.get('calculation') or {}).get('type')
            if got != exp['calculation']:
                layers['plan'] = False
                notes.append(f'calculation={got} want={exp["calculation"]}')
            else:
                layers['plan'] = True
        else:
            layers['plan'] = True
        if layers['plan'] is not False and exp.get('time_contains'):
            hay = _dump(plan) + ' ' + sql
            missing = [t for t in exp['time_contains'] if t not in hay]
            if missing:
                layers['plan'] = False
                notes.append(f'time missing={missing}')
    elif assert_kind in ('plan_sql',):
        layers['plan'] = False
        notes.append('plan absent')

    if case.get('sql_keys'):
        hay = sql.lower()
        miss = []
        for key in case['sql_keys']:
            alts = [a.strip().lower() for a in key.split('|') if a.strip()]
            if not any(a in hay for a in alts):
                miss.append(key)
        layers['sql'] = not miss and bool(sql)
        if miss:
            notes.append(f'sql_keys miss={miss}')
        if not sql:
            notes.append('sql empty')
    elif assert_kind == 'sql':
        layers['sql'] = bool(sql)

    # CLARIFY 阶段一（2026-11-30）：仅检测级；options 软校验（note 记录，不阻断 pass）
    if assert_kind == 'clarify':
        amb = (plan or {}).get('ambiguity') or {}
        nc = amb.get('need_clarification')
        layers['clarify'] = bool(nc)
        opts = amb.get('options') or []
        want = (case.get('expect') or {}).get('options_contains') or []
        hit = (not want) or any(k in o for o in opts for k in want)
        conf = ((plan or {}).get('confidence') or {}).get('metric_confidence')
        notes.append(f'need_clarification={nc} options={opts} options_hit={hit} conf={conf}')
    elif assert_kind == 'fallback':
        ok = ev['route'] not in ('dsl', 'dsl_compiled')
        layers['fallback'] = ok
        notes.append(f'route={ev["route"]} reason={ev["route_reason"]}')
    elif assert_kind == 'no_plan':
        layers['plan'] = plan is None or plan_status_is_failed(ev)
        notes.append(f'plan={"absent" if not plan else "present"}')

    if assert_kind == 'plan_sql':
        passed = layers['plan'] and layers['sql'] and exec_ok
    elif assert_kind == 'sql':
        passed = layers['sql'] and exec_ok
    elif assert_kind == 'exec':
        passed = exec_ok
    elif assert_kind == 'clarify':
        passed = layers['clarify']
    elif assert_kind == 'fallback':
        passed = layers['fallback'] and exec_ok
    elif assert_kind == 'no_plan':
        passed = layers['plan'] and (not sql) and exec_ok
    else:
        passed = False
        notes.append(f'unknown assert={assert_kind}')

    # P1-3 阶段A：真值断言并入 pass（有 expected 才参与；manual=None 不拦）
    truth = None
    if case.get('expected'):
        truth, tnotes = judge_expected(case['expected'], ev.get('exec_data'))
        notes.extend(tnotes)
    return bool(passed and truth is not False), layers, notes, truth


def plan_status_is_failed(ev):
    return ev['plan_status'] == 'failed'


def track_of(ev):
    if ev['route'] in ('dsl', 'dsl_compiled'):
        return 'dsl'
    if ev['route'] == 'llm_fallback':
        return 'llm'
    return 'no_dsl'


async def run_all(cases, repeat, datasource_id):
    user_session = SessionLocal()
    try:
        user = load_user(user_session)
        # 问题23 方案A：题级 datasource 字段优先（缺省用 --datasource），按 ds 分组各建 chat
        chat_by_ds: dict[int, int] = {}
    finally:
        user_session.close()

    results = []
    for case in cases:
        case_ds = int(case.get('datasource') or datasource_id)
        if case_ds not in chat_by_ds:
            cs = SessionLocal()
            try:
                chat_by_ds[case_ds] = get_or_create_eval_chat(
                    cs, oid=user.oid, datasource_id=case_ds)
            finally:
                cs.close()
        chat_id = chat_by_ds[case_ds]
        for attempt in range(1, repeat + 1):
            s = SessionLocal()
            t0 = time.time()
            try:
                rec_id, rerr, dur = await run_one(
                    s, user, chat_id, case['q'], case_ds, ChatFinishStep.QUERY_DATA)
            except Exception as e:  # noqa: BLE001
                rec_id, rerr, dur = None, f'create:{type(e).__name__}: {e}', time.time() - t0
            finally:
                s.close()
            ev = fetch_evidence(rec_id) if rec_id else {
                'sql': '', 'error': rerr or '', 'exec_res': '', 'plan': None,
                'plan_status': 'absent', 'route': None, 'route_reason': None, 'calc': None}
            passed, layers, notes, truth = judge(case, ev, rerr)
            results.append({
                'id': case['id'], 'cat': case['cat'], 'assert': case['assert'],
                'want_track': case.get('track'), 'attempt': attempt, 'ds': case_ds,
                'record_id': rec_id, 'passed': passed, 'layers': layers, 'truth': truth,
                'regression': bool(case.get('regression')),
                'split': case.get('split') or 'tune',
                'track': track_of(ev), 'plan_status': ev['plan_status'],
                'route_reason': ev['route_reason'], 'conf': _conf_of(ev),
                'notes': notes, 'duration': round(dur, 1),
                'sql_head': (ev['sql'] or '')[:160].replace('\n', ' '),
            })
            mark = 'PASS' if passed else 'FAIL'
            print(f'{mark} {case["id"]} [{case["assert"]}] ds{case_ds} {case["q"][:40]} '
                  f'({dur:.1f}s track={results[-1]["track"]})'
                  + (f' | {"; ".join(notes)}' if not passed and notes else ''))
    return results


def _conf_of(ev):
    plan = ev.get('plan') or {}
    return ((plan.get('confidence') or {}).get('metric_confidence'))


def write_report(results, cases, out_path, aggregate_only=False):
    total = len(results)
    passed = sum(1 for r in results if r['passed'])
    by_cat, by_assert, by_track = {}, {}, {}
    for r in results:
        by_cat.setdefault(r['cat'], []).append(r)
        by_assert.setdefault(r['assert'], []).append(r)
        by_track.setdefault(r['track'], []).append(r)

    lines = [f'# Phase 0 评测报告 · {datetime.now():%Y-%m-%d %H:%M:%S}', '',
             f'- 题数：{len(cases)}（跑批次数 {total}）',
             f'- 总通过率：**{passed}/{total} = {passed / total * 100:.1f}%**',
             '- 口径：SQL 正确率=assert∈(plan_sql,sql) 且 passed；结果正确率=assert=exec 且 passed（弱断言：不报错）；'
             '澄清/回退按各自断言', '',
             '## 分类', '', '| 分类 | 通过/总数 | 通过率 |', '| --- | --- | --- |']
    for cat in sorted(by_cat):
        rs = by_cat[cat]
        p = sum(1 for x in rs if x['passed'])
        lines.append(f'| {cat} | {p}/{len(rs)} | {p / len(rs) * 100:.0f}% |')
    # P1-3 阶段A：回归集/常规集分段（题集含 regression 标记时输出，门禁口径素材）
    if any(r.get('regression') for r in results):
        reg = [r for r in results if r.get('regression')]
        nor = [r for r in results if not r.get('regression')]
        lines += ['', '## 回归集 / 常规集', '', '| 集合 | 通过/总数 | 通过率 |', '| --- | --- | --- |']
        for name, rs in (('回归集', reg), ('常规集', nor)):
            if rs:
                p = sum(1 for x in rs if x['passed'])
                lines.append(f'| {name} | {p}/{len(rs)} | {p / len(rs) * 100:.1f}% |')
        lines += ['', '> 回归集=历史缺陷实证题（regression 标记），任一 FAIL 即防反弹网告警。']
    # P1-3 留出集 vs 调参集：泛化落差（§八）——split 标记存在时输出
    if any(r.get('split') == 'holdout' for r in results):
        tune = [r for r in results if r.get('split') == 'tune']
        hold = [r for r in results if r.get('split') == 'holdout']
        lines += ['', '## 留出集 / 调参集（泛化落差）', '', '| 集合 | 通过/总数 | 通过率 |', '| --- | --- | --- |']
        for name, rs in (('调参集', tune), ('留出集', hold)):
            if rs:
                p = sum(1 for x in rs if x['passed'])
                lines.append(f'| {name} | {p}/{len(rs)} | {p / len(rs) * 100:.1f}% |')
        if tune and hold:
            tp = sum(1 for x in tune if x['passed']) / len(tune) * 100
            hp = sum(1 for x in hold if x['passed']) / len(hold) * 100
            gap = tp - hp
            tag = '无显著过拟合' if gap <= 10 else '⚠ 过拟合告警（人工审视）'
            lines += ['', f'> 泛化落差 = 调参 {tp:.1f}% − 留出 {hp:.1f}% = **{gap:.1f}pp**'
                      f'（≤10pp 视为无显著过拟合；>10pp 审视，见 §八）。判定：{tag}。']
    lines += ['', '## 断言类型', '', '| assert | 通过/总数 |', '| --- | --- |']
    for k in sorted(by_assert):
        rs = by_assert[k]
        p = sum(1 for x in rs if x['passed'])
        lines.append(f'| {k} | {p}/{len(rs)} |')
    lines += ['', '## 实际轨道分布', '', '| track | 次数 |', '| --- | --- |']
    for k in sorted(by_track):
        lines.append(f'| {k} | {len(by_track[k])} |')
    if not aggregate_only:  # 留出集只出聚合：--aggregate-only 时不落逐题明细/失败清单（防调参污染，§八）
        lines += ['', '## 明细', '',
                  '| id | 结果 | ds | assert | 真值 | 期望轨 | 实际轨 | conf | record | 耗时 | 备注 |',
                  '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
        for r in results:
            truth_s = {True: '✅', False: '❌', None: '—'}[r.get('truth')]
            lines.append(
                f"| {r['id']} | {'✅' if r['passed'] else '❌'} | {r.get('ds', 1)} | {r['assert']} | {truth_s} | "
                f"{r['want_track']} | {r['track']} | {r['conf']} | {r['record_id']} | "
                f"{r['duration']}s | {'; '.join(r['notes'])[:180]} |")
        fails = [r for r in results if not r['passed']]
        if fails:
            lines += ['', '## 失败清单（含 SQL 头）', '']
            for r in fails:
                lines.append(f"- **{r['id']}** [{r['assert']}] {'; '.join(r['notes'])[:300]}")
                if r['sql_head']:
                    lines.append(f"  - SQL: `{r['sql_head']}`")
    out_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return passed, total


def _suggest_kind(case, exec_data):
    """候选清单「建议 kind」列（仅参考，最终以人工审核为准）。
    新语义（2026-11-23 二次拍板）：rows=行内容断言（不绑列名/列序）、key=趋势/大表关键点、manual=人工核。"""
    if case['assert'] in ('clarify', 'fallback', 'no_plan'):
        return 'manual'
    if not exec_data or not exec_data.get('data'):
        return '—（无历史执行结果）'
    rows = exec_data.get('data') or []
    if len(rows) > 50:
        return f'key（{len(rows)}行 趋势/大表：首末关键点+行数）'
    if len(rows) > 1:
        return 'rows（多行；排名/月度topN 若行序有意义加 row_order=true）'
    return 'rows（单行）'


def export_candidates(cases):
    """P1-3 阶段A3：从历史 chat_record 取最近一次执行结果 → 真值候选审核清单（零跑批成本）。"""
    out = Path(__file__).with_name(f'candidates_{datetime.now():%Y%m%d_%H%M}.md')
    lines = ['# 真值候选审核清单（P1-3 阶段A3 · 候选+人工审核模式）', '',
             f'> 生成时间 {datetime.now():%Y-%m-%d %H:%M}｜题数 {len(cases)}｜'
             '请逐题确认「建议 kind」与真值数值，回填交助手合入 cases.jsonl expected 字段。', '']
    no_hist = []
    for c in cases:
        s = SessionLocal()
        try:
            rec = s.execute(sa_text(
                "select id, sql, data from chat_record where question = :q "
                "and coalesce(data,'') <> '' order by id desc limit 1"),
                {'q': c['q']}).mappings().first()
        finally:
            s.close()
        if not rec:
            no_hist.append(c['id'])
            lines += [f"## {c['id']}（{c['cat']}｜{c['assert']}）", '', f"- 问法：{c['q']}",
                      '- **无历史执行结果**——需跑批后重新导出', '']
            continue
        try:
            ed = json.loads(rec['data'])
        except Exception:  # noqa: BLE001
            ed = {}
        rows = ed.get('data') or []
        fields = ed.get('fields') or []
        kind = _suggest_kind(c, ed)
        cur = c.get('expected')
        cur_s = json.dumps(cur, ensure_ascii=False) if cur else '（未回填）'
        mark = '｜✅ 已回填' if cur else ''
        lines += [f"## {c['id']}（{c['cat']}｜{c['assert']}｜建议 kind=`{kind}`{mark}）", '',
                  f"- 问法：{c['q']}",
                  f"- 历史 record：{rec['id']}",
                  f"- 现状 expected：`{cur_s}`",
                  f"- SQL：`{(rec['sql'] or '')[:300]}`",
                  f"- 字段：{fields}",
                  '- 结果行：']
        for i, row in enumerate(rows[:10]):
            lines.append(f'  - [{i}] {json.dumps(row, ensure_ascii=False)}')
        if len(rows) > 10:
            lines.append(f'  - …共 {len(rows)} 行')
        if not rows:
            lines.append('  - （空结果）')
        lines.append('')
    if no_hist:
        lines += ['---', '', f'**无历史结果（{len(no_hist)} 题）**：' + '、'.join(no_hist), '']
    out.write_text('\n'.join(lines), encoding='utf-8')
    print(f'candidates -> {out}（无历史 {len(no_hist)} 题）')
    return out


def main_cli():
    ap = argparse.ArgumentParser(description='Phase 0 评测跑批')
    ap.add_argument('--id', nargs='*', help='只跑指定题号')
    ap.add_argument('--repeat', type=int, default=1, help='每题重复次数（默认 1）')
    ap.add_argument('--datasource', type=int, default=1, help='评测数据源 id（默认 1）')
    ap.add_argument('--force-track', choices=['llm', 'dsl'], default=None,
                    help='Phase 7 双轨互补：llm=进程内关 DSL_COMPILE（纯 LLM 轨）；'
                         'dsl=进程内开 DSL_COMPILE（编译轨）；不传=按开关原值')
    ap.add_argument('--dry', action='store_true', help='只列题不执行')
    ap.add_argument('--only-regression', action='store_true', help='P1-3 只跑回归集（regression 标记题）')
    ap.add_argument('--split', choices=['all', 'tune', 'holdout'], default='all',
                    help='P1-3 留出分层：all=全部；tune=调参集（缺省 split）；holdout=留出集')
    ap.add_argument('--aggregate-only', action='store_true',
                    help='P1-3 只出聚合指标（不落逐题明细，供留出集防污染）')
    ap.add_argument('--export-candidates', action='store_true',
                    help='P1-3 A3：从历史记录导出真值候选审核清单（不跑批）')
    ap.add_argument('--out', default=None, help='报告输出路径（默认 tests/evals/report_<ts>.md）')
    args = ap.parse_args()

    if args.export_candidates:
        export_candidates(load_cases(args.id))
        return 0

    if args.force_track == 'llm':
        # 纯 LLM 轨：关 DSL_COMPILE（普通题早退回退 LLM）+ 关 CALC_ENGINE
        # （calc 题否则走 calc 编译轨，见问题17方案C——force llm 需一并关）
        settings.DSL_COMPILE_ENABLED = False
        settings.CALC_ENGINE_ENABLED = False
    elif args.force_track == 'dsl':
        settings.DSL_COMPILE_ENABLED = True
    if args.force_track:
        print(f'force-track={args.force_track} DSL_COMPILE_ENABLED={settings.DSL_COMPILE_ENABLED} '
              f'CALC_ENGINE_ENABLED={settings.CALC_ENGINE_ENABLED}')

    cases = load_cases(args.id)
    if args.only_regression:  # P1-3 回归层：--only-regression 快跑防反弹网
        cases = [c for c in cases if c.get('regression')]
        if not cases:
            print('无 regression 标记题（先圈定回归集）')
            return 1
    if args.split in ('tune', 'holdout'):  # P1-3 留出分层：缺省 split 视为 tune
        cases = [c for c in cases if (c.get('split') or 'tune') == args.split]
        if not cases:
            print(f'无 split={args.split} 题目')
            return 1
    if not cases:
        print('无匹配题目')
        return 1
    print(f'loaded {len(cases)} cases (repeat={args.repeat}, split={args.split})')
    if args.dry:
        for c in cases:
            print(f"{c['id']} [{c['assert']}] ds{c.get('datasource', args.datasource)} {c['q']}")
        return 0

    results = asyncio.run(run_all(cases, args.repeat, args.datasource))
    out = Path(args.out) if args.out else Path(__file__).with_name(
        f'report_{datetime.now():%Y%m%d_%H%M}.md')
    passed, total = write_report(results, cases, out, aggregate_only=args.aggregate_only)
    print(f'\nTOTAL {passed}/{total} = {passed / total * 100:.1f}%  report -> {out}')
    return 0 if passed == total else 2


if __name__ == '__main__':
    sys.exit(main_cli())
