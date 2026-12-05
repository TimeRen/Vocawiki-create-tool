# -*- coding: utf-8 -*-
"""《周刊UTAU排行榜65》复盘修复的定向单测（用户 2026-12-03）。

覆盖从 #65「自动结果 → 用户手改 39/47 行」里归出的几类代码问题：

* 评论权重脏值（`×0.94` / 12.92 / 6.31）与两位小数写法；
* 名次被整页表改错（`自分ルール` 10 → 61）；
* 整页表只按名次覆盖（主榜 6/9 拿到番外 6/9 的数字）；
* 番外与主榜撞号时 OCR 配条目（不能跨段猜）；
* 撞号提示误报（PICKUP 51 / TOPIC 51 是站上正常写法）；
* 重读只取最近一帧（twinkle 反复读到 1/6 名）。

数据夹具：tests/data/chart65_truth.json（站上 47 行真值）、
tests/data/chart65_playlist.json（当时 47 条播放列表），都由 2026-12-03 的 #65 快照生成。
"""
import json
import os
import unittest

from utils import chart_editor, chart_nico, chart_recognize as cr

DATA = os.path.join(os.path.dirname(__file__), "..", "data")


def load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as handle:
        return json.load(handle)


class CleanWeightTest(unittest.TestCase):
    """评论权重：卡片上的 `×0.94`、越界值、一位小数都要在落盘前处理干净。"""

    def test_times_prefix_is_stripped(self):
        self.assertEqual("0.94", cr.clean_weight("×0.94"))
        self.assertEqual("0.97", cr.clean_weight("✕0.97"))
        self.assertEqual("20.00", cr.clean_weight("×20", "收藏权重"))

    def test_out_of_range_or_garbage_becomes_empty(self):
        # #65 的 twinkle=12.92、凸待ち相談室=6.31：不是合理权重，宁可留空让公式重算
        self.assertEqual("", cr.clean_weight("12.92"))
        self.assertEqual("", cr.clean_weight("6.31"))
        self.assertEqual("", cr.clean_weight("abc"))
        self.assertEqual("", cr.clean_weight(None))

    def test_unsolvable_row_does_not_get_an_out_of_range_weight(self):
        """区间整体在 0.3～1.2 之外时不能把端点（10.1）当权重写上去。"""
        row = {"得点": "1002", "再生": "500", "评论": "10", "收藏": "20",
               "评论权重": "0.9"}
        solved = cr.solve_weight(row, "2008")
        self.assertEqual("printed", solved["source"])
        self.assertEqual("0.9", solved["weight"])
        bad = {"得点": "1002", "再生": "500", "评论": "10", "收藏": "20",
               "评论权重": "12.92"}
        self.assertEqual("none", cr.solve_weight(bad, "2008")["source"])
        cr.apply_weights([bad], "2008")
        self.assertNotIn("评论权重", bad)

    def test_two_decimal_format(self):
        self.assertEqual("0.90", cr.clean_weight("0.9"))
        self.assertEqual("0.94", cr.clean_weight("0.94"))

    def test_normalize_row_cleans_the_weight_fields(self):
        row = cr.normalize_row({"本周": 6, "曲名": "Pane dhiria", "评论权重": "×0.94",
                                "收藏权重": "×20", "再生权重": "×1.0"})
        self.assertEqual("0.94", row["评论权重"])
        self.assertEqual("20.00", row["收藏权重"])
        self.assertEqual("1.00", row["再生权重"])

    def test_strip_weights_cleans_and_drops(self):
        row = {"得点": "1", "评论权重": "×0.95", "再生权重": "1.00",
               "收藏权重": "20", "点赞权重": "20"}
        cr._strip_weights(row)
        self.assertEqual({"得点": "1", "评论权重": "0.95"}, row)

    def test_wikitext_weight_uses_two_decimals(self):
        row = chart_editor.ChartRow(title="twinkle", rank="15")
        row.other = {"评论权重": "×0.93"}
        self.assertEqual("0.93", row.to_params()["评论权重"])
        row.other = {"评论权重": "×12.92"}
        self.assertNotIn("评论权重", row.to_params())


