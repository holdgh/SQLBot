"""列权限别名剔除（COLUMN-PERM-ALIAS，2026-11-30）单元测试。

覆盖：
1. extract_sql_column_refs 的 with_aliases 参数（向后兼容 + SELECT 输出别名收集）
2. 别名剔除语义 _filter_output_aliases（表匹配 + 物理列同名保守 + 跨表不误匹配）
3. judge_column_access 回归（真实物理列禁用仍 fail-closed）

说明：被测纯函数已抽至 common.utils.sql_refs（消除 permission.py 的循环导入），本文件直接 import 真实实现。
"""
from common.utils.sql_refs import (
    _filter_output_aliases,
    extract_sql_column_refs,
    judge_column_access,
)


class TestExtractSqlColumnRefs:
    """extract_sql_column_refs 的 with_aliases 行为。"""

    def test_default_returns_three_tuple(self):
        refs, star_quals, alias_map = extract_sql_column_refs("SELECT a FROM t", ds_type="mysql")
        assert refs == {"a"}
        assert isinstance(star_quals, set)
        assert isinstance(alias_map, dict)

    def test_with_aliases_collects_select_aliases(self):
        sql = ("SELECT SUBSTRING(`统计日期`, 1, 7) AS `月份`, SUM(`游客数量`) AS `total` "
               "FROM `t` GROUP BY `月份` ORDER BY `月份`")
        refs, _star, _alias_map, out_aliases = extract_sql_column_refs(sql, ds_type="mysql", with_aliases=True)
        # ORDER BY/GROUP BY 引用的输出别名会被 sqlglot 解析成 Column 收进 refs（这是缺陷根因）
        assert "月份" in refs
        # SELECT 输出别名被独立收集
        assert "月份" in out_aliases
        assert "total" in out_aliases

    def test_select_only_alias_not_collected_as_ref(self):
        # 仅 SELECT 位置的别名（非 ORDER BY/GROUP BY 引用）不应进入 refs
        refs, _star, _alias_map, out_aliases = extract_sql_column_refs(
            "SELECT SUM(`游客数量`) AS `total` FROM `t`", ds_type="mysql", with_aliases=True)
        assert "total" not in refs
        assert "total" in out_aliases


class TestFilterOutputAliases:
    """别名剔除语义 _filter_output_aliases。"""

    def test_pure_alias_is_ignored(self):
        refs = {"月份", "统计日期", "游客数量"}
        out_aliases = {"月份"}
        table_access = {"t": ({"统计日期", "游客数量"}, {"统计日期", "游客数量", "境外来源地区"})}
        kept, ignored = _filter_output_aliases(refs, out_aliases, table_access)
        assert kept == {"统计日期", "游客数量"}
        assert ignored == {"月份"}

    def test_alias_same_as_physical_is_kept(self):
        # 别名与物理列同名 → 保守保留，交下游按物理列判定（fail-closed）
        refs = {"游客数量"}
        out_aliases = {"游客数量"}
        table_access = {"t": ({"游客数量"}, {"游客数量"})}
        kept, ignored = _filter_output_aliases(refs, out_aliases, table_access)
        assert kept == {"游客数量"}
        assert ignored == set()

    def test_cross_table_physical_not_matched(self):
        # 表匹配：仅本次 SQL 实际查询的表（table_access 键）参与判断；库内其他表不参与
        refs = {"月份"}
        out_aliases = {"月份"}
        # 实际查询表 t 没有「月份」字段；另一个表 t2（不在本次查询）才有 → 应剔除
        table_access = {"t": ({"统计日期"}, {"统计日期"})}
        kept, ignored = _filter_output_aliases(refs, out_aliases, table_access)
        assert kept == set()
        assert ignored == {"月份"}

    def test_no_alias_unchanged(self):
        refs = {"a", "b"}
        kept, ignored = _filter_output_aliases(refs, set(), {"t": ({"a"}, {"a", "b"})})
        assert kept == refs
        assert ignored == set()


class TestJudgeRegression:
    """judge_column_access 回归：真实物理列禁用仍拒答。"""

    def test_physical_column_denied(self):
        refs = {"游客数量"}
        alias_map = {"t": "t"}
        table_access = {"t": ({"统计日期"}, {"统计日期", "游客数量"})}
        ok, denied = judge_column_access(refs, set(), alias_map, table_access)
        assert ok is False
        assert denied == {"游客数量"}
