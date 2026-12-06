"""榜单画面识别（见 utils/chart_recognize.py）。"""
import json
import re
import unittest
from unittest import mock

from utils import chart_nico, chart_playlist, chart_recognize as cr

SPEC = chart_nico.CHARTS["utau"]


class ParseReplyTest(unittest.TestCase):
    def test_rows_object(self):
        rows = cr.parse_reply('{"rows": [{"本周": 1, "曲名": "Lilium", "得点": 12759}]}')
        self.assertEqual([{"本周": "1", "曲名": "Lilium", "得点": "12759"}], rows)

    def test_code_fence_is_tolerated(self):
        text = '```json\n{"rows": [{"rank": 2, "title": "白花"}]}\n```'
        self.assertEqual([{"本周": "2", "曲名": "白花"}], cr.parse_reply(text))

    def test_bare_array_is_tolerated(self):
        self.assertEqual([{"本周": "3", "曲名": "アスタシア"}],
                         cr.parse_reply('[{"順位": 3, "曲名": "アスタシア"}]'))

    def test_extra_prose_is_ignored(self):
        text = '好的，结果如下：{"rows": [{"本周": 1, "曲名": "A"}]} 希望有帮助'
        self.assertEqual([{"本周": "1", "曲名": "A"}], cr.parse_reply(text))

    def test_garbage_is_empty(self):
        self.assertEqual([], cr.parse_reply("看不懂"))
        self.assertEqual([], cr.parse_reply(""))


class NormalizeRowTest(unittest.TestCase):
    def test_aliases_map_to_site_param_names(self):
        row = cr.normalize_row({"順位": 1, "タイトル": "Lilium", "P名": "むのーP",
                                "マイリス": 363, "コメント": 146})
        self.assertEqual({"本周": "1", "曲名": "Lilium", "P主": "むのーP",
                          "评论": "146", "收藏": "363"}, row)

    def test_numbers_lose_grouping_and_units(self):
        self.assertEqual("12759", cr.normalize_row({"曲名": "A", "得点": "12,759"})["得点"])
        self.assertEqual("5358", cr.normalize_row({"曲名": "A", "再生": 5358.0})["再生"])

    def test_null_like_values_are_dropped(self):
        row = cr.normalize_row({"曲名": "A", "得点": None, "点赞": "null", "歌姬": "-"})
        self.assertEqual({"曲名": "A"}, row)

    def test_unknown_keys_are_dropped(self):
        self.assertEqual({"曲名": "A"}, cr.normalize_row({"曲名": "A", "瞎编的": "x"}))

    def test_row_without_rank_or_title_is_dropped(self):
        self.assertEqual({}, cr.normalize_row({"得点": 1234}))
        self.assertEqual({}, cr.normalize_row("不是字典"))


class MergeTest(unittest.TestCase):
    def test_same_rank_merges_and_keeps_the_first_non_empty_value(self):
        rows = cr.merge([{"本周": "1", "曲名": "Lilium"}, {"本周": "1", "得点": "12759"},
                         {"本周": "2", "曲名": "白花"}])
        self.assertEqual([{"本周": "1", "曲名": "Lilium", "得点": "12759"},
                          {"本周": "2", "曲名": "白花"}], rows)

    def test_first_occurrence_wins(self):
        rows = cr.merge([{"本周": "1", "曲名": "先"}, {"本周": "1", "曲名": "后"}])
        self.assertEqual("先", rows[0]["曲名"])

    def test_sort_puts_the_op_row_first_and_ed_before_the_extra_section(self):
        # 用户 2026-11-17：#54 / #55 的顺序是 OP → 主榜 → … → HISTORY → ED → 番外
        rows = cr.sort_rows([{"本周": "1", "曲名": "主榜一"},
                             {"本周": "OP", "曲名": "片头", "角标": "OP"},
                             {"本周": "2", "曲名": "主榜二"},
                             {"本周": "ED", "曲名": "片尾", "角标": "ED"},
                             {"本周": "1", "曲名": "番外一", "小节": "番外"},
                             {"本周": "2", "曲名": "往期二", "角标": "HISTORY"},
                             {"本周": "1", "曲名": "往期一", "角标": "HISTORY"}])
        self.assertEqual(["片头", "主榜一", "主榜二", "往期一", "往期二", "片尾", "番外一"],
                         [row["曲名"] for row in rows])

    def test_topic_rows_keep_the_video_order(self):
        # 用户 2026-11-17：TOPIC 区按视频出现先后（`_序`），不按卡片上的数字
        rows = cr.sort_rows([{"本周": "110", "曲名": "第三", "角标": "TOPIC", "_序": "5"},
                             {"本周": "67", "曲名": "第一", "角标": "TOPIC", "_序": "1"},
                             {"本周": "285", "曲名": "第二", "角标": "TOPIC", "_序": "3"}])
        self.assertEqual(["第一", "第二", "第三"], [row["曲名"] for row in rows])

    def test_pickup_rows_come_before_topic_and_after_the_numbers(self):
        rows = cr.sort_rows([{"本周": "67", "曲名": "TOPIC曲", "角标": "TOPIC", "_序": "1"},
                             {"本周": "83", "曲名": "PICKUP曲", "角标": "PICKUP"},
                             {"本周": "20", "曲名": "主榜20"}])
        self.assertEqual(["主榜20", "PICKUP曲", "TOPIC曲"], [row["曲名"] for row in rows])

    def test_badge_rows_without_a_rank_come_last(self):
        rows = cr.sort_rows([{"曲名": "朝食", "角标": "PICKUP"},
                             {"本周": "21", "曲名": "かえりみち", "角标": "PICKUP"},
                             {"本周": "1", "曲名": "一位"}])
        self.assertEqual(["一位", "かえりみち", "朝食"], [row["曲名"] for row in rows])

    def test_last_rank_is_normalised(self):
        # 用户 2026-11-17：`上期：new!!` 不该写成 `|上周 = new!!`（模板自己渲染彩色 NEW!!）
        self.assertEqual("", cr.clean_last_rank("new!!"))
        self.assertEqual("", cr.clean_last_rank("NEW"))
        self.assertEqual("", cr.clean_last_rank("--"))
        self.assertEqual("", cr.clean_last_rank("圏外"))
        self.assertEqual("32", cr.clean_last_rank("32位"))
        self.assertEqual("9", cr.clean_last_rank(" 9 "))
        self.assertEqual("", cr.clean_last_rank(""))
        row = cr.normalize_row({"本周": 6, "曲名": "Lilium", "上期": "1位"})
        self.assertEqual("1", row["上周"])


class SectionTest(unittest.TestCase):
    """番外榜 / History（截图 3）：番外的 1～3 名不能和主榜的 1～3 名撞号合并。"""

    def test_section_names_are_normalized(self):
        self.assertEqual("", cr.normalize_section(None))
        self.assertEqual("", cr.normalize_section("主榜"))
        self.assertEqual("番外", cr.normalize_section("UTAU番外榜"))
        # HISTORY / OP / ED 现在用角标表示，小节一律归主榜（顺序由 sort_rows 排）
        self.assertEqual("", cr.normalize_section("今週のHistory"))
        self.assertEqual("HISTORY", cr.normalize_badge("ヒストリー2位"))
        self.assertEqual("OP", cr.normalize_badge("オープニング曲"))
        self.assertEqual("ED", cr.normalize_badge("エンディング曲"))

    def test_badge_names_are_normalized(self):
        self.assertEqual("PICKUP", cr.normalize_badge("p i c k u p"))
        self.assertEqual("TOPIC", cr.normalize_badge("T O P I C"))
        self.assertEqual("上周冠军", cr.normalize_badge("上周冠军"))
        self.assertEqual("", cr.normalize_badge("#FF9999"))   # 绝不从颜色反推名字

    def test_merge_keys_on_section_and_rank(self):
        rows = cr.merge([{"本周": "1", "曲名": "主榜第一"},
                         {"本周": "1", "曲名": "番外第一", "小节": "番外"},
                         {"本周": "1", "曲名": "番外第一", "小节": "番外", "得点": "8016"}])
        self.assertEqual(["主榜第一", "番外第一"], [row["曲名"] for row in rows])
        self.assertEqual("8016", rows[1]["得点"])

    def test_different_songs_never_merge_even_on_a_rank_clash(self):
        """用户 2026-11-19：番外 1～10 被主榜 1～10 吞掉（模型把番外的小节标成主榜）。"""
        rows = cr.merge([{"本周": "1", "曲名": "主榜第一"},
                         {"本周": "1", "曲名": "番外第一"},
                         {"本周": "2", "曲名": "番外第二"},
                         {"本周": "2", "曲名": "主榜第二"}])
        self.assertEqual(["主榜第一", "番外第一", "番外第二", "主榜第二"],
                         [row["曲名"] for row in rows])

    def test_untitled_rows_merge_into_their_song(self):
        """一批读到曲名、另一批只读到名次 → 仍然是同一首。"""
        rows = cr.merge([{"本周": "1", "曲名": "Lilium"},
                         {"本周": "1", "得点": "12759"},
                         {"本周": "1", "曲名": "Lilium", "再生": "5358"}])
        self.assertEqual(1, len(rows))
        self.assertEqual({"本周": "1", "曲名": "Lilium", "得点": "12759", "再生": "5358"},
                         rows[0])

    def test_sort_puts_the_extra_section_after_the_main_chart(self):
        rows = [{"本周": "1", "小节": "番外"}, {"本周": "2"}, {"本周": "1"}]
        self.assertEqual([("", "1"), ("", "2"), ("番外", "1")],
                         [(row.get("小节", ""), row["本周"]) for row in cr.sort_rows(rows)])

    def test_missing_ranks_are_reported_per_section(self):
        rows = [{"本周": "1"}, {"本周": "2"}, {"本周": "4"},
                {"本周": "1", "小节": "番外"}]
        self.assertEqual({"": [3]}, cr.missing_ranks(rows))

    def test_contiguous_ranks_have_no_gaps(self):
        self.assertEqual({}, cr.missing_ranks([{"本周": "1"}, {"本周": "2"}]))

    def test_history_rows_are_kept(self):
        # 用户 2026-11-17：HISTORY 也要写进条目（#54 里就是带 H I S T O R Y 角标的行）
        rows = [{"本周": "1", "曲名": "榜单"},
                {"本周": "1", "曲名": "往期", "角标": "HISTORY"}]
        self.assertEqual(["榜单", "往期"], [row["曲名"] for row in cr.drop_non_chart(rows)])

    def test_only_the_new_source_section_is_dropped(self):
        """「新音源」原始段仍不算榜单；OP / ED 现在要留（#54 / #55 的写法）。"""
        rows = [{"本周": "1", "曲名": "榜单"},
                {"本周": "110", "曲名": "新音源曲", "小节": "新音源"},
                {"本周": "OP", "曲名": "片头", "角标": "OP"}]
        self.assertEqual(["榜单", "片头"], [row["曲名"] for row in cr.drop_non_chart(rows)])