class FixRanksByTitleTest(unittest.TestCase):
    """名次纠错不能只看标题：数字对不上时不许改（#65 自分ルール 10→61）。"""

    def test_rank_is_not_changed_when_the_numbers_disagree(self):
        row = {"本周": "10", "曲名": "自分ルール", "得点": "2106", "再生": "1211",
               "评论": "58", "收藏": "42"}
        table = {
            "10": {"曲名": "別の曲", "得点": "1", "再生": "1", "评论": "0", "收藏": "0"},
            "61": {"曲名": "自分ルール", "得点": "377", "再生": "302", "评论": "16",
                   "收藏": "3"},
        }
        self.assertEqual(0, cr.fix_ranks_by_title([row], table))
        self.assertEqual("10", row["本周"])
        self.assertNotIn("备注", row)

    def test_rank_is_changed_when_the_row_has_no_numbers(self):
        """#63 右肩の蝶：卡片名次 22 读错、行上没数字时才用表里的 126。"""
        row = {"本周": "22", "曲名": "右肩の蝶"}
        table = {"126": {"曲名": "右肩の蝶"}, "22": {"曲名": "ぜんぜん別の曲"}}
        self.assertEqual(1, cr.fix_ranks_by_title([row], table))
        self.assertEqual("126", row["本周"])

    def test_playlist_rank_is_protected_without_number_evidence(self):
        """#65：播放列表已经给了第 10 名，整页表第 61 行只有标题像，不能把名次改走。"""
        row = {"本周": "10", "曲名": "自分ルール", "id": "sm9549111", "_序": "9",
               "再生": "2106", "评论": "58", "收藏": "42"}
        table = {"10": {"曲名": "別の曲"},
                 "61": {"曲名": "自分ルール", "得点": "377", "再生": "302",
                        "评论": "16", "收藏": "3"}}
        self.assertEqual(0, cr.fix_ranks_by_title([row], table))
        self.assertEqual("10", row["本周"])

    def test_rank_is_changed_when_numbers_agree(self):
        row = {"本周": "22", "曲名": "右肩の蝶", "得点": "100", "再生": "90",
               "评论": "1", "收藏": "0"}
        table = {"126": {"曲名": "右肩の蝶", "得点": "100", "再生": "90",
                         "评论": "1", "收藏": "0"},
                 "22": {"曲名": "ぜんぜん別の曲"}}
        self.assertEqual(1, cr.fix_ranks_by_title([row], table))
        self.assertEqual("126", row["本周"])


class TableIdentityTest(unittest.TestCase):
    """整页表覆盖/回填必须先核对曲名，别把邻行的数字搬过来。"""

    def test_merge_table_skips_a_row_with_a_different_title(self):
        """#65：标题不一致时不能**覆盖**已有数字；#67（2026-12-05）补：行里一个数字都
        没有时允许按名次补上，但必须写备注待核对（#67 的 6/8/11/19/20 名就靠这个）。"""
        row = {"本周": "6", "曲名": "Pane dhiria"}
        numbered = {"本周": "6", "曲名": "Pane dhiria", "得点": "2811"}
        table = {"6": {"曲名": "重音テト", "得点": "1771", "再生": "1144",
                       "评论": "50", "收藏": "29", "评论权重": "0.95"}}
        cr.merge_table([row, numbered], table)
        self.assertEqual("1771", row.get("得点"))
        self.assertIn("数字按整页表第6名补", str(row.get("备注") or ""))
        self.assertEqual("2811", numbered["得点"], "已有数字的行不许被别条曲子的表行覆盖")

    def test_merge_table_still_overrides_when_titles_match(self):
        row = {"本周": "9", "曲名": "ラビリンス"}
        table = {"9": {"曲名": "ラビリンス", "得点": "2199", "再生": "1360",
                       "评论": "41", "收藏": "40", "评论权重": "0.97"}}
        cr.merge_table([row], table)
        self.assertEqual("2199", row["得点"])

    def test_fill_from_table_skips_a_different_title(self):
        row = {"本周": "9", "曲名": "Labyrinth"}
        table = {"9": {"曲名": "UTAU事件簿", "得点": "1646", "再生": "779",
                       "评论": "8", "收藏": "43"}}
        self.assertEqual(0, cr.fill_from_table([row], table, "2008"))
        self.assertNotIn("得点", row)

    def test_one_side_missing_a_title_keeps_the_old_behaviour(self):
        self.assertTrue(cr._table_row_matches({"曲名": "x"}, {}))
        self.assertTrue(cr._table_row_matches({}, {"曲名": "y"}))
        self.assertFalse(cr._table_row_matches({"曲名": "Pane dhiria"},
                                               {"曲名": "重音テト"}))


