# -*- coding: utf-8 -*-
"""《周刊UTAU排行榜64》修复的定向单测（用户 2026-12-03 的 plan.md）。

覆盖：

* A 权重求解：`solve_weight()` / `apply_weights()`，正确的数字不再因为权重印错被清空；
* C 重读/补读身份校验：名次不同、曲名差太多、写入后与他行共用数字 → 拒绝；
* E 整页表结构校验：列串位、数字组重复（按卡片读数裁决）、得点单调递减；
* F 收尾审计 `audit_rows()`：共用数字组、缺名次、翻唱漏标；
* I 网络失败与「画面没卡片」分开计数、失败批次串行回收；
* J `VOCAWIKI_CHART_DEBUG=1` 调试快照落盘。
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from utils import chart_nico, chart_recognize as cr

SPEC = chart_nico.CHARTS["utau"]

# #64 站上真值（wiki_64.txt）
XIANGKOU = {"本周": "2", "曲名": "向こう", "得点": "6819", "再生": "2256",
            "评论": "65", "收藏": "225"}                       # 真值 评论权重 0.97
TORINO_UTA = {"本周": "11", "曲名": "鸟之诗", "得点": "1656", "再生": "946",
              "评论": "32", "收藏": "34"}                       # 真值 0.96（示例泄漏成 0.94）
IEEE = {"本周": "16", "曲名": "ieee", "得点": "1254", "再生": "502",
        "评论": "35", "收藏": "36", "评论权重": "0.93"}
MONOKURO = {"本周": "20", "曲名": "モノクロ", "得点": "996", "再生": "415",
            "评论": "23", "收藏": "28", "评论权重": "0.95"}


def numbers(text):
    """把中文键的行转成 `(得点, 再生, 评论, 收藏)`。"""
    return tuple(str(text.get(name) or "") for name in ("得点", "再生", "评论", "收藏"))


class SolveWeightTest(unittest.TestCase):
    """A：由 得点/再生/评论/收藏 反解评论权重（不再拿印刷错值当真）。"""

    def test_leaked_example_weight_is_corrected_to_the_true_value(self):
        """#64 根因 2：12 行把示例的 0.94 抄了下来，向こう 的真值是 0.97。"""
        row = dict(XIANGKOU, 评论权重="0.94")
        solved = cr.solve_weight(row, "2008")
        self.assertEqual("solved", solved["source"])
        self.assertEqual("0.97", solved["weight"])
        self.assertIn("0.94→0.97", solved["note"])

    def test_printed_weight_inside_the_interval_is_kept(self):
        solved = cr.solve_weight(IEEE, "2008")
        self.assertEqual("printed", solved["source"])
        self.assertEqual("0.93", solved["weight"])

    def test_missing_weight_is_filled_with_a_value_that_fits(self):
        solved = cr.solve_weight(dict(XIANGKOU), "2008")
        self.assertEqual("solved", solved["source"])
        weight = float(solved["weight"])
        self.assertGreaterEqual(weight, solved["low"])
        self.assertLessEqual(weight, solved["high"] + 1e-9)

    def test_comment_zero_keeps_the_printed_value(self):
        row = {"得点": "500", "再生": "500", "评论": "0", "收藏": "0", "评论权重": "0.9"}
        solved = cr.solve_weight(row, "2008")
        self.assertEqual("printed", solved["source"])
        self.assertEqual("0.9", solved["weight"])

    def test_without_materials_nothing_is_solved(self):
        solved = cr.solve_weight({"曲名": "x"}, "2008")
        self.assertEqual("none", solved["source"])
        self.assertIsNone(solved["low"])

    def test_apply_weights_writes_the_correction_back(self):
        row = dict(XIANGKOU, 评论权重="0.94")
        result = cr.apply_weights([row], "2008")
        self.assertEqual(1, len(result["fixed"]))
        self.assertEqual("0.97", row["评论权重"])
        self.assertIn("评论权重", row["备注"])


class NoFalseClearTest(unittest.TestCase):
    """A 的验收：站上正确的行，不许因为「权重那格抄错」被清空。"""

    def test_correct_numbers_with_wrong_weight_still_pass(self):
        for row in (dict(XIANGKOU, 评论权重="0.94"), dict(TORINO_UTA),
                    dict(IEEE), dict(MONOKURO)):
            ok, why = cr.verify_row(row, "2008")
            self.assertIs(True, ok, "%s: %s" % (row["曲名"], why))

    def test_missing_weight_is_not_a_reason_to_fail(self):
        # 旧实现的根因：缺权重时假设 1.0，2256+65+4500=6821 ≠ 6819 → 判错 → 清空
        ok, why = cr.verify_row(dict(XIANGKOU), "2008")
        self.assertIs(True, ok, why)

    def test_hard_contradiction_is_still_caught(self):
        row = {"得点": "100", "再生": "5000", "评论": "10", "收藏": "3"}
        ok, why = cr.verify_row(row, "2008")
        self.assertIs(False, ok)
        self.assertIn("小于再生", why)

    def test_repair_numbers_does_not_clear_correct_rows(self):
        rows = [dict(XIANGKOU, 评论权重="0.94"), dict(IEEE), dict(MONOKURO)]
        report = cr.repair_numbers(rows, "2008")
        self.assertEqual([], report["failed"])
        for row in rows:
            self.assertTrue(row.get("得点"), row.get("曲名"))


