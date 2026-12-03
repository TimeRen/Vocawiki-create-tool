# -*- coding: utf-8 -*-
"""《周刊UTAU排行榜》#64 / #63 离线回放验收测试（不联网、确定性）。

夹具 `tests/data/chart64.json` / `chart63.json` 是站上条目（wiki）的离线快照：

* ``rows`` —— 站上真值行：``section / title / rank / score / view / comment / rate /
  mylist / cover / bottom / badge``（``badge`` 由 ``bottom-column`` 里的模板推出来）；
* ``table`` —— 把「主榜里有数字且非 HISTORY」的行按名次做成的整页表：
  ``title``（= 代码里的 ``曲名``）/ ``曲名`` / ``得点`` / ``再生`` / ``评论`` /
  ``收藏`` / ``评论权重``。

验收点（plan 第 1 / 3 / 7 条）：

1. `sanitize_table()` 不再因为「评论权重」那格缺失、或被提示词示例 ``0.94`` 污染，
   就把数字正确的行丢掉；
2. `verify_row()` / `solve_weight()` / `apply_weights()`：只要**存在**合理权重让等式
   在印刷容差内成立就不判 ``False``；反解区间要包含站上真值权重；修正后得点误差
   落在 ``1.2 + 0.0055×评论`` 内；
3. `dedupe_numbers()` 只清「共用同一组数字」的多余行，保留与整页表一致的那一行；
4. 整页表得点随名次递减，构造的违反行会被丢掉（或被修正）；
5. #63 回归：站上有数字的行不被清空、共用数字组为 0。
"""
import inspect
import json
import math
import os
import unittest

from utils import chart_recognize as cr

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
RULE = "2008"
# 提示词里的示例值被模型照抄：#63 的真实缓存里整列评论权重都是 0.94
LEAKED_WEIGHT = "0.94"
# 得点是整数印刷，评论权重只印两位小数（与 chart_recognize._print_tolerance 同口径）
WEIGHT_SLACK = 0.006