class OcrItemForSectionTest(unittest.TestCase):
    """OCR 卡片配播放列表条目：段优先、撞号名次不跨段猜（#65 主榜 6/9 串到番外）。"""

    ITEMS = [
        {"video_id": "sm-main-6", "title": "Pane dhiria", "rank": "6", "section": ""},
        {"video_id": "sm-extra-6", "title": "重音テト", "rank": "6", "section": "番外"},
        {"video_id": "sm-main-21", "title": "E.F.B", "rank": "21", "section": ""},
    ]

    def setUp(self):
        self.by_rank = cr._items_by_rank(self.ITEMS)

    def test_per_section_ranks_are_both_kept(self):
        self.assertIn(("", 6), self.by_rank)
        self.assertIn(("番外", 6), self.by_rank)

    def test_ambiguous_ranks_are_detected(self):
        self.assertEqual({6}, cr._ambiguous_ranks(self.ITEMS))

    def test_extra_label_wins_and_never_falls_back_to_main(self):
        item = cr._ocr_item_for({}, {"本周": "6"}, ["番外ランキング6位"],
                                self.ITEMS, self.by_rank, [])
        self.assertEqual("sm-extra-6", item["video_id"])

    def test_unreadable_label_on_a_colliding_rank_is_not_guessed(self):
        item = cr._ocr_item_for({}, {"本周": "6"}, [], self.ITEMS, self.by_rank, [])
        self.assertIsNone(item)

    def test_unique_main_rank_still_matches(self):
        item = cr._ocr_item_for({}, {"本周": "21"}, [], self.ITEMS, self.by_rank, [])
        self.assertEqual("sm-main-21", item["video_id"])

    def test_badge_items_are_matched_by_title_not_by_order(self):
        items = [
            {"video_id": "sm-p1", "title": "かさなる花びら", "badge": "PICKUP"},
            {"video_id": "sm-p2", "title": "携帯写真", "badge": "PICKUP"},
        ]
        item = cr._ocr_item_for({}, {"本周": "53"}, ["携帯写真", "ピックアップ曲"], items,
                                cr._items_by_rank(items), [])
        self.assertEqual("sm-p2", item["video_id"])


class CollisionTest(unittest.TestCase):
    """PICKUP / TOPIC 与主榜同号是站上正常写法，不该被当成撞号。"""

    def test_cross_badge_collision_is_not_flagged(self):
        rows = [{"曲名": "かさなる花びら", "本周": "51", "角标": "PICKUP"},
                {"曲名": "UTAU男性音声ライブラリ作ってみた", "本周": "51", "角标": "TOPIC"}]
        cr._warn_rank_collisions(rows)
        self.assertNotIn("备注", rows[0])
        self.assertNotIn("备注", rows[1])

    def test_same_class_collision_is_still_flagged(self):
        rows = [{"曲名": "A", "本周": "18"}, {"曲名": "B", "本周": "18"}]
        cr._warn_rank_collisions(rows)
        self.assertIn("撞号", rows[0]["备注"])


