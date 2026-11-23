# Author: Junjun
# Date: 2025/6/25

from typing import List, Dict

from apps.datasource.models.datasource import CoreField, CoreDatasource
from apps.db.constant import DB
from apps.system.models.system_variable_model import SystemVariable
from common.core.deps import SessionDep, CurrentUser


def _escape_sql_value(value: str) -> str:
    """Escape a string value for safe inclusion in a SQL literal.

    Replaces single quotes with two single quotes (standard SQL escaping)
    and strips characters that could break out of the string context.
    """
    if value is None:
        return value
    # Standard SQL escaping: double any embedded single-quote characters
    escaped = str(value).replace("'", "''")
    # Remove backslashes that some drivers interpret as escape characters
    escaped = escaped.replace("\\", "\\\\")
    return escaped


# ========= 【改造标记 P0-1】↓ 第三层 fail-open 修复：transFilterTree 三态 verdict 分流（2026-11-13 拍板） =========
def transFilterTree(session: SessionDep, current_user: CurrentUser, tree_list: List[any],
                    ds: CoreDatasource) -> tuple[str | None, str]:
    """求值行权限规则树（同一表的多规则恒 AND）→ (where 片段, verdict)。

    P0-1 第三层修复（2026-11-13 拍板）：三态求值替代静默跳过——
    - str  ：正常条件片段；
    - False：规则求值恒假（用户无该变量值/值交集空/超限）→ verdict 'deny'，调用方按「无权限」反馈，不告警；
    - None ：引用失效（字段/系统变量不存在、配置结构非法）→ verdict 'fault'，调用方按故障拒答 + 管理员告警。
    verdict: 'ok' 正常有条件 | 'empty' 无有效规则 | 'deny' 求值恒假 | 'fault' 引用失效。
    """
    if tree_list is None:
        return '', 'empty'
    res: List[str] = []
    fault = False
    deny = False
    for dto in tree_list:
        tree = dto.tree
        if tree is None:
            continue
        try:
            tree_exp = transTreeToWhere(session, current_user, tree, ds)
        except Exception as e:  # noqa: BLE001  # 求值异常按配置故障处理（fail-closed），不再向上崩溃或静默放行
            from common.utils.utils import SQLBotLogUtil
            SQLBotLogUtil.error(f'[ROW-PERMISSION] rule evaluation error: {e}', exc_info=True)
            fault = True
            continue
        if tree_exp is None:
            fault = True
        elif tree_exp is False:
            deny = True
        elif tree_exp == '':
            continue
        else:
            res.append(tree_exp)
    if fault:
        return None, 'fault'
    if deny:
        return None, 'deny'
    if not res:
        return '', 'empty'
    return " AND ".join(res), 'ok'
# ---- 旧代码注释保留（P0-1 前原实现，禁止删除）----
# def transFilterTree(session: SessionDep, current_user: CurrentUser, tree_list: List[any],
#                     ds: CoreDatasource) -> str | None:
#     if tree_list is None:
#         return None
#     res: List[str] = []
#     for dto in tree_list:
#         tree = dto.tree
#         if tree is None:
#             continue
#         tree_exp = transTreeToWhere(session, current_user, tree, ds)
#         if tree_exp is not None:
#             res.append(tree_exp)
#     return " AND ".join(res)
# ========= 【改造标记 P0-1】↑ transFilterTree 三态改造结束 =========


_VALID_LOGIC_OPS = {"AND", "OR"}


# ========= 【改造标记 P0-1】↓ transTreeToWhere 三值聚合（AND 含假→假 / OR 剔假 / 故障上抛） =========
def transTreeToWhere(session: SessionDep, current_user: CurrentUser, tree: any, ds: CoreDatasource) -> str | bool | None:
    """规则子树 → 片段三态：str=正常片段（含空串=空树无贡献）、False=子树恒假、None=引用失效（故障）。"""
    if tree is None:
        return ''
    logic = tree['logic']
    # Validate the logic operator to prevent injection via this field
    if logic.upper() not in _VALID_LOGIC_OPS:
        return None

    items = tree['items']
    list: List[str] = []
    has_false = False
    if items is not None:
        for item in items:
            exp: str = None
            if item['type'] == 'item':
                exp = transTreeItem(session, current_user, item, ds)
            elif item['type'] == 'tree':
                exp = transTreeToWhere(session, current_user, item['sub_tree'], ds)
            else:
                return None  # 未知节点类型：配置故障

            if exp is None:
                return None  # 子级引用失效 → 整树故障（fail-closed，不再静默跳过）
            if exp is False:
                has_false = True  # 三值聚合：求值假按逻辑符参与聚合
                continue
            if exp == '':
                continue
            list.append(exp)
    if logic.upper() == 'AND':
        if has_false:
            return False  # AND 列表含假 → 整树恒假
        return '(' + f' {logic} '.join(list) + ')' if len(list) > 0 else ''
    # OR：求值假项对 OR 无贡献，剔除后聚合；剔空（全假）→ 恒假
    if len(list) == 0:
        return False if has_false else ''
    return '(' + f' {logic} '.join(list) + ')'