class TableStructureTest(unittest.TestCase):
    """E：整页表的结构校验（列串位 / 数字组重复 / 单调递减）。"""

    @staticmethod
    def _row(title, score, view, comment, weight, mylist):
        return {"曲名": title, "得点": str(score), "再生": str(view), "评论": str(comment),
                "评论权重": str(weight), "收藏": str(mylist)}

    def test_column_shift_is_dropped(self):
        table = {"1": self._row("a", 3045, 1000, 50, 0.9, 100),
                 "2": {"曲名": "串位", "得点": "", "再生": "500", "评论": "10", "收藏": "2"}}
        clean = cr.sanitize_table(table, "2008")
        self.assertNotIn("2", clean)
        self.assertIn("1", clean)

    def test_duplicated_number_group_keeps_the_one_matching_the_card(self):
        numbers_row = self._row("LOKE", 320, 209, 37, 0.85, 4)
        table = {"65": dict(numbers_row, 曲名="けんか別れ"),
                 "82": dict(numbers_row, 曲名="LOKE")}
        cards = [{"本周": "82", "曲名": "LOKE", "得点": "320", "再生": "209",
                  "评论": "37", "收藏": "4"}]
        clean = cr.sanitize_table(table, "2008", rows=cards)
        self.assertIn("82", clean)
        self.assertNotIn("65", clean)

    def test_monotonic_violation_keeps_the_row_matching_the_card(self):
        good = self._row("A", 3045, 1000, 50, 0.9, 100)      # 第 1 名
        jumped = self._row("B", 3340, 900, 40, 1.0, 120)     # 第 2 名，得点反而更高
        table = {"1": good, "2": jumped}
        cards = [{"本周": "1", "曲名": "A", "得点": "3045", "再生": "1000",
                  "评论": "50", "收藏": "100"},
                 {"本周": "2", "曲名": "B", "得点": "2736", "再生": "900",
                  "评论": "40", "收藏": "90"}]
        clean = cr.sanitize_table(table, "2008", rows=cards)
        self.assertIn("1", clean)
        self.assertNotIn("2", clean)

    def test_clean_table_survives(self):
        table = {"1": self._row("A", 3045, 1000, 50, 0.9, 100),
                 "2": self._row("B", 2736, 900, 40, 0.9, 90)}
        self.assertEqual({"1", "2"}, set(cr.sanitize_table(table, "2008")))


class AuditTest(unittest.TestCase):
    """F：收尾审计（共用数字组 / 缺名次 / 翻唱漏标 / 单调性）。"""

    def test_shared_numbers_keep_the_table_consistent_row(self):
        numbers_row = {"得点": "320", "再生": "209", "评论": "37", "收藏": "4"}
        owner = dict(numbers_row, 本周="82", 曲名="LOKE")
        stolen = dict(numbers_row, 本周="94", 曲名="音源作ってみた")
        table = {"82": dict(numbers_row, 曲名="LOKE")}
        report = cr.audit_rows([owner, stolen], table, "2008")
        self.assertEqual(1, report["cleared"])
        self.assertEqual(1, len(report["shared"]))
        self.assertTrue(owner.get("得点"))
        self.assertNotIn("得点", stolen)
        self.assertIn("重复", stolen["备注"])

    def test_rankless_pickup_is_reported(self):
        row = {"曲名": "无号曲", "角标": "TOPIC"}
        report = cr.audit_rows([row], {}, "2008")
        self.assertEqual(1, len(report["rankless"]))
        self.assertIn("没有名次", row["备注"])

    def test_cover_missing_label_is_reported(self):
        row = {"本周": "5", "曲名": "千本桜を歌ってみた", "后得点": "1"}
        report = cr.audit_rows([row], {}, "2008")
        self.assertEqual(1, len(report["cover"]))
        self.assertIn("翻唱", row["备注"])

    def test_original_song_is_not_flagged_as_cover(self):
        row = {"本周": "5", "曲名": "オリジナル曲「春歌終灯」"}
        report = cr.audit_rows([row], {}, "2008")
        self.assertEqual([], report["cover"])

    def test_monotonic_violation_is_reported(self):
        rows = [{"本周": "1", "曲名": "A", "得点": "1000", "再生": "900",
                 "评论": "1", "收藏": "0"},
                {"本周": "2", "曲名": "B", "得点": "2000", "再生": "1900",
                 "评论": "1", "收藏": "0"}]
        report = cr.audit_rows(rows, {}, "2008")
        self.assertEqual(1, len(report["monotonic"]))
        self.assertIn("名次越大得点应越小", report["monotonic"][0])