class WeightsTest(unittest.TestCase):
    def test_old_rule_derives_the_comment_weight(self):
        """#52 第 1 名：得点 12759 = 5358 + 146×0.97 + 363×20。"""
        row = {"本周": "1", "得点": "12759", "再生": "5358", "评论": "146", "收藏": "363"}
        cr.derive_weights([row])
        self.assertEqual("0.97", row["评论权重"])
        self.assertNotIn("收藏权重", row)

    def test_modern_rule_derives_the_mylist_weight(self):
        """#813 第 1 名：33389 = 24223 + 444×0.99 + (900+273)×7.44。"""
        row = {"本周": "1", "得点": "33389", "再生": "24223", "评论": "444", "评论权重": "0.99",
               "点赞": "900", "收藏": "273"}
        cr.derive_weights([row])
        self.assertEqual("1.00", row["再生权重"])
        self.assertEqual("7.44", row["收藏权重"])
        self.assertEqual("7.44", row["点赞权重"])

    def test_existing_weights_are_left_alone(self):
        row = {"得点": "12759", "再生": "5358", "评论": "146", "收藏": "363", "评论权重": "1.00"}
        cr.derive_weights([row])
        self.assertEqual("1.00", row["评论权重"])

    def test_missing_score_is_skipped(self):
        row = {"再生": "5358", "评论": "146", "收藏": "363"}
        cr.derive_weights([row])
        self.assertNotIn("评论权重", row)

    def test_inferred_weight_never_goes_negative(self):
        """用户 2026-12-01：以前算出过 `-17.83`（得点比再生还小），现在夹到合理范围内。"""
        row = {"得点": "1550", "再生": "1550", "评论": "46", "收藏": "41"}
        cr.derive_weights([row])
        weight = float(row["评论权重"])
        self.assertGreaterEqual(weight, cr.WEIGHT_BOUNDS["评论权重"][0])


class VerifyRowTest(unittest.TestCase):
    """等式校验：`得点 = 再生 + 评论×评论权重 + 收藏×收藏权重`（用户 2026-12-01）。"""

    def test_a_print_consistent_row_passes(self):
        """#62 第 17 名：492 + 26×0.95 + 32×20 = 1156.7 → 1,156。"""
        row = {"本周": "17", "得点": "1156", "再生": "492", "评论": "26",
               "评论权重": "0.95", "收藏": "32", "收藏权重": "20"}
        ok, why = cr.verify_row(row, "2008")
        self.assertIs(True, ok, why)

    def test_swapped_score_and_view_is_caught(self):
        """#62 第 7 名（错读）：得点 323 / 再生 1845。"""
        row = {"本周": "7", "得点": "323", "再生": "1845", "评论": "55",
               "评论权重": "0.94", "收藏": "43"}
        ok, why = cr.verify_row(row, "2008")
        self.assertIs(False, ok)
        self.assertIn("小于再生", why)

    def test_wrong_printed_weight_is_solvable_and_corrected(self):
        """用户 2026-12-03（#64）：数字对、只有印刷权重抄错的行不该判错。

        以前按印刷的 1.00 算等式，判 False → 整行被清空（#64 的 4 行就是这么丢的）。
        现在改成「求解」：存在合理权重能解释这一行 → 通过；再把解出的权重写回去。
        """
        row = {"本周": "1", "得点": "19570", "再生": "4327", "评论": "326",
               "评论权重": "1.00", "收藏": "747"}
        ok, why = cr.verify_row(row, "2008")
        self.assertIs(True, ok, why)
        cr.apply_weights([row], "2008")
        self.assertEqual("0.93", row["评论权重"])


    def test_negative_weight_is_out_of_range(self):
        row = {"得点": "1550", "再生": "1550", "评论": "46", "评论权重": "-17.83", "收藏": "41"}
        ok, why = cr.verify_row(row, "2008")
        self.assertIs(False, ok)
        self.assertIn("评论权重", why)

    def test_without_enough_material_it_is_not_judged(self):
        ok, _why = cr.verify_row({"本周": "3", "曲名": "x"}, "2008")
        self.assertIsNone(ok)

    def test_repair_swaps_the_two_cells_back(self):
        """#62 第 7 名的真值：934 + 55×0.94 + 43×20 = 1845.7；两格抄反时应该换回来。"""
        row = {"本周": "7", "得点": "934", "再生": "1845", "评论": "55",
               "评论权重": "0.94", "收藏": "43"}
        cr.repair_row(row, "2008")
        self.assertEqual("1845", row["得点"])
        self.assertEqual("934", row["再生"])
        self.assertIs(True, cr.verify_row(row, "2008")[0])

    def test_repair_numbers_reports_what_it_could_not_fix(self):
        good = {"本周": "17", "曲名": "好", "得点": "1156", "再生": "492", "评论": "26",
                "评论权重": "0.95", "收藏": "32"}
        bad = {"本周": "99", "曲名": "坏", "得点": "100", "再生": "500", "评论": "5",
               "评论权重": "0.95", "收藏": "3"}
        report = cr.repair_numbers([good, bad], "2008")
        self.assertEqual([], report["fixed"])
        self.assertTrue(any("坏" in name for name in report["failed"]))


class MergeTableTest(unittest.TestCase):
    """整页排名表是数字的第二个来源，冲突时以表为准（用户 2026-12-01）。"""

    def test_table_values_override_the_card(self):
        row = {"本周": "7", "曲名": "magnet", "得点": "323", "再生": "1845"}
        table = {"7": {"本周": "7", "得点": "1845", "再生": "934", "评论": "55",
                       "评论权重": "0.94", "收藏": "43"}}
        cr.merge_table([row], table)
        self.assertEqual("1845", row["得点"])
        self.assertEqual("934", row["再生"])
        self.assertEqual("0.94", row["评论权重"])

    def test_rows_missing_from_the_table_keep_the_card_values(self):
        row = {"本周": "200", "曲名": "Melt", "得点": "73", "再生": "49"}
        cr.merge_table([row], {"7": {"得点": "1"}})
        self.assertEqual("73", row["得点"])

    def test_empty_table_changes_nothing(self):
        row = {"本周": "1", "得点": "5", "再生": "3"}
        self.assertEqual({"over": 0, "conflict": 0}, cr.merge_table([row], {}))


class TableFrameTest(unittest.TestCase):
    def _frame(self, position, payload=b"\xff\xd8fake"):
        return (position, payload)

    def test_tiny_frame_sets_are_skipped(self):
        """单测 / 截图兜底只有几帧时不该去找整页表（会白花一次请求）。"""
        self.assertEqual([], cr._table_frames([self._frame(0.5)] * 3, []))

    def test_high_rank_rows_point_at_the_table_frames(self):
        """读到 21 名以后的行 → 用它们那些帧，并额外补片尾帧覆盖表头页（#65）。"""
        frames = [(index / 100.0, b"\xff\xd8fake") for index in range(100)]
        rows = [{"本周": "150", "_帧": "0.30"}]
        with mock.patch.object(cr, "_is_table_frame", return_value=True):
            picked = cr._table_frames(frames, rows)
        self.assertTrue(picked)
        self.assertTrue(any(0.25 <= float(item[0]) <= 0.35 for item in picked))
        self.assertTrue(any(float(item[0]) >= 0.55 for item in picked),
                        "整页表第一页（1～20 名）要靠片尾补帧覆盖")

    def test_falls_back_to_the_tail_frames(self):
        frames = [(index / 100.0, b"\xff\xd8fake") for index in range(40)]
        picked = cr._table_frames(frames, [])
        self.assertTrue(picked)


class TableSignalTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：整页表的帧信号来自主榜行 + TOPIC 累计编号卡。

    MMD杯 卡的行（段内名次 1~5）不能当信号 —— 它们的 `_帧` 是卡片帧，会把整页表
    第 1~5 名读成 MMD 的卡。新音源 TOPIC 行的 `本周` 是**累计编号**（137 / 143…），
    它印在 TOPIC 卡上，仍然是数字来源，所以保留它的卡片帧当信号。
    """

    def _frame(self, position, payload=b"\xff\xd8fake"):
        return (position, payload)

    def test_topic_card_frame_is_a_signal_but_mmd_card_is_not(self):
        frames = [(index / 100.0, b"\xff\xd8fake") for index in range(100)]
        topic = {"本周": "137", "角标": "TOPIC", "_帧": "0.20"}
        mmd = {"本周": "3", "小节": "MMD杯", "_帧": "0.16"}
        main = {"本周": "60", "_帧": "0.50"}
        picked = cr._table_frames(frames, [topic, mmd, main])
        positions = [round(float(item[0]), 2) for item in picked]
        # 0.20 是 TOPIC 卡：累计编号要读回来，所以是信号帧
        self.assertIn(0.20, positions)
        # 0.16 是 MMD杯 卡（段内名次 3），不能当整页表信号
        self.assertNotIn(0.16, positions)
        self.assertIn(0.50, positions)

    def test_table_interval_is_read_every_frame(self):
        """整页表是一整段连续画面：信号帧之间每一帧都要读（#67 只读到 42/100 名）。"""
        frames = [(index / 100.0, b"\xff\xd8fake") for index in range(100)]
        rows = [{"本周": "60", "_帧": "0.50"}]
        with mock.patch.object(cr, "_is_table_frame", return_value=True):
            picked = cr._table_frames(frames, rows)
        positions = [round(float(item[0]), 2) for item in picked]
        for want in (0.49, 0.50, 0.51, 0.52):
            self.assertIn(want, positions)


class TableRequestTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：整页表必须**一帧一请求**。

    以前 4 帧塞进一次请求，模型的 JSON 被输出上限截断，每批只回 1~2 行 ——
    #67 的 74 帧只读到 55 行，主榜第 9~18 名永远空着。单帧请求实测一页 4 行全读对。
    """

    def test_each_table_frame_gets_its_own_request(self):
        frames = [(index / 100.0, b"\xff\xd8fake") for index in range(20)]
        spec = chart_nico.CHARTS["utau"]
        asked = []

        def fake_ask(cfg, prompt, images, meta=None):
            asked.append(len(images))
            return {"rows": [{"本周": str(len(asked)), "曲名": "x", "得点": "10"}]}

        with mock.patch.object(cr, "_table_frames", return_value=frames[:10]), \
                mock.patch.object(cr, "_images_for", return_value=["img"]), \
                mock.patch.object(cr, "_ask", side_effect=fake_ask):
            table = cr._table_pass({}, spec, 67, frames, [], parallel=2)
        self.assertEqual([1] * 10, asked, "每帧应当各发一次、每次只带 1 张图")
        self.assertEqual(10, len(table))


class TablePageScanTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：整页表逐页版式扫描。

    原来靠横幅 OCR 判表格页 + 4 帧一请求读表，一页只回 1~2 行、主榜 5~20 名永远空着。
    新方案：纯 numpy 按名次列橙色像素判页 → 一页一次 OCR → 按列归位 → 等式校验 →
    多帧投票；读不全的页再交给 AI 一帧一请求补读。
    """

    WIDTH = 480
    HEIGHT = 360
    TOPS = (45, 123, 202, 281)
    COLUMNS = {"名次": 0.32, "得点": 0.515, "再生": 0.667, "评论": 0.80, "收藏": 0.93}

    def _page(self, tops=TOPS, date_line=False):
        from io import BytesIO

        from PIL import Image, ImageDraw

        image = Image.new("RGB", (self.WIDTH, self.HEIGHT), "white")
        draw = ImageDraw.Draw(image)
        for top in tops:
            # 名次列（画面宽度 24%～40%）的橙色大字
            draw.rectangle((int(0.26 * self.WIDTH), top,
                            int(0.36 * self.WIDTH), top + 20), fill=(235, 90, 30))
        if date_line:
            # DATE 标签那一行也是橙色：离上一行太近，必须被丢掉
            draw.rectangle((int(0.26 * self.WIDTH), 78,
                            int(0.36 * self.WIDTH), 82), fill=(235, 90, 30))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def _boxes(self, rows):
        """按版式造 read_boxes() 的返回值（坐标是裁掉左侧 20% 后放大 3 倍的空间）。"""
        left = int(0.20 * self.WIDTH)
        boxes = []
        for top, values in rows:
            center_y = (top + 15) * 3
            for name, value in values.items():
                center_x = (self.COLUMNS[name] * self.WIDTH - left) * 3
                boxes.append(((center_x - 25, center_y - 12, center_x + 25, center_y + 12),
                              str(value), 0.95))
        return boxes

    def test_blank_frame_is_not_a_table_page(self):
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new("RGB", (self.WIDTH, self.HEIGHT), "white").save(buffer, format="PNG")
        self.assertEqual([], cr._table_page_tops(buffer.getvalue()))

    def test_four_rank_clusters_are_detected(self):
        self.assertEqual(list(self.TOPS), cr._table_page_tops(self._page()))

    def test_date_line_between_rows_is_ignored(self):
        """DATE 标签的橙色横条离上一行很近，不能当成第 5 行。"""
        self.assertEqual(list(self.TOPS), cr._table_page_tops(self._page(date_line=True)))

    def test_scan_table_page_maps_text_into_columns(self):
        data = self._page(tops=(45, 123, 202))
        rows = [(45, {"名次": 21, "得点": 1203, "再生": 505, "评论": 42, "收藏": 33}),
                (123, {"名次": 22, "得点": 1100, "再生": 469, "评论": 32, "收藏": 30}),
                (202, {"名次": 23, "得点": 1050, "再生": 440, "评论": 30, "收藏": 28})]
        with mock.patch.object(cr.chart_ocr, "read_boxes",
                               return_value=self._boxes(rows)):
            scanned = cr._scan_table_page(data)
        self.assertEqual(3, len(scanned))
        self.assertEqual({"名次": 21, "得点": 1203, "再生": 505, "评论": 42, "收藏": 33},
                         scanned[0])
        self.assertEqual(22, scanned[1]["名次"])

    def test_scanned_row_equation_check(self):
        good = {"名次": 21, "得点": 1203, "再生": 505, "评论": 42, "收藏": 33}
        self.assertTrue(cr._scanned_row_ok(good))
        # #67 的 45～48 那一页把 666 读成 999：等式反解出 8.6，必须判不过
        bad = {"名次": 46, "得点": 999, "再生": 474, "评论": 13, "收藏": 9}
        self.assertFalse(cr._scanned_row_ok(bad))
        self.assertTrue(cr._scanned_row_ok({"名次": 46, "得点": 666, "再生": 474,
                                            "评论": 13, "收藏": 9}))
        # 评论为 0 时权重无意义，只要求 得点 ≈ 再生 + 收藏×20
        self.assertTrue(cr._scanned_row_ok({"名次": 5, "得点": 100, "再生": 80,
                                            "评论": 0, "收藏": 1}))

    def test_same_page_tolerates_video_noise(self):
        from io import BytesIO

        from PIL import Image

        first = Image.new("RGB", (self.WIDTH, self.HEIGHT), (250, 250, 250))
        second = Image.new("RGB", (self.WIDTH, self.HEIGHT), (249, 250, 251))
        other = Image.new("RGB", (self.WIDTH, self.HEIGHT), "white")
        from PIL import ImageDraw

        ImageDraw.Draw(other).rectangle((0, 0, 200, 200), fill=(30, 30, 30))
        buffers = []
        for image in (first, second, other):
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            buffers.append(buffer.getvalue())
        self.assertTrue(cr._same_page(cr._frame_signature(buffers[0]),
                                      cr._frame_signature(buffers[1])))
        self.assertFalse(cr._same_page(cr._frame_signature(buffers[0]),
                                       cr._frame_signature(buffers[2])))

    def test_pages_are_voted_and_incomplete_pages_are_handed_to_ai(self):
        frames = [(index / 100.0, self._page()) for index in range(3)]
        full = [{"名次": 21, "得点": 1203, "再生": 505, "评论": 42, "收藏": 33}]
        partial = [{"名次": 45, "得点": 684, "再生": 313, "评论": 12, "收藏": 15}]
        with mock.patch.object(cr, "_table_page_tops", return_value=[45, 123, 202, 281]), \
                mock.patch.object(cr, "_frame_signature", side_effect=[b"\x00", b"\x00", b"\x10"]), \
                mock.patch.object(cr, "_scan_table_page", side_effect=[full, full, partial]):
            table, unread = cr._scan_table_pages(frames)
        self.assertEqual("1203", table["21"]["得点"])
        self.assertEqual(2, len(unread), "只读到 1 行的页要交给 AI 补读（每页留一帧）")
        self.assertEqual([0.0, 0.02], [round(float(item[0]), 2) for item in unread])


    def test_merge_scanned_table_prefers_the_self_consistent_scan(self):
        """扫描出来的一行 4 个数字来自同一页同一行、还过了等式校验 → 整行覆盖 AI 读数。

        #67 的实测：AI 表行把第 21 名的得点和邻行的再生拼在一起，反解权重 -8.6；
        扫描行是自洽的（1203/505/42/33 → 权重 0.90），必须以扫描为准。
        """
        table = {"21": {"曲名": "A", "得点": "1203", "再生": "1014", "评论": "19"},
                 "22": {"得点": "0", "再生": "469", "评论": "32", "收藏": "30"}}
        scanned = {"21": {"得点": "1203", "再生": "505", "评论": "42", "收藏": "33"},
                   "22": {"得点": "9999", "再生": "1"}}
        filled = cr._merge_scanned_table(table, scanned)
        self.assertEqual("505", table["21"]["再生"], "扫描行整行覆盖 AI 的拼行")
        self.assertEqual("0.90", table["21"]["评论权重"], "评论权重按合并后数字反解")
        self.assertEqual("9999", table["22"]["得点"], "扫描到的名次同样以扫描为准")
        self.assertGreater(filled, 0)


class OffTableTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：番外 / MMD杯 / 新音源 TOPIC 都不在整页表里。"""

    TABLE = {
        "3": {"曲名": "花になる", "得点": "13500", "再生": "4773"},
        "7": {"曲名": "星間飛行", "得点": "2022", "再生": "1558"},
        "137": {"曲名": "Magnet", "得点": "216", "再生": "171"},
    }

    def test_off_table_covers_mmd_topic_and_extra(self):
        self.assertTrue(cr._off_table({"小节": "番外", "本周": "3"}))
        self.assertTrue(cr._off_table({"小节": "MMD杯", "本周": "3"}))
        self.assertTrue(cr._off_table({"角标": "TOPIC", "本周": "137"}))
        self.assertFalse(cr._off_table({"本周": "7"}))

    def test_mmd_row_never_takes_table_numbers(self):
        row = {"曲名": "UTA事件簿", "小节": "MMD杯", "本周": "3", "得点": "99243"}
        cr.merge_table([row], self.TABLE)
        self.assertEqual("99243", row["得点"])
        cr.fill_from_table([row], self.TABLE)
        self.assertEqual("99243", row["得点"])

    def test_mmd_row_takes_table_numbers_when_the_title_matches(self):
        """MMD杯 的卡帧可能被当成整页表帧读到（段内名次 1..5 与主榜同号）。

        标题一致就说明是同一首 —— 允许回填，否则 #67 的 5 条 MMD 数字全空。
        """
        table = {"3": {"曲名": "ちょっと一息つきませんか？", "得点": "34894"}}
        row = {"曲名": "ちょっと一息つきませんか？", "小节": "MMD杯", "本周": "3"}
        cr.fill_from_table([row], table)
        self.assertEqual("34894", row["得点"])

    def test_topic_row_never_takes_table_numbers(self):
        row = {"曲名": "Magnet", "角标": "TOPIC", "本周": "7", "得点": "2022"}
        cr.merge_table([row], self.TABLE)
        self.assertEqual("2022", row["得点"])
        self.assertNotIn("_表名次", row)
        cr.fill_from_table([row], self.TABLE)
        self.assertEqual("2022", row["得点"])


class TopicRankRepairTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：新音源的 `本周` 是累计编号，卡片上常读成个位数。"""

    TABLE = {
        "7": {"曲名": "デフォ子･重音テトで『星間飛行』", "得点": "2022", "再生": "1558",
              "评论": "160", "收藏": "16"},
        "137": {"曲名": "【ルカ・ミク】Magnet", "得点": "216", "再生": "171",
                "评论": "6", "收藏": "2"},
    }

    def test_topic_rank_is_taken_from_the_table_by_title(self):
        row = {"曲名": "Magnet", "角标": "TOPIC", "本周": "7",
               "得点": "2022", "再生": "171", "评论": "160", "收藏": "16"}
        fixed = cr.repair_topic_ranks([row], self.TABLE)
        self.assertEqual(1, fixed)
        self.assertEqual("137", row["本周"])
        self.assertEqual("216", row["得点"])
        self.assertEqual("6", row["评论"])

    def test_main_row_is_untouched(self):
        row = {"曲名": "星間飛行", "本周": "7", "得点": "2022"}
        self.assertEqual(0, cr.repair_topic_ranks([row], self.TABLE))
        self.assertEqual("7", row["本周"])
        self.assertEqual("2022", row["得点"])

    def test_implausible_rank_stays_when_no_table_title_matches(self):
        row = {"曲名": "誰も知らない歌", "角标": "TOPIC", "本周": "7"}
        self.assertEqual(0, cr.repair_topic_ranks([row], self.TABLE))
        self.assertEqual("7", row["本周"])

    def test_plausible_rank_is_left_alone(self):
        row = {"曲名": "Magnet", "角标": "TOPIC", "本周": "137"}
        self.assertEqual(0, cr.repair_topic_ranks([row], self.TABLE))