class FrameCandidatesTest(unittest.TestCase):
    """重读要能试附近的几帧（#65 twinkle 只取最近一帧一直读到邻卡）。"""

    def test_candidates_are_sorted_by_distance(self):
        frames = [(index / 100.0, b"x") for index in range(100)]
        picked = cr._candidate_frames({cr.FRAME_KEY: "0.50"}, frames, limit=3)
        self.assertEqual(3, len(picked))
        self.assertAlmostEqual(0.50, picked[0][0], places=2)
        self.assertTrue(all(abs(position - 0.50) <= 0.03 for position, _ in picked))

    def test_row_without_a_frame_has_no_candidates(self):
        self.assertEqual([], cr._candidate_frames({}, [(0.1, b"x")]))


class Chart65WeightAuditTest(unittest.TestCase):
    """#65 站上 47 行真值：印刷的评论权重都必须落在公式反解区间里（±0.006）。"""

    def test_every_printed_weight_fits_the_solved_interval(self):
        truth = load("chart65_truth.json")
        bad = []
        for entry in truth:
            if not entry.get("score") or not entry.get("rate"):
                continue
            row = {name: entry.get(name) for name in
                   ("得点", "再生", "评论", "收藏", "评论权重")}
            solved = cr.solve_weight(row, "2008")
            if solved["low"] is None:
                continue
            printed = float(entry["rate"])
            if not solved["low"] - 0.006 <= printed <= solved["high"] + 0.006:
                bad.append((entry.get("rank"), entry.get("title"), printed,
                            solved["low"], solved["high"]))
        self.assertEqual([], bad, "站上权重不在反解区间里的行：%s" % bad)

    def test_numbered_rows_do_not_fail_verification(self):
        truth = load("chart65_truth.json")
        bad = []
        for entry in truth:
            if not entry.get("score") or not entry.get("view"):
                continue
            row = {name: entry.get(name) for name in
                   ("得点", "再生", "评论", "收藏", "评论权重")}
            ok, why = cr.verify_row(row, "2008")
            if ok is False:
                bad.append((entry.get("rank"), entry.get("title"), why))
        self.assertEqual([], bad)


class UntranslatedTitleHintTest(unittest.TestCase):
    """报告要能点出「曲名还是视频标题」的行（#65 手改清单里的 8 行）。"""

    def test_video_title_noise_is_flagged(self):
        for title in ("Bad Apple!! feat. nomico", "Magnet full.ver",
                      "duet～カサネテ～ MMD版 short PV",
                      "携帯写真（UTAU／卯想月レノ／オリジナル）",
                      "【UTAU】穂歌ソラでGO MY WAY!!【MikuMikuDance】"):
            self.assertTrue(cr._looks_untranslated(title), title)

    def test_clean_titles_are_not_flagged(self):
        for title in ("Alive", "Pane dhiria", "GO MY WAY!!", "深層",
                      "ボーカロイドたちの日常２４『道化師の面接』"):
            self.assertFalse(cr._looks_untranslated(title), title)


