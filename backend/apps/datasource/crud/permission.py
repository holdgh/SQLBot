import json
from typing import List, Optional

import sqlglot
from sqlalchemy import and_, cast, or_
from sqlglot import exp
from sqlbot_xpack.permissions.api.permission import transRecord2DTO
from sqlbot_xpack.permissions.models.ds_permission import DsPermission, PermissionDTO
from sqlbot_xpack.permissions.models.ds_rules import DsRules

from apps.datasource.crud.row_permission import transFilterTree
from apps.datasource.models.datasource import CoreDatasource, CoreField, CoreTable
from apps.db.db import get_sqlglot_dialect
from common.core.deps import CurrentUser, SessionDep
from common.error import SingleMessageError
from common.utils.utils import SQLBotLogUtil
from sqlalchemy.dialects.postgresql import JSONB


# ========= 【改造标记 P0-1】↓ get_row_permission_filters 返回 (filters, verdict)（fail-open → fail-closed） =========
def get_row_permission_filters(session: SessionDep, current_user: CurrentUser, ds: CoreDatasource,
                               tables: Optional[list] = None, single_table: Optional[CoreTable] = None) -> tuple[list, str]:
    """取当前用户的行权限过滤条件 → (filters, verdict)。

    P0-1 第三层修复（2026-11-13 拍板，fail-open → fail-closed）：
    verdict 'ok'/'empty'/'deny'/'fault'，见 transFilterTree 文档。
    - 'deny'  ：任一在查表规则求值恒假 → 调用方按「无权限查看该数据」反馈，不告警；
    - 'fault' ：任一在查表规则引用失效 → 调用方拒答「校验暂时失败，请稍后重试」+ 管理员告警；
    filters 每项: {"table": 表名, "filter": where 片段}（仅 verdict='ok' 时非空）。
    """
    if single_table:
        table_list = [session.get(CoreTable, single_table.id)]
    else:
        table_list = session.query(CoreTable).filter(
            and_(CoreTable.ds_id == ds.id, CoreTable.table_name.in_(tables))
        ).all()

    filters = []
    verdict = 'empty'
    if is_normal_user(current_user):
        # contain_rules = session.query(DsRules).all()
        for table in table_list:
            row_permissions = session.query(DsPermission).filter(
                and_(DsPermission.table_id == table.id, DsPermission.type == 'row')).all()
            res: List[PermissionDTO] = []
            if row_permissions is not None:
                for permission in row_permissions:
                    # check permission and user in same rules
                    obj = session.query(DsRules).filter(
                        and_(DsRules.permission_list.op('@>')(cast([permission.id], JSONB)),
                             or_(DsRules.user_list.op('@>')(cast([f'{current_user.id}'], JSONB)),
                                 DsRules.user_list.op('@>')(cast([current_user.id], JSONB))))
                    ).first()
                    if obj is not None:
                        res.append(transRecord2DTO(session, permission))

                    # flag = False
                    # for r in contain_rules:
                    #     p_list = json.loads(r.permission_list)
                    #     u_list = json.loads(r.user_list)
                    #     if p_list is not None and u_list is not None and permission.id in p_list and (
                    #             current_user.id in u_list or f'{current_user.id}' in u_list):
                    #         flag = True
                    #         break
                    # if flag:
                    #     res.append(transRecord2DTO(session, permission))
            where_str, t_verdict = transFilterTree(session, current_user, res, ds)
            if t_verdict == 'fault':
                return [], 'fault'  # fail-closed：故障拒答优先，不再静默跳过该表规则
            if t_verdict == 'deny':
                return [], 'deny'
            if where_str:
                filters.append({"table": table.table_name, "filter": where_str})
                verdict = 'ok'
    return filters, verdict
