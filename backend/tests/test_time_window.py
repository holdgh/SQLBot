"""时间窗末日截断修复（TIME-WINDOW-END，2026-11-30）单元测试。

覆盖：
1. _time_end_exclusive：ISO 日期/日期时间 → 次日（含跨月/跨年/闰年/带时间），非日期形态 → None
2. _time_window_conditions：正常日期 → 半开区间（GTE + LT 次日）；非日期形态 → 闭区间（GTE + LTE）

说明：被测纯函数抽至 common.utils.time_window（消除 sql_builder 的循环导入）。
"""
from sqlglot import exp

from apps.chat.schemas.query_plan import TimeWindow
from common.utils.time_window import (
    _time_end_exclusive,
    _time_window_conditions,
)


class TestTimeEndExclusive:
    """_time_end_exclusive：闭区间上界 → 半开区间次日。"""

    def test_pure_date_plus_one_day(self):
        assert _time_end_exclusive("2026-11-30") == "2026-12-01"

    def test_cross_month(self):
        assert _time_end_exclusive("2026-01-31") == "2026-02-01"

    def test_cross_year(self):
        assert _time_end_exclusive("2026-12-31") == "2027-01-01"

    def test_leap_year(self):
        assert _time_end_exclusive("2024-02-29") == "2024-03-01"

    def test_datetime_keeps_time(self):
        assert _time_end_exclusive("2026-11-30 15:30:00") == "2026-12-01 15:30:00"

    def test_invalid_returns_none(self):
        assert _time_end_exclusive("abc") is None
        assert _time_end_exclusive("") is None
        assert _time_end_exclusive(None) is None


class TestTimeWindowConditions:
    """_time_window_conditions：边界条件生成（半开/闭区间回退）。"""

    def test_half_open_interval(self):
        conds = _time_window_conditions("统计日期", TimeWindow(start="2026-11-01", end="2026-11-30"))
        assert isinstance(conds[0], exp.GTE)
        assert isinstance(conds[1], exp.LT)
        # 下界用 start 原值，上界用次日（半开区间）
        assert conds[0].expression.this == "2026-11-01"
        assert conds[1].expression.this == "2026-12-01"

    def test_invalid_end_falls_back_to_closed(self):
        # end 非日期形态 → 保守回退闭区间 `<= end`，不改变现状
        conds = _time_window_conditions("统计日期", TimeWindow(start="2026-11-01", end="abc"))
        assert isinstance(conds[0], exp.GTE)
        assert isinstance(conds[1], exp.LTE)
        assert conds[1].expression.this == "abc"

    def test_sql_half_open_semantics(self):
        # 最终产物为半开区间：>= start AND < 次日（无 <=）
        conds = _time_window_conditions("统计日期", TimeWindow(start="2026-11-01", end="2026-11-30"))
        sql = exp.and_(*conds).sql()
        assert ">= '2026-11-01'" in sql
        assert "< '2026-12-01'" in sql
        assert "<=" not in sql