class AlignReplay65Test(unittest.TestCase):
    """用 #65 的「对齐前」阶段快照 + 真实播放列表离线重放 align。

    快照是 2026-12-03 重放 #65 时 `VOCAWIKI_CHART_DEBUG=1` 落下的
    `01-合并整页表后`（148 行，含主榜/番外/表行），与旧代码相比新 assign 必须做到：
    没有一行**完整**数字属于别的曲子（主榜 6/9 不再拿番外 6/9 的数字）。
    """

    def aligned(self):
        from utils import chart_playlist

        rows = load("chart65_before_align.json")
        playlist = load("chart65_playlist.json")
        aligned, stat = chart_playlist.align(rows, playlist, 20)
        return aligned, stat

    def test_no_complete_number_set_belongs_to_another_song(self):
        aligned, _stat = self.aligned()
        truth = load("chart65_truth.json")
        strip = lambda value: str(value or "")[2:] if str(value or "")[:2].lower() in ("sm", "nm", "so") else str(value or "")
        truth_by_id = {strip(entry.get("id")): entry for entry in truth}
        wrong = []
        for row in aligned:
            entry = truth_by_id.get(strip(row.get("id")))
            if entry is None:
                continue
            got = [str(row.get(name) or "").strip() for name in
                   ("得点", "再生", "评论", "收藏")]
            want = [entry.get(key) or "" for key in ("score", "view", "comment", "mylist")]
            if all(got) and got != want:
                wrong.append((entry.get("rank"), entry.get("title"), got, want))
        self.assertEqual([], wrong, "对齐后仍有整组数字串到别的行：%s" % (wrong[:3],))

    def test_topic_row_keeps_its_own_numbers(self):
        """#65 的 TOPIC 鳥の詩（179）曾被整页表第 45 名的数字顶掉。"""
        aligned, _stat = self.aligned()
        row = next((item for item in aligned
                    if str(item.get("id") or "") == "nm9574800"), None)
        self.assertIsNotNone(row)
        self.assertEqual("179", str(row.get("本周") or ""))
        self.assertEqual(["77", "65", "15", "0"],
                         [str(row.get(name) or "") for name in
                          ("得点", "再生", "评论", "收藏")])

    def test_main_rank_six_does_not_borrow_the_extra_row_numbers(self):
        """主榜第 6 名不能拿番外第 6 名的 1771/1144/50/29。"""
        aligned, _stat = self.aligned()
        row = next((item for item in aligned
                    if str(item.get("id") or "") == "sm9510167"), None)
        self.assertIsNotNone(row)
        got = [str(row.get(name) or "") for name in ("得点", "再生", "评论", "收藏")]
        self.assertNotEqual(["1771", "1144", "50", "29"], got)


class PlaylistFixtureTest(unittest.TestCase):
    """#65 快照：确认夹具本身可用、并且暴露的失败形态能被新规则挡住。"""

    def test_fixture_has_the_expected_rows(self):
        truth = load("chart65_truth.json")
        playlist = load("chart65_playlist.json")
        self.assertEqual(47, len(truth))
        self.assertEqual(47, len(playlist))
        main6 = [item for item in playlist
                 if str(item.get("rank")) == "6" and not item.get("section")]
        extra6 = [item for item in playlist
                  if str(item.get("rank")) == "6" and item.get("section") == "番外"]
        self.assertEqual(1, len(main6))
        self.assertEqual(1, len(extra6))
        self.assertNotEqual(main6[0]["video_id"], extra6[0]["video_id"])

    def test_main_rank_is_not_taken_by_the_extra_row(self):
        """主榜第 6 名那一行不能拿走番外第 6 名的数字（assign 的回归用例）。"""
        from utils import chart_playlist

        playlist = load("chart65_playlist.json")
        main6 = next(item for item in playlist
                     if str(item.get("rank")) == "6" and not item.get("section"))
        extra6 = next(item for item in playlist
                      if str(item.get("rank")) == "6" and item.get("section") == "番外")
        rows = [
            {"本周": "6", "曲名": extra6.get("title") or "", "小节": "番外",
             "id": extra6.get("video_id"), "得点": "1771", "再生": "1144",
             "评论": "50", "收藏": "29"},
        ]
        plan = chart_playlist.assign(playlist, rows)
        index = playlist.index(main6)
        self.assertNotIn(index, plan, "主榜第 6 名不能拿走番外第 6 名的行")
        self.assertIn(playlist.index(extra6), plan)


if __name__ == "__main__":
    unittest.main()