# ---- 旧代码注释保留（P0-1 前原实现，禁止删除）----
# def get_row_permission_filters(session: SessionDep, current_user: CurrentUser, ds: CoreDatasource,
#                                tables: Optional[list] = None, single_table: Optional[CoreTable] = None):
#     if single_table:
#         table_list = [session.get(CoreTable, single_table.id)]
#     else:
#         table_list = session.query(CoreTable).filter(
#             and_(CoreTable.ds_id == ds.id, CoreTable.table_name.in_(tables))
#         ).all()
#
#     filters = []
#     if is_normal_user(current_user):
#         for table in table_list:
#             row_permissions = session.query(DsPermission).filter(
#                 and_(DsPermission.table_id == table.id, DsPermission.type == 'row')).all()
#             res: List[PermissionDTO] = []
#             if row_permissions is not None:
#                 for permission in row_permissions:
#                     # check permission and user in same rules
#                     obj = session.query(DsRules).filter(
#                         and_(DsRules.permission_list.op('@>')(cast([permission.id], JSONB)),
#                              or_(DsRules.user_list.op('@>')(cast([f'{current_user.id}'], JSONB)),
#                                  DsRules.user_list.op('@>')(cast([current_user.id], JSONB))))
#                     ).first()
#                     if obj is not None:
#                         res.append(transRecord2DTO(session, permission))
#             where_str = transFilterTree(session, current_user, res, ds)
#             if where_str:
#                 filters.append({"table": table.table_name, "filter": where_str})
#     return filters
# ========= 【改造标记 P0-1】↑ get_row_permission_filters verdict 改造结束 =========


def get_column_permission_fields(session: SessionDep, current_user: CurrentUser, table: CoreTable,
                                 fields: list[CoreField], contain_rules: list[DsRules]):
    if is_normal_user(current_user):
        column_permissions = session.query(DsPermission).filter(
            and_(DsPermission.table_id == table.id, DsPermission.type == 'column')).all()
        if column_permissions is not None:
            for permission in column_permissions:
                # check permission and user in same rules
                obj = session.query(DsRules).filter(
                    and_(DsRules.permission_list.op('@>')(cast([permission.id], JSONB)),
                         or_(DsRules.user_list.op('@>')(cast([f'{current_user.id}'], JSONB)),
                             DsRules.user_list.op('@>')(cast([current_user.id], JSONB))))
                ).first()
                if obj is not None:
                    permission_list = json.loads(permission.permissions)
                    fields = filter_list(fields, permission_list)

                # flag = False
                # for r in contain_rules:
                #     p_list = json.loads(r.permission_list)
                #     u_list = json.loads(r.user_list)
                #     if p_list is not None and u_list is not None and permission.id in p_list and (
                #             current_user.id in u_list or f'{current_user.id}' in u_list):
                #         flag = True
                #         break
                # if flag:
                #     permission_list = json.loads(permission.permissions)
                #     fields = filter_list(fields, permission_list)
    return fields


def is_normal_user(current_user: CurrentUser):
    return current_user.id != 1


def filter_list(list_a, list_b):
    id_to_invalid = {}
    for b in list_b:
        if not b['enable']:
            id_to_invalid[b['field_id']] = True

    return [a for a in list_a if not id_to_invalid.get(a.id, False)]


# ========= 【改造标记 COLUMN-PERM】↓ 方案 a：问数链路列权限校验（2026-11-19 拍板：可访问语义、全树列引用、fail-closed、行列冲突文案分流；C 项配置侧事前校验另立问题 29 待排期） =========
def extract_sql_column_refs(sql: str, ds_type: str = None) -> tuple:
    """纯函数：全树提取 SQL 引用列名（lower）+ Star 限定符（lower，''=裸 *）+ 表名映射 {alias_lower: 原样表名}。

    只认 Column 位置的 Star（`*`/`t.*`），COUNT(*) 等函数内 Star 不触发；
    解析失败返回 (None, None, None) → 调用方 fail-closed 拒答。
    """
    dialect = get_sqlglot_dialect(ds_type)
    try:
        statements = sqlglot.parse(sql, dialect=dialect)
    except Exception:  # noqa: BLE001
        return None, None, None
    cols: set = set()
    star_quals: set = set()
    alias_map: dict = {}
    for stmt in statements:
        if not stmt:
            continue
        for tbl in stmt.find_all(exp.Table):
            if tbl.name:
                alias_map.setdefault((tbl.alias or tbl.name).lower(), tbl.name)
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
    return cols, star_quals, alias_map


