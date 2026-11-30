"""# ========= 【改造标记 DSL-COMPILE】↓ Phase 5 SQL Builder 模块（DSL → SQL 确定性编译，G1 独立模块） =========

权威规格：v201改造方案_v1.2.md Phase 5 章节与第九节；方案分析 selfdoc/v201/detail/phase5-sql-builder方案分析.md。

分流原则（双轨永久，G2）：仅「单表聚合主干 + calculation=none + atomic 指标」进编译轨；
任一条件不满足/解析失败/编译异常 → 返回 None 走原 generate_sql（LLM 永久轨）。
开关关（DSL_COMPILE_ENABLED=False）= 零开销早退、不记 op17；开关开 = 必记一条 op17（含 no_plan）。
编译器自身故障绝不影响问数主流程：整包 try/except 兜底 → llm_fallback(internal_error)。

拍板（2026-10-26 五点全按建议）：
① 首期编译范围 aggregate/detail/trend + calculation=none + 单表 + atomic；
② 方言白名单首期 mysql/postgresql；
③ chart-type 规则映射 detail→table、trend→line、aggregate 有维度→bar/单值→table；
④ enforce 代码完整实现、走查临时开实测；
⑤ aggregation 仲裁以 metric_definition 固化口径为准 + op17 记差异（G3）。
"""
import re
from typing import Any

import orjson
import sqlglot
from sqlalchemy import select as sa_select
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session
from sqlglot import exp

from apps.chat.curd.chat import end_log, start_log
from apps.chat.models.chat_model import OperationEnum
from apps.chat.schemas.query_plan import QueryPlan, TimeWindow
from apps.db.db import get_sqlglot_dialect
from apps.metric.models.metric_model import (
    Dimension,
    MetricDefinition,
    MetricDimensionRelation,
)
from common.core.config import settings
from common.utils.time_window import _time_window_conditions
from common.utils.utils import SQLBotLogUtil

# 拍板①：首期可编译 query_type；calculation 必须 none（compare/rank/share/yoy/qoq 属 Phase 6 或无结构字段）
COMPILED_QUERY_TYPES = {'aggregate', 'detail', 'trend'}
# 问题17 方案C（2026-10-29 拍板）：计算题并入编译轨接管——calculation∈此集 ∧ query_type∈此集时
# 编译「当期窗」SQL（合成 answer，LLM 不生成主 SQL），前期补算与公式合并由 calc_engine 负责；
# 单一真源由 calc_engine.SUPPORTED_CALC_TYPES 引用（反向 import 会成环，故常量定义于此）。
CALC_COMPILE_TYPES = {'yoy', 'qoq', 'growth'}
CALC_COMPILE_QUERY_TYPES = {'aggregate', 'compare'}
# 拍板②：首期方言白名单（按 ds.type 原值，doris/starrocks 等即使 sqlglot 族内也回退）
DIALECT_WHITELIST = {'mysql', 'postgresql'}
MONTH_ALIAS = '月份'
ROW_LIMIT = 1000  # 与提示词行限规则同源（enable_sql_row_limit 开时附加）
AGG_FUNCTIONS = {'sum': exp.Sum, 'count': exp.Count, 'avg': exp.Avg, 'max': exp.Max, 'min': exp.Min}

# operator 归一白名单（提示词枚举 =|!=|>|<|>=|<=|in|like + between），含中文/符号别名
_OPERATOR_ALIASES = {
    '=': 'eq', '==': 'eq', 'eq': 'eq', 'equals': 'eq', '等于': 'eq',
    '!=': 'ne', '<>': 'ne', 'ne': 'ne', 'neq': 'ne', '不等于': 'ne',
    '>': 'gt', 'gt': 'gt', '大于': 'gt',
    '<': 'lt', 'lt': 'lt', '小于': 'lt',
    '>=': 'ge', 'ge': 'ge', 'gte': 'ge', '大于等于': 'ge', '不小于': 'ge',
    '<=': 'le', 'le': 'le', 'lte': 'le', '小于等于': 'le', '不大于': 'le',
    'in': 'in',
    'not in': 'not_in',
    'like': 'like', 'contains': 'like', '包含': 'like',
    'between': 'between',
}
# trend 的 plan.dimensions 允许的时间词（其余非时间维度 → scope 回退）
_TIME_DIM_WORDS = {'月份', '月度', '年月', '统计日期', '日期', '时间', '年', '季度',
                   'date', 'month', 'year', 'time'}


