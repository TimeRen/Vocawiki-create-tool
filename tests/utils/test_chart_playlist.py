"""官方播放列表解析 + 与画面 OCR 的对齐（见 utils/chart_playlist.py）。"""
import unittest
from unittest import mock

from utils import chart_playlist as cp, chart_recognize as cr

# FC2 播放列表页的真实结构：每条形如
#   <iframe …><a href="…/watch/sm1">【ニコニコ動画】标题</a></iframe>　1位<br>
# 标签在条目**后面**（这一点读错，`かえりみち` 就会被当成主榜 21 位）
MARKUP = """
<div class="e-text">
<iframe src="http://ext.nicovideo.jp/thumb/sm8753968"><a href="http://www.nicovideo.jp/watch/sm8753968">【ニコニコ動画】【リン＆テト】 汽車の窓が映す恋 【オリジナル】</a></iframe>　1位<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm8673630"><a href="http://www.nicovideo.jp/watch/sm8673630">【ニコニコ動画】【UTAU連続音】Lilium　【重音テト】</a></iframe>　2位<br>
<iframe src="http://ext.nicovideo.jp/thumb/nm8753537"><a href="http://www.nicovideo.jp/watch/nm8753537">【ニコニコ動画】【重音テト】かえりみち【オリジナル曲】【弾き語り】</a></iframe>　ピックアップ曲<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm8792484"><a href="http://www.nicovideo.jp/watch/sm8792484">【ニコニコ動画】【重音テト】口論【オリジナル曲】</a></iframe>　ピックアップ曲<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm8736774"><a href="http://www.nicovideo.jp/watch/sm8736774">【ニコニコ動画】UTAU三人娘でGO MY WAY!! 改【MMD】</a></iframe>　番外ランキング1位<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm8752783"><a href="http://www.nicovideo.jp/watch/sm8752783">【ニコニコ動画】【Voc@loidM@ster祭り3】アイマスの3人で驫&#40612;～とりぷるばか～【トレスMAD】</a></iframe>　番外ランキング3位<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm8740457"><a href="http://www.nicovideo.jp/watch/sm8740457">【ニコニコ動画】【UTAU新音源】今もあなたのために(オリジナル)【阿井植男】</a></iframe>　新音源<br>
<iframe src="http://ext.nicovideo.jp/thumb/sm5183609"><a href="http://www.nicovideo.jp/watch/sm5183609">【ニコニコ動画】【UTAU】初音ミクの消失【重音テト/カバー】</a></iframe>　ヒストリー1位<br>
<iframe src="http://ext.nicovideo.jp/thumb/nm6962413"><a href="http://www.nicovideo.jp/watch/nm6962413">【ニコニコ動画】【揺歌サユ】あの虹の真下へ【重音テト】</a></iframe>　オープニング曲<br>
</div>
"""

DESCRIPTION = ("○集計期間：2009年11月8日0時～2009年11月15日0時\n"
               "PL:終了 blogにて(http://utauhirohiro.blog56.fc2.com/blog-entry-452.html)")


class PlaylistUrlTest(unittest.TestCase):
    def test_finds_the_blog_entry_link(self):
        self.assertEqual("http://utauhirohiro.blog56.fc2.com/blog-entry-452.html",
                         cp.playlist_url(DESCRIPTION))

    def test_no_link_means_nothing(self):
        self.assertEqual("", cp.playlist_url("○集計期間：…"))


class FetchPlaylistTest(unittest.TestCase):
    """FC2 抽风时（502）不能安静降级 —— 用户 2026-11-19 的第 61 期就是这么丢段信息的。"""

    def response(self, status, text=MARKUP):
        return mock.Mock(status_code=status, text=text)

    def test_retries_after_a_502(self):
        replies = [self.response(502), self.response(200)]
        with mock.patch.object(cp, "http_get", side_effect=replies) as fetch, \
             mock.patch.object(cp.time, "sleep"):
            items, reason = cp.fetch_playlist_ex(DESCRIPTION)
        self.assertEqual("", reason)
        self.assertTrue(items)
        self.assertEqual(2, fetch.call_count)

    def test_gives_up_with_a_reason(self):
        with mock.patch.object(cp, "http_get", return_value=self.response(502)), \
             mock.patch.object(cp.time, "sleep"):
            items, reason = cp.fetch_playlist_ex(DESCRIPTION)
        self.assertEqual([], items)
        self.assertIn("502", reason)

    def test_a_plain_404_is_not_retried(self):
        with mock.patch.object(cp, "http_get", return_value=self.response(404)) as fetch, \
             mock.patch.object(cp.time, "sleep"):
            items, reason = cp.fetch_playlist_ex(DESCRIPTION)
        self.assertEqual([], items)
        self.assertIn("404", reason)
        self.assertEqual(1, fetch.call_count)

    def test_https_is_tried_when_http_fails(self):
        def reply(url, **_kwargs):
            if url.startswith("http://"):
                return self.response(502)
            return self.response(200)
        with mock.patch.object(cp, "http_get", side_effect=reply) as fetch, \
             mock.patch.object(cp.time, "sleep"):
            items, _reason = cp.fetch_playlist_ex(DESCRIPTION)
        self.assertTrue(items)
        self.assertIn("https://utauhirohiro", fetch.call_args.args[0])


class ParsePlaylistTest(unittest.TestCase):
    def setUp(self):
        self.items = cp.parse_playlist(MARKUP)
        self.by_id = {item["video_id"]: item for item in self.items}

    def test_label_belongs_to_the_item_before_it(self):
        self.assertEqual(1, self.by_id["sm8753968"]["rank"])
        self.assertEqual(2, self.by_id["sm8673630"]["rank"])

    def test_pickup_group(self):
        self.assertEqual(cp.PICKUP, self.by_id["nm8753537"]["badge"])
        self.assertEqual(cp.PICKUP, self.by_id["sm8792484"]["badge"])
        self.assertIsNone(self.by_id["nm8753537"]["rank"])

    def test_extra_ranking_number(self):
        # 用户纠正过：`GO MY WAY!! 改` 是番外 1 位，不是主榜 1 位
        self.assertEqual(cp.EXTRA, self.by_id["sm8736774"]["section"])
        self.assertEqual(1, self.by_id["sm8736774"]["rank"])
        self.assertEqual(3, self.by_id["sm8752783"]["rank"])

    def test_new_source_is_only_a_topic_candidate(self):
        item = self.by_id["sm8740457"]
        self.assertEqual(cp.TOPIC, item["candidate"])
        self.assertEqual("", item["badge"])

    def test_history_opening_and_ending_are_kept_with_badges(self):
        # 用户 2026-11-17：HISTORY / OP / ED 要写进条目（照 #54 / #55 的写法）
        history = self.by_id["sm5183609"]
        self.assertEqual(cp.MAIN, history["section"])
        self.assertEqual(cp.HISTORY, history["badge"])
        self.assertEqual(1, history["rank"])
        opening = self.by_id["nm6962413"]
        self.assertEqual(cp.OP, opening["badge"])
        self.assertEqual("OP", opening["rank"])
        self.assertEqual(cp.ED, cp.label_of("エンディング曲")["badge"])
        self.assertEqual("ED", cp.label_of("エンディング曲")["rank"])
        self.assertEqual(cp.DROP, cp.label_of("CM")["section"])

    def test_titles_are_cleaned_and_entities_restored(self):
        self.assertEqual("Lilium", self.by_id["sm8673630"]["title"])
        self.assertIn("驫麤", self.by_id["sm8752783"]["title"])   # &#40612; = U+9EA4
        self.assertEqual("重音Teto", self.by_id["nm8753537"]["vocalist"])