class OpEdLabelTest(unittest.TestCase):
    """OP / ED 卡片左上角印着 `OPENING NUMBER` / `ENDING NUMBER`（用户 2026-12-01 的 #62）。"""

    def test_opening_number_is_op(self):
        self.assertEqual("OP", cr.normalize_badge("OPENING NUMBER"))
        self.assertEqual("OP", cr.normalize_badge("OPENINGNUME"))

    def test_ending_number_is_ed(self):
        self.assertEqual("ED", cr.normalize_badge("ENDING NUMBER"))
        self.assertEqual("ED", cr.normalize_badge("ending num"))

    def test_unrelated_labels_are_ignored(self):
        self.assertEqual("", cr.normalize_badge("DATE"))


class BatchesTest(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual([[1, 2], [3]], cr.batches([1, 2, 3], 2))
        self.assertEqual([[1], [2]], cr.batches([1, 2], 0))
        self.assertEqual([], cr.batches([], 4))


class LabelTest(unittest.TestCase):
    """卡片上那行小字（`番外ランキング3位` / `ピックアップ曲` / `新音源`）→ 小节 / 角标 / 名次。"""

    def test_extra_rank_comes_from_the_label(self):
        self.assertEqual({"section": "番外", "rank": "3"},
                         cr.parse_label("番外ランキング3位"))
        self.assertEqual({"section": "番外", "rank": "1"}, cr.parse_label("UTAU番外榜1位"))

    def test_pickup_and_topic_come_from_words_not_colours(self):
        self.assertEqual({"badge": "PICKUP"}, cr.parse_label("ピックアップ曲"))
        self.assertEqual({"badge": "TOPIC"}, cr.parse_label("T O P I C"))
        self.assertEqual({}, cr.parse_label("#FF9999"))

    def test_non_chart_sections(self):
        self.assertEqual("新音源", cr.parse_label("新音源")["section"])
        # HISTORY / OP / ED 改用角标表示（用户 2026-11-17），不再是小节
        self.assertEqual({"badge": "HISTORY", "rank": "2"}, cr.parse_label("ヒストリー2位"))
        self.assertEqual({"badge": "OP"}, cr.parse_label("オープニング曲"))
        self.assertEqual({"badge": "ED"}, cr.parse_label("エンディング曲"))
        self.assertNotIn("section", cr.parse_label("ヒストリー2位"))

    def test_plain_rank_label(self):
        self.assertEqual({"rank": "7"}, cr.parse_label("7位"))
        self.assertEqual({}, cr.parse_label(""))
        self.assertEqual({}, cr.parse_label(None))

    def test_normalize_row_applies_the_label(self):
        row = cr.normalize_row({"标签": "番外ランキング3位", "本周": 3,
                                "曲名": "カルシウムガール", "得点": 2805})
        self.assertEqual("番外", row["小节"])
        self.assertEqual("3", row["本周"])

    def test_pickup_label_sets_the_badge(self):
        row = cr.normalize_row({"标签": "ピックアップ曲", "本周": 26, "曲名": "六花待ち"})
        self.assertEqual("PICKUP", row["角标"])
        self.assertEqual("", row.get("小节", ""))

    def test_new_source_rows_are_marked_and_dropped(self):
        row = cr.normalize_row({"标签": "新音源", "本周": 110, "曲名": "右肩の蝶"})
        self.assertEqual("新音源", row["小节"])
        self.assertEqual([], cr.drop_non_chart([row]))

    def test_extra_rows_no_longer_collide_with_main_ranks(self):
        """#53 的真事：番外 1～5 名被当成主榜 1～5 名，主榜第 1 名整首丢失。"""
        rows = cr.merge([{"本周": "1", "曲名": "汽車の窓が映す恋"},
                         {"本周": "1", "曲名": "UTAU三人娘でGO MY WAY!!", "小节": "番外"}])
        self.assertEqual(["汽車の窓が映す恋", "UTAU三人娘でGO MY WAY!!"],
                         [row["曲名"] for row in cr.sort_rows(rows)])


class BorrowRanksTest(unittest.TestCase):
    """用户 2026-11-19：PICKUP / TOPIC 曲的名次本来就在末尾那 89 行里，别先丢掉。"""

    def rows(self):
        return [{"本周": "1", "曲名": "主榜第一", "得点": "4660"},
                {"曲名": "TOPIC候选", "小节": "新音源"},                    # 缺名次
                {"本周": "85", "曲名": "TOPIC候选", "得点": "326", "再生": "219"},  # 整页表那行
                {"曲名": "PICKUP曲"},
                {"本周": "23", "曲名": "PICKUP曲", "得点": "1202", "角标": "PICKUP"}]

    def test_ranks_are_borrowed_before_dropping(self):
        rows = self.rows()
        borrowed = cr._borrow_ranks(rows, 20)
        self.assertEqual(2, borrowed)
        candidate = [row for row in rows if row.get("小节") == "新音源"][0]
        self.assertEqual("85", candidate["本周"])
        self.assertEqual("326", candidate["得点"])
        self.assertEqual("TOPIC", candidate["角标"])       # 20 名之外 + 没角标 → TOPIC
        pickup = [row for row in rows if row["曲名"] == "PICKUP曲"][0]
        self.assertEqual("23", pickup["本周"])
        self.assertEqual("PICKUP", pickup["角标"])          # 已有角标就不动

    def test_rows_that_already_have_a_rank_are_untouched(self):
        rows = [{"本周": "1", "曲名": "A"}, {"本周": "2", "曲名": "A", "得点": "9"}]
        self.assertEqual(0, cr._borrow_ranks(rows, 20))
        self.assertEqual("1", rows[0]["本周"])

    def test_history_and_extra_rows_are_never_lent_to(self):
        """用户 2026-11-19 的 #61：HISTORY 第 5 名（炉心融解）被借成了主榜 218 位。"""
        rows = [{"本周": "218", "曲名": "炉心融解", "得点": "68"},
                {"曲名": "炉心融解", "角标": "HISTORY"},
                {"本周": "4", "曲名": "ひらひら", "得点": "2728", "小节": "番外"},
                {"曲名": "ひらひら", "小节": "番外"}]
        self.assertEqual(0, cr._borrow_ranks(rows, 20))
        self.assertEqual("", rows[1].get("本周") or "")
        self.assertEqual("", rows[3].get("本周") or "")

    def test_playlist_sections_are_respected(self):
        """给了播放列表时，属于 HISTORY / 番外 的曲名也不借。"""
        items = [{"video_id": "sm1", "title": "炉心融解", "section": "history", "badge": "HISTORY",
                  "rank": None, "raw_title": "炉心融解", "vocalist": "", "candidate": ""}]
        rows = [{"本周": "218", "曲名": "炉心融解", "得点": "68"},
                {"曲名": "炉心融解", "角标": "HISTORY"}]
        self.assertEqual(0, cr._borrow_ranks(rows, 20, items))

    def test_a_fragment_in_the_tail_table_still_matches(self):
        """整页表把曲名读成片段（`カンタレラ`），包含匹配也要能借回名次。"""
        rows = [{"曲名": "[UTAU]ゆき てくりね - カンタレラ", "角标": "TOPIC"},
                {"本周": "242", "曲名": "カンタレラ", "得点": "242", "再生": "54"}]
        borrowed = cr._borrow_ranks(rows, 20)
        self.assertEqual(1, borrowed)
        self.assertEqual("242", rows[0]["本周"])
        self.assertEqual("242", rows[0]["得点"])


class DedupeRowsTest(unittest.TestCase):
    """用户 2026-11-19：#61 里同一首曲子出现 2～3 次。"""

    def test_duplicates_are_folded_into_the_richest_row(self):
        rows = [{"本周": "9", "曲名": "モーションブラーテスト", "id": "sm9302024"},
                {"本周": "9", "曲名": "モーションブラーテスト", "id": "sm9302024",
                 "得点": "1163", "再生": "624"},
                {"本周": "9", "曲名": "モーションブラーテスト", "id": "sm9302024",
                 "评论": "42"},
                {"本周": "1", "曲名": "别的一首"}]
        merged, folded = cr.dedupe_rows(rows)
        self.assertEqual(2, folded)
        self.assertEqual(2, len(merged))
        first = merged[0]
        self.assertEqual("1163", first["得点"])
        self.assertEqual("42", first["评论"])                # 其他行的非空字段补进来

    def test_same_title_in_both_sections_stays(self):
        rows = [{"本周": "1", "曲名": "同名曲"},
                {"本周": "1", "曲名": "同名曲", "小节": "番外"}]
        merged, folded = cr.dedupe_rows(rows)
        self.assertEqual(0, folded)
        self.assertEqual(2, len(merged))


class OcrItemMatchTest(unittest.TestCase):
    """段信息以播放列表为准：小字读不到也能把番外卡配到番外去（用户 2026-11-19）。"""

    def playlist(self):
        return [{"video_id": "sm1", "raw_title": "主榜第一", "title": "主榜第一",
                 "vocalist": "", "section": "", "rank": 1, "badge": "", "candidate": ""},
                {"video_id": "sm2", "raw_title": "番外第二", "title": "番外第二",
                 "vocalist": "", "section": "番外", "rank": 2, "badge": "", "candidate": ""}]

    def test_title_match_wins_over_the_main_chart(self):
        items = self.playlist()
        by_rank = cr._items_by_rank(items)
        item = cr._ocr_item_for({"本周": "2"}, {"本周": "2"},
                                ["番外第二", "2", "TOTAL", "7156"], items, by_rank, [])
        self.assertEqual("sm2", item["video_id"])

    def test_label_says_extra_and_never_falls_back_to_main(self):
        items = self.playlist()
        by_rank = cr._items_by_rank(items)
        item = cr._ocr_item_for({"本周": "2"}, {"本周": "2"},
                                ["番外ランキング2位", "2"], items, by_rank, [])
        self.assertEqual("sm2", item["video_id"])

    def test_bare_number_still_matches_the_main_chart(self):
        items = self.playlist()
        by_rank = cr._items_by_rank(items)
        item = cr._ocr_item_for({"本周": "1"}, {"本周": "1"}, ["1", "TOTAL", "10"],
                                items, by_rank, [])
        self.assertEqual("sm1", item["video_id"])


class TrimMainTest(unittest.TestCase):
    """用户 2026-11-16 的口径：主榜只收录前 20 名，20 名之后除非是 PICKUP / TOPIC 否则不收。"""

    def rows(self):
        rows = [{"本周": str(index), "曲名": f"曲{index}"} for index in range(1, 41)]
        rows.append({"本周": "26", "曲名": "六花待ち", "角标": "PICKUP"})
        rows.append({"本周": "88", "曲名": "TOPIC曲", "角标": "TOPIC"})
        rows.append({"本周": "3", "曲名": "番外第三", "小节": "番外"})
        return rows

    def test_drops_tail_but_keeps_pickup_topic_and_extra(self):
        kept, dropped = cr.trim_main(self.rows(), 20)
        titles = [row["曲名"] for row in kept]
        self.assertEqual(20, dropped)                   # 21～40 共 20 首被丢掉
        self.assertIn("曲20", titles)
        self.assertNotIn("曲21", titles)
        self.assertIn("六花待ち", titles)
        self.assertIn("TOPIC曲", titles)
        self.assertIn("番外第三", titles)

    def test_zero_limit_keeps_everything(self):
        rows = self.rows()
        self.assertEqual((rows, 0), cr.trim_main(rows, 0))

    def test_missing_ranks_only_checks_the_limit(self):
        rows = [{"本周": str(index), "曲名": "x"} for index in range(6, 31)]
        self.assertEqual({"": [1, 2, 3, 4, 5]}, cr.missing_ranks(rows, limit=20))
        self.assertEqual({"": [1, 2, 3, 4, 5]}, cr.expected_gaps(rows, limit=20))

    def test_history_and_new_source_never_count_as_gaps(self):
        rows = [{"本周": "1", "曲名": "a"}, {"本周": "1", "曲名": "h", "小节": "history"},
                {"本周": "110", "曲名": "n", "小节": "新音源"}]
        self.assertEqual({}, cr.missing_ranks(rows, limit=20))


class RecognizeTest(unittest.TestCase):
    def frames(self, count=3):
        return [(index / count, b"jpeg" + bytes([index])) for index in range(count)]

    def test_collects_and_merges_batches(self):
        replies = ['{"rows": [{"本周": 1, "曲名": "Lilium", "得点": 12759, "再生": 5358,'
                   ' "评论": 146, "收藏": 363}]}',
                   '{"rows": [{"本周": 2, "曲名": "白花"}]}']
        calls = []

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            calls.append((prompt, len(images)))
            if len(calls) > len(replies):
                return '{"rows": []}', ""          # 第 2 行缺数字 → 会再补读一次，这里给空
            return replies[len(calls) - 1], ""

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               side_effect=lambda data: ("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(4), SPEC, 52, batch=2, progress=None)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(["1", "2"], [row["本周"] for row in rows])
        self.assertEqual("Lilium", rows[0]["曲名"])

    def test_missing_api_key_raises(self):
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": ""}):
            with self.assertRaises(RuntimeError):
                cr.recognize(self.frames(1), SPEC, 52)

    def test_failed_batch_is_skipped(self):
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=("", "接口挂了")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            self.assertEqual([], cr.recognize(self.frames(2), SPEC, 52, batch=1))

    def test_no_frames_is_empty(self):
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}):
            self.assertEqual([], cr.recognize([], SPEC, 52))


    def test_prompt_names_the_issue_and_the_extra_hint(self):
        prompt = cr.build_prompt(SPEC, 52, 4, 0.25, 0.5, extra="只认前 20 名")
        self.assertIn("周刊UTAU排行榜 #52", prompt)
        self.assertIn("第25%–50%", prompt.replace("-", "–"))
        self.assertIn("只认前 20 名", prompt)

    def test_progress_is_reported(self):
        seen = []
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=(json.dumps({"rows": []}), "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            cr.recognize(self.frames(2), SPEC, 52, batch=1,
                         progress=lambda done, total: seen.append((done, total)))
        self.assertEqual([(0, 2), (1, 2), (2, 2)], seen)

    def test_empty_batch_is_retried_with_the_lenient_prompt(self):
        """实测 69 批里 11 批读到 0 行（番外 / PICKUP 卡片被「片头片尾不抄」误伤）。"""
        prompts = []

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            prompts.append(prompt)
            if len(prompts) == 1:
                return '{"rows": []}', ""
            return '{"rows": [{"本周": 2, "曲名": "カルシウムガール", "标签": "番外ランキング2位"}]}', ""

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(1), SPEC, 52, batch=1)
        self.assertGreaterEqual(len(prompts), 2)
        self.assertIn("一行都没抄出来", prompts[1])
        self.assertEqual("番外", rows[0]["小节"])
        self.assertEqual("2", rows[0]["本周"])

    def test_tail_rows_are_trimmed_and_pickup_kept(self):
        reply = json.dumps({"rows": [
            {"本周": 1, "曲名": "主榜第一"},
            {"本周": 25, "曲名": "点名曲", "标签": "ピックアップ曲"},
            {"本周": 30, "曲名": "列表里的第30名"},
        ]})

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            return reply, ""

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(1), SPEC, 52, batch=1, main_limit=20)
        self.assertEqual(["主榜第一", "点名曲"], [row["曲名"] for row in rows])

    def test_badge_second_pass_fills_the_colour_rows(self):
        """角标在抄表时没读到 → 对整批再问一次「哪些行是粉/绿底」。"""
        replies = ['{"rows": [{"本周": 26, "曲名": "六花待ち"}]}',
                   '{"badges": {"26": "PICKUP"}}']
        asked = []

        def ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            asked.append(prompt)
            if len(asked) > len(replies):
                return '{"rows": []}', ""          # 缺数字时还会补读，这里给空
            return replies[min(len(asked) - 1, len(replies) - 1)], ""

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(1), SPEC, 52, batch=1, main_limit=20)
        self.assertGreaterEqual(len(asked), 2)
        self.assertIn("底色", asked[1])
        self.assertEqual([("26", "PICKUP")],
                         [(row["本周"], row["角标"]) for row in rows if row.get("角标")])

    def test_top_level_section_covers_the_whole_batch(self):
        reply = json.dumps({"section": "新音源",
                            "rows": [{"本周": 110, "曲名": "新音源曲"}]})
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=(reply, "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(1), SPEC, 52, batch=1)
        # 没有官方播放列表时「新音源」段不再整批丢掉，而是按 TOPIC 收下（用户 2026-11-19：
        # 第 61 期播放列表 502，20 首新音源全没了，条目里一首 TOPIC 都没有）
        self.assertEqual([("110", "TOPIC")], [(row["本周"], row["角标"]) for row in rows])

    def test_new_sources_are_dropped_when_the_playlist_is_known(self):
        reply = json.dumps({"section": "新音源",
                            "rows": [{"本周": 110, "曲名": "新音源曲"}]})
        playlist = [{"video_id": "sm1", "raw_title": "一首目", "title": "一首目", "vocalist": "",
                     "section": "", "rank": 1, "badge": "", "candidate": ""}]
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=(reply, "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(1), SPEC, 52, batch=1, playlist=playlist)
        self.assertEqual(["一首目"], [row["曲名"] for row in rows])


class TopicWindowTest(unittest.TestCase):
    """段序 `主榜 10→4 ➡ 情报段 ➡ TOPIC段 ➡ 主榜 3→1`：中间的卡片就是 TOPIC。"""

    def row(self, rank=None, title="x", frame=None, section=""):
        row = {"曲名": title}
        if rank is not None:
            row["本周"] = str(rank)
        if section:
            row["小节"] = section
        if frame is not None:
            row[cr.FRAME_KEY] = "%.3f" % frame
        return row

    def test_rows_between_rank4_and_rank3_become_topic(self):
        rows = [self.row(10, "十位", 10), self.row(4, "四位", 20),
                self.row(None, "今もあなたのために", 30),
                self.row(None, "口論", 32),
                self.row(3, "三位", 40), self.row(1, "一位", 50)]
        tagged, count = cr._apply_topic_window(rows)
        self.assertEqual(2, count)
        self.assertEqual(["", "", "TOPIC", "TOPIC", "", ""], [row.get("角标", "") for row in tagged])

    def test_extra_section_rows_are_not_topic(self):
        rows = [self.row(4, "四位", 20), self.row(None, "番外曲", 30, section="番外"),
                self.row(3, "三位", 40)]
        _tagged, count = cr._apply_topic_window(rows)
        self.assertEqual(0, count)

    def test_empty_window_changes_nothing(self):
        rows = [self.row(1, "一位", 10), self.row(None, "某曲", 20)]
        _tagged, count = cr._apply_topic_window(rows)
        self.assertEqual(0, count)

    def test_new_source_rows_inside_the_window_become_topic(self):
        # 模型把 TOPIC 段的卡片标成「新音源」时，靠画面位置改回 TOPIC 并留在主榜
        rows = [self.row(4, "四位", 20),
                self.row(None, "今もあなたのために", 30, section="新音源"),
                self.row(3, "三位", 40)]
        tagged, count = cr._apply_topic_window(rows)
        self.assertEqual(1, count)
        self.assertEqual("TOPIC", tagged[1]["角标"])
        self.assertEqual("", tagged[1].get("小节", ""))
        self.assertEqual(3, len(cr.drop_non_chart(tagged)), "改回主榜后不会被丢弃")

    def test_existing_badge_is_kept(self):
        rows = [self.row(4, "四位", 20), {"曲名": "已是角标", "角标": "PICKUP",
                                          cr.FRAME_KEY: "30.000"}, self.row(3, "三位", 40)]
        tagged, count = cr._apply_topic_window(rows)
        self.assertEqual(0, count)
        self.assertEqual("PICKUP", tagged[1]["角标"])

    def test_frame_marker_is_removed_from_the_result(self):
        reply = json.dumps({"rows": [{"本周": 1, "曲名": "Lilium"}]})
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=(reply, "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize([(0.5, b"jpeg")], SPEC, 52, batch=1)
        self.assertEqual([], [key for key in rows[0] if key == cr.FRAME_KEY])


class PlaylistRecognizeTest(unittest.TestCase):
    """有官方播放列表时：行/名次以它为准，画面只贡献数字。"""

    def test_playlist_decides_the_ranks(self):
        reply = json.dumps({"rows": [{"本周": 1, "曲名": "UTAU三人娘でGO MY WAY!! 改",
                                      "得点": 9000}]})
        playlist = [{"video_id": "sm8736774", "raw_title": "UTAU三人娘でGO MY WAY!! 改",
                     "title": "UTAU三人娘でGO MY WAY!! 改", "vocalist": "",
                     "section": "番外", "rank": 1, "badge": "", "candidate": ""}]
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", return_value=(reply, "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize([(0.5, b"jpeg")], SPEC, 52, batch=1, playlist=playlist)
        self.assertEqual(1, len(rows))
        self.assertEqual("番外", rows[0]["小节"])
        self.assertEqual("1", rows[0]["本周"])
        self.assertEqual("9000", rows[0]["得点"])


class BackfillTest(unittest.TestCase):
    """第一次就一行没读到的帧再问一遍（用户 2026-11-17：主榜 1～5 名与 TOPIC 段整段丢在空批次里）。"""

    ITEMS = [{"video_id": "sm8753968", "raw_title": "汽車の窓が映す恋",
              "title": "汽車の窓が映す恋", "vocalist": "", "section": "", "rank": 1,
              "badge": "", "candidate": ""},
             {"video_id": "sm8785342", "raw_title": "きるきるにしてあげる",
              "title": "きるきるにしてあげる", "vocalist": "", "section": "", "rank": None,
              "badge": "", "candidate": "TOPIC"}]

    def fake_replies(self, replies):
        calls = []

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            calls.append(prompt)
            if len(calls) <= len(replies):
                return replies[len(calls) - 1], ""
            return '{"rows": []}', ""

        return calls, fake_ask

    def test_missing_numbers_and_topic_cards_are_read_back(self):
        replies = ['{"rows": []}',                       # 第一次
                   '{"rows": []}',                       # 重试
                   '{"rows": [{"曲名": "汽車の窓が映す恋", "得点": 1200, "再生": 800, "上周": null}]}',
                   '{"rows": [{"曲名": "きるきるにしてあげる", "本周": 18, "角标": "TOPIC",'
                   ' "得点": 900, "再生": 400}]}']
        calls, fake_ask = self.fake_replies(replies)
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize([(0.1, b"jpeg"), (0.5, b"jpeg2")], SPEC, 53, batch=1,
                                playlist=self.ITEMS)
        by_title = {row["曲名"]: row for row in rows}
        self.assertEqual("1200", by_title["汽車の窓が映す恋"]["得点"])
        self.assertEqual("1", by_title["汽車の窓が映す恋"]["本周"], "名次仍以播放列表为准")
        self.assertEqual("TOPIC", by_title["きるきるにしてあげる"]["角标"])
        self.assertEqual("18", by_title["きるきるにしてあげる"]["本周"])
        self.assertEqual("sm8785342", by_title["きるきるにしてあげる"]["id"])
        self.assertTrue(any("T O P I C" in prompt for prompt in calls[2:]),
                        "补读的提示词要专门问 TOPIC / PICKUP 卡片")

    def test_colliding_ranks_are_flagged_not_overwritten(self):
        # 同一类别里撞号才告警（主榜 vs 主榜）
        rows = [{"曲名": "0と1が確定する私の可能性", "本周": "18", "id": "sm1"},
                {"曲名": "ぐりぐりにしてあげる", "本周": "18", "id": "sm2"}]
        cr._warn_rank_collisions(rows)
        self.assertIn("撞号", rows[0]["备注"])
        self.assertIn("撞号", rows[1]["备注"])

    def test_topic_and_main_rank_collision_is_normal(self):
        """用户 2026-12-03（#65）：TOPIC / PICKUP 本来就从低名次里挑，与主榜同号不告警。"""
        rows = [{"曲名": "かさなる花びら", "本周": "51", "角标": "PICKUP", "id": "sm1"},
                {"曲名": "UTAU男性音声ライブラリ作ってみた", "本周": "51",
                 "角标": "TOPIC", "id": "sm2"}]
        cr._warn_rank_collisions(rows)
        self.assertNotIn("备注", rows[0])
        self.assertNotIn("备注", rows[1])

    def test_nothing_missing_means_no_extra_requests(self):
        reply = json.dumps({"rows": [{"本周": 1, "曲名": "汽車の窓が映す恋", "得点": 100,
                                      "再生": 50}]})
        calls, fake_ask = self.fake_replies([reply])
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            cr.recognize([(0.1, b"jpeg")], SPEC, 53, batch=1, playlist=self.ITEMS[:1])
        self.assertEqual(1, len(calls), "没有缺数字的行就不该再问一遍")


class ResampleTest(unittest.TestCase):
    """时间轴空档重采（用户 2026-11-17：主榜 1～5 名、TOPIC 卡片停在没采到的时间点）。

    卡片按名次顺序播，所以「没读到卡片 = 时间轴空档」；空档按 `RESAMPLE_STEP`（0.5 秒）
    重采一遍就有。
    """

    ITEMS = [{"video_id": "sm8753968", "raw_title": "汽車の窓が映す恋",
              "title": "汽車の窓が映す恋", "vocalist": "", "section": "", "rank": 1,
              "badge": "", "candidate": ""},
             {"video_id": "sm8750934", "raw_title": "3拍子5拍子7拍子",
              "title": "3拍子5拍子7拍子", "vocalist": "", "section": "", "rank": 2,
              "badge": "", "candidate": ""}]

    def test_gap_window_is_recomputed_and_rows_come_back(self):
        calls = []

        def fake_refetch(start, end):
            calls.append((start, end))
            return [(start + 0.001, b"jpeg-gap")]

        replies = ['{"rows": []}',                      # 正常那一批：什么也没读到
                   '{"rows": []}',                      # 空批次的宽松重试：还是没读到
                   json.dumps({"rows": [{"本周": 2, "曲名": "3拍子5拍子7拍子",
                                         "得点": 800, "再生": 400}]})]
        answers = iter(replies)

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr, "_ocr_rows", return_value=([], set())), \
             mock.patch.object(cr.ai_css, "ask",
                               side_effect=lambda *a, **k: (next(answers, '{"rows": []}'), "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize([(0.10, b"jpeg")], SPEC, 53, batch=1, playlist=self.ITEMS,
                                duration=1000.0, refetch=fake_refetch)
        self.assertTrue(calls, "没读到名次时应该重采空档")
        by_title = {row["曲名"]: row for row in rows}
        self.assertEqual("800", by_title["3拍子5拍子7拍子"]["得点"], "重采回来的数字要并进表格")
        self.assertEqual("2", by_title["3拍子5拍子7拍子"]["本周"])

    def test_no_refetch_means_no_resampling(self):
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr, "_ocr_rows", return_value=([], set())), \
             mock.patch.object(cr.ai_css, "ask", return_value=('{"rows": []}', "")), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize([(0.10, b"jpeg")], SPEC, 53, batch=1, playlist=self.ITEMS,
                                duration=1000.0)
        self.assertEqual(2, len(rows), "没有 refetch 就只按播放列表补行（两首各一行）")

    def test_gap_windows_skip_covered_frames(self):
        positions = [0.10, 0.20, 0.30]
        covered = {cr._position_key(0.30)}
        windows = cr._gap_windows(positions, covered, 300.0)
        self.assertEqual(1, len(windows), "中间那段连着的空档应该合成一个窗口")
        self.assertLess(windows[0][0], 0.10)
        self.assertGreater(windows[0][1], 0.20)

    def test_long_gaps_are_split(self):
        # 0.1 的窗口在 1000 秒的片子里是 100 秒，超过单窗口上限 → 拆成两个
        windows = cr._gap_windows([0.10, 0.20], set(), 1000.0)
        self.assertEqual(2, len(windows))

    def test_short_gaps_are_ignored(self):
        # 只有一帧没读到、窗口又短于 GAP_SECONDS → 不值得再重采
        self.assertEqual([], cr._gap_windows([0.10], set(), 10.0))

    def test_long_span_is_capped_by_the_total_budget(self):
        """用户 2026-11-18：`102～1202秒` 那种巨型窗口白烧了 10 分钟，总秒数要有上限。"""
        positions = [index / 2000.0 for index in range(0, 2000, 2)]
        windows = cr._gap_windows(positions, set(), 2000.0)
        covered = sum((end - start) * 2000.0 for start, end in windows)
        self.assertLessEqual(covered, cr.RESAMPLE_TOTAL_SECONDS + cr.GAP_MAX_SECONDS)
        self.assertLessEqual(len(windows), cr.RESAMPLE_BUDGET)


class SkeletonRowsTest(unittest.TestCase):
    """识别整段失败时的兜底：只按播放列表摆行（用户 2026-11-18 的 #61）。"""

    ITEMS = [
        {"video_id": "sm1", "title": "オープニング曲", "raw_title": "オープニング曲",
         "section": "", "rank": "OP", "badge": "OP", "candidate": ""},
        {"video_id": "sm2", "title": "一首目", "raw_title": "一首目", "section": "",
         "rank": 1, "badge": "", "candidate": ""},
        {"video_id": "sm3", "title": "エンディング曲", "raw_title": "エンディング曲",
         "section": "", "rank": "ED", "badge": "ED", "candidate": ""},
        {"video_id": "sm4", "title": "番外的一首", "raw_title": "番外的一首",
         "section": "番外", "rank": 1, "badge": "", "candidate": ""},
    ]

    def test_rows_follow_the_playlist_without_numbers(self):
        rows = cr.skeleton_rows(self.ITEMS, 20)
        self.assertEqual(["OP", "1", "ED", "1"], [row.get("本周") for row in rows])
        self.assertEqual(["sm1", "sm2", "sm3", "sm4"], [row.get("id") for row in rows])
        self.assertEqual("番外", rows[-1].get("小节"))
        for row in rows:
            self.assertNotIn("得点", row, "没有画面就没有数字")

    def test_no_items_is_empty(self):
        self.assertEqual([], cr.skeleton_rows([], 20))


class OcrSkipTest(unittest.TestCase):
    """本地 OCR 读全的批次不再调 AI（用户 2026-11-17 的建议）。"""

    def test_fully_read_batch_skips_the_model(self):
        frames = [(0.1, b"jpeg1"), (0.2, b"jpeg2")]
        ocr_rows = [{"本周": "1", "曲名": "汽車の窓が映す恋", "得点": "100", "再生": "50",
                     cr.FRAME_KEY: "0.100"},
                    {"本周": "2", "曲名": "3拍子5拍子7拍子", "得点": "90", "再生": "40",
                     cr.FRAME_KEY: "0.200"}]
        covered = {cr._position_key(0.1), cr._position_key(0.2)}
        asked = []
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr, "_ocr_rows", return_value=(ocr_rows, covered)), \
             mock.patch.object(cr.ai_css, "ask",
                               side_effect=lambda *a, **k: asked.append(1) or ('{"rows": []}', "")):
            rows = cr.recognize(frames, SPEC, 53, batch=2)
        self.assertEqual([], asked, "OCR 已经读全了就不该再问模型")
        self.assertEqual({"1", "2"}, {row["本周"] for row in rows})

    def test_only_a_budget_of_frames_is_read(self):
        """一张卡片 ~2 秒，600 帧全读要 20 分钟 —— 必须限量（用户 2026-11-18 实测）。

        只挑 `budget` 帧、而且**均匀铺满时间轴**：头尾都要覆盖到，别只读前 120 帧。
        """
        frames = [(index / 600.0, b"\xff\xd8jpeg") for index in range(600)]
        seen = []

        def fake_read(data):
            seen.append(data)
            return {}, []

        with mock.patch.object(cr.chart_ocr, "available", return_value=True), \
             mock.patch.object(cr.chart_ocr, "read_card_lines", side_effect=fake_read):
            rows, covered = cr._ocr_rows(frames, [], budget=10, deadline=30.0, workers=2)
        self.assertEqual([], rows)
        self.assertEqual(10, len(seen))
        self.assertEqual(600, len(frames), "原始帧列表不能被改动")

    def test_spread_frames_covers_the_whole_timeline(self):
        frames = [(index / 100.0, b"x") for index in range(100)]
        picked = cr._spread_frames(frames, 5)
        self.assertEqual(5, len(picked))
        self.assertEqual(0.0, picked[0][0])
        self.assertGreaterEqual(picked[-1][0], 0.95, "最后一帧要落在片尾附近")

    def test_spread_keeps_everything_when_under_budget(self):
        frames = [(0.1, b"a"), (0.2, b"b")]
        self.assertEqual(frames, cr._spread_frames(frames, 10))

    def test_a_read_batch_covers_all_of_its_frames(self):
        """用户 2026-11-18：只记「每批第一帧」害得 3/4 的帧被当成没读到 → 巨型空档。

        一批读到行，这一批的**每一帧**都算看过，不该再触发重采。
        """
        frames = [(index / 10.0, b"jpeg") for index in range(10)]
        asked = []

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            asked.append(1)
            match = re.search(r"取自全片第(\d+)%", prompt)
            rank = int(match.group(1)) if match else 1
            return json.dumps({"rows": [{"本周": rank, "曲名": f"曲{rank}"}]}), ""

        refetched = []

        def refetch(start, end):
            refetched.append((start, end))
            return []

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")), \
             mock.patch.object(cr, "_ocr_rows", return_value=([], set())):
            cr.recognize(frames, SPEC, 52, batch=2, parallel=1, duration=100.0,
                         refetch=refetch)
        self.assertEqual([], refetched, "整批都读到行，就没有空档可重采")

    def test_ocr_logs_what_it_did(self):
        """用户 2026-11-18：主 pass 里 OCR 2 秒返回 0 行却没留下任何线索。"""
        frames = [(0.1, b"\xff\xd8jpeg"), (0.2, b"\xff\xd8jpeg")]

        def fake_read(data):
            raise RuntimeError("模型没进包")

        with mock.patch.object(cr.chart_ocr, "available", return_value=True), \
             mock.patch.object(cr.chart_ocr, "read_card_lines", side_effect=fake_read):
            with self.assertLogs(level="WARNING") as logs:
                cr._ocr_rows(frames, [], budget=4, deadline=10.0, workers=1)
        joined = "\n".join(logs.output)
        self.assertIn("本地OCR", joined)
        self.assertIn("模型没进包", joined)

    def test_ocr_says_why_it_did_nothing(self):
        """引擎不可用 / 没有图片时以前是静默返回，日志里看不出「为什么是 0 张」。"""
        frames = [(0.1, b"\xff\xd8jpeg")]
        with mock.patch.object(cr.chart_ocr, "available", return_value=False), \
             mock.patch.object(cr.chart_ocr, "engine", return_value=""):
            with self.assertLogs(level="WARNING") as logs:
                rows, covered = cr._ocr_rows(frames, [], budget=4, deadline=10.0, workers=1)
        self.assertEqual(([], set()), (rows, covered))
        self.assertIn("本地OCR不可用", "\n".join(logs.output))
        with self.assertLogs(level="WARNING") as logs:
            cr._ocr_rows([(0.1, b"not-an-image")], [], budget=4, deadline=10.0, workers=1)
        self.assertIn("没有可读的图片", "\n".join(logs.output))


class ParallelBatchesTest(unittest.TestCase):
    """`ai_parallel > 1` 时结果必须与串行完全一致（用户 2026-11-18 的提速要求）。

    每批都是互不依赖的请求，串行跑 157 批就是 7 分钟；并行只改「什么时候问」，
    不许改「问出什么」——所以这里直接比较串行与并行的行内容。
    """

    def frames(self, count=6):
        return [(index / count, b"jpeg" + bytes([index])) for index in range(count)]

    def run_with(self, parallel: int):
        """按「这一批第一帧的位置」还原成名次，回一句固定内容（与线程调度顺序无关）。"""
        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            match = re.search(r"取自全片第(\d+)%", prompt)
            rank = int(match.group(1)) * 6 // 100 + 1 if match else 1
            return json.dumps({"rows": [{"本周": rank, "曲名": f"曲{rank}"}]}), ""

        progress = []
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(6), SPEC, 52, batch=1, parallel=parallel,
                                progress=lambda done, total: progress.append((done, total)))
        return rows, progress

    def test_parallel_matches_serial(self):
        serial, _serial_progress = self.run_with(1)
        parallel, _parallel_progress = self.run_with(4)
        self.assertEqual([row["本周"] for row in serial],
                         [row["本周"] for row in parallel])
        self.assertEqual([row["曲名"] for row in serial], [row["曲名"] for row in parallel])

    def test_progress_finishes_at_the_total(self):
        _rows, progress = self.run_with(4)
        self.assertEqual((6, 6), progress[-1])
        done = [entry[0] for entry in progress]
        self.assertEqual(sorted(done), done, "进度不能往回跳")

    def test_badge_pass_gives_up_after_fruitless_tries(self):
        """#61 实测：29 批补问底色、确认 0 行 —— 连白 5 次就该停（用户 2026-11-18）。"""
        asked = {"badge": 0}

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            if "底色" in prompt:
                asked["badge"] += 1
                return '{"badges": {}}', ""
            match = re.search(r"取自全片第(\d+)%", prompt)
            rank = int(match.group(1)) * 6 // 100 + 30 if match else 30
            return json.dumps({"rows": [{"本周": rank, "曲名": f"曲{rank}"}]}), ""

        frames = [(index / 20.0, b"jpeg") for index in range(20)]
        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")), \
             mock.patch.object(cr, "_ocr_rows", return_value=([], set())):
            cr.recognize(frames, SPEC, 52, batch=1, parallel=1, main_limit=20)
        self.assertEqual(cr.BADGE_GIVE_UP_AFTER, asked["badge"])

    def test_one_failed_batch_does_not_stop_the_others(self):
        """按帧位置决定回什么（并行下调用顺序不定，不能再靠计数器）。"""

        def fake_ask(cfg, prompt, images=(), system=None, max_tokens=0, temperature=0.0):
            match = re.search(r"取自全片第(\d+)%", prompt)
            index = int(match.group(1)) if match else 0
            if index == 33:                       # 中间那一批固定失败（含它的重试）
                return "", "接口挂了"
            return json.dumps({"rows": [{"本周": index, "曲名": f"曲{index}"}]}), ""

        with mock.patch.object(cr.ai_css, "settings", return_value={"api_key": "k"}), \
             mock.patch.object(cr.ai_css, "ask", side_effect=fake_ask), \
             mock.patch.object(cr.ai_css, "encode_image_bytes",
                               return_value=("image/jpeg", "b64")):
            rows = cr.recognize(self.frames(3), SPEC, 52, batch=1, parallel=3)
        self.assertEqual(["曲0", "曲66"], sorted(row["曲名"] for row in rows))