class _Fallback(Exception):
    """编译轨内部回退信号：带 reason 码，由入口统一记 op17 后返回 None。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _metric_matches(name: str, ds_id: Any, metrics: list) -> Any | None:
    """按 metric_name（ci）解析；多 ds 命中优先当前 ds；空名/无命中 → None。"""
    target = (name or '').strip().lower()
    if not target:
        return None
    hits = [m for m in metrics if (m.metric_name or '').strip().lower() == target]
    for m in hits:
        if m.source_ds_id == ds_id:
            return m
    return hits[0] if hits else None


def _metric_in_ds(metric: Any, ds_id: Any) -> bool:
    if metric.source_ds_id is not None and metric.source_ds_id != ds_id:
        return False
    if metric.specific_ds and ds_id not in (metric.datasource_ids or []):
        return False
    return True


def _resolve_dims(session: Session, ds_id: Any) -> dict[str, Any]:
    """维度名与别名（ci）→ Dimension 行索引。"""
    rows = session.execute(sa_select(Dimension)).scalars().all()
    index: dict[str, Any] = {}
    for d in rows:
        if d.source_ds_id is not None and d.source_ds_id != ds_id:
            continue
        if d.dimension_name:
            index.setdefault(d.dimension_name.strip().lower(), d)
        for alias in (d.aliases or []):
            if isinstance(alias, str) and alias.strip():
                index.setdefault(alias.strip().lower(), d)
    return index


def _resolve_filter_column(field: str, table: str, session: Session,
                           dim_index: dict[str, Any]) -> str | None:
    """filter field → 列名：① 维度名/别名（同表）② 该表真实列名（core_field）。失败 → None。"""
    f = (field or '').strip()
    if not f:
        return None
    dim = dim_index.get(f.lower())
    if dim is not None:
        col = dim.column_name
        if not col:
            return None
        if dim.source_table and dim.source_table != table:
            return None
        return col
    # 真实列直配（术语库为纯文本词无结构映射，首期不作解析源——方案边界注记）
    try:
        rows = session.execute(sa_text(
            'select f.field_name from core_field f '
            'join core_table t on t.id = f.table_id '
            'where t.table_name = :tbl'), {'tbl': table}).fetchall()
        names = {(r[0] or '').strip().lower() for r in rows}
        if f.lower() in names:
            return f
    except Exception as e:  # noqa: BLE001
        SQLBotLogUtil.error(f'[DSL-COMPILE] core_field lookup failed: {e}', exc_info=True)
    return None


def _normalize_operator(op: str) -> str | None:
    return _OPERATOR_ALIASES.get((op or '').strip().lower())


def _lit(v: Any) -> exp.Literal:
    # 字面量统一按字符串常量输出（未知类型 literal 由目标库按列类型隐式强转，MySQL/PG 通用）
    if isinstance(v, bool):
        v = 'true' if v else 'false'
    return exp.Literal.string(str(v))


# ========= 【改造标记 TIME-WINDOW-END】↓ 2026-11-30：_time_end_exclusive / _time_window_conditions 抽至 common.utils.time_window（消除循环导入），本文件顶部 import 复用 =========





_DATE_RE = re.compile(r'\d{4}[-/]?\d{1,2}[-/]?\d{1,2}([ T]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?)?')


def _is_text_like_value(v: Any) -> bool:
    """B1（2026-10-27 拍板）：eq 该否编译为 LIKE 包含匹配的判定。
    【改造标记 DSL-TEXT-EQ】2026-11-25 问题16 方案C 撤销 B1：本函数保留供回退参考，当前
    未在 `_filter_condition` 使用（文本 eq 已一律等值）。

    数字 / 日期时间形态 / 布尔 → False（保持等号）；
    值内含 LIKE 通配符（% _ \\）→ False（回退精确等号，避免通配失控；
    escape 子句在 MySQL/PG 存在字符串字面量方言差异，故用回退实现同一目的）；
    其余文本 → True。
    """
    if v is None or isinstance(v, bool):
        return False
    s = str(v)
    if not s.strip():
        return False
    if any(c in s for c in ('%', '_', '\\')):
        return False
    try:
        float(s)
        return False
    except ValueError:
        pass
    if _DATE_RE.fullmatch(s.strip()):
        return False
    return True


def _filter_condition(item: Any, column: str) -> exp.Condition | None:
    """单个 FilterItem → sqlglot 条件；值/operator 不合法 → None（调用方回退）。"""
    op = _normalize_operator(item.operator)
    if op is None:
        return None
    col = exp.column(column)
    if op == 'in':
        values = item.value if isinstance(item.value, (list, tuple)) else [item.value]
        if not values or any(v is None for v in values):
            return None
        return exp.In(this=col, expressions=[_lit(v) for v in values])
    if op == 'not_in':
        values = item.value if isinstance(item.value, (list, tuple)) else [item.value]
        if not values or any(v is None for v in values):
            return None
        return exp.Not(this=exp.In(this=col, expressions=[_lit(v) for v in values]))
    if op == 'between':
        values = item.value if isinstance(item.value, (list, tuple)) else []
        if len(values) != 2 or any(v is None for v in values):
            return None
        return exp.Between(this=col, low=_lit(values[0]), high=_lit(values[1]))
    if op == 'like':
        if item.value is None:
            return None
        v = str(item.value)
        if '%' not in v:
            v = f'%{v}%'
        return exp.Like(this=col, expression=exp.Literal.string(v))
    # 标量比较族
    if item.value is None or isinstance(item.value, (list, tuple)):
        return None
    # ========= 【改造标记 DSL-TEXT-EQ】↓ 文本等值改等号（问题16 方案C，2026-11-25） =========
    # 撤销 B1（2026-10-27 拍板）：原「文本 eq → LIKE '%值%'」会误吞国家/地区名的属地
    # （如 '英国' 命中 '开曼群岛(英国)' 等 → 数值偏大），且 LLM 轨实际为等值口径，B1 反致
    # 双轨分叉。口语↔库存值差异（如 '黑龙江' vs '黑龙江省'）改由术语层维护；代码侧一律等值。
    # if op == 'eq' and _is_text_like_value(item.value):
    #     return exp.Like(this=col, expression=exp.Literal.string(f'%{str(item.value)}%'))
    # ========= 【改造标记 DSL-TEXT-EQ】↑ 结束 =========
    rhs = _lit(item.value)
    return {'eq': exp.EQ, 'ne': exp.NEQ, 'gt': exp.GT, 'lt': exp.LT,
            'ge': exp.GTE, 'le': exp.LTE}[op](this=col, expression=rhs)


def _month_expr(column: str, read_dialect: str | None) -> exp.Expression:
    """月份提取表达式：MySQL 直接 SUBSTRING；PG 走 CAST(col AS text)（拍板②方言内通用）。"""
    if read_dialect == 'postgres':
        snippet = 'SUBSTRING(CAST(x AS text), 1, 7)'
    else:
        snippet = 'SUBSTRING(x, 1, 7)'
    node = sqlglot.parse_one(snippet, read=read_dialect)
    node.find(exp.Column).replace(exp.column(column))
    return node


def _chart_type(query_type: str, has_dims: bool) -> str:
    # 拍板③：规则映射（DSL 轨道无 LLM 选图表）
    if query_type == 'detail':
        return 'table'
    if query_type == 'trend':
        return 'line'
    return 'bar' if has_dims else 'table'


def _normalize_plan_semantics(plan: QueryPlan) -> None:
    """问题24 方案B（2026-11-11 拍板）：detail+聚合指标矛盾组合以聚合语义归一化（就地改写）。

    决策树：矛盾组合（query_type=detail ∧ 任一 metric ref 自报 aggregation）
    → query_type=aggregate；此后有维度列走 aggregate+GROUP BY、无维度列走
    纯聚合 SUM 不加 GROUP BY。限定 calculation=none（calc 题的 detail 误标属
    calc 轨 scope 面=问题 20 领地，不在此改）。置于 _resolve_scope 之前：
    detail 门（detail∧无维度→scope）只继续拦真明细（ref 无聚合自报）。
    """
    if (plan.query_type == 'detail'
            and plan.calculation.type == 'none'
            and any(ref.aggregation for ref in plan.metrics)):
        plan.query_type = 'aggregate'


def _resolve_scope(plan: QueryPlan) -> str | None:
    """拍板① 范围判定（纯结构，不碰库）。返回 None=通过，否则 reason 码。

    问题17 方案C（2026-10-29）：calculation∈CALC_COMPILE_TYPES 的计算题，
    query_type∈CALC_COMPILE_QUERY_TYPES 时纳入编译（仅编译当期窗）；
    其余 calculation（share/rank 等）与结构不满足维持原回退。
    问题20 方案A（2026-11-02）：计算题仅在 CALC_ENGINE_ENABLED 开时进编译轨
    （方案C「计算题编译放行由 CALC_ENGINE_ENABLED 独立控制」的原意；此前
    DSL_COMPILE_ENABLED 开关独立放行全部题型致 calc 关时计算题误入编译轨、
    无人接管出单期结果）——calc 关 → 回 scope（Phase 5 基线同 reason 码，
    op17 记 llm_fallback scope，LLM 轨出答案型 SQL）。
    """
    if plan.calculation.type in CALC_COMPILE_TYPES and not settings.CALC_ENGINE_ENABLED:
        return 'scope'  # 问题20 方案A：calc 开关关，计算题回退 LLM 轨（Phase 5 基线）
    calc_mode = plan.calculation.type in CALC_COMPILE_TYPES  # 问题17 方案C
    if plan.query_type not in COMPILED_QUERY_TYPES:
        if not (calc_mode and plan.query_type in CALC_COMPILE_QUERY_TYPES):
            return 'scope'
    if plan.calculation.type != 'none' and not calc_mode:
        return 'scope'
    if plan.time_range is None:
        return 'no_time_range'
    if plan.time_range.previous is not None and not calc_mode:
        # 计算题（calc_mode）自带 previous 窗是预期（前期由 calc_engine 补算），不回退
        return 'scope'
    if plan.query_type == 'detail' and not plan.dimensions:
        return 'scope'
    if plan.query_type == 'trend':
        for dim in plan.dimensions:
            if dim.strip().lower() not in _TIME_DIM_WORDS:
                return 'scope'
    if any(f.logic and f.logic != 'and' for f in plan.filters):
        return 'scope'
    return None


def _relation_enabled(session: Session, metric_id: Any, dimension_id: Any) -> bool:
    row = session.execute(sa_select(MetricDimensionRelation).where(
        MetricDimensionRelation.metric_id == metric_id,
        MetricDimensionRelation.dimension_id == dimension_id,
        MetricDimensionRelation.enabled == True,  # noqa: E712
    )).scalars().first()
    return row is not None


def _compile(plan: QueryPlan, service, session: Session, metrics: list,
             dim_index: dict[str, Any], time_window: TimeWindow | None = None) -> tuple[str, dict]:
    """解析 + sqlglot AST 组装（禁字符串拼接）。返回 (sql, meta)；不满足 → raise _Fallback(reason)。

    time_window（Phase 6 计算引擎复用）：None=用 plan.time_range.current（Phase 5 主入口原行为）；
    非 None=用指定窗组装同构子查询（前期窗），其余逻辑逐字一致。
    """
    # ---- 指标解析（G3 仲裁：固化口径优先，plan aggregation 差异记 meta 不回退） ----
    agg_mismatch: list[dict] = []
    resolved: list[dict] = []
    for ref in plan.metrics:
        m = _metric_matches(ref.metric_name, service.ds.id, metrics)
        if m is None or not _metric_in_ds(m, service.ds.id):
            raise _Fallback('metric_resolve')
        if (m.metric_type or 'atomic') != 'atomic':
            raise _Fallback('not_atomic')
        if not m.source_table or not m.source_column or not m.aggregation:
            raise _Fallback('metric_resolve')
        agg_key = (m.aggregation or '').strip().lower()
        if agg_key not in AGG_FUNCTIONS:
            raise _Fallback('metric_resolve')
        if ref.aggregation and ref.aggregation.strip().lower() != agg_key:
            agg_mismatch.append({'metric': m.metric_name,
                                 'plan': ref.aggregation, 'resolved': m.aggregation})
        resolved.append({'row': m, 'agg': agg_key})
    tables = {r['row'].source_table for r in resolved}
    if len(tables) != 1:
        raise _Fallback('multi_table')
    table = next(iter(tables))
    metric0 = resolved[0]['row']
    ds_type = (service.ds.type or '').lower()
    read_dialect = get_sqlglot_dialect(ds_type)

    # ---- 维度解析（trend 特例：时间词维度按 time_field 月分组） ----
    dim_cols: list[str] = []
    if plan.query_type != 'trend':
        for name in plan.dimensions:
            dim = dim_index.get(name.strip().lower())
            if dim is None or not dim.column_name:
                raise _Fallback('dimension_resolve')
            if dim.source_table and dim.source_table != table:
                raise _Fallback('dimension_resolve')
            for r in resolved:
                if not _relation_enabled(session, r['row'].id, dim.id):
                    raise _Fallback('relation')
            dim_cols.append(dim.column_name)

    # ---- 时间与过滤条件 ----
    if not metric0.time_field:
        raise _Fallback('no_time_field')
    if time_window is None:
        if plan.time_range is None:
            raise _Fallback('no_time_range')
        time_window = plan.time_range.current
    # ========= 【改造标记 TIME-WINDOW-END】↓ 2026-11-30：时间窗上界改半开区间（P2 修复，条件构造见 _time_window_conditions） =========
    conditions: list[exp.Condition] = _time_window_conditions(metric0.time_field, time_window)
    # ========= 【改造标记 TIME-WINDOW-END】↑ 结束 =========
    for item in plan.filters:
        column = _resolve_filter_column(item.field, table, session, dim_index)
        if column is None:
            raise _Fallback('filter_resolve')
        cond = _filter_condition(item, column)
        if cond is None:
            raise _Fallback('operator')
        conditions.append(cond)

    # ---- AST 组装（sqlglot>=20 builder 不可变：每步必须重赋值） ----
    select = exp.Select()
    if plan.query_type == 'trend':
        select = select.select(exp.alias_(_month_expr(metric0.time_field, read_dialect), MONTH_ALIAS))
    for r in resolved:
        agg_cls = AGG_FUNCTIONS[r['agg']]
        expr = agg_cls(this=exp.column(r['row'].source_column))
        select = select.select(exp.alias_(expr, r['row'].metric_name))
    for c in dim_cols:
        select = select.select(exp.column(c))
    select = select.from_(exp.table_(table))
    select = select.where(*conditions)
    if plan.query_type == 'trend':
        select = select.group_by(exp.column(MONTH_ALIAS)).order_by(exp.column(MONTH_ALIAS))
    elif dim_cols:
        # 问题24 方案B 底线（2026-11-11）：L358 对指标无条件聚合，凡 SELECT 含维度列
        # 必须 GROUP BY——出门 SQL 结构合法的无条件兜底（未被归一化的 detail 如
        # ref.aggregation 空也兜住）；compare（Phase 6 前期子查询复用）与 aggregate 同构分组。
        select = select.group_by(*[exp.column(c) for c in dim_cols])
    if getattr(service, 'enable_sql_row_limit', False):
        select = select.limit(ROW_LIMIT)

    sql_out = select.sql(dialect=read_dialect)

    # ---- 自检：可解析 ∧ 表白名单（失败 → 回退而非抛错；避免 import llm 的循环依赖） ----
    try:
        parsed = sqlglot.parse_one(sql_out, read=read_dialect)
        used = {t.name for t in parsed.find_all(exp.Table)}
    except Exception as e:  # noqa: BLE001
        raise _Fallback('self_check') from e
    allowed = {str(a).split('.')[-1].strip('`"') for a in (service.table_name_list or [])}
    if not used or not used.issubset(allowed):
        raise _Fallback('self_check')

    meta = {'table': table, 'metric': '、'.join(r['row'].metric_name for r in resolved),
            'dimensions': dim_cols, 'agg_mismatch': agg_mismatch,
            'chart_type': _chart_type(plan.query_type, bool(dim_cols) or plan.query_type == 'trend'),
            'query_type': plan.query_type}
    return sql_out, meta


def compile_plan_to_answer(service, _session: Session,
                           plan: QueryPlan | None) -> str | None:
    """Plan 分流入口：编译成功返回合成 answer（str），否则 None（走 generate_sql）。

    service: llm service 实例（读 ds/table_name_list/enable_sql_row_limit/record）；
    调用方 llm.py 仅一行调用（G1）。副作用：service._dsl_compiled / service._dsl_meta。
    """
    # 问题17 方案C：计算题的编译放行由 CALC_ENGINE_ENABLED 独立控制（不要求 DSL_COMPILE_ENABLED 同开）；
    # 因此 calc 题即使 Phase 5 开关关也会产生 op17（触发来源=计算引擎接管，诊断需要）。
    if not settings.DSL_COMPILE_ENABLED and not (
            settings.CALC_ENGINE_ENABLED and plan is not None
            and plan.calculation.type in CALC_COMPILE_TYPES):
        return None

    service._dsl_compiled = False
    meta: dict[str, Any] = {'route': 'llm_fallback', 'reason': 'internal_error'}
    log = start_log(session=_session, operate=OperationEnum.DSL_COMPILE,
                    record_id=service.record.id, local_operation=True)
    try:
        if plan is not None:
            _normalize_plan_semantics(plan)  # 问题24 方案B：scope 判定前归一化矛盾组合
        reason = _resolve_scope(plan) if plan is not None else 'no_plan'
        if reason is None:
            ds_type = (service.ds.type or '').lower()
            if ds_type not in DIALECT_WHITELIST:
                reason = 'dialect'
        if reason is None:
            metrics = list(_session.execute(sa_select(MetricDefinition)).scalars().all())
            dim_index = _resolve_dims(_session, service.ds.id)
            sql_out, compiled_meta = _compile(plan, service, _session, metrics, dim_index)
            answer = orjson.dumps({
                'success': True,
                'sql': sql_out,
                'tables': [compiled_meta['table']],
                'chart-type': compiled_meta['chart_type'],
            }).decode()
            meta = {'route': 'dsl', 'reason': '', 'sql': sql_out, **compiled_meta}
            service._dsl_compiled = True
            service._dsl_meta = meta
            return answer
        meta = {'route': 'llm_fallback', 'reason': reason}
    except Exception as e:  # noqa: BLE001
        # 编译器自身故障绝不影响问数主流程（G2）：_Fallback 与意外异常统一回退
        reason = getattr(e, 'reason', None)
        meta = {'route': 'llm_fallback', 'reason': reason or 'internal_error'}
        if reason is None:
            SQLBotLogUtil.error(f'[DSL-COMPILE] internal error: {e}', exc_info=True)
    finally:
        service._dsl_meta = meta
        end_log(session=_session, log=log,
                full_message=[{'type': 'ai',
                               'content': orjson.dumps(meta, default=str).decode()}])
    return None


# ========= 【改造标记 DSL-COMPILE】↑ Phase 5 SQL Builder 模块结束 =========