# 第 67 期（blog-entry-544.html）是 `</a></iframe><br>1位<br><br><iframe …>`：
# 两个 <br> 会把旧的「取第二个标签之后」那截吃空，必须先把整段标签去掉再交给 label_of()。
def entry_544(video_id, title, label):
    return ('<iframe width="312" height="176" '
            'src="http://ext.nicovideo.jp/thumb/%s" scrolling="no" '
            'style="border:solid 1px #CCC;" frameborder="0">'
            '<a href="http://www.nicovideo.jp/watch/%s">【ニコニコ動画】%s</a>'
            '</iframe><br>%s<br><br>' % (video_id, video_id, title, label))


MARKUP_544 = "\n".join([
    entry_544("sm9758056", "花になる", "1位"),
    entry_544("sm9704573", "ハイパーチョコクリスピーガール", "2位"),
    entry_544("sm9631664", "slight light", "3位"),
])


def markup_544_all():
    """第 67 期 54 条的等价结构：主榜20 / PICKUP5 / 番外7 / MMD5 / TOPIC10 / HISTORY5 / OP1 / ED1。"""
    parts = []
    for rank in range(1, 21):
        parts.append(entry_544("sm%d" % (1000 + rank), "主榜曲%d" % rank, "%d位" % rank))
    for index in range(5):
        parts.append(entry_544("nm%d" % (2000 + index), "ピックアップ%d" % index, "ピックアップ曲"))
    for index in range(7):
        parts.append(entry_544("sm%d" % (3000 + index), "番外曲%d" % (index + 1),
                               "番外ランキング%d位" % (index + 1)))
    for index in range(5):
        parts.append(entry_544("sm%d" % (4000 + index), "MMD曲%d" % (index + 1),
                               "MMD杯%d位" % (index + 1)))
    for index in range(10):
        parts.append(entry_544("sm%d" % (5000 + index), "トピック%d" % index, "新音源"))
    for index in range(5):
        parts.append(entry_544("sm%d" % (6000 + index), "ヒストリー%d" % (index + 1),
                               "ヒストリー%d位" % (index + 1)))
    parts.append(entry_544("nm7001", "オープニング曲", "オープニング曲"))
    parts.append(entry_544("sm7002", "エンディング曲", "エンディング曲"))
    return "\n".join(parts)


class ParsePlaylist544Test(unittest.TestCase):
    def test_br_between_iframe_and_label(self):
        by_id = {item["video_id"]: item for item in cp.parse_playlist(MARKUP_544)}
        self.assertEqual(1, by_id["sm9758056"]["rank"])
        self.assertEqual(2, by_id["sm9704573"]["rank"])
        self.assertEqual(3, by_id["sm9631664"]["rank"])
        self.assertEqual(cp.MAIN, by_id["sm9758056"]["section"])
        self.assertEqual("", by_id["sm9758056"]["badge"])

    def test_all_54_items_have_a_label(self):
        items = cp.parse_playlist(markup_544_all())
        self.assertEqual(54, len(items))
        unlabelled = [item for item in items
                      if not item["section"] and item["rank"] is None
                      and not item["badge"] and not item["candidate"]]
        self.assertEqual([], unlabelled)
        self.assertEqual(20, sum(1 for item in items
                                 if item["section"] == cp.MAIN and isinstance(item["rank"], int)
                                 and not item["badge"] and not item["candidate"]))
        self.assertEqual(5, sum(1 for item in items if item["badge"] == cp.PICKUP))
        self.assertEqual(7, sum(1 for item in items if item["section"] == cp.EXTRA))
        self.assertEqual(5, sum(1 for item in items if item["section"] == cp.MMD))
        self.assertEqual(10, sum(1 for item in items if item["candidate"] == cp.TOPIC))
        self.assertEqual(5, sum(1 for item in items if item["badge"] == cp.HISTORY))
        self.assertEqual(1, sum(1 for item in items if item["badge"] == cp.OP))
        self.assertEqual(1, sum(1 for item in items if item["badge"] == cp.ED))
        self.assertEqual(list(range(1, 21)), sorted(
            item["rank"] for item in items
            if item["section"] == cp.MAIN and isinstance(item["rank"], int)
            and not item["badge"] and not item["candidate"]))
        self.assertEqual({}, cp._tail_op_ed(items))

    def test_skeleton_keeps_main_extra_and_mmd_ranks(self):
        items = cp.parse_playlist(markup_544_all())
        rows = cr.skeleton_rows(items, 20)
        self.assertEqual(54, len(rows))
        for row in rows:
            if row.get("小节") in (cp.EXTRA, cp.MMD):
                self.assertTrue(row.get("本周"), row)
            elif not row.get("角标") and not row.get("备注"):
                self.assertTrue(row.get("本周"), row)


def item(video_id, title, section=cp.MAIN, rank=None, badge="", candidate=""):
    return {"video_id": video_id, "raw_title": title, "title": title, "vocalist": "",
            "section": section, "rank": rank, "badge": badge, "candidate": candidate}


