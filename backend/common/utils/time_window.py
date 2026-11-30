"""时间窗边界构造纯函数（TIME-WINDOW-END，2026-11-30）。

从 apps.chat.task.sql_builder 抽出的纯函数，用于消除循环导入：sql_builder 顶部
`from apps.db.db import ...` 与 `from apps.chat.curd.chat import ...` 传递 import sqlbot_xpack，
单测无法直接 import sql_builder。本模块仅依赖标准库 datetime 与 sqlglot.exp（纯第三方库），
以及轻量 schema apps.chat.schemas.query_plan（仅 pydantic/typing），可被单测直接 import。
"""
from datetime import datetime, timedelta

from sqlglot import exp

from apps.chat.schemas.query_plan import TimeWindow


# ========= 【改造标记 TIME-WINDOW-END】↓ 2026-11-30：闭区间上界 → 半开区间次日（P2 修复） =========
def _time_end_exclusive(end: str | None) -> str | None:
    """把闭区间上界 end（ISO 日期/日期时间字符串）转成半开区间的「次日」上界；非日期形态返回 None。

    P2（2026-11-30 拍板）：原 `time_field <= 'YYYY-MM-DD'` 对 datetime/timestamp 字段被库解释为
    `<= 当日 00:00:00`，末日数据被静默排除；改为 `< (end+1天)` 对 date 与 datetime 字段均正确
    （date 值最大即当日，`< 次日` 天然含全；datetime 值 `< 次日 00:00:00` 亦含全），无需查字段类型。
    返回 None（end 非合法日期形态）时调用方保守回退原闭区间 `<= end`，不改变现状、不引入新破坏。
    """
    s = (end or '').strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    nxt = dt + timedelta(days=1)
    # 纯日期（无时分秒）输出纯日期次日，保持字面量简洁；带时间则 +1 天保留时分秒
    if len(s) <= 10:
        return nxt.date().isoformat()
    return nxt.strftime('%Y-%m-%d %H:%M:%S')


def _time_window_conditions(time_field: str, time_window: TimeWindow) -> list[exp.Condition]:
    """时间窗 → 边界条件列表（GTE start + 上界半开/闭区间）。

    P2（2026-11-30）：上界默认 `<= end`；end 为合法 ISO 日期/日期时间时改为 `< (end+1天)`
    （半开区间，对 date/datetime 字段均正确，见 _time_end_exclusive）；end 非日期形态保守回退闭区间。
    下界 `>= start` 对 date/datetime 字段均正确（含开始当日），保持不变。
    """
    end_exclusive = _time_end_exclusive(time_window.end)
    if end_exclusive is not None:
        end_cond = exp.LT(this=exp.column(time_field), expression=exp.Literal.string(end_exclusive))
    else:
        end_cond = exp.LTE(this=exp.column(time_field), expression=exp.Literal.string(str(time_window.end)))
    return [
        exp.GTE(this=exp.column(time_field), expression=exp.Literal.string(str(time_window.start))),
        end_cond,
    ]
# ========= 【改造标记 TIME-WINDOW-END】↑ 结束 =========
