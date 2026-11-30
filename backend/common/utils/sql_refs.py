"""SQL 列引用提取与列权限判定的纯函数模块（COLUMN-PERM / COLUMN-PERM-ALIAS，2026-11-30）。

从 apps.datasource.crud.permission 抽出的纯函数，用于消除循环导入：permission.py 顶部
`from sqlbot_xpack...` → sqlbot_xpack __init__ → apps.system.api.user → apps.system.schemas.permission
→ apps.datasource.crud.datasource → apps.datasource.crud.permission（绕回自身）。这些纯函数不依赖任何
会触发该循环的业务模块，可被单测直接 import。

方言映射 _dialect_of 复刻 apps.db.db.get_sqlglot_dialect（不直接 import apps.db.db：其传递 import
sqlbot_xpack，同样会触发上述循环导入）。若 db.py 的方言映射发生变更，需同步此处的 _dialect_of。
"""

import sqlglot
from sqlglot import exp

from common.utils.utils import equals_ignore_case


def _dialect_of(ds_type: str | None) -> str | None:
    """复刻 apps.db.db.get_sqlglot_dialect：按数据源类型映射 sqlglot 方言。

    独立实现而不 import apps.db.db，是因为 apps.db.db 传递 import sqlbot_xpack，
    会触发 permission.py 同款的循环导入，破坏本纯函数模块的可独立导入性。
    """
    if equals_ignore_case(ds_type, 'mysql', 'doris', 'starrocks'):
        return 'mysql'
    elif equals_ignore_case(ds_type, 'sqlServer'):
        return 'tsql'
    elif equals_ignore_case(ds_type, 'hive'):
        return 'hive'
    return None


# ========= 【改造标记 COLUMN-PERM】↓ 方案 a：问数链路列权限校验（2026-11-19 拍板：可访问语义、全树列引用、fail-closed；C 项配置侧事前校验另立问题 29 待排期） =========
def extract_sql_column_refs(sql: str, ds_type: str = None, *, with_aliases: bool = False) -> tuple:
    """纯函数：全树提取 SQL 引用列名（lower）+ Star 限定符（lower，''=裸 *）+ 表名映射 {alias_lower: 原样表名}。

    只认 Column 位置的 Star（`*`/`t.*`），COUNT(*) 等函数内 Star 不触发；
    with_aliases=True 时额外返回 SELECT 输出别名集合（lower，第四元组），用于剔除 ORDER BY/GROUP BY 里的别名引用；
    解析失败返回全 None（with_aliases=True 为四元组，否则三元组）→ 调用方 fail-closed 拒答。
    """
    dialect = _dialect_of(ds_type)
    try:
        statements = sqlglot.parse(sql, dialect=dialect)
    except Exception:  # noqa: BLE001
        return (None, None, None, None) if with_aliases else (None, None, None)
    cols: set = set()
    star_quals: set = set()
    alias_map: dict = {}
    out_aliases: set = set()
    for stmt in statements:
        if not stmt:
            continue
        for tbl in stmt.find_all(exp.Table):
            if tbl.name:
                alias_map.setdefault((tbl.alias or tbl.name).lower(), tbl.name)
        # ========= 【改造标记 COLUMN-PERM-ALIAS】↓ 2026-11-30：收集 SELECT 输出别名（ORDER BY/GROUP BY 引用别名时不应判为物理列） =========
        if with_aliases:
            for al in stmt.find_all(exp.Alias):
                if al.alias:
                    out_aliases.add(al.alias.lower())
        # ========= 【改造标记 COLUMN-PERM-ALIAS】↑ 结束 =========
        for col in stmt.find_all(exp.Column):
            if isinstance(col.this, exp.Star):
                star_quals.add((col.table or '').lower() if col.table else '')
            elif col.name:
                cols.add(col.name.lower())
        for star in stmt.find_all(exp.Star):
            # 裸 * 的 parent 是 Select（不是 Column）；t.* 的 parent 是 Column；COUNT(*) 等函数内 Star 忽略
            parent = star.parent
            if isinstance(parent, exp.Select):
                star_quals.add('')
            elif isinstance(parent, exp.Column):
                star_quals.add((parent.table or '').lower() if parent.table else '')
    if with_aliases:
        return cols, star_quals, alias_map, out_aliases
    return cols, star_quals, alias_map