class AlignTest(unittest.TestCase):
    def test_trailing_unlabelled_items_become_op_and_ed(self):
        """用户 2026-12-01 的 #62：播放列表尾部两条没标注的曲子就是 OP / ED。

        `メリー・レインは流浪わない`(nm8542912) 是 OP、`モノノケノモノ`(sm7775791) 是 ED，
        画面里那张卡是 `OPENING NUMBER` 版式、标题又对不上，以前整行消失。
        """
        items = [item("sm1", "冠軍曲", cp.MAIN, 1),
                 item("nm8542912", "メリー・レインは流浪わない"),
                 item("sm7775791", "モノノケノモノ"),
                 item("sm8590889", "E.F.B～恒久の氷結～")]
        rows, stat = cp.align([], items, 20)
        by_id = {row["id"]: row for row in rows}
        self.assertEqual("OP", by_id["nm8542912"]["角标"])
        self.assertEqual("OP", by_id["nm8542912"]["本周"])
        self.assertEqual("ED", by_id["sm7775791"]["角标"])
        self.assertNotIn("sm8590889", by_id, "只有前两条当 OP / ED，第三条仍然丢弃")
        self.assertEqual(["OP", "ED"], list(stat["tail_badges"]))

    def test_a_single_trailing_item_is_not_turned_into_op(self):
        items = [item("sm1", "冠軍曲", cp.MAIN, 1), item("sm2", "解析失败的一首")]
        rows, stat = cp.align([], items, 20)
        self.assertEqual([], list(stat["tail_badges"]))
        self.assertEqual(["sm1"], [row["id"] for row in rows])

    def test_too_many_unlabelled_tail_items_are_not_guessed_as_op_ed(self):
        # 第 67 期整页 54 条没标签时，旧逻辑把前两条误补成 OP/ED；4 条以上应当放弃兜底。
        items = [item("sm1", "冠軍曲", cp.MAIN, 1)]
        items += [item("sm%d" % index, "解析失败%d" % index) for index in range(2, 6)]
        rows, stat = cp.align([], items, 20)
        self.assertEqual([], list(stat["tail_badges"]))
        self.assertEqual(["sm1"], [row["id"] for row in rows])

    def test_op_from_the_card_wins_over_the_tail_guess(self):
        items = [item("sm1", "冠軍曲", cp.MAIN, 1),
                 item("nm8542912", "メリー・レインは流浪わない", badge=cp.OP),
                 item("sm7775791", "モノノケノモノ", badge=cp.ED)]
        rows, stat = cp.align([], items, 20)
        by_id = {row["id"]: row for row in rows}
        self.assertEqual("OP", by_id["nm8542912"]["角标"])
        self.assertEqual("ED", by_id["sm7775791"]["角标"])
        self.assertEqual([], list(stat["tail_badges"]), "画面/播放列表已经标好了就不用猜")

    def test_ranks_come_from_the_playlist_not_the_pictures(self):
        # 画面把番外 1 位读成了「主榜 1 位」——对齐后必须是番外 1 位
        ocr = [{"本周": "1", "曲名": "UTAU三人娘でGO MY WAY!! 改", "得点": "9000"},
               {"本周": "2", "曲名": "Lilium", "得点": "8000"}]
        items = [item("sm8736774", "UTAU三人娘でGO MY WAY!! 改", cp.EXTRA, 1),
                 item("sm8673630", "Lilium", cp.MAIN, 2)]
        rows, _stat = cp.align(ocr, items, 20)
        self.assertEqual(["sm8736774", "sm8673630"], [row["id"] for row in rows])
        self.assertEqual("番外", rows[0]["小节"])
        self.assertEqual("1", rows[0]["本周"])
        self.assertEqual("9000", rows[0]["得点"], "数字要从画面搬过来")
        self.assertEqual("2", rows[1]["本周"])

    def test_pickup_keeps_the_big_rank_from_the_full_table(self):
        ocr = [{"本周": "83", "曲名": "口論", "得点": "120"}]
        rows, _stat = cp.align(ocr, [item("sm8792484", "口論", badge=cp.PICKUP)], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("PICKUP", rows[0]["角标"])
        self.assertEqual("83", rows[0]["本周"])

    def test_pickup_keeps_the_rank_read_from_the_picture(self):
        # 播放列表不给 ピックアップ曲 号码，画面里读到多少就用多少（#53：かえりみち 21、口論 83）
        ocr = [{"本周": "21", "曲名": "かえりみち"}]
        rows, stat = cp.align(ocr, [item("nm8753537", "かえりみち", badge=cp.PICKUP)], 20)
        self.assertEqual("21", rows[0]["本周"])
        self.assertEqual("PICKUP", rows[0]["角标"])
        self.assertEqual([], list(stat["missing"]))

    def test_two_cards_for_one_song_take_the_numbered_one(self):
        # 用户 2026-11-17：朝食（あさ）在 TOPIC 段那张卡上没有号码，整页排名表里是 44 位
        ocr = [{"曲名": "朝食（あさ）"},
               {"本周": "44", "曲名": "朝食（あさ）", "得点": "1120", "再生": "780"}]
        rows, stat = cp.align(ocr, [item("nm8744495", "朝食（あさ）", badge=cp.PICKUP)], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("44", rows[0]["本周"])
        self.assertEqual("1120", rows[0]["得点"])
        self.assertEqual("PICKUP", rows[0]["角标"])
        self.assertEqual([], list(stat["dropped"]), "同一首曲子的另一张卡不该算「不在列表里」")
        self.assertEqual(1, stat["merged"])

    def test_history_rows_carry_no_numbers(self):
        """用户 2026-12-02：HISTORY / OP / ED 在条目里只写曲名与 id。"""
        ocr = [{"本周": "1", "曲名": "ぽっぴっぽー", "得点": "826", "再生": "291",
                "评论": "16", "收藏": "26", "评论权重": "0.95"}]
        items = [item("sm5909001", "ぽっぴっぽー", cp.MAIN, 1, badge=cp.HISTORY)]
        rows, _stat = cp.align(ocr, items, 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("HISTORY", rows[0]["角标"])
        for name in ("得点", "再生", "评论", "收藏", "评论权重"):
            self.assertNotIn(name, rows[0], "HISTORY 行不该带数字")

    def test_merged_pickup_cards_keep_the_numbered_one(self):
        # 同一首曲子的两张卡（TOPIC 段那张没号码、整页表那张有）仍然并成一行
        ocr = [{"曲名": "朝食（あさ）"},
               {"本周": "44", "曲名": "朝食（あさ）", "得点": "1120"}]
        rows, stat = cp.align(ocr, [item("nm8744495", "朝食（あさ）", badge=cp.PICKUP)], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("44", rows[0]["本周"])
        self.assertEqual("1120", rows[0]["得点"])
        self.assertEqual(1, stat["merged"])

    def test_garbled_ocr_title_still_matches(self):
        ocr = [{"本周": "3", "曲名": "アイマスの3人で驫?～とぅりぷるか～", "得点": "5000"}]
        items = [item("sm8752783", "アイマスの3人で驫龤～とりぷるばか～", cp.EXTRA, 3)]
        rows, _stat = cp.align(ocr, items, 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("sm8752783", rows[0]["id"])
        self.assertEqual("5000", rows[0]["得点"])

    def test_rows_outside_the_playlist_are_dropped(self):
        ocr = [{"曲名": "散らばる五枚の絵。"}, {"曲名": "きみがくれた唄でひとり"},
               {"本周": "1", "曲名": "汽車の窓が映す恋"}]
        rows, stat = cp.align(ocr, [item("sm8753968", "汽車の窓が映す恋", cp.MAIN, 1)], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual(2, len(stat["dropped"]))

    def test_topic_rows_from_the_picture_are_kept_even_if_unmatched(self):
        ocr = [{"曲名": "今もあなたのために", "角标": "TOPIC", "得点": "77"},
               {"曲名": "散らばる五枚の絵。"}]
        rows, stat = cp.align(ocr, [], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual("TOPIC", rows[0]["角标"])
        self.assertEqual(["散らばる五枚の絵。"], stat["dropped"])

    def test_badges_come_from_the_playlist_not_the_picture(self):
        """用户 2026-11-19 的 #61：主榜第 2 名被贴了 OP、番外第 4 名被贴了 TOPIC。"""
        ocr = [{"本周": "2", "曲名": "リフレクティア", "角标": "OP", "得点": "7156"},
               {"本周": "4", "曲名": "ひらひら", "角标": "TOPIC", "得点": "2728"}]
        items = [item("sm9324390", "リフレクティア", cp.MAIN, 2),
                 item("sm7635057", "オープニング曲", cp.MAIN, cp.OP, badge=cp.OP),
                 item("nm9292586", "ひらひら", cp.EXTRA, 4)]
        rows, stat = cp.align(ocr, items, 20)
        by_title = {row["曲名"]: row for row in rows}
        self.assertNotIn("角标", by_title["リフレクティア"], "2 位不是 OP")
        self.assertEqual("2", by_title["リフレクティア"]["本周"])
        self.assertNotIn("角标", by_title["ひらひら"], "番外榜没有角标")
        self.assertEqual("OP", by_title["オープニング曲"]["角标"])
        self.assertEqual(2, stat["badges_cleared"])

    def test_history_rank_is_always_the_playlist_order(self):
        """`_borrow_ranks()` 可能先把整页表的名次借了过来，align 要以播放列表为准重编。"""
        items = [item("sm5754428", "星が弧を", badge=cp.HISTORY),
                 item("sm5753084", "炉心融解", badge=cp.HISTORY)]
        ocr = [{"曲名": "炉心融解", "本周": "218", "得点": "68", "角标": "HISTORY"}]
        rows, _stat = cp.align(ocr, items, 20)
        self.assertEqual(["1", "2"], [row["本周"] for row in rows])

    def test_missing_items_are_added_without_numbers(self):
        items = [item("sm8753968", "汽車の窓が映す恋", cp.MAIN, 1),
                 item("nm8770781", "六花待ち", badge=cp.PICKUP)]
        rows, stat = cp.align([], items, 20)
        self.assertEqual(2, len(rows))
        self.assertEqual("1", rows[0]["本周"])
        self.assertNotIn("本周", rows[1], "ピックアップ曲 的名次画面里没读到就空着")
        self.assertEqual("PICKUP", rows[1]["角标"])
        self.assertEqual(1, len(stat["missing"]), "只有 ピックアップ曲 缺名次")

    def test_main_limit_only_keeps_the_top_n(self):
        items = [item("sm1", "一首目", cp.MAIN, 1), item("sm2", "二十一名", cp.MAIN, 21)]
        rows, _stat = cp.align([], items, 20)
        self.assertEqual(["sm1"], [row["id"] for row in rows])

    def test_op_and_ed_survive_the_main_limit(self):
        """用户 2026-11-18：第 61 期生成不了 —— `int('OP')` 直接抛 ValueError。

        播放列表页给 `オープニング曲` / `エンディング曲` 时名次是 `OP` / `ED`（不是数字），
        以前 `wanted()` 会拿它去比 `main_limit`。
        """
        items = [item("sm1", "オープニング曲", cp.MAIN, cp.OP, badge=cp.OP),
                 item("sm2", "一首目", cp.MAIN, 1),
                 item("sm3", "エンディング曲", cp.MAIN, cp.ED, badge=cp.ED),
                 item("sm4", "二十一名", cp.MAIN, 21)]
        self.assertTrue(cp.wanted(items[0], 20))
        self.assertTrue(cp.wanted(items[2], 20))
        self.assertFalse(cp.wanted(items[3], 20))
        rows, _stat = cp.align([], items, 20)
        self.assertEqual(["OP", "1", "ED"], [row.get("本周") for row in rows])
        self.assertEqual([cp.OP, None, cp.ED], [row.get("角标") for row in rows])

    def test_history_songs_are_numbered_when_the_playlist_forgets(self):        # 第 61 期的播放列表只写「ヒストリー」不写第几位 → 按出现顺序补 1、2…
        items = [item("sm1", "一首目", cp.MAIN, 1),
                 item("sm2", "回想一", cp.MAIN, None, badge=cp.HISTORY),
                 item("sm3", "回想二", cp.MAIN, None, badge=cp.HISTORY)]
        rows, _stat = cp.align([], items, 20)
        self.assertEqual(["1", "1", "2"], [row.get("本周") for row in rows])
        self.assertEqual([None, cp.HISTORY, cp.HISTORY], [row.get("角标") for row in rows])

    def test_rank_number_ignores_non_numeric_ranks(self):
        self.assertEqual(12, cp.rank_number("12"))
        self.assertEqual(44, cp.rank_number("44位"))
        self.assertIsNone(cp.rank_number(cp.OP))
        self.assertIsNone(cp.rank_number(None))
        self.assertIsNone(cp.rank_number(" "))

    def test_topic_candidates_without_a_picture_are_kept_with_a_note(self):
        # 用户 2026-11-17：憑歌ルク（中二病賛歌）与 きるきる 画面没读到就整首消失了，
        # 现在候选一律先占一行，名次空着 + 备注提醒手填
        items = [item("sm8740457", "今もあなたのために", candidate=cp.TOPIC),
                 item("sm5161232", "【short】驫龤", candidate=cp.TOPIC)]
        rows, stat = cp.align([], items, 20)
        self.assertEqual(["sm8740457", "sm5161232"], [row["id"] for row in rows])
        self.assertNotIn("本周", rows[0])
        self.assertEqual("TOPIC", rows[0]["角标"])
        self.assertIn("TOPIC名次没读到", rows[0]["备注"])
        self.assertEqual(2, len(stat["unread_topics"]))

    def test_topic_candidate_seen_on_screen_gets_the_badge(self):
        # 用户 2026-11-17：TOPIC 段就是播放列表的「新音源」段，画面里出现过就该标 TOPIC
        items = [item("sm8785342", "きるきるにしてあげる", candidate=cp.TOPIC)]
        rows, _stat = cp.align([{"本周": "18", "曲名": "きるきるにしてあげる",
                                 "得点": "900"}], items, 20)
        self.assertEqual("TOPIC", rows[0]["角标"])
        self.assertEqual("18", rows[0]["本周"])
        self.assertEqual("sm8785342", rows[0]["id"])

    def test_topic_candidates_helper(self):
        items = [item("sm1", "一", candidate=cp.TOPIC), item("sm2", "二", cp.MAIN, 1)]
        self.assertEqual(["sm1"], [entry["video_id"] for entry in cp.topic_candidates(items)])


class Assign65Test(unittest.TestCase):
    """#65（2026-12-03）复盘：播放列表对齐不能串段、也不能被读花的标题带偏。

    站上真值（《周刊UTAU排行榜65》）：主榜第 6 名 `Pane dhiria`(sm9510167) 是
    2811/1356/37/71，番外第 6 名 `重音テト`(sm9560744) 才是 1771/1144/50/29；
    主榜第 9 名 `ラビリンス`(sm9486708) 与番外第 9 名 `UTAU事件簿…`(sm9497269) 同理。
    自动结果里主榜 6/9 拿到了番外 6/9 的数字，番外 2/3/4 位整体错一位、番外 4 被清空。
    """

    def test_main_rank_does_not_take_the_extra_row(self):
        """主榜按名次直配的候选池里不许有番外卡片（#65 主榜 6 / 9 名的数字就是这么串的）。"""
        items = [item("sm9510167", "Pane dhiria", cp.MAIN, 6),
                 item("sm9486708", "ラビリンス", cp.MAIN, 9),
                 item("sm9560744", "重音テト", cp.EXTRA, 6),
                 item("sm9497269", 'UTAU事件簿-All Starts are the "M"-', cp.EXTRA, 9)]
        rows = [
            # 番外第 6 名那张卡：名次也是 6，标题被读成「MMD☆ふともも選手権…」这种长串
            {"本周": "6", "曲名": "【MMD☆ふともも選手権】重音テト【修正版】",
             "小节": "番外", "得点": "1771", "再生": "1144", "评论": "50", "收藏": "29"},
            {"本周": "9", "曲名": '【第4回MMD杯予選】UTAU事件簿-All Starts are the "M"-',
             "小节": "番外", "得点": "1646", "再生": "779", "评论": "8", "收藏": "43"},
        ]
        plan = cp.assign(items, rows)
        self.assertNotIn(0, plan, "主榜第 6 名不能拿走番外第 6 名的卡")
        self.assertNotIn(1, plan, "主榜第 9 名不能拿走番外第 9 名的卡")
        self.assertEqual([rows[0]], plan[2])
        self.assertEqual([rows[1]], plan[3])

        merged, _stat = cp.align(rows, items, 20)
        by_id = {row["id"]: row for row in merged}
        self.assertNotIn("得点", by_id["sm9510167"], "主榜第 6 名读不到数字就留空，不能拿番外的")
        self.assertNotIn("得点", by_id["sm9486708"])
        self.assertEqual("1771", by_id["sm9560744"]["得点"])
        self.assertEqual("1144", by_id["sm9560744"]["再生"])
        self.assertEqual("1646", by_id["sm9497269"]["得点"])
        self.assertEqual("番外", by_id["sm9560744"]["小节"])
        self.assertEqual("6", by_id["sm9560744"]["本周"])

    def test_a_row_whose_title_does_not_match_is_blocked_not_adopted(self):
        """标题对不上、又有多张带数字的卡时不能乱认：记 stat['blocked'] 后留空。

        （2026-12-05 #67 修订：名次唯一、且只有一张带数字的卡时会认——见
        `RankNumberInheritanceTest`；这里保留「有歧义仍留空」的保护。）
        """
        items = [item("sm9510167", "Pane dhiria", cp.MAIN, 6)]
        rows = [{"本周": "6", "曲名": "まったく別の曲", "得点": "1771"},
                {"本周": "6", "曲名": "さらに別の曲", "得点": "99"}]
        merged, stat = cp.align(rows, items, 20)
        self.assertEqual(2, len(stat["blocked"]))
        self.assertEqual("Pane dhiria", merged[0]["曲名"])
        self.assertNotIn("得点", merged[0])
        self.assertEqual(2, len(stat["dropped"]))

    def test_extra_ranks_are_paired_by_rank_not_by_the_ocr_title(self):
        """番外 2/3/4 位：OCR 曲名被写成邻卡名字时，段内名次优先仍要配回自己的数字。"""
        items = [item("sm9539157", "Kosmos,Cosmos モモ・テト・デフォ子ver", cp.EXTRA, 2),
                 item("sm9533785", "ボーカロイドたちの日常２４『道化師の面接』", cp.EXTRA, 3),
                 item("sm9597914", "てってってー", cp.EXTRA, 4)]
        rows = [
            {"本周": "2", "曲名": "ボーカロイドたちの日常２４『道化師の面接』",
             "小节": "番外", "得点": "4716", "再生": "2121"},
            {"本周": "3", "曲名": "てってってー", "小节": "番外",
             "得点": "3979", "再生": "1896"},
            {"本周": "4", "曲名": "Kosmos,Cosmos モモ・テト・デフォ子ver",
             "小节": "番外", "得点": "3312", "再生": "2480"},
        ]
        merged, stat = cp.align(rows, items, 20)
        by_id = {row["id"]: row for row in merged}
        self.assertEqual("4716", by_id["sm9539157"]["得点"])
        self.assertEqual("3979", by_id["sm9533785"]["得点"])
        self.assertEqual("3312", by_id["sm9597914"]["得点"])
        self.assertEqual(["2", "3", "4"], [row["本周"] for row in merged])
        self.assertEqual(3, len(stat["rank_matched"]), "番外 2/3/4 位应按段内名次配回")

    def test_same_title_twice_is_split_by_the_rank_inside_the_section(self):
        """`Kosmos,Cosmos` 在番外出现两次：标题一样，只能靠段内名次区分 2 位 / 11 位。"""
        items = [item("sm9539157", "Kosmos,Cosmos", cp.EXTRA, 2),
                 item("sm9575543", "Kosmos,Cosmos", cp.EXTRA, 11)]
        rows = [
            {"本周": "11", "曲名": "Kosmos,Cosmos", "小节": "番外", "得点": "1233"},
            {"本周": "2", "曲名": "Kosmos,Cosmos", "小节": "番外", "得点": "4716"},
        ]
        plan = cp.assign(items, rows)
        self.assertEqual([rows[1]], plan[0])
        self.assertEqual([rows[0]], plan[1])
        merged, _stat = cp.align(rows, items, 20)
        by_id = {row["id"]: row for row in merged}
        self.assertEqual("4716", by_id["sm9539157"]["得点"])
        self.assertEqual("1233", by_id["sm9575543"]["得点"])

    def test_the_second_card_must_come_from_the_same_section(self):
        """第二张卡并入要段一致：番外的同名卡不能并进主榜条目，反之亦然。"""
        main_items = [item("sm9510167", "Pane dhiria", cp.MAIN, 6)]
        rows = [{"本周": "6", "曲名": "Pane dhiria", "得点": "2811", "再生": "1356"},
                {"曲名": "Pane dhiria", "小节": "番外", "得点": "1771", "再生": "1144"}]
        plan = cp.assign(main_items, rows)
        self.assertEqual(1, len(plan[0]), "番外的同名卡不能并进主榜条目")

        extra_items = [item("sm9597914", "てってってー", cp.EXTRA, 4)]
        extra_rows = [{"本周": "4", "曲名": "てってってー", "小节": "番外",
                       "得点": "3312", "再生": "2480"},
                      {"本周": "4", "曲名": "てってってー", "得点": "7777"}]
        extra_plan = cp.assign(extra_items, extra_rows)
        self.assertEqual(1, len(extra_plan[0]), "主榜的同名卡也不能并进番外条目")

    def test_a_garbled_main_card_does_not_steal_the_extra_row(self):
        """反向事故：主榜 9 名的标题读花时，也不能把番外 9 名的卡按名次抢过来。"""
        items = [item("sm9486708", "ラビリンス", cp.MAIN, 9),
                 item("sm9497269", 'UTAU事件簿-All Starts are the "M"-', cp.EXTRA, 9)]
        rows = [
            {"本周": "9", "曲名": '【第4回MMD杯予選】UTAU事件簿-All Starts are the "M"-',
             "小节": "番外", "得点": "1646"},
            {"本周": "9", "曲名": "まったく別の曲", "得点": "2199"},
        ]
        plan = cp.assign(items, rows)
        # 2026-12-05（#67）：主榜名次唯一、这张卡又读到了数字 → 认它（但绝不认番外那张）。
        self.assertEqual([rows[1]], plan[0])
        self.assertEqual([rows[0]], plan[1])
        merged, stat = cp.align(rows, items, 20)
        by_title = {row["曲名"]: row for row in merged}
        self.assertEqual("2199", by_title["ラビリンス"]["得点"])
        self.assertEqual("1646", by_title['UTAU事件簿-All Starts are the "M"-']["得点"])
        self.assertEqual(1, len(stat["adopted"]))

    def test_a_row_with_another_sections_badge_is_not_matched_by_rank(self):
        """候选池还要排除带别段角标（TOPIC / PICKUP / …）的行。"""
        items = [item("sm-main-3", "右肩の蝶", cp.MAIN, 3)]
        rows = [{"本周": "3", "曲名": "まったく別の曲", "角标": "TOPIC", "得点": "111"}]
        self.assertEqual({}, cp.assign(items, rows))

    def test_align_stat_has_the_new_keys(self):
        """stat 只增键（blocked / rank_matched），不影响已有调用方。"""
        rows, stat = cp.align([], [item("sm1", "冠军曲", cp.MAIN, 1)], 20)
        self.assertEqual(1, len(rows))
        self.assertEqual([], list(stat["blocked"]))
        self.assertEqual([], list(stat["rank_matched"]))
        for name in ("dropped", "missing", "kept_topic", "merged", "unread_topics",
                     "badges_cleared", "tail_badges"):
            self.assertIn(name, stat)


class CandidateTitleTest(unittest.TestCase):
    """用户 2026-11-17：`【新音源】憑歌ルク【中二病賛歌】【UTAU】` 的曲名是「中二病賛歌」。"""

    def test_splits_song_and_vocalist(self):
        self.assertEqual(("中二病賛歌", "憑歌ルク"),
                         cp.split_candidate_title("【新音源】憑歌ルク【中二病賛歌】【ＵＴＡu】"))

    def test_leaves_leading_bracketed_titles_alone(self):
        # 前导带括号说明括号里是曲名的一部分，不能当歌姬
        self.assertEqual(("", ""),
                         cp.split_candidate_title("【新音源】今もあなたのために(オリジナル)【阿井植男】"))

    def test_leaves_composite_titles_alone(self):
        self.assertEqual(("", ""),
                         cp.split_candidate_title("【新音源】綿歌チトセ ／ Fire◎Flower 【UTAUカバー】"))

    def test_ignores_titles_without_the_marker(self):
        self.assertEqual(("", ""), cp.split_candidate_title("【UTAU】冬の金魚【揺歌サク】"))

    def test_playlist_uses_the_split_title(self):
        markup = ('<a href="http://www.nicovideo.jp/watch/sm8757272">'
                  '【新音源】憑歌ルク【中二病賛歌】【ＵＴＡu】</a></iframe> 新音源<br>')
        items = cp.parse_playlist(markup)
        self.assertEqual("中二病賛歌", items[0]["title"])
        self.assertEqual("憑歌ルク", items[0]["vocalist"])
        self.assertEqual(cp.TOPIC, items[0]["candidate"])


class MergeRowsTest(unittest.TestCase):
    """用户 2026-12-05（#67 复盘）：卡片行与整页表行并成一行时，表后备行说了算。

    #67 的 Magnet：卡片行读到 `本周 7` + 星間飛行 的 2022/160/16，整页表行是
    `本周 137` + 正确的 216/171/6/2。以前 `_merge_rows()` 按「先到非空」合并，
    错的卡片数字赢了 —— 条目里 Magnet 一直是错的，用户每次手改。
    """

    def test_table_backed_row_wins_numbers_and_rank(self):
        card = {"曲名": "Magnet", "本周": "7", "得点": "2022", "评论": "160"}
        table_row = {"曲名": "Magnet", "本周": "137", "得点": "216", "再生": "171",
                     "_表名次": "137"}
        merged = cp._merge_rows([card, table_row])
        self.assertEqual("216", merged["得点"])
        self.assertEqual("171", merged["再生"])
        self.assertEqual("137", merged["本周"])

    def test_unrelated_table_row_does_not_override(self):
        card = {"曲名": "Magnet", "本周": "7", "得点": "2022"}
        table_row = {"曲名": "星間飛行", "本周": "7", "得点": "2022", "_表名次": "7"}
        merged = cp._merge_rows([card, table_row])
        self.assertEqual("7", merged["本周"])


class RankNumberInheritanceTest(unittest.TestCase):
    """#67（2026-12-05）：卡片标题读花、名次却对得上时，数字不能整行丢掉。

    用户每次都要手补 6/8/11/19/20 名——这些行的卡在画面里读成了 `m.u.` /
    `11話 ｢氷河期｣` / `空` / `ヨーグルト` / `spiritus`，与播放列表标题核对不过，
    `assign()` 跳过 → 数字丢失。
    """

    def test_card_with_numbers_is_adopted_when_rank_is_unambiguous(self):
        items = [item("sm9675262", "m.u.", cp.MAIN, 6)]
        rows = [{"本周": "6", "曲名": "m.u."},
                {"本周": "6", "曲名": "【蟹音ぱん。連続音】m.u.【波音リツ強連続音】",
                 "得点": "2132", "再生": "1014", "评论": "19", "收藏": "55"}]
        merged, stat = cp.align(rows, items)
        row = [r for r in merged if r["id"] == "sm9675262"][0]
        self.assertEqual("2132", row.get("得点"))
        self.assertEqual("1014", row.get("再生"))
        self.assertEqual(1, len(stat.get("adopted") or []))

    def test_two_numbered_cards_are_not_adopted(self):
        """同名列有两张带数字的卡 → 不知道哪张是真的，宁可留空让人核对。"""
        items = [item("sm9675262", "m.u.", cp.MAIN, 6)]
        rows = [{"本周": "6", "曲名": "m.u."},
                {"本周": "6", "曲名": "甲の曲", "得点": "2132"},
                {"本周": "6", "曲名": "乙の曲", "得点": "99"}]
        merged, stat = cp.align(rows, items)
        row = [r for r in merged if r["id"] == "sm9675262"][0]
        self.assertFalse(str(row.get("得点") or "").strip())
        self.assertFalse(stat.get("adopted") or [])

    def test_adoption_needs_a_unique_playlist_rank(self):
        """同一个名次在播放列表里出现两次（数据脏）→ 不认。"""
        items = [item("sm1", "A", cp.MAIN, 6), item("sm2", "B", cp.MAIN, 6)]
        rows = [{"本周": "6", "曲名": "A"}, {"本周": "6", "曲名": "B", "得点": "10"}]
        merged, stat = cp.align(rows, items)
        self.assertFalse(stat.get("adopted") or [])


class DuplicateRowTest(unittest.TestCase):
    """同一个视频出现两行：留数字能对上公式的那一行（#67 的 Magnet）。"""

    def test_the_formula_consistent_row_wins(self):
        good = {"id": "sm9721405", "曲名": "Magnet", "本周": "137", "得点": "216",
                "再生": "171", "评论": "6", "收藏": "2", "评论权重": "0.96"}
        bad = {"id": "sm9721405", "曲名": "Magnet", "本周": "7", "得点": "2022",
               "再生": "171", "评论": "160", "收藏": "16", "评论权重": "0.94"}
        rows = cp._prefer_consistent_rows([bad, good])
        self.assertEqual(1, len(rows))
        self.assertEqual("216", rows[0]["得点"])

    def test_a_filled_row_beats_an_empty_one_when_both_fail(self):
        empty = {"id": "sm1", "得点": "", "再生": "", "评论": "", "收藏": ""}
        filled = {"id": "sm1", "得点": "100", "再生": "80", "评论": "2", "收藏": ""}
        rows = cp._prefer_consistent_rows([empty, filled])
        self.assertEqual("100", rows[0]["得点"])



class MmdCupTest(unittest.TestCase):
    """#66（2026-12-04）：第 4 回 MMD 杯是**独立的节**，6 条整段被丢掉过。

    站上《周刊UTAU排行榜65》的 blog 把 MMD 杯并进番外连续编号，#66 改成独立标签
    `MMD杯1位`…`MMD杯6位`；`label_of` 认不出就把它们记成「主榜、没名次」，最后整段消失。
    """

    def test_mmd_labels_are_recognized(self):
        for label, rank in (("MMD杯1位", 1), ("ＭＭＤ杯6位", 6), ("MMD杯 12位", 12),
                            ("第4回MMD杯1位", 1), ("【第4回MMD杯本選】MMD杯3位", 3)):
            info = cp.label_of(label)
            self.assertEqual(cp.MMD, info.get("section"), label)
            self.assertEqual(cp.TOPIC, info.get("badge"), label)
            self.assertEqual(rank, info.get("rank"), label)

    def test_mmd_does_not_shadow_the_extra_section(self):
        self.assertEqual(cp.EXTRA, cp.label_of("番外1位")["section"])
        self.assertIsNone(cp.label_of("第4回MMD杯")["rank"])   # 只有届数，没有名次

    def test_mmd_items_are_not_main_chart_items(self):
        self.assertFalse(cp._is_main_item(cp.label_of("MMD杯1位")))

    def test_align_keeps_mmd_rows_with_badge(self):
        items = [item("sm9689611", "【第4回MMD杯本選】仮面ライダーデフォ子", cp.MMD, 1,
                      cp.TOPIC),
                 item("sm9688608", "【第4回MMD杯本選】ほめ春香 超陰乱", cp.MMD, 2, cp.TOPIC)]
        rows = [{"本周": "1", "曲名": "仮面ライダーデフォ子", "小节": "MMD杯"},
                {"本周": "2", "曲名": "ほめ春香 超陰乱", "小节": "MMD杯"}]
        merged, _stat = cp.align(rows, items)
        by_id = {row["id"]: row for row in merged}
        self.assertEqual(cp.MMD, by_id["sm9689611"]["小节"])
        self.assertEqual(cp.TOPIC, by_id["sm9689611"]["角标"])
        self.assertEqual("1", by_id["sm9689611"]["本周"])
        self.assertEqual("2", by_id["sm9688608"]["本周"])
        self.assertEqual(cp.MMD, cp._row_group({"小节": "MMD杯"}))

    def test_mmd_duplicate_cards_merge_into_one_row(self):
        """同一张 MMD 卡被读出两个标题时：数字并进已配上的那行，不追加重复行（#66 复盘）。"""
        items = [item("sm9688608", "【第4回MMD杯本選】ほめ春香 超陰乱", cp.MMD, 2, cp.TOPIC)]
        rows = [{"本周": "2", "曲名": "ほめ春香 超陰乱", "小节": "MMD杯"},
                {"本周": "2", "曲名": "ほめ春香 超険乱", "小节": "MMD杯",
                 "得点": 30912, "再生": 17885, "评论": 987, "收藏": 605}]
        merged, _stat = cp.align(rows, items)
        self.assertEqual(1, len(merged))
        row = merged[0]
        self.assertEqual("【第4回MMD杯本選】ほめ春香 超陰乱", row["曲名"])  # 曲名以播放列表为准
        self.assertEqual(30912, row["得点"])                 # 另一张卡的号码补进来
        self.assertEqual("2", row["本周"])

    def test_mmd_leftover_cards_are_dropped_not_kept_as_topic(self):
        """MMD 段的剩余行带 TOPIC 角标，不能被当成「额外 TOPIC 曲」补成重复行。"""
        items = [item("sm9689611", "【第4回MMD杯本選】仮面ライダーデフォ子", cp.MMD, 1, cp.TOPIC)]
        rows = [{"本周": "1", "曲名": "仮面ライダーデフォ子", "小节": "MMD杯",
                 "得点": 31874, "再生": 17334},
                {"本周": "1", "曲名": "仮面ライダーデフォフォ", "小节": "MMD杯", "角标": cp.TOPIC}]
        merged, stat = cp.align(rows, items)
        self.assertEqual(1, len(merged))
        self.assertEqual([], stat["kept_topic"])
        self.assertEqual(31874, merged[0]["得点"])     # 补空字段时原值类型保留


class TopicDuplicateCardTest(unittest.TestCase):
    """#68（2026-12-06）：同一首 TOPIC 曲被读成两个曲名时，不能多补一行影子行。"""

    def test_an_empty_topic_placeholder_is_dropped_when_the_song_is_already_there(self):
        rows = [{"曲名": "自作音源で「ワールドイズマイン」カバー", "本周": "113",
                 "角标": cp.TOPIC, "id": "sm9826598", "得点": "208"},
                {"曲名": "World is mine", "本周": "113", "角标": cp.TOPIC,
                 "备注": "TOPIC名次没读到，请手填"}]
        items = [{"video_id": "sm9826598", "title": "自作音源で「ワールドイズマイン」カバー",
                  "candidate": cp.TOPIC}]
        dropped = cp._prune_topic_placeholders(rows, items)
        self.assertEqual(1, dropped)
        self.assertEqual(1, len(rows))
        self.assertEqual("208", rows[0]["得点"])

    def test_a_duplicate_topic_card_merges_into_the_existing_row(self):
        items = [item("sm9821847", "自己音源に☆宿命☆を歌わせてみた", candidate=cp.TOPIC),
                 item("sm9714253", "矢島美容室", cp.MAIN, 6)]
        rows = [
            {"本周": "97", "曲名": "自己音源に☆宿命☆を歌わせてみた", "角标": cp.TOPIC,
             "得点": 230, "再生": 124, "评论": 7, "收藏": 5},
            # 同一张卡另一批读成「☆歌を…」：以前会再补一行（无 id → 补全报「没找到稿件」）
            {"本周": "97", "曲名": "自己音源に☆宿命☆歌を歌わせてみた", "角标": cp.TOPIC},
        ]
        merged, stat = cp.align(rows, items)
        topics = [row for row in merged if row.get("角标") == "TOPIC"]
        self.assertEqual(1, len(topics), "同一首 TOPIC 曲只应一行")
        self.assertEqual("sm9821847", topics[0]["id"])
        self.assertEqual(230, topics[0]["得点"])
        self.assertEqual([], stat["kept_topic"], "重复卡不能再补成新行")
        self.assertEqual([], stat["dropped_topic"])

    def test_a_topic_card_with_a_main_rank_and_no_candidate_is_dropped(self):
        """名次落在主榜号码、又对不上任何「新音源」候选的 TOPIC 卡是误读（#68 的「手描きは者ニー卿」）。"""
        items = [item("sm9714253", "矢島美容室", cp.MAIN, 6),
                 item("nm9826598", "自作音源で「ワールドイズマイン」カバー",
                      candidate=cp.TOPIC)]
        rows = [{"本周": "5", "曲名": "手描きは者ニー卿", "角标": cp.TOPIC}]
        merged, stat = cp.align(rows, items)
        self.assertEqual([], [row for row in merged if row["曲名"] == "手描きは者ニー卿"])
        self.assertEqual(["手描きは者ニー卿"], stat["dropped_topic"])


class MainRankGarbledCardTest(unittest.TestCase):
    """#68 rank15「ココロ」：卡片标题读成「コロコロ」，名次唯一、数字过等式 → 认它。"""

    def test_a_single_garbled_card_is_adopted_by_its_unique_rank(self):
        items = [item("sm9797821", "ココロ", cp.MAIN, 15)]
        rows = [{"本周": "15", "曲名": "【MMD】重音テト、欲音ルコ、波音リツ、櫻歌ミコで「コロコロ」",
                 "得点": "1245", "再生": "851", "评论": "36", "收藏": "18",
                 "评论权重": "0.94"}]
        merged, stat = cp.align(rows, items)
        row = merged[0]
        self.assertEqual("1245", row["得点"])
        self.assertEqual("851", row["再生"])
        self.assertTrue(stat.get("adopted") or "按名次并数字" in str(row.get("备注") or ""))


class NoteHygieneTest(unittest.TestCase):
    """#68：数字修好后要清掉过期的校验备注；画面真没读到的行要写明。"""

    def test_stale_verification_notes_are_removed_once_numbers_are_fine(self):
        items = [item("sm9791036", "m.u.を歌ってみた", cp.EXTRA, 10)]
        rows = [{"本周": "10", "曲名": "m.u.を歌ってみた", "小节": "番外",
                 "得点": "1229", "再生": "525", "评论": "26", "收藏": "34",
                 "评论权重": "0.92",
                 "备注": "数字没通过校验（得点1229与公式对不上），已保留数字，请核对；"
                         "标题里写着翻唱字样但没标「翻唱」，请核对"}]
        merged, _stat = cp.align(rows, items)
        note = str(merged[0].get("备注") or "")
        self.assertNotIn("数字没通过校验", note)
        self.assertIn("翻唱", note)

    def test_a_main_row_without_any_card_gets_an_explanatory_note(self):
        items = [item("sm9774361", "Still Alive In Love", cp.MAIN, 1)]
        rows, _stat = cp.align([], items, 20)
        self.assertEqual(1, len(rows))
        self.assertIn("画面里没读到", str(rows[0].get("备注") or ""))


if __name__ == "__main__":
    unittest.main()
