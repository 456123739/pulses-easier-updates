"""
test_apply_rules.py — 判定规则的一致性（快路径 vs 慢路径）

`apply_rules` 有两套入口：

  * `will_skip()` / `resolve_strategy_for()`       —— 传原始映射（字符串键/值）
  * `will_skip_n()` / `resolve_strategy_for_n()`   —— 传已归一化的映射

界面热路径（变更列表、执行计划）用后者，避免逐条变更重复归一化和
重复构造 `Strategy`。两套必须**逐条给出完全相同的判定**，否则就会出现
"界面说更新、实际跳过"这类最难查的偏差。这里把两者钉在一起。
"""

import unittest
from pathlib import Path

from app.config import ChangeKind, ContentType, Strategy
from app.core import apply_rules
from app.core.differ import Change

TOPS = ["mods", "config", "resourcepacks", "shaderpacks", "saves"]


def _changes():
    out = []
    for top in TOPS:
        out.append(Change(Path(top) / "a.jar", ChangeKind.ADDED))
        out.append(Change(Path(top) / "b.jar", ChangeKind.MODIFIED))
        out.append(Change(Path(top) / "c.jar", ChangeKind.DELETED))
        out.append(Change(Path(top) / "sub" / "d.jar", ChangeKind.MODIFIED))
        out.append(Change(Path(top) / "sub", ChangeKind.MODIFIED,
                          is_folder_level=True))
    return out


class TestNormalize(unittest.TestCase):
    def test_string_keys_are_returned_as_is(self):
        mapping = {"mods": Strategy.SKIP_SAME.value}
        self.assertIs(apply_rules.normalize_keys(mapping), mapping)

    def test_content_type_keys_are_translated(self):
        mapping = {ContentType.MODS: Strategy.SKIP_SAME.value,
                   ContentType.CONFIG: Strategy.SMART_EXCLUDE.value}
        self.assertEqual(apply_rules.normalize_keys(mapping),
                         {"mods": Strategy.SKIP_SAME.value,
                          "config": Strategy.SMART_EXCLUDE.value})

    def test_strategy_values_become_enums(self):
        """界面存的是 `Strategy.value`（中文字面量），热路径要的是枚举。"""
        norm = apply_rules.normalize_strategies(
            {"mods": Strategy.SKIP_SAME.value, "config": Strategy.SMART_EXCLUDE})
        self.assertIs(norm["mods"], Strategy.SKIP_SAME)
        self.assertIs(norm["config"], Strategy.SMART_EXCLUDE)

    def test_unknown_strategy_falls_back_to_full_match(self):
        """未知策略必须回落"完全匹配"——它会删除多余文件，但至少不是
        "看着跳过、其实覆盖"。"""
        norm = apply_rules.normalize_strategies({"mods": "no-such-strategy"})
        self.assertIs(norm["mods"], Strategy.FULL_MATCH)

    def test_empty_mapping(self):
        self.assertEqual(apply_rules.normalize_strategies(None), {})
        self.assertEqual(apply_rules.normalize_strategies({}), {})


class TestFastPathMatchesSlowPath(unittest.TestCase):
    def test_resolve_strategy_for_precedence(self):
        """逐项策略优先级：完整路径 > 前两段 > 顶层。

        只认这三档：`recommended_strategies` 允许的键最多两段
        （`saves/WorldA`），三段前缀不参与匹配。
        """
        strategies = {"saves": Strategy.SKIP_SAME.value,
                      "saves/WorldA": Strategy.FULL_MATCH.value,
                      "mods/x.jar": Strategy.SMART_EXCLUDE.value}
        cases = [
            # 三段前缀不参与：落到"前两段"的 saves/WorldA
            ("saves/WorldA/region/r.0.0.mca", Strategy.FULL_MATCH),
            ("saves/WorldA/level.dat", Strategy.FULL_MATCH),
            ("saves/WorldB/level.dat", Strategy.SKIP_SAME),
            ("mods/x.jar", Strategy.SMART_EXCLUDE),      # 完整路径命中
            ("mods/other.jar", Strategy.FULL_MATCH),     # 顶层没有 → 默认
        ]
        norm = apply_rules.normalize_strategies(strategies)
        for rel, want in cases:
            with self.subTest(rel=rel):
                self.assertIs(
                    apply_rules.resolve_strategy_for(strategies, Path(rel)), want)
                self.assertIs(
                    apply_rules.resolve_strategy_for_n(norm, Path(rel)), want)

    def test_empty_strategies_is_full_match(self):
        for mapping in (None, {}):
            self.assertIs(
                apply_rules.resolve_strategy_for(mapping, Path("mods/a.jar")),
                Strategy.FULL_MATCH)
            self.assertIs(
                apply_rules.resolve_strategy_for_n(
                    apply_rules.normalize_strategies(mapping), Path("mods/a.jar")),
                Strategy.FULL_MATCH)

    def test_will_skip_all_combinations(self):
        strategies = {"mods": Strategy.SKIP_SAME.value,
                      "config": Strategy.SMART_EXCLUDE.value,
                      "resourcepacks": Strategy.FULL_MATCH.value,
                      "shaderpacks": Strategy.FULL_MATCH.value,
                      "saves": Strategy.FULL_MATCH.value}
        checked = {"mods": True, "config": True, "resourcepacks": False,
                   "shaderpacks": True}
        norm_s = apply_rules.normalize_strategies(strategies)
        norm_c = apply_rules.normalize_keys(checked)
        for ch in _changes():
            with self.subTest(rel=str(ch.rel_path), kind=ch.kind):
                self.assertEqual(
                    apply_rules.will_skip(ch, checked, strategies, True),
                    apply_rules.will_skip_n(ch, norm_c, norm_s, True))

    def test_unchecked_top_is_skipped(self):
        """未勾选的顶层项整项跳过（不论策略）。"""
        strategies = apply_rules.normalize_strategies(
            {"resourcepacks": Strategy.FULL_MATCH.value})
        ch = Change(Path("resourcepacks/a.zip"), ChangeKind.ADDED)
        self.assertTrue(apply_rules.will_skip_n(ch, {"resourcepacks": False},
                                                strategies, True))
        self.assertFalse(apply_rules.will_skip_n(ch, {"resourcepacks": True},
                                                 strategies, True))

    def test_string_and_enum_values_agree(self):
        """界面存字符串、旧代码存枚举，两种都要得到同样的判定。"""
        as_str = {"mods": Strategy.SKIP_SAME.value,
                  "config": Strategy.SMART_EXCLUDE.value}
        as_enum = {"mods": Strategy.SKIP_SAME, "config": Strategy.SMART_EXCLUDE}
        checked = {"mods": True, "config": True}
        for ch in _changes():
            with self.subTest(rel=str(ch.rel_path), kind=ch.kind):
                self.assertEqual(
                    apply_rules.will_skip(ch, checked, as_str, True),
                    apply_rules.will_skip(ch, checked, as_enum, True))


if __name__ == "__main__":
    unittest.main()