def extract_filter_columns(row_filters: list | None, ds_type: str | None = None) -> set:
    """纯函数：行权限 where 片段 → 引用列名（lower）；仅用于行列冲突识别（文案分流 + [CONFIG-CONFLICT] 日志），不参与拦截。

    片段列名带方言引号（transTreeItem L167 `db.prefix+field_name+db.suffix`，MySQL=反引号）——必须按数据源方言 parse，
    默认方言解析反引号失败会静默漏识别（2026-11-20 回归发现）。
    """
    dialect = _dialect_of(ds_type)
    cols: set = set()
    for f in row_filters or []:
        frag = f.get('filter') if isinstance(f, dict) else None
        if not frag:
            continue
        try:
            stmt = sqlglot.parse_one(f'SELECT 1 FROM _row_perm_x WHERE {frag}', dialect=dialect)
            for col in stmt.find_all(exp.Column):
                if col.name and not isinstance(col.this, exp.Star):
                    cols.add(col.name.lower())
        except Exception:  # noqa: BLE001
            continue  # 片段解析失败：放弃该片段冲突识别（不影响拦截）
    return cols


def judge_column_access(refs: set, star_quals: set, alias_map: dict, table_access: dict) -> tuple:
    """纯函数判定（可访问语义，全树列引用）。

    table_access: {物理表名(原样): (allowed_lower:set, physical_lower:set)}
    返回 (ok, denied_cols lower set)；无可校验表 → (True, set())。
    - 普通列：列名 ∈ 全部可校验表允许列并集（列名归属简化为并集，同名跨表过宽边界已记录）；
    - Star：限定表按 alias_map 归属（查无=CTE/动态 → fallback 全部可校验表）；裸 * → 全部可校验表；
      该表 physical ⊄ allowed → 拒，被拒列 = physical - allowed。
    """
    if not table_access:
        return True, set()
    all_allowed: set = set()
    for allowed, _physical in table_access.values():
        all_allowed |= allowed
    denied = set(refs or set()) - all_allowed
    for qual in star_quals or set():
        if qual:
            mapped = alias_map.get(qual)
            targets = [mapped] if mapped in table_access else list(table_access.keys())
        else:
            targets = list(table_access.keys())
        for tname in targets:
            allowed, physical = table_access[tname]
            if not physical <= allowed:
                denied |= (physical - allowed)
    return (not denied), denied
# ========= 【改造标记 COLUMN-PERM】↑ 结束 =========


# ========= 【改造标记 COLUMN-PERM-ALIAS】↓ 2026-11-30：剔除 SELECT 输出别名被 ORDER BY/GROUP BY 引用产生的伪列 =========
def _filter_output_aliases(refs: set, out_aliases: set, table_access: dict) -> tuple:
    """纯函数：剔除输出别名引用产生的伪列，返回 (剔除后的 refs, 被剔除集合)。

    保守 fail-closed 且「表匹配」：
    - 仅当某列名 ∈ out_aliases 且不在「本次实际查询表（table_access 键）的物理列并集」中时，判定为别名引用并剔除；
    - 别名与物理列同名 → 不剔除，交下游按物理列判定（fail-closed，宁可误拒不漏放）；
    - 库内其他未参与本次查询的表不参与判断（避免把 a 表字段拿去和 b 表做匹配校验）。
    """
    if not out_aliases:
        return set(refs), set()
    queried_physical: set = set()
    for _allowed, physical in table_access.values():
        queried_physical |= physical
    ignored = {c for c in refs if c in out_aliases and c not in queried_physical}
    return set(refs) - ignored, ignored
# ========= 【改造标记 COLUMN-PERM-ALIAS】↑ 结束 =========
