"""行权限确定性注入器（P0-1 方案 B，2026-11-13 拍板）。

用 sqlglot AST（抽象语法树）代码级改写替代 LLM 行权限改写：
同一输入必得同一输出、可程序化复检；注入失败一律返回 error_code 由调用方拒答
（fail-closed，v1.2 #14 已同步修订——权限规则是管理员硬规则，失败不能无视）。

语义约定：
- 注入层恒 AND：权限条件以 AND 挂到目标表所在最内层 SELECT 的顶层 WHERE；
  条件片段内部的 AND/OR 为规则配置原样黑盒，不展开不改写。
- 目标定位：按 filter 声明的表名匹配 SQL 中的表引用（含别名、CTE 作用域），
  每个匹配引用各自注入（自 JOIN 两侧、UNION 各分支均须生效，否则泄漏）。
- 裸列补表限定：规则片段列无表前缀，注入时按匹配引用的别名/表名补
  `alias.col`，避免多表查询列歧义。
- 自检复检：注入产物重新解析、表引用集合注入前后必须一致（注入不增表）、
  每个已注入条件文本在产物中存在；任一不过 → self_check_failed。
"""

# ========= 【改造标记 P0-1】↓ row_permission_inject 行权限确定性注入器（新模块，方案 B） =========


from sqlglot import exp, parse, parse_one

from common.utils.utils import SQLBotLogUtil

# error_code 约定（调用方按 fail-closed 拒答，统一用户文案「校验暂时失败，请稍后重试」+ 管理员日志）
ERR_PARSE = 'parse_error'                    # 原 SQL 不可解析 / 非单语句
ERR_FILTER_PARSE = 'filter_parse_error'      # 规则 where 片段不可解析
ERR_TABLE_NOT_FOUND = 'table_not_found'      # 规则声明的表在 SQL 中无引用
ERR_SCOPE = 'scope_not_found'                # 表引用向上找不到所属 SELECT 作用域
ERR_SELF_CHECK = 'self_check_failed'         # 注入后复检未通过


def _get_dialect(ds_type: str | None) -> str | None:
    try:
        from apps.db.db import get_sqlglot_dialect
    except ImportError:
        import sqlbot_xpack  # noqa: F401

        from apps.db.db import get_sqlglot_dialect
    return get_sqlglot_dialect(ds_type)


def _parse_single(sql: str, dialect: str | None) -> tuple[exp.Expression | None, str | None]:
    """解析 SQL → (首语句 AST, None) 或 (None, error_code)；多语句拒收（防绕过注入）。"""
    try:
        statements = [s for s in parse(sql, dialect=dialect) if s is not None]
    except Exception:  # noqa: BLE001
        return None, ERR_PARSE
    if not statements:
        return None, ERR_PARSE
    if len(statements) > 1:
        return None, ERR_PARSE
    return statements[0], None


def _parse_filter_condition(cond_sql: str, dialect: str | None) -> exp.Condition | None:
    """规则 where 片段 → 条件 AST；失败返回 None。"""
    try:
        stmt = parse_one(f'SELECT 1 WHERE ({cond_sql})', dialect=dialect)
        where = stmt.args.get('where') if stmt is not None else None
        if where is None:
            return None
        return where.this
    except Exception:  # noqa: BLE001
        return None


def _find_nearest_select(node: exp.Expression) -> exp.Select | None:
    p = node.parent
    while p is not None and not isinstance(p, exp.Select):
        p = p.parent
    return p


def _qualify_columns(cond: exp.Condition, alias: str) -> None:
    """给片段中的裸列补表限定（alias.col），多表查询防列歧义。"""
    for col in cond.find_all(exp.Column):
        if not col.table:
            col.set('table', exp.to_identifier(alias))


def _non_cte_table_names(stmt: exp.Expression) -> set:
    cte_names = {cte.alias for cte in stmt.find_all(exp.CTE) if cte.alias}
    return {t.name for t in stmt.find_all(exp.Table) if t.name and t.name not in cte_names}


def _normalize(text: str) -> str:
    return ' '.join(text.split())


def inject_row_permission(sql: str, filters: list, ds_type: str | None) -> tuple[str | None, str | None]:
    """确定性注入行权限条件。

    Args:
        sql: 待注入 SQL（上游已过表白名单校验）。
        filters: [{"table": 表名, "filter": where 片段}]，每表一条（多规则已在规则层恒 AND）。
        ds_type: 数据源类型（方言映射）。

    Returns:
        (injected_sql, None) 注入成功；(None, error_code) 失败——调用方一律拒答，不回退原 SQL。
    """
    if not filters:
        return sql, None

    dialect = _get_dialect(ds_type)
    stmt, err = _parse_single(sql, dialect)
    if err:
        return None, err

    tables_before = _non_cte_table_names(stmt)

    injected_texts = []
    for f in filters:
        table_name = (f.get('table') or '').lower()
        cond_sql = f.get('filter') or ''
        cond = _parse_filter_condition(cond_sql, dialect)
        if cond is None:
            return None, ERR_FILTER_PARSE

        matches = [t for t in stmt.find_all(exp.Table)
                   if t.name and t.name.lower() == table_name]
        if not matches:
            # 规则声明的表在 SQL 中无引用：过滤按表生效，无关表不注入（调用方按实际表取规则，此处理应不出现；
            # 出现即规则/表清单不一致，fail-closed 拒答）
            return None, ERR_TABLE_NOT_FOUND

        for m in matches:
            select = _find_nearest_select(m)
            if select is None:
                return None, ERR_SCOPE
            cond_copy = cond.copy()
            alias = m.alias_or_name
            _qualify_columns(cond_copy, alias)
            existing = select.args.get('where')
            if existing is not None:
                merged = exp.and_(existing.this, cond_copy)  # 执行AND连接【拼接权限条件】
            else:
                merged = cond_copy  # 当原始sql不存在条件时，直接采用权限条件
            select.set('where', exp.Where(this=merged))  # 对原始SQL采用新where条件
            injected_texts.append(cond_copy.sql(dialect=dialect))

    final_sql = stmt.sql(dialect=dialect)

    # ===== 自检复检（拍板四判定之「改写后复检」）=====
    reparsed, err = _parse_single(final_sql, dialect)
    if err:
        SQLBotLogUtil.error(f'[ROW-PERMISSION] self-check reparse failed: {err}')
        return None, ERR_SELF_CHECK
    if _non_cte_table_names(reparsed) != tables_before:
        SQLBotLogUtil.error('[ROW-PERMISSION] self-check failed: table set changed after injection')
        return None, ERR_SELF_CHECK
    final_norm = _normalize(final_sql)
    for text in injected_texts:
        if _normalize(text) not in final_norm:
            SQLBotLogUtil.error(f'[ROW-PERMISSION] self-check failed: injected condition missing: {text}')
            return None, ERR_SELF_CHECK

    return final_sql, None
# ========= 【改造标记 P0-1】↑ row_permission_inject 注入器结束 =========