class RereadIdentityTest(unittest.TestCase):
    """C：重读/补读写回前必须核对身份，写重复了要回滚。"""

    def test_card_with_another_rank_is_rejected(self):
        row = {"本周": "13", "曲名": "追憶", "得点": "100", "再生": "90",
               "评论": "1", "收藏": "0"}
        card = {"本周": "14", "曲名": "重音テトのヤッターマンのうた",
                "得点": "1103", "再生": "573", "评论": "32", "收藏": "25"}
        self.assertFalse(cr._apply_recheck(row, card, "2008"))
        self.assertEqual("100", row["得点"])
        self.assertIn("已忽略", row["备注"])

    def test_card_with_a_totally_different_title_is_rejected(self):
        row = {"本周": "18", "曲名": "Pane dhiria", "得点": "100", "再生": "90",
               "评论": "1", "收藏": "0"}
        card = {"本周": "18", "曲名": "まったく別の曲名です", "得点": "1008",
                "再生": "450", "评论": "19", "收藏": "27"}
        self.assertFalse(cr._apply_recheck(row, card, "2008"))
        self.assertEqual("100", row["得点"])

    def test_write_that_duplicates_another_row_is_rolled_back(self):
        row = {"本周": "18", "曲名": "Pane dhiria", "得点": "100", "再生": "90",
               "评论": "1", "收藏": "0"}
        other = {"本周": "19", "曲名": "别的曲子", "得点": "1008", "再生": "450",
                 "评论": "19", "收藏": "27"}
        card = {"本周": "19", "曲名": "别的曲子", "得点": "1008", "再生": "450",
                "评论": "19", "收藏": "27"}
        self.assertFalse(cr._apply_recheck(row, card, "2008", [row, other]))
        self.assertEqual("100", row["得点"])

    def test_backfill_with_another_rank_is_rejected(self):
        row = {"本周": "14", "曲名": "重音テトのヤッターマンのうた"}
        raw = {"本周": "16", "曲名": "重音テトのヤッターマンのうた",
               "得点": "1254", "再生": "502", "评论": "35", "收藏": "36"}
        self.assertFalse(cr._merge_backfill(row, raw))
        self.assertNotIn("得点", row)
        self.assertIn("已忽略", row["备注"])


class NetworkBatchTest(unittest.TestCase):
    """I：网络失败与「画面里没卡片」分开计数，失败批次回收重试。"""

    def test_network_error_is_reported_as_such(self):
        group = [(0.1, b"jpeg")]
        with mock.patch.object(cr.ai_css, "ask", return_value=("", "ProxyError")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows, _badges, empty, _retried, _asked, network_failed = \
                cr._recognize_group({}, SPEC, 64, "", group, 20)
        self.assertEqual([], rows)
        self.assertTrue(empty)
        self.assertTrue(network_failed)

    def test_failed_batch_is_retried_serially(self):
        calls = []

        def fake_recognize(cfg, spec, index, extra, group, main_limit, badge_state=None):
            calls.append(1)
            if len(calls) == 1:
                return [], {}, True, 0, False, True       # 第一次网络失败
            return [{"本周": "2", "曲名": "向こう"}], {}, False, 0, False, False

        pending = [(1, [(0.1, b"jpeg")])]
        with mock.patch.object(cr, "_recognize_group", side_effect=fake_recognize):
            results = cr._run_batches({}, SPEC, 64, "", pending, 1, 20, 1)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, len(results))
        self.assertEqual([{"本周": "2", "曲名": "向こう"}], results[0][1])
        self.assertFalse(results[0][6])


class DebugDumpTest(unittest.TestCase):
    """J：`VOCAWIKI_CHART_DEBUG=1` 时把阶段快照写到调试目录。"""

    def test_snapshot_is_written_when_debug_is_on(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.dict(os.environ, {"VOCAWIKI_CHART_DEBUG": "1",
                                              "VOCAWIKI_CHART_DEBUG_DIR": folder}):
                cr._debug_dump(SPEC, 64, "01-合并后", [{"本周": "1"}])
            path = os.path.join(folder, "debug-utau-64", "01-合并后.json")
            self.assertTrue(os.path.exists(path), path)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual([{"本周": "1"}], json.load(handle))

    def test_nothing_is_written_when_debug_is_off(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.dict(os.environ, {"VOCAWIKI_CHART_DEBUG_DIR": folder},
                                 clear=False):
                os.environ.pop("VOCAWIKI_CHART_DEBUG", None)
                cr._debug_dump(SPEC, 64, "01-合并后", [{"本周": "1"}])
            self.assertFalse(os.path.exists(os.path.join(folder, "debug-utau-64")))


if __name__ == "__main__":
    unittest.main()