def load_fixture(name):
    with open(os.path.join(DATA_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


def clone(value):
    """深拷贝夹具，避免一个用例改坏另一个用例的数据。"""
    return json.loads(json.dumps(value))


def page_table(data):
    return clone(data["table"])


def numeric_rows(data):
    """站上「有得点」的行（主榜 + 番外；OP / ED / HISTORY 本来就不写数字）。"""
    return [clone(row) for row in data["rows"]
            if str(row.get("rank") or "").isdigit()
            and str(row.get("score") or "")
            and row.get("badge") not in ("HISTORY",)]


def main_numeric_rows(data):
    return [row for row in numeric_rows(data) if not row.get("section")]


def main_by_rank(data):
    """主榜真值行按名次索引（番外也有 1、2、3… 的名次，不能混进来）。"""
    return {row["rank"]: row for row in main_numeric_rows(data)}


def card_rows(data):
    """把真值行转成识别流水线内部的中文键卡片行（`_cards_by_rank()` 用的形状）。"""
    cards = []
    for row in numeric_rows(data):
        cards.append({
            "曲名": row["title"],
            "本周": row["rank"],
            "得点": row["score"],
            "再生": row["view"],
            "评论": row["comment"],
            "收藏": row["mylist"],
            "评论权重": row["rate"],
            "角标": row.get("badge") or "",
            "小节": row.get("section") or "",
        })
    return cards


def pipeline_row(row, weight=LEAKED_WEIGHT):
    """真值行 → 流水线中文键行；`weight=None` 表示「评论权重」那格没读到。"""
    probe = {
        "曲名": row["title"],
        "本周": row["rank"],
        "得点": row["score"],
        "再生": row["view"],
        "评论": row["comment"],
        "收藏": row["mylist"],
        "角标": row.get("badge") or "",
        "小节": row.get("section") or "",
    }
    if weight is not None:
        probe["评论权重"] = weight
    return probe


def tolerance(row):
    return 1.2 + 0.0055 * float(row.get("评论") or 0.0)


class FixtureTest(unittest.TestCase):
    """夹具本身：行数 / 表行数 / 不含外部路径。"""

    def test_chart64_shape(self):
        data = load_fixture("chart64.json")
        self.assertEqual(64, data["index"])
        self.assertEqual("2008", data["rule"])
        self.assertEqual(52, len(data["rows"]), "#64 站上条目应有 52 行")
        self.assertEqual(31, len(data["table"]), "#64 整页表应有 31 行")
        self.assertEqual(31, len(main_numeric_rows(data)),
                         "#64 主榜有数字的行应有 31 行")
        self.assertEqual(45, len(numeric_rows(data)),
                         "#64 站上有数字的行（含番外）应有 45 行")
        for row in data["rows"]:
            for name in ("section", "title", "rank", "score", "view", "comment",
                         "rate", "mylist", "cover", "bottom"):
                self.assertIn(name, row, "#64 行 %r 缺字段 %s" % (row.get("title"), name))
        for rank, entry in data["table"].items():
            self.assertTrue(rank.isdigit(), "#64 整页表键必须是名次，实际 %r" % (rank,))
            for name in ("title", "曲名", "得点", "再生", "评论", "收藏", "评论权重"):
                self.assertIn(name, entry, "#64 表第%s名缺字段 %s" % (rank, name))

    def test_chart63_shape(self):
        data = load_fixture("chart63.json")
        self.assertEqual(63, data["index"])
        self.assertEqual(50, len(data["rows"]), "#63 站上条目应有 50 行")
        self.assertEqual(35, len(data["table"]), "#63 整页表应有 35 行")
        self.assertEqual(35, len(main_numeric_rows(data)),
                         "#63 主榜有数字的行应有 35 行")
        self.assertEqual(43, len(numeric_rows(data)),
                         "#63 站上有数字的行（含番外）应有 43 行")

    def test_table_is_main_chart_numeric_rows(self):
        for name in ("chart64.json", "chart63.json"):
            data = load_fixture(name)
            truth = {row["rank"]: row for row in main_numeric_rows(data)}
            self.assertEqual(set(truth), set(data["table"]),
                             "%s：整页表的名次与「主榜有数字行」不一一对应" % name)
            for rank, entry in data["table"].items():
                row = truth[rank]
                self.assertEqual(row["title"], entry["曲名"],
                                 "%s 表第%s名曲名不一致" % (name, rank))
                for key, truth_key in (("得点", "score"), ("再生", "view"),
                                       ("评论", "comment"), ("收藏", "mylist"),
                                       ("评论权重", "rate")):
                    self.assertEqual(row[truth_key], entry[key],
                                     "%s 表第%s名「%s」不一致：%r≠%r"
                                     % (name, rank, key, entry[key], row[truth_key]))

    def test_fixtures_are_offline_snapshots(self):
        for name in ("chart64.json", "chart63.json"):
            path = os.path.join(DATA_DIR, name)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            self.assertNotIn("session-state", text, "%s 不应包含 session-state 路径" % name)
            self.assertNotIn("C:\\\\", text, "%s 不应包含本机绝对路径" % name)
            self.assertNotIn("D:\\\\", text, "%s 不应包含本机绝对路径" % name)

    def test_rounding_samples_are_kept(self):
        """站上得点是**四舍五入**而不是截断的两行回归样例（不能从夹具里丢）。

        * #64 第13名 追忆：524 + 21×0.94 + 46×20 = 1463.74 → 站上 1464（截断会得 1463）；
        * #63 第15名 忧郁的心情：336 + 20×0.94 + 47×20 = 1294.8 → 站上 1295（截断会得 1294）。

        所以 `solve_weight()` 的反解区间要同时覆盖截断与四舍五入（±1 分），
        这两行也是「区间含真值权重」的边界样例。
        """
        for name, rank, title in ((
                "chart64.json", "13", "追忆"), ("chart63.json", "15", "忧郁的心情")):
            data = load_fixture(name)
            rows = [row for row in main_numeric_rows(data)
                    if row["rank"] == rank and row["title"] == title]
            self.assertEqual(1, len(rows),
                             "%s 缺取整方式回归样例：第%s名「%s」" % (name, rank, title))
            row = rows[0]
            entry = data["table"].get(rank)
            self.assertIsNotNone(entry,
                                 "%s 第%s名「%s」不在整页表里（取整样例必须保留在表上）"
                                 % (name, rank, title))
            for table_key, row_key in (("曲名", "title"), ("得点", "score"),
                                       ("再生", "view"), ("评论", "comment"),
                                       ("收藏", "mylist"), ("评论权重", "rate")):
                self.assertEqual(row[row_key], entry[table_key],
                                 "%s 第%s名「%s」rows 与 table 的 %s 不一致"
                                 % (name, rank, title, table_key))
            value = (float(row["view"]) + float(row["comment"]) * float(row["rate"])
                     + float(row["mylist"]) * 20)
            self.assertEqual(int(row["score"]), round(value),
                             "%s 第%s名「%s」按四舍五入应得 %d，实际 %s"
                             % (name, rank, title, round(value), row["score"]))
            self.assertEqual(int(row["score"]) - 1, math.floor(value),
                             "%s 第%s名「%s」的得点应比截断值大 1（四舍五入样例）"
                             % (name, rank, title))

    def test_main_table_scores_decrease_with_rank(self):
        # #64 真值表（含 PICKUP / TOPIC 名次）得点严格随名次递减
        data = load_fixture("chart64.json")
        table = data["table"]
        ranks = sorted(table, key=int)
        previous = None
        for rank in ranks:
            score = float(table[rank]["得点"])
            if previous is not None:
                self.assertLess(
                    score, previous[1],
                    "#64 整页表第%s名得点%g 不小于第%s名得点%g（应随名次递减）"
                    % (rank, score, previous[0], previous[1]))
            previous = (rank, score)


class SanitizeTableTest(unittest.TestCase):
    """整页表自检：不误杀真值行，丢掉刻意造的噪声行。"""

    def setUp(self):
        self.data = load_fixture("chart64.json")
        self.table = page_table(self.data)
        self.cards = card_rows(self.data)

    def test_weightless_rows_survive(self):
        """#64 的「本机有却被清空」行：评论权重一空就不该整行被清掉。

        plan 里的 4 行是 向こう(2)、鳥の詩(11)、モノクロ(20)、
        ボーカロイドたちの日常２４(番外 6)；整页表只收主榜，番外那行不在表里，
        所以这里断言前 3 行，番外行单独断言它确实不参与整页表。
        """
        cleared_ranks = {"2": "向こう", "11": "鸟之诗", "20": "モノクロ"}
        for rank in cleared_ranks:
            self.assertIn(rank, self.table, "夹具缺 #64 主榜第%s名" % rank)
            self.table[rank].pop("评论权重", None)

        extra = next(row for row in self.data["rows"]
                     if row.get("section") == "番外" and row.get("rank") == "6")
        self.assertEqual("ボーカロイドたちの日常２４『道化師の面接』", extra["title"])
        self.assertNotIn(extra["title"],
                         [entry.get("title") for entry in self.table.values()],
                         "#64 番外第6名不该出现在主榜整页表里（番外段本来就不在表上）")

        for rows_arg, label in ((self.cards, "带卡片行"), (None, "不带卡片行")):
            clean = cr.sanitize_table(clone(self.table), RULE, rows=rows_arg)
            self.assertEqual(set(self.table), set(clean),
                             "sanitize_table（%s）丢了行：%s"
                             % (label, sorted(set(self.table) - set(clean), key=int)))
            for rank, title in cleared_ranks.items():
                self.assertIn(rank, clean,
                              "sanitize_table（%s）把评论权重缺失的第%s名「%s」丢了"
                              % (label, rank, title))
                self.assertEqual(self.table[rank]["得点"], clean[rank].get("得点"),
                                 "第%s名「%s」得点被改动" % (rank, title))

    def test_printed_leaked_weight_does_not_clear_rows(self):
        """整页表权重整列被示例值 0.94 污染时，真值行也不该被清掉（#63 现场）。"""
        for entry in self.table.values():
            entry["评论权重"] = LEAKED_WEIGHT
        clean = cr.sanitize_table(clone(self.table), RULE, rows=self.cards)
        self.assertEqual(set(self.table), set(clean),
                         "#64 整页表权重全被 0.94 污染后丢了行：%s"
                         % sorted(set(self.table) - set(clean), key=int))

    def test_page_table_loses_no_row(self):
        clean = cr.sanitize_table(clone(self.table), RULE, rows=self.cards)
        self.assertEqual(31, len(clean), "#64 整页表应保留 31 行，实际 %d" % len(clean))

    def test_column_shift_row_is_dropped(self):
        """得点空、再生有值 = 整行串列，必须丢。"""
        self.table["73"] = {"title": "串列行", "曲名": "串列行", "得点": "",
                            "再生": "123", "评论": "", "收藏": "", "评论权重": ""}
        clean = cr.sanitize_table(clone(self.table), RULE, rows=self.cards)
        self.assertNotIn("73", clean, "第73名得点空、再生有值（列串位），不该留在整页表里")
        self.assertEqual(set(self.table) - {"73"}, set(clean),
                         "除了串列噪声行，其它真值行都不该丢")

    def test_duplicated_numbers_keep_the_row_matching_cards(self):
        """AI 把一行数字抄到另一个名次：与卡片一致的那行留下，另一行丢掉。"""
        source = clone(self.table["5"])
        self.table["74"] = dict(source, title="抄错行", 曲名="抄错行")
        clean = cr.sanitize_table(clone(self.table), RULE, rows=self.cards)
        self.assertNotIn("74", clean, "第74名与第5名共用同一组数字，74 应被丢掉")
        self.assertIn("5", clean, "第5名与卡片读数一致，应保留")
        self.assertEqual("3021", str(clean["5"].get("得点")))

    def test_non_monotonic_row_is_dropped_or_fixed(self):
        """第72名塞一个得点 9999（等式自洽但破坏单调递减）→ 丢或修正。"""
        self.table["72"] = {"title": "噪声行", "曲名": "噪声行", "得点": "9999",
                            "再生": "9992", "评论": "7", "收藏": "0",
                            "评论权重": "1.00"}
        clean = cr.sanitize_table(clone(self.table), RULE, rows=self.cards)
        if "72" in clean:
            self.assertNotEqual(
                "9999", str(clean["72"].get("得点")),
                "#64 第72名得点9999 违反「名次越大得点越小」，既没被丢也没被修正")
        truth = set(self.table) - {"72"}
        self.assertEqual(truth, set(clean) & truth,
                         "第72名噪声行连累了真值行：%s"
                         % sorted(truth - set(clean), key=int))


class WeightSolveTest(unittest.TestCase):
    """权重求解：存在合理权重就判对，反解区间含真值，修正后误差在印刷容差内。"""

    def test_verify_row_does_not_reject_leaked_or_missing_weight(self):
        for name in ("chart64.json", "chart63.json"):
            data = load_fixture(name)
            for row in numeric_rows(data):
                for weight in (LEAKED_WEIGHT, None):
                    probe = pipeline_row(row, weight=weight)
                    ok, why = cr.verify_row(probe, RULE)
                    self.assertIsNot(
                        ok, False,
                        "%s 第%s名「%s」（评论权重=%r）被判 False：%s"
                        % (name, row["rank"], row["title"], weight, why))

    def test_verify_row_keeps_the_historically_cleared_rows(self):
        data = load_fixture("chart64.json")
        expected = {"2": "向こう", "11": "鸟之诗", "20": "モノクロ"}
        by_rank = main_by_rank(data)
        for rank, title in expected.items():
            probe = pipeline_row(by_rank[rank], weight=LEAKED_WEIGHT)
            ok, why = cr.verify_row(probe, RULE)
            self.assertIs(ok, True,
                          "#64 第%s名「%s」把评论权重抄成 0.94 后仍应判对，实际 %r（%s）"
                          % (rank, title, ok, why))

    def test_solve_weight_interval_contains_truth_weight(self):
        """反解区间（±0.006）必须包含站上印的评论权重。"""
        checked = 0
        for name in ("chart64.json", "chart63.json"):
            data = load_fixture(name)
            for row in numeric_rows(data):
                if not row.get("rate") or not row.get("comment") \
                        or float(row["comment"]) <= 0:
                    continue                      # 没印权重 / 评论为 0：反解不出区间
                probe = pipeline_row(row, weight=LEAKED_WEIGHT)
                solved = cr.solve_weight(probe, RULE)
                with self.subTest(chart=name, rank=row["rank"], title=row["title"]):
                    self.assertIsNotNone(
                        solved.get("low"),
                        "%s 第%s名「%s」反解不出评论权重区间"
                        % (name, row["rank"], row["title"]))
                    low, high = float(solved["low"]), float(solved["high"])
                    truth = float(row["rate"])
                    self.assertGreaterEqual(
                        truth, low - WEIGHT_SLACK,
                        "%s 第%s名「%s」真值权重 %s 低于反解区间下限 %.4f（区间 %.4f～%.4f）"
                        % (name, row["rank"], row["title"], row["rate"], low, low, high))
                    self.assertLessEqual(
                        truth, high + WEIGHT_SLACK,
                        "%s 第%s名「%s」真值权重 %s 高于反解区间上限 %.4f（区间 %.4f～%.4f）"
                        % (name, row["rank"], row["title"], row["rate"], high, low, high))
                    checked += 1
        self.assertGreater(checked, 60, "带印刷权重的真值行太少，夹具不完整")

    def test_solve_weight_sources(self):
        data = load_fixture("chart64.json")
        by_rank = main_by_rank(data)

        solved = cr.solve_weight(pipeline_row(by_rank["2"]), RULE)
        self.assertEqual({"low", "high", "weight", "source", "note"}, set(solved))
        self.assertEqual("solved", solved["source"],
                         "向こう（2）的 0.94 与反解区间不符，应判为 solved")
        self.assertNotEqual(LEAKED_WEIGHT, solved["weight"])
        self.assertIn("纠正", solved["note"])

        printed = cr.solve_weight(pipeline_row(by_rank["1"]), RULE)
        self.assertEqual("printed", printed["source"], "ラビリンス（1）的 0.94 在区间内")
        self.assertEqual("0.94", printed["weight"])

        # 评论为 0：反解不出区间，保留印刷值
        zero = cr.solve_weight(pipeline_row(by_rank["292"], weight="1.00"), RULE)
        self.assertIsNone(zero["low"], "评论为 0 时不该反解出区间")
        self.assertIsNone(zero["high"], "评论为 0 时不该反解出区间")
        self.assertEqual("printed", zero["source"])
        self.assertAlmostEqual(1.0, float(zero["weight"]),
                               msg="评论为 0 时应保留印刷值 1.00，实际 %r"
                                   % zero["weight"])

        missing = cr.solve_weight(pipeline_row(by_rank["2"], weight=None), RULE)
        self.assertEqual("solved", missing["source"], "评论权重缺失时应按得点反解")

    def test_apply_weights_corrects_leak(self):
        for name in ("chart64.json", "chart63.json"):
            data = load_fixture(name)
            rows = [pipeline_row(row, weight=LEAKED_WEIGHT) for row in numeric_rows(data)]
            result = cr.apply_weights(rows, RULE)
            self.assertEqual({"fixed", "kept"}, set(result),
                             "%s：apply_weights 返回键不符合契约" % name)
            self.assertIsInstance(result["kept"], int,
                                  "%s：apply_weights['kept'] 应是整数" % name)
            self.assertIsInstance(result["fixed"], list,
                                  "%s：apply_weights['fixed'] 应是列表" % name)
            self.assertGreater(len(result["fixed"]), 0,
                               "%s：评论权重整列被 0.94 污染，应当修正至少一行" % name)
            self.assertEqual(len(rows), result["kept"] + len(result["fixed"]),
                             "%s：kept + fixed 应等于行数" % name)
            for row in rows:
                ok, why = cr.verify_row(row, RULE)
                self.assertIsNot(
                    ok, False,
                    "%s 第%s名「%s」修正权重后仍判 False：%s"
                    % (name, row["本周"], row["曲名"], why))
                expect = cr.expected_score(row, RULE)
                if expect is None:
                    continue
                error = abs(float(row["得点"]) - expect)
                self.assertLessEqual(
                    error, tolerance(row) + 1e-9,
                    "%s 第%s名「%s」修正后得点误差 %.3f 超过印刷容差 %.3f"
                    % (name, row["本周"], row["曲名"], error, tolerance(row)))
            again = cr.apply_weights(rows, RULE)
            self.assertEqual([], again["fixed"],
                             "%s：权重修好后再跑一遍不该再改" % name)

    def test_apply_weights_corrects_the_illustrative_leak(self):
        """#64 向こう(2)：印刷值被示例 0.94 污染时，修正后应是 0.97 且等式成立。"""
        data = load_fixture("chart64.json")
        by_rank = main_by_rank(data)
        row = pipeline_row(by_rank["2"], weight=LEAKED_WEIGHT)
        result = cr.apply_weights([row], RULE)
        self.assertEqual(1, len(result["fixed"]), "向こう（2）的 0.94 应被判定为抄错")
        self.assertEqual("0.97", row["评论权重"],
                         "向こう（2）按公式修正后评论权重应为 0.97，实际 %r"
                         % row.get("评论权重"))
        ok, why = cr.verify_row(row, RULE)
        self.assertIs(True, ok, "向こう（2）修正后等式应成立，实际 %r（%s）" % (ok, why))

    def test_apply_weights_keeps_printed_weight_inside_interval(self):
        data = load_fixture("chart64.json")
        by_rank = main_by_rank(data)
        row = pipeline_row(by_rank["2"], weight=by_rank["2"]["rate"])
        result = cr.apply_weights([row], RULE)
        self.assertEqual([], result["fixed"], "向こう（2）的印刷权重在区间内，不该被改")
        self.assertEqual("0.97", row["评论权重"])


class SharedNumbersTest(unittest.TestCase):
    """共用数字组：只清多余行，保留与整页表一致的那行。"""

    def setUp(self):
        self.data = load_fixture("chart63.json")
        self.table = page_table(self.data)
        by_rank = main_by_rank(self.data)
        # #63 的真实事故：65 / 94 都拿到了 82 的 320 / 209 / 37 / 4
        self.rows = [pipeline_row(by_rank[rank], weight=None)
                     for rank in ("65", "82", "94")]
        owner = self.table["82"]
        for row in self.rows:
            if row["本周"] in ("65", "94"):
                for name in ("得点", "再生", "评论", "收藏", "评论权重"):
                    row[name] = owner[name]

    def test_dedupe_numbers_keeps_the_table_owner(self):
        cleared = cr.dedupe_numbers(self.rows, table=self.table)
        self.assertEqual(2, cleared, "#63 的 65/82/94 三行共用数字，应清掉 2 行")
        by_rank = {row["本周"]: row for row in self.rows}
        owner = self.table["82"]
        for name in ("得点", "再生", "评论", "收藏"):
            self.assertEqual(owner[name], str(by_rank["82"].get(name) or ""),
                             "第82名「LOKE」与整页表一致，数字不该被动：%s" % name)
        for rank in ("65", "94"):
            for name in ("得点", "再生", "评论", "收藏"):
                self.assertIn(
                    str(by_rank[rank].get(name) or ""), ("", "None"),
                    "第%s名共用了他行数字，%s 应被清空" % (rank, name))
            self.assertIn("重复", str(by_rank[rank].get("备注") or ""),
                          "第%s名数字被清空后应在备注里点名" % rank)

    def test_dedupe_numbers_without_table_still_clears_extras(self):
        rows = clone(self.rows)
        cleared = cr.dedupe_numbers(rows)
        self.assertEqual(2, cleared, "没有整页表时也应清掉 2 行共用数字")
        kept = [row for row in rows if str(row.get("得点") or "")]
        self.assertEqual(1, len(kept), "一组数字只能留给一行")

    def test_audit_rows_reports_the_shared_group(self):
        rows = clone(self.rows)
        report = cr.audit_rows(rows, table=self.table, rule=RULE, main_limit=20)
        self.assertTrue({"monotonic", "shared", "rankless", "cover", "doubtful"}
                        <= set(report), "audit_rows 结果键不符合契约：%s" % sorted(report))
        self.assertEqual(1, len(report["shared"]),
                         "#63 的共用数字组应被审计点名 1 组：%s" % report["shared"])
        self.assertIn("82", report["shared"][0], "审计应点名保留第82名")
        self.assertEqual(2, report["cleared"], "审计应记下清空了 2 行")

    def test_truth_rows_have_no_shared_numbers(self):
        for name in ("chart64.json", "chart63.json"):
            data = load_fixture(name)
            rows = [pipeline_row(row, weight=None) for row in numeric_rows(data)]
            report = cr.audit_rows(clone(rows), table=data["table"], rule=RULE,
                                   main_limit=20)
            self.assertEqual([], report["shared"],
                             "%s 真值行不该有共用数字组：%s" % (name, report["shared"]))
            self.assertEqual(0, cr.dedupe_numbers(clone(rows), table=data["table"]),
                             "%s 真值行去重应清 0 行" % name)


class Chart63RegressionTest(unittest.TestCase):
    """#63 回归：站上有数字的行不被清空、共用数字组 = 0。"""

    def setUp(self):
        self.data = load_fixture("chart63.json")
        self.table = page_table(self.data)

    def test_page_table_not_cleared(self):
        cards = card_rows(self.data)
        clean = cr.sanitize_table(clone(self.table), RULE, rows=cards)
        self.assertEqual(set(self.table), set(clean),
                         "#63 整页表丢了真值行：%s"
                         % sorted(set(self.table) - set(clean), key=int))
        self.assertEqual(35, len(clean), "#63 整页表应保留 35 行，实际 %d" % len(clean))

    def test_no_weights_in_table_still_not_cleared(self):
        table = clone(self.table)
        for entry in table.values():
            entry.pop("评论权重", None)
        clean = cr.sanitize_table(table, RULE, rows=card_rows(self.data))
        self.assertEqual(set(table), set(clean),
                         "#63 整页表评论权重全缺时丢了行：%s"
                         % sorted(set(table) - set(clean), key=int))

    def test_numeric_rows_keep_their_numbers(self):
        for row in numeric_rows(self.data):
            probe = pipeline_row(row, weight=LEAKED_WEIGHT)
            ok, why = cr.verify_row(probe, RULE)
            self.assertIsNot(ok, False,
                             "#63 第%s名「%s」站上有数字却被判 False：%s"
                             % (row["rank"], row["title"], why))

    def test_numeric_rows_survive_dedupe(self):
        rows = [pipeline_row(row, weight=LEAKED_WEIGHT) for row in numeric_rows(self.data)]
        before = [dict(row) for row in rows]
        cleared = cr.dedupe_numbers(rows, table=self.table)
        self.assertEqual(0, cleared, "#63 真值行没有共用数字，不该清任何行")
        for old, new in zip(before, rows):
            self.assertEqual(old.get("得点"), new.get("得点"),
                             "#63 第%s名「%s」得点被误清" % (new.get("本周"),
                                                           new.get("曲名")))


class ApiContractTest(unittest.TestCase):
    """新 API 的签名契约（主代理实现、测试只读调用）。"""

    @staticmethod
    def _params(func):
        return list(inspect.signature(func).parameters.values())

    def test_functions_exist(self):
        for name in ("solve_weight", "apply_weights", "verify_row",
                     "sanitize_table", "audit_rows", "dedupe_numbers"):
            self.assertTrue(callable(getattr(cr, name, None)),
                            "chart_recognize 缺少新 API %s()" % name)

    def test_signatures(self):
        expected = {
            "solve_weight": ["row", "rule"],
            "apply_weights": ["rows", "rule"],
            "verify_row": ["row", "rule"],
            "sanitize_table": ["table", "rule", "rows"],
            "audit_rows": ["rows", "table", "rule", "main_limit"],
            "dedupe_numbers": ["rows", "table"],
        }
        for name, parameters in expected.items():
            got = self._params(getattr(cr, name))
            self.assertEqual(parameters, [item.name for item in got],
                             "%s 的参数表不符合契约：%s" % (name, parameters))
        defaults = {item.name: item.default for item in self._params(cr.sanitize_table)}
        self.assertIsNone(defaults["rows"], "sanitize_table(rows=) 默认应为 None")
        defaults = {item.name: item.default for item in self._params(cr.audit_rows)}
        self.assertIsNone(defaults["table"], "audit_rows(table=) 默认应为 None")
        defaults = {item.name: item.default for item in self._params(cr.dedupe_numbers)}
        self.assertIsNone(defaults["table"], "dedupe_numbers(table=) 默认应为 None")


if __name__ == "__main__":
    unittest.main()