# ---- 旧代码注释保留（P0-1 前原实现，禁止删除）----
# def transTreeToWhere(session: SessionDep, current_user: CurrentUser, tree: any, ds: CoreDatasource) -> str | None:
#     if tree is None:
#         return None
#     logic = tree['logic']
#     # Validate the logic operator to prevent injection via this field
#     if logic.upper() not in _VALID_LOGIC_OPS:
#         return None
#
#     items = tree['items']
#     list: List[str] = []
#     if items is not None:
#         for item in items:
#             exp: str = None
#             if item['type'] == 'item':
#                 exp = transTreeItem(session, current_user, item, ds)
#             elif item['type'] == 'tree':
#                 exp = transTreeToWhere(session, current_user, item['sub_tree'], ds)
#
#             if exp is not None:
#                 list.append(exp)
#     return '(' + f' {logic} '.join(list) + ')' if len(list) > 0 else None
# ========= 【改造标记 P0-1】↑ transTreeToWhere 三值聚合结束 =========


# ========= 【改造标记 P0-1】↓ transTreeItem 三态化（被替换：旧签名 def transTreeItem(...) -> str | None，旧各分支 return None 静默跳过） =========
def transTreeItem(session: SessionDep, current_user: CurrentUser, item: Dict, ds: CoreDatasource) -> str | bool | None:
    """单条件项 → 三态：str=正常条件、False=求值恒假（deny）、None=引用失效（fault）。

    P0-1 第三层修复分流依据（§7.2 拍板）：
    - 求值假（用户无该变量/值交集空/区间超限）→ False → verdict 'deny'，「无权限查看该数据」不告警；
    - 引用失效（字段/系统变量不存在、variable_id 缺）→ None → verdict 'fault'，拒答 + 管理员告警。
    """
    res: str = None
    field = session.query(CoreField).filter(CoreField.id == int(item['field_id'])).first()
    if field is None:
        return None  # 字段引用失效（配置故障 → fault）

    db = DB.get_db(ds.type)
    whereName = db.prefix + field.field_name + db.suffix
    whereTerm = transFilterTerm(item['term'])

    if item['filter_type'] == 'enum':
        if len(item['enum_value']) > 0:
            escaped_values = [_escape_sql_value(v) for v in item['enum_value']]
            if ds['type'] == 'sqlServer' and (
                    field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                res = "(" + whereName + " IN (N'" + "',N'".join(escaped_values) + "'))"
            else:
                res = "(" + whereName + " IN ('" + "','".join(escaped_values) + "'))"
    else:
        # if system variable, do check and get value
        # new field: value_type(variable or normal), variable_id
        value_type = item.get('value_type')
        if value_type and value_type == 'variable':
            # get system variable
            variable_id = item.get('variable_id')
            if variable_id is not None:
                sys_variable = session.query(SystemVariable).filter(SystemVariable.id == variable_id).first()
                if sys_variable is None:
                    return None  # 系统变量引用失效（配置故障 → fault）

                # do inner system variable
                if sys_variable.type == 'system':
                    res = whereName + whereTerm + getSysVariableValue(sys_variable, current_user, ds, field, item)
                else:
                    # check user variable
                    user_variables = current_user.system_variables
                    if user_variables is None or len(user_variables) == 0 or not userHaveVariable(user_variables,
                                                                                                  sys_variable):
                        return False  # 用户无该变量分配 → 规则求值恒假（deny）；旧值 return None（静默跳过）
                    else:
                        # get user variable
                        u_variable = None
                        for u in user_variables:
                            if u.get('variableId') == sys_variable.id:
                                u_variable = u
                                break
                        if u_variable is None:
                            return False  # 求值恒假（deny）；旧值 return None（静默跳过）

                        # check value
                        values = u_variable.get('variableValues')
                        if sys_variable.var_type == 'text':
                            set_sys = set(sys_variable.value)
                            values = [x for x in values if x in set_sys]
                            if values is None or len(values) == 0:
                                return False  # 值交集空 → 求值恒假（deny）；旧值 return None（静默跳过）
                        elif sys_variable.var_type == 'number':
                            if (sys_variable.value[0] is not None and values[0] < sys_variable.value[0]) or (
                                    sys_variable.value[1] is not None and values[0] > sys_variable.value[1]):
                                return False  # 区间超限 → 求值恒假（deny）；旧值 return None（静默跳过）
                        elif sys_variable.var_type == 'datetime':
                            if (sys_variable.value[0] is not None and values[0] < sys_variable.value[0]) or (
                                    sys_variable.value[1] is not None and values[0] > sys_variable.value[1]):
                                return False  # 区间超限 → 求值恒假（deny）；旧值 return None（静默跳过）
                        elif sys_variable.var_type == 'kv':
                            key_set = set(values)
                            values = [item["value"] for item in sys_variable.value if item["value"] in key_set]
                            if values is None or len(values) == 0:
                                return False  # 值交集空 → 求值恒假（deny）；旧值 return None（静默跳过）

                        # build exp
                        whereValue = ''
                        if item['term'] == 'null':
                            whereValue = ''
                        elif item['term'] == 'not_null':
                            whereValue = ''
                        elif item['term'] == 'empty':
                            whereValue = "''"
                        elif item['term'] == 'not_empty':
                            whereValue = "''"
                        elif item['term'] == 'in' or item['term'] == 'not in':
                            escaped_values = [_escape_sql_value(v) for v in values]
                            if ds.type == 'sqlServer' and (
                                    field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                                whereValue = "(N'" + "', N'".join(escaped_values) + "')"
                            else:
                                whereValue = "('" + "', '".join(escaped_values) + "')"
                        elif item['term'] == 'like' or item['term'] == 'not like':
                            escaped_v = _escape_sql_value(values[0])
                            if ds.type == 'sqlServer' and (
                                    field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                                whereValue = f"N'%{escaped_v}%'"
                            else:
                                whereValue = f"'%{escaped_v}%'"
                        else:
                            escaped_v = _escape_sql_value(values[0])
                            if ds.type == 'sqlServer' and (
                                    field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                                whereValue = f"N'{escaped_v}'"
                            else:
                                whereValue = f"'{escaped_v}'"

                        res = whereName + whereTerm + whereValue
            else:
                return None  # variable_id 缺失（配置故障 → fault）
        else:
            value = item['value']
            whereValue = ''

            if item['term'] == 'null':
                whereValue = ''
            elif item['term'] == 'not_null':
                whereValue = ''
            elif item['term'] == 'empty':
                whereValue = "''"
            elif item['term'] == 'not_empty':
                whereValue = "''"
            elif item['term'] == 'in' or item['term'] == 'not in':
                escaped_values = [_escape_sql_value(v) for v in value.split(",")]
                if ds.type == 'sqlServer' and (
                        field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                    whereValue = "(N'" + "', N'".join(escaped_values) + "')"
                else:
                    whereValue = "('" + "', '".join(escaped_values) + "')"
            elif item['term'] == 'like' or item['term'] == 'not like':
                escaped_v = _escape_sql_value(value)
                if ds.type == 'sqlServer' and (
                        field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                    whereValue = f"N'%{escaped_v}%'"
                else:
                    whereValue = f"'%{escaped_v}%'"
            else:
                escaped_v = _escape_sql_value(value)
                if ds.type == 'sqlServer' and (
                        field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
                    whereValue = f"N'{escaped_v}'"
                else:
                    whereValue = f"'{escaped_v}'"

            res = whereName + whereTerm + whereValue
    return res
# ========= 【改造标记 P0-1】↑ transTreeItem 三态化结束 =========


def transFilterTerm(term: str) -> str:
    if term == "eq":
        return " = "
    if term == "not_eq":
        return " <> "
    if term == "lt":
        return " < "
    if term == "le":
        return " <= "
    if term == "gt":
        return " > "
    if term == "ge":
        return " >= "
    if term == "in":
        return " IN "
    if term == "not in":
        return " NOT IN "
    if term == "like":
        return " LIKE "
    if term == "not like":
        return " NOT LIKE "
    if term == "null":
        return " IS NULL "
    if term == "not_null":
        return " IS NOT NULL "
    if term == "empty":
        return " = "
    if term == "not_empty":
        return " <> "
    if term == "between":
        return " BETWEEN "
    return ""


def userHaveVariable(user_variables: List, sys_variable: SystemVariable):
    for u in user_variables:
        if sys_variable.id == u.get('variableId'):
            return True
    return False


def getSysVariableValue(sys_variable: SystemVariable, current_user: CurrentUser, ds: CoreDatasource, field: CoreField,
                        item: Dict, ):
    v = None
    if sys_variable.value[0] == 'name':
        v = current_user.name
    if sys_variable.value[0] == 'account':
        v = current_user.account
    if sys_variable.value[0] == 'email':
        v = current_user.email

    escaped_v = _escape_sql_value(v) if v is not None else v

    whereValue = ''
    if item['term'] == 'null':
        whereValue = ''
    elif item['term'] == 'not_null':
        whereValue = ''
    elif item['term'] == 'empty':
        whereValue = "''"
    elif item['term'] == 'not_empty':
        whereValue = "''"
    elif item['term'] == 'in' or item['term'] == 'not in':
        if ds.type == 'sqlServer' and (
                field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
            whereValue = f"(N'{escaped_v}')"
        else:
            whereValue = f"('{escaped_v}')"
    elif item['term'] == 'like' or item['term'] == 'not like':
        if ds.type == 'sqlServer' and (
                field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
            whereValue = f"N'%{escaped_v}%'"
        else:
            whereValue = f"'%{escaped_v}%'"
    else:
        if ds.type == 'sqlServer' and (
                field.field_type == 'nchar' or field.field_type == 'NCHAR' or field.field_type == 'nvarchar' or field.field_type == 'NVARCHAR'):
            whereValue = f"N'{escaped_v}'"
        else:
            whereValue = f"'{escaped_v}'"

    return whereValue