class TableSanitizeTest(unittest.TestCase):
    """整页排名表的自检与按名次回填（用户 2026-12-02 的 #63）。"""

    RULE = "2008"

    def table(self):
        return {
            "1": {"曲名": "a day in the loop.", "得点": "56262", "再生": "18123",
                  "评论": "770", "收藏": "1870", "评论权重": "0.96"},
            "2": {"曲名": "向こう", "得点": "10426", "再生": "2586", "评论": "127",
                  "收藏": "386", "评论权重": "0.95"},
            "82": {"曲名": "LOKE", "得点": "320", "再生": "209", "评论": "37",
                   "收藏": "4", "评论权重": "0.85"},
            "65": {"曲名": "LOKE", "得点": "320", "再生": "209", "评论": "37",
                   "收藏": "4", "评论权重": "0.85"},
            "72": {"曲名": "言の葉の森で", "得点": "9999", "再生": "120", "评论": "4",
                   "收藏": "12", "评论权重": "0.97"},
        }

    def test_shared_numbers_are_dropped_from_every_rank(self):
        # 两个名次共用一组数字时，不猜谁是原主（以前留「名次最小」的那行，
        # 结果 65 写成了 82 的数据）
        clean = cr.sanitize_table(self.table(), self.RULE)
        self.assertNotIn("82", clean)
        self.assertNotIn("65", clean)

    def test_broken_equation_is_dropped(self):
        clean = cr.sanitize_table(self.table(), self.RULE)
        self.assertNotIn("72", clean)
        self.assertIn("1", clean)

    def test_extra_rows_are_never_filled_from_the_main_table(self):
        # 番外榜名次也是 1、2、3…，与主榜撞号
        rows = [{"本周": "1", "曲名": "かがみうさぎを作ってみた", "小节": "番外"},
                {"本周": "1", "曲名": "a day in the loop."}]
        cr.fill_from_table(rows, self.table(), self.RULE)
        self.assertNotIn("得点", rows[0], "番外第1名不能拿主榜第1名的数字")
        self.assertEqual("56262", rows[1]["得点"])

    def test_op_and_history_get_no_numbers(self):
        rows = [{"本周": "OP", "角标": "OP", "曲名": "夏華"},
                {"本周": "3", "角标": "HISTORY", "曲名": "ぽっぴっぽー"}]
        cr.fill_from_table(rows, self.table(), self.RULE)
        self.assertNotIn("得点", rows[0])
        self.assertNotIn("得点", rows[1])

    def test_missing_rank_is_recovered_from_the_table_title(self):
        rows = [{"曲名": "LOKE", "角标": "PICKUP"}]
        self.assertEqual(1, cr._recover_ranks(rows, {"82": {"曲名": "LOKE "}}))
        self.assertEqual("82", rows[0]["本周"])

    def test_wrong_rank_is_corrected_by_title(self):
        rows = [{"本周": "22", "曲名": "右肩の蝶"}]
        table = {"126": {"曲名": "右肩の蝶"}, "22": {"曲名": "ぜんぜん別の曲"}}
        self.assertEqual(1, cr.fix_ranks_by_title(rows, table))
        self.assertEqual("126", rows[0]["本周"])
        self.assertIn("改为126", rows[0]["备注"])

    def test_a_close_rank_is_left_alone(self):
        # 两个名次的曲名都像 → 差得不够远就别动（避免同曲多投互换）
        rows = [{"本周": "22", "曲名": "右肩の蝶"}]
        table = {"22": {"曲名": "右肩の蝶 改"}, "126": {"曲名": "右肩の蝶"}}
        self.assertEqual(0, cr.fix_ranks_by_title(rows, table))
        self.assertEqual("22", rows[0]["本周"])

    def test_duplicated_numbers_are_cleared_with_a_note(self):
        rows = [{"本周": "82", "曲名": "LOKE", "得点": "320", "再生": "209",
                 "评论": "37", "收藏": "4"},
                {"本周": "94", "曲名": "音源作ってみた", "得点": "320", "再生": "209",
                 "评论": "37", "收藏": "4"}]
        self.assertEqual(1, cr.dedupe_numbers(rows))
        self.assertEqual("", rows[1].get("得点", ""))
        self.assertIn("重复", rows[1]["备注"])

    def test_extra_weights_are_stripped(self):
        row = {"得点": "1", "评论权重": "0.9", "再生权重": "1.00", "收藏权重": "20",
               "点赞权重": "20"}
        cr._strip_weights(row)
        # 评论权重统一成站上的两位小数写法（用户 2026-12-03 的 #65：0.9 → 0.90）
        self.assertEqual({"得点": "1", "评论权重": "0.90"}, row)

    def test_table_banner_accepts_any_top_number(self):
        # #63 的横幅读成 `TOP10`，站上还有 215 / 248 名（横幅可能是 `TOP300`）
        pattern = r"^TOP\d{2,}"
        self.assertTrue(re.match(pattern, "TOP10"))
        self.assertTrue(re.match(pattern, "TOP300"))
        self.assertFalse(re.match(pattern, "OPENINGNUMBER"))