def extract_filter_columns(row_filters: list | None, ds_type: str | None = None) -> set:
    """纯函数：行权限 where 片段 → 引用列名（lower）；仅用于行列冲突识别（文案分流 + [CONFIG-CONFLICT] 日志），不参与拦截。

    片段列名带方言引号（transTreeItem L167 `db.prefix+field_name+db.suffix`，MySQL=反引号）——必须按数据源方言 parse，
    默认方言解析反引号失败会静默漏识别（2026-11-20 回归发现）。
    """
    dialect = get_sqlglot_dialect(ds_type)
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


def check_column_permission(session: SessionDep, current_user: CurrentUser, ds: CoreDatasource,
                            sql: str, row_filters: list | None = None) -> None:
    """执行前列权限校验（方案 a，2026-11-19 拍板）：违规 raise SingleMessageError（fail-closed）。

    - 管理员（id=1）短路放行；
    - SQL 引用表在本 ds 无 CoreTable 记录（动态逻辑表等）→ 该表无列权限配置面；全部不可校验 → 放行；
    - 拒答文案：被拒列 ∩ 行权限注入列 ≠ 空 → 「权限配置冲突，请联系管理员」+ [CONFIG-CONFLICT] 日志
      （行列权限配置矛盾由管理员修正，系统不豁免不兜底——2026-11-19 拍板）；否则
      「无权限查看列：col（中文注释）…」，注释取 CoreField.custom_comment。
    """
    if not is_normal_user(current_user):
        return
    refs, star_quals, alias_map = extract_sql_column_refs(sql, ds_type=getattr(ds, 'type', None))
    if refs is None:
        SQLBotLogUtil.error(f'[COLUMN-PERMISSION] sql parse failed (fail-closed), sql={sql}')
        raise SingleMessageError('SQL 无法解析，已拒绝执行')
    table_names = sorted(set(alias_map.values()))
    core_tables = session.query(CoreTable).filter(
        and_(CoreTable.ds_id == ds.id, CoreTable.table_name.in_(table_names))).all() if table_names else []
    if not core_tables:
        return  # 动态逻辑表/无物理表可校验：无列权限配置面
    contain_rules = session.query(DsRules).all()
    table_access: dict = {}
    comment_map: dict = {}
    for ct in core_tables:
        all_fields = session.query(CoreField).filter(CoreField.table_id == ct.id).all()
        checked = [f for f in all_fields if f.checked]
        allowed_fields = get_column_permission_fields(
            session=session, current_user=current_user, table=ct, fields=checked, contain_rules=contain_rules)
        table_access[ct.table_name] = (
            {f.field_name.lower() for f in allowed_fields if f.field_name},
            {f.field_name.lower() for f in all_fields if f.field_name})
        for f in all_fields:
            if f.field_name and f.custom_comment and f.field_name.lower() not in comment_map:
                comment_map[f.field_name.lower()] = f.custom_comment.strip()
    ok, denied = judge_column_access(refs, star_quals, alias_map, table_access)
    if ok:
        return
    injected = extract_filter_columns(row_filters, ds_type=getattr(ds, 'type', None))
    conflict = bool(denied & injected)
    _denied_list = sorted(denied)
    if conflict:
        SQLBotLogUtil.error(f'[COLUMN-PERMISSION][CONFIG-CONFLICT] row-permission field not accessible, '
                            f'denied={_denied_list}, conflict={sorted(denied & injected)}, sql={sql}')
        raise SingleMessageError('权限配置冲突，请联系管理员')
    _shown = _denied_list[:5]
    _text = '、'.join(f'{c}（{comment_map[c]}）' if comment_map.get(c) else c for c in _shown)
    if len(_denied_list) > 5:
        _text += f' 等 {len(_denied_list)} 列'
    SQLBotLogUtil.error(f'[COLUMN-PERMISSION] denied columns={_denied_list}, sql={sql}')
    raise SingleMessageError(f'无权限查看列：{_text}')
# ========= 【改造标记 COLUMN-PERM】↑ 结束 =========