class CardTriplesTest(unittest.TestCase):
    def test_each_pick_reads_three_neighbouring_frames(self):
        frames = [(index / 100.0, b"x") for index in range(100)]
        picks = cr._card_triples(frames, budget=9)
        self.assertEqual(9, len(picks))
        positions = [round(float(pair[0]) * 100) for pair in picks]
        self.assertIn(0, positions)
        self.assertIn(99, positions)
        for start in range(0, len(positions), 3):
            block = positions[start:start + 3]
            self.assertEqual(2, block[-1] - block[0], "同一次投票的 3 帧必须是相邻帧")

    def test_budget_is_filled_even_when_the_edges_lack_neighbours(self):
        frames = [(index / 600.0, b"x") for index in range(600)]
        self.assertEqual(10, len(cr._card_triples(frames, budget=10)))


class MmdSectionTest(unittest.TestCase):
    """#66（2026-12-04）：MMD 杯是独立小节，排在番外榜之后、名次从 1 重新开始。"""

    ITEMS = [
        {"video_id": "sm2", "title": "主榜一", "raw_title": "主榜一", "section": "",
         "rank": 1, "badge": "", "candidate": ""},
        {"video_id": "sm4", "title": "番外一", "raw_title": "番外一", "section": "番外",
         "rank": 1, "badge": "", "candidate": ""},
        {"video_id": "sm5", "title": "MMD一", "raw_title": "MMD一", "section": "MMD杯",
         "rank": 1, "badge": "", "candidate": ""},
    ]

    def test_section_and_label_are_recognized(self):
        self.assertEqual(cr.SECTION_MMD, cr.normalize_section("MMD杯"))
        self.assertEqual(cr.SECTION_MMD, cr.normalize_section("ＭＭＤ杯"))
        self.assertEqual(cr.SECTION_MMD, cr.normalize_section("第4回MMD杯本選"))
        info = cr.parse_label("MMD杯2位")
        self.assertEqual(cr.SECTION_MMD, info.get("section"))
        self.assertEqual("2", info.get("rank"))
        self.assertIsNone(info.get("badge"))      # 绿角标由 apply_label 补（见下一个用例）

    def test_label_writes_section_badge_and_rank(self):
        row = {"标签": "【第4回MMD杯本選】MMD杯3位"}
        cr.apply_label(row)
        self.assertEqual(cr.SECTION_MMD, row.get("小节"))
        self.assertEqual(cr.TOPIC, row.get("角标"))
        self.assertEqual("3", row.get("本周"))

    def test_skeleton_rows_keep_the_mmd_section(self):
        rows = cr.skeleton_rows(self.ITEMS, 20)
        by_id = {row.get("id"): row for row in rows}
        self.assertEqual(cr.SECTION_MMD, by_id["sm5"].get("小节"))
        self.assertEqual("1", by_id["sm5"].get("本周"))

    def test_sort_puts_mmd_after_the_extra_section(self):
        rows = [{"本周": "1", "小节": "MMD杯", "曲名": "MMD一"},
                {"本周": "1", "曲名": "主榜一"},
                {"本周": "1", "小节": "番外", "曲名": "番外一"}]
        self.assertEqual(["", "番外", "MMD杯"],
                         [row.get("小节", "") for row in cr.sort_rows(rows)])

    def test_missing_ranks_are_checked_per_mmd_section(self):
        self.assertEqual({"MMD杯": [2]},
                         cr.missing_ranks([{"本周": "1", "小节": "MMD杯"},
                                           {"本周": "3", "小节": "MMD杯"}]))


class CardLayoutTest(unittest.TestCase):

    def test_layout_numbers_are_applied_to_an_existing_row(self):
        rows = [{"曲名": "心", "本周": "15", "小节": "", "角标": ""}]
        scanned = [{"id": "sm9797821", "本周": "15", "得点": "1245", "再生": "851",
                    "评论": "36", "收藏": "18", "评论权重": "0.94"}]
        applied = cr._apply_layout_rows(rows, scanned)
        self.assertEqual(1, applied)
        self.assertEqual("1245", rows[0]["得点"])
        self.assertEqual("851", rows[0]["再生"])

    """卡片版式扫描与「用画面编号改正名次」（用户 2026-12-06 的三件事之一）。"""

    ITEMS = [
        {"video_id": "sm9675262", "title": "m.u.", "raw_title": "m.u.", "section": "",
         "rank": 6, "badge": "", "candidate": ""},
        {"video_id": "sm9749373", "title": "ヨーグルト", "raw_title": "ヨーグルト",
         "section": "", "rank": 19, "badge": "", "candidate": ""},
        {"video_id": "nm9717635", "title": "女声？両声類？",
         "raw_title": "女声？両声類？", "section": "", "rank": None, "badge": "",
         "candidate": "TOPIC"},
    ]

    @staticmethod
    def _frame(width=480, height=360, color="white") -> bytes:
        import io

        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (width, height), color).save(buffer, format="PNG")
        return buffer.getvalue()

    @staticmethod
    def _boxes(values):
        """按卡片版式造 OCR 结果：`values` 是 {段落: 文字}。"""
        bands = {"得点": 0.34, "再生": 0.43, "评论": 0.52, "收藏": 0.60}
        boxes = []
        for name, text in values.items():
            y = bands[name] * 360 * 3            # 裁剪图放大 3 倍后的像素纵坐标
            boxes.append(((10, y, 200, y + 40), str(text), 0.99))
        return boxes

    def _value_boxes(self, values, weight="x0.98"):
        boxes = self._boxes(values)
        y = 0.50 * 360 * 3
        boxes.append(((10, y, 160, y + 30), weight, 0.9))   # 权重小字，不能当数字
        return boxes

    def test_right_column_numbers_are_read(self):
        boxes = self._value_boxes({"得点": "2,132", "再生": "1,014",
                                   "评论": "19", "收藏": "55"})
        with mock.patch.object(cr.chart_ocr, "read_boxes", return_value=boxes):
            numbers = cr._card_layout_numbers(self._frame())
        self.assertEqual({"得点": "2132", "再生": "1014", "评论": "19",
                          "收藏": "55", "评论权重": "0.95"}, numbers)

    def test_bad_equation_is_rejected(self):
        boxes = self._value_boxes({"得点": "9999", "再生": "1014",
                                   "评论": "19", "收藏": "55"})
        with mock.patch.object(cr.chart_ocr, "read_boxes", return_value=boxes):
            self.assertIsNone(cr._card_layout_numbers(self._frame()))

    def test_movie_id_is_read_from_the_bottom_strip(self):
        boxes = [((10, 20, 200, 60), "sm9675262", 0.99),
                 ((10, 90, 300, 130), "【蟹音ぱん。連続音】m.u.", 0.98)]
        with mock.patch.object(cr.chart_ocr, "read_boxes", return_value=boxes):
            video_id, text = cr._card_layout_identity(self._frame())
        self.assertEqual("sm9675262", video_id)
        self.assertIn("m.u.", text)

    def test_scan_builds_a_row_from_the_playlist_item(self):
        numbers = {"得点": "2132", "再生": "1014", "评论": "19", "收藏": "55",
                   "评论权重": "0.95"}
        with mock.patch.object(cr.chart_ocr, "available", return_value=True), \
                mock.patch.object(cr, "_card_layout_numbers", return_value=numbers), \
                mock.patch.object(cr, "_card_layout_identity",
                                  return_value=("sm9675262", "【蟹音ぱん。】m.u.")):
            rows = cr._scan_card_layouts([(0.5, b"x")], self.ITEMS)
        self.assertEqual(1, len(rows))
        self.assertEqual("6", rows[0].get("本周"))
        self.assertEqual("m.u.", rows[0].get("曲名"))
        self.assertEqual("2132", rows[0].get("得点"))

    def test_fill_scans_only_missing_main_cards(self):
        rows = [{"曲名": "m.u.", "得点": "2132"}]
        with mock.patch.object(cr, "_scan_card_layouts", return_value=[]) as scan:
            cr._fill_missing_by_layout(rows, [(index / 100.0, b"x") for index in range(50)],
                                       [], self.ITEMS)
        self.assertGreaterEqual(scan.call_count, 1)
        missing = scan.call_args_list[0][0][1]
        self.assertEqual(["ヨーグルト"], [item.get("title") for item in missing],
                         "TOPIC 候选本来就没有名次卡，不该为它扫描")

    def test_rank_is_corrected_by_the_movie_id(self):
        # #67 实测：m.u. 的卡片名次被读成 4（LAST WEEK 的值），画面编号 sm9675262 才是真的
        card = {"本周": "4", "得点": "2132", "再生": "1014", "评论": "19",
                "收藏": "55"}
        group = {"position": 0.4, "card": card, "cards": [card],
                 "lines": [["sm9675262", "TOTAL", "2,132"]], "complete": True}
        row = cr._row_from_group(group, self.ITEMS, cr._items_by_rank(self.ITEMS),
                                 chart_playlist.topic_candidates(self.ITEMS),
                                 cr._items_by_video_id(self.ITEMS))
        self.assertIsNotNone(row)
        self.assertEqual("6", row.get("本周"))
        self.assertEqual("m.u.", row.get("曲名"))

    def test_a_duplicated_movie_id_is_not_used_to_correct_the_rank(self):
        # #67 的 sm9703589 同时在主榜 82 名和 MMD 杯 5 名，用画面编号改名次会把 MMD 行吞掉
        items = self.ITEMS + [
            {"video_id": "sm9703589", "title": "La Noel Sucree",
             "section": "", "rank": 82, "badge": "", "candidate": ""},
            {"video_id": "sm9703589", "title": "La Noel Sucree",
             "section": chart_playlist.MMD, "rank": 5, "badge": "TOPIC",
             "candidate": ""},
        ]
        by_id = cr._items_by_video_id(items)
        self.assertNotIn("sm9703589", by_id)
        self.assertIn("sm9675262", by_id)


if __name__ == "__main__":
    unittest.main()
