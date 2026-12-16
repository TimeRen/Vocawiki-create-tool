"""`utils/vocalist_template.py` 的单测：殿堂页解析、分栏、模板拼接、样式/相关人物继承。

全部 HTTP 都 mock 掉（这一层要求能在终端里跑），真实网络那套由 `.tmp_vt*.py` 那类探针核对。
"""
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from utils import vocalist_template as vt

# —— 站上的真实写法（照 `VOCALOID殿堂曲/2023年投稿` / `VOCALOID神话曲/YouTube投稿/2023年投稿` 抄） ——
HALL_NICO_2023 = """
{{VOCALOID Song Counter|VOCALOID|site=n|rank=1}}
==一览==
{{Temple Song
|color = #39C5BB
|nnd_id = sm41926207
|P主 = {{lj|[[ゆこぴ]]}}
|投稿时间 = 2023-03-15 20:30
|曲目 = [[强风大背头|{{lj|強風オールバック}}]]
|image link = https://example.invalid/a.jpg}}
{{Temple Song
|传说 = 1
|nnd_id = sm1924663
|曲目 = [[把你给碾到哭哦|把你给辗到哭喔♪]](翻)
|image link = https://example.invalid/b.jpg}}
{{Temple Song
|nnd_id = sm999
|曲目 = {{lj|パラオナボーイ}}*
|image link = https://example.invalid/c.jpg}}
"""

HALL_YT_2023 = """
{{Song Honor
|歌手 = 初音未来
|yt_id = tktcOUi-x-A
|P主 = {{lj|[[カニミソP]]}}
|投稿时间 = 2023-02-03 20:07
|条目 = [[细菌污染]]
|image = 细菌污染A.jpg
}}
{{Song Honor
|神话 = 1
|yt_id = mizIaPGNJaE
|條目 = [[Tell Your World]]
}}
"""

HALL_PAGE_2024 = """
{{Temple Song
|曲目 = [[大人渣|{{lj|ド屑}}]]
|nnd_id = sm1}}
{{Temple Song
|传说 = 1
|曲目 = [[大人渣|{{lj|ド屑}}]]
|nnd_id = sm1}}
"""

SONG_PAGE = """{{标题替换|{{lj|強風オールバック}}}}
{{虚拟歌手歌曲荣誉题头|VOCALOID|nrank=2|yrank=4}}
{{VOCALOID Songbox
|image = 强风大背头封面.jpg
|演唱 = [[歌爱雪]]
|歌曲名称 = {{lj|強風オールバック}}<br/>强风大背头
|P主 = {{lj|[[ゆこぴ]]}}
|nnd_id = sm41926207
|nnd_date = 2023-03-15
|yt_id = D6DVTLvOupE
|yt_date = 2023-03-15
}}
《'''{{lj|強風オールバック}}'''》是……
[[分类:使用VOCALOID的歌曲]]
"""

ONLY_YT_PAGE = """{{VOCALOID_Songbox
|演唱 = {{lj|[[歌愛ユキ]]}}
|歌曲名称 = {{lj|此岸花}}
|P主 = {{lj|[[Nejimaki|病みちゃん]]}}
|投稿 =
{{VOCALOID_Songbox/card|yt|N8r4bHSqtPU|2022-03-26|原版|count=11,414|class=deleted}}
{{VOCALOID_Songbox/card|yt|3OudebR5LhM|2022-11-08|重投版|count=1,000+|class=deleted}}
}}
"""

EXISTING_TEMPLATE = """{{#invoke:Nav|box
|name = 歌爱雪
|title = {{coloredlink|#333333|歌爱雪}}
|state = mw-collapsible {{#ifeq:{{{1<noinclude>|uncollapsed</noinclude>}}}|uncollapsed|mw-uncollapsed|mw-collapsed}}
|titlestyle = background:#f38286;color:#333333
|groupstyle = background:#f38286
|evenstyle = background:{{ColorOps|-90|#f38286}}
|list1 = {{#invoke:Nav|box|subgroup
         |titlestyle = background:#f38286;color:#333333
         |groupstyle = text-align:center;background:{{ColorOps|-30|#f38286}};color:#333333
         |title = 相关人物
         |group1 = AH-Software
         |list1 = [[冰山清辉]] • [[miki]] • [[结缘]]
         }}
|list2 = {{#invoke:Nav|box|subgroup
         |title = 歌曲
         |group1 = 传说曲
         |groupstyle = text-align:center;background:{{ColorOps|-30|#f38286}};color:#cccccc
         |list1 = [[Mr.Music]]
         }}
}}<includeonly>{{#if: {{{ nocate | }}} | | {{ac|歌爱雪歌曲}} }}</includeonly><noinclude>[[Category:虚拟歌手模板]]</noinclude>
"""


def _brace_depth(text: str) -> int:
    """`{{ }}` 的配平深度（`{{{…}}}` 这种三联花括号按一层算）—— 不为 0 就是闭合错位。"""
    depth = 0
    index = 0
    while index < len(text):
        if text[index] in "{}":
            end = index
            while end < len(text) and text[end] == text[index]:
                end += 1
            steps = (end - index) // 2
            depth += steps if text[index] == "{" else -steps
            index = end
        else:
            index += 1
    return depth


CARD_ONLY_PAGE = """{{标题替换|{{lj|深海}}}}
{{VOCALOID_Songbox
|image = 深海 ネイル.jpg
|演唱 = [[歌爱雪]]
|歌曲名称 = {{lj|深海}}
|P主 = {{lj|[[たると]]}}
|投稿 = {{VOCALOID Songbox/card|nnd|sm27471201|2015年10月29日}}
}}
"""

# 多版本（`{{tabs}}`）条目：一个版本一个 Songbox，`|演唱 =` 各不同（照 `深海(たると)` 摭）
MULTI_VERSION_PAGE = """{{标题替换|{{lj|深海}}}}
{{tabs
|bt1 = 原版
|tab1 = {{VOCALOID_Songbox
|演唱 = [[初音未来]]
|歌曲名称 = {{lj|深海}}
|P主 = {{lj|[[たると]]}}
|投稿 = {{VOCALOID Songbox/card|nnd|sm13549415|2011年2月10日}}
}}
|bt2 = 歌爱雪
|tab2 = {{VOCALOID_Songbox
|演唱 = [[歌爱雪]]
|歌曲名称 = {{lj|深海}}
|P主 = {{lj|[[たると]]}}
|投稿 = {{VOCALOID Songbox/card|nnd|sm27471201|2015年10月29日}}
}}
}}
"""


def _fact(title, ja="", stations=(), ranks=None, date="", singers=("歌爱雪",), exists=True):
    return vt.SongFact(title=title, exists=exists, is_song=exists, ja=ja or title,
                       stations=tuple(stations), ranks=dict(ranks or {}), date=date,
                       singers=tuple(singers))


# 拆分前的 `Template:歌爱雪`（revid 251675）那种写法：`{{#invoke:Nav|box|subgroup` 套三层，
# 曲目**一条一行**（续行以 `-->` 开头）。照抄几段实写的：翻唱记 `*`、红链、以及站上按
# 「无法收录」处理的裸日文名（`{{lj|パラオナボーイ}}*`）。
OLD_STYLE_TEMPLATE = """{{#invoke:Nav|box
|name = 歌爱雪
|title = {{coloredlink|#333333|歌爱雪}}
|titlestyle = background:#f38286;color:#333333
|groupstyle = background:#f38286
|list1 = {{#invoke:Nav|box|subgroup
         |title = 相关人物
         |group1 = AH-Software
         |list1 = [[冰山清辉]] • <!--
                  -->[[miki]]
         }}
|list2 = {{#invoke:Nav|box|subgroup
         |title = 歌曲
         |group1 = 殿堂曲
         |list1 = {{#invoke:Nav|box|subgroup
                  |group1 = niconico
                  |list1 = {{#invoke:Nav|box|subgroup
                           |group1 = 2014年
                           |list1 = [[凤仙花|{{lj|鳳仙花}}]]* • <!--
                                    -->[[夜晚的梦|{{lj|よるのゆめ}}]]
                           |group2 = 2023年
                           |list2 = {{lj|パラオナボーイ}}* • <!-- Paraona Boy，无法收录。-->
                           }}
                  }}
         |group2 = 其他
         |list2 = {{#invoke:Nav|box|subgroup
                  |group1 = {{mousetext|部分YouTube投稿|指YouTube投稿}}
                  |list1 = [[Five Nights At Freddy's Song]]* • <!--
                           -->[[此岸花]]
                  }}
         }}
}}<includeonly>{{#if: {{{ nocate | }}} | | {{ac|歌爱雪歌曲}} }}</includeonly>"""


def _work(name="歌爱雪", split=False):
    return vt.VocalistWork(name=name, engine="VOCALOID", split=split)


# ============================================================ 殿堂页

class HallTitleTest(unittest.TestCase):
    def test_niconico_year_page(self):
        self.assertEqual({"rank": "殿堂曲", "station": "niconico", "year": "2008"},
                         vt.parse_hall_title("VOCALOID殿堂曲/2008年投稿"))

    def test_youtube_year_page(self):
        self.assertEqual({"rank": "神话曲", "station": "YouTube", "year": "2012"},
                         vt.parse_hall_title("VOCALOID神话曲/YouTube投稿/2012年投稿"))

    def test_bilibili_page_without_year(self):
        self.assertEqual({"rank": "传说曲", "station": "bilibili", "year": ""},
                         vt.parse_hall_title("UTAU传说曲/bilibili投稿"))

    def test_overview_page_is_niconico_without_year(self):
        self.assertEqual({"rank": "殿堂曲", "station": "niconico", "year": ""},
                         vt.parse_hall_title("VOCALOID殿堂曲"))

    def test_unknown_station_and_subpage_are_rejected(self):
        self.assertIsNone(vt.parse_hall_title("VOCALOID殿堂曲/acfun投稿"))
        self.assertIsNone(vt.parse_hall_title("VOCALOID殿堂曲/2008年投稿/doc"))
        self.assertIsNone(vt.parse_hall_title("VOCALOID殿堂曲列表"))


class HallParseTest(unittest.TestCase):
    def test_temple_song_entries(self):
        entries = vt.parse_hall_page("VOCALOID殿堂曲/2023年投稿", HALL_NICO_2023)
        self.assertEqual(3, len(entries))
        self.assertEqual(("强风大背头", "強風オールバック", "殿堂曲", "niconico", "2023"),
                         (entries[0].title, entries[0].ja, entries[0].rank,
                          entries[0].station, entries[0].year))
        # ⚠️ 殿堂页里也列着已经升到传说的歌，靠 `|传说 = 1` 标出来
        self.assertEqual(("把你给碾到哭哦", "传说曲"), (entries[1].title, entries[1].rank))
        # 红链写成裸名字（`{{lj|パラオナボーイ}}*`）也要收
        self.assertEqual(("パラオナボーイ", "殿堂曲"), (entries[2].title, entries[2].rank))

    def test_song_honor_entries_and_traditional_key(self):
        # 整页是神话曲：页面里没有 `|神话 = 1` 的那些也按神话曲算
        entries = vt.parse_hall_page("VOCALOID神话曲/YouTube投稿/2023年投稿", HALL_YT_2023)
        self.assertEqual([("细菌污染", "神话曲"), ("Tell Your World", "神话曲")],
                         [(entry.title, entry.rank) for entry in entries])
        self.assertTrue(all(entry.station == "YouTube" for entry in entries))

    def test_higher_flag_raises_the_page_level(self):
        page = ("{{Song Honor|歌手 = 初音未来|yt_id = a|条目 = [[甲]]}}\n"
                "{{Song Honor|神话 = 1|yt_id = b|條目 = [[乙]]}}\n")
        entries = vt.parse_hall_page("VOCALOID殿堂曲/YouTube投稿/2023年投稿", page)
        self.assertEqual([("甲", "殿堂曲"), ("乙", "神话曲")],
                         [(entry.title, entry.rank) for entry in entries])

    def test_highest_flag_wins(self):
        entries = vt.parse_hall_page("VOCALOID殿堂曲/2024年投稿", HALL_PAGE_2024)
        self.assertEqual(["殿堂曲", "传说曲"], [entry.rank for entry in entries])

    def test_temple_song_with_underscore(self):
        """YouTube 那批页写的是 `{{Temple_Song}}`（**下划线版**）：实测
        `VOCALOID传说曲/YouTube投稿/2023年投稿` 90 个里 89 个是下划线 ——
        不认就会把 YouTube 的传说 / 神话曲整页漏掉。
        """
        page = ("{{Temple_Song\n|yt_id = a\n|投稿时间 = 2023-01-03\n|条目 = [[宇宙船]]\n}}\n"
                "{{Temple_Song\n|神话 = 1\n|yt_id = b\n|條目 = [[Tell Your World]]\n}}\n")
        entries = vt.parse_hall_page("VOCALOID传说曲/YouTube投稿/2023年投稿", page)
        self.assertEqual([("宇宙船", "传说曲", "YouTube"),
                          ("Tell Your World", "神话曲", "YouTube")],
                         [(entry.title, entry.rank, entry.station) for entry in entries])

    def test_hall_page_titles_filters_subpages(self):
        with mock.patch.object(vt.wiki_api, "pages_with_prefix", side_effect=[
                ["VOCALOID殿堂曲", "VOCALOID殿堂曲/2008年投稿", "VOCALOID殿堂曲/2008年投稿/doc"],
                [], [], []]):
            self.assertEqual(["VOCALOID殿堂曲", "VOCALOID殿堂曲/2008年投稿"],
                             vt.hall_page_titles("VOCALOID"))

class FetchHallsTest(unittest.TestCase):
    def test_batches_and_retries_missing_pages(self):
        calls = []
        failed_once = set()

        def fake_fetch(titles, batch=None):
            calls.append(list(titles))
            if "VOCALOID殿堂曲/2007年投稿" in titles and \
                    "VOCALOID殿堂曲/2007年投稿" not in failed_once:
                failed_once.add("VOCALOID殿堂曲/2007年投稿")
                return {title: HALL_NICO_2023 for title in titles
                        if title != "VOCALOID殿堂曲/2007年投稿"}
            return {title: HALL_NICO_2023 for title in titles}

        with mock.patch.object(vt, "hall_page_titles",
                               return_value=["VOCALOID殿堂曲/2023年投稿",
                                             "VOCALOID殿堂曲/2007年投稿"]), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", side_effect=fake_fetch), \
                mock.patch.object(vt.time, "sleep"):
            entries, pages = vt.fetch_halls("VOCALOID")
        self.assertEqual(["VOCALOID殿堂曲/2007年投稿", "VOCALOID殿堂曲/2023年投稿"],
                         sorted(pages))
        self.assertEqual(6, len(entries))                 # 两个页面各 3 条（重试不会重复收）
        self.assertEqual(2, len(calls))                   # 一批一次请求（不是一页一次）

    def test_two_failed_rounds_are_reported(self):
        def always_fail(titles, batch=None):
            return {}

        with mock.patch.object(vt, "hall_page_titles",
                               return_value=["VOCALOID殿堂曲/2023年投稿"]), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", side_effect=always_fail), \
                mock.patch.object(vt.time, "sleep"):
            entries, pages = vt.fetch_halls("VOCALOID")
        self.assertEqual([], pages)
        self.assertEqual([], entries)

    def test_redirect_pages_take_their_station_from_the_target_title(self):
        """`VOCALOID破亿曲` 是**重定向** → `YouTube上播放数量超过1亿的VOCALOID歌曲`：

        站点信息只在目标标题里（原标题里没有 `/YouTube投稿` 那套后缀）——
        不认就会把 YouTube 的破亿曲全算成 niconico，破亿栏也就归错了站点。
        """
        with mock.patch.object(vt, "hall_page_titles", return_value=["VOCALOID破亿曲"]), \
                mock.patch.object(vt.wiki_api, "redirect_targets",
                                  return_value={"VOCALOID破亿曲":
                                                "YouTube上播放数量超过1亿的VOCALOID歌曲"}), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text",
                                  return_value={"VOCALOID破亿曲": HALL_NICO_2023}), \
                mock.patch.object(vt.time, "sleep"):
            entries, _pages = vt.fetch_halls("VOCALOID")
        self.assertTrue(entries)
        self.assertEqual({"YouTube"}, {entry.station for entry in entries})
        self.assertEqual({vt.RANK_BILLION}, {entry.rank for entry in entries})

    def test_billion_title_parsing(self):
        self.assertEqual({"rank": "破亿曲", "station": "YouTube", "year": ""},
                         vt.parse_hall_title(
                             "VOCALOID破亿曲",
                             "YouTube上播放数量超过1亿的VOCALOID歌曲"))
        self.assertEqual("niconico", vt.parse_hall_title("VOCALOID殿堂曲")["station"])


# ============================================================ 条目侧

class HonorRankTest(unittest.TestCase):
    def test_station_ranks(self):
        self.assertEqual({"niconico": 2, "YouTube": 4},
                         vt.honor_ranks("{{虚拟歌手歌曲荣誉题头|VOCALOID|nrank=2|yrank=4}}"))

    def test_zero_and_unknown_are_ignored(self):
        self.assertEqual({}, vt.honor_ranks("{{虚拟歌手歌曲荣誉题头|VOCALOID}}"))
        self.assertEqual({"bilibili": 1},
                         vt.honor_ranks("{{虚拟歌手歌曲荣誉题头|VOCALOID|brank=1|nrank=0}}"))


class SongFactTest(unittest.TestCase):
    def test_stations_dates_singers_ja(self):
        fact = vt.song_fact("强风大背头", SONG_PAGE)
        self.assertTrue(fact.exists)
        self.assertTrue(fact.is_song)
        self.assertEqual(("niconico", "YouTube"), fact.stations)
        self.assertEqual("2023-03-15", fact.date)
        self.assertEqual("2023", fact.year)
        self.assertEqual("強風オールバック", fact.ja)
        self.assertEqual(("歌爱雪",), fact.singers)
        self.assertEqual({"niconico": 2, "YouTube": 4}, fact.ranks)

    def test_card_station_code_is_nnd(self):
        """投稿卡片里的站点码是 `nnd`（实测站上 23 张卡里 15 张是它）——

        不认它的话整首歌就成了「既没有投稿 ID 也没有荣誉题头」（用户 2026-09-30 报的
        `深海(たると)`：站点与栏都定不下来，还被丢进待复核）。
        """
        fact = vt.song_fact("深海(たると)", CARD_ONLY_PAGE)
        self.assertEqual(("niconico",), fact.stations)
        self.assertEqual("2015-10-29", fact.date)
        self.assertEqual("2015", fact.year)

    def test_multi_version_page_picks_the_version_by_singer(self):
        """多版本（`{{tabs}}`）条目按 `|演唱 =` 挑这位歌姬那一版（用户 2026-09-30）：

        实测 `深海(たると)`：原版是初音未来 2011 年、歌爱雪唱的那版 2015 年 ——
        默认取第一个会把年份算成 2011。
        """
        fact = vt.song_fact("深海(たると)", MULTI_VERSION_PAGE, vocalist="歌爱雪")
        self.assertEqual("2015-10-29", fact.date)
        self.assertEqual("2015", fact.year)
        self.assertEqual(("niconico",), fact.stations)
        self.assertEqual(("初音未来", "歌爱雪"), fact.singers)      # 所有版本取并集
        self.assertEqual("2011", vt.song_fact("深海(たると)", MULTI_VERSION_PAGE,
                                              vocalist="初音未来").year)
        # 没给歌姬名（或没命中）就用第一个 Songbox
        self.assertEqual("2011", vt.song_fact("深海(たると)", MULTI_VERSION_PAGE).year)
        self.assertEqual("2011", vt.song_fact("深海(たると)", MULTI_VERSION_PAGE,
                                              vocalist="重音Teto").year)

    def test_the_japanese_name_also_counts(self):
        """`|演唱 =` 只写日文名的也得认（实测歌爱雪 142 个多版本条目里有 34 个是
        `{{lj|[[歌愛ユキ]]}}`，不靠别名表就得靠「第一个恰好是对的」碰运气）。
        """
        text = MULTI_VERSION_PAGE.replace("|演唱 = [[歌爱雪]]", "|演唱 = {{lj|[[歌愛ユキ]]}}")
        fact = vt.song_fact("深海(たると)", text, vocalist="歌爱雪")
        self.assertEqual("2015-10-29", fact.date)
        self.assertEqual("2015", fact.year)
        self.assertTrue(vt.belongs_to(text, "歌爱雪"))
        self.assertFalse(vt.belongs_to(text, "重音Teto"))

    def test_only_youtube_card(self):
        fact = vt.song_fact("此岸花", ONLY_YT_PAGE)
        self.assertEqual(("YouTube",), fact.stations)

    def test_missing_page(self):
        fact = vt.song_fact("没有这条", None)
        self.assertFalse(fact.exists)
        self.assertFalse(fact.is_song)
        self.assertEqual((), fact.stations)

    def test_fetch_facts_retries_missing_texts(self):
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=[{}, {"A": SONG_PAGE}]) as fetch, \
                mock.patch.object(vt.wiki_api, "pages_exist",
                                  return_value={"A": True, "B": False}) as exists:
            facts = vt.fetch_song_facts(["A", "B"])
        self.assertTrue(facts["A"].exists)
        self.assertEqual(2, fetch.call_count)             # 第一趟 + 重抓
        self.assertTrue(exists.called)
        self.assertFalse(facts["B"].exists)               # 真的没有这一页 → 红链

    def test_fetch_facts_treats_unknowable_pages_as_read_failures(self):
        with mock.patch.object(vt.wiki_api, "fetch_pages_text", return_value={}), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}), \
                mock.patch.object(vt, "song_fact") as fact:
            fact.return_value = vt.SongFact(title="A")
            vt.fetch_song_facts(["A"])
        self.assertTrue(fact.return_value.exists)         # 查不出来就别当红链


class BelongsTest(unittest.TestCase):
    def test_singers_field(self):
        self.assertTrue(vt.belongs_to(SONG_PAGE, "歌爱雪"))
        self.assertFalse(vt.belongs_to(SONG_PAGE, "重音Teto"))


# ============================================================ 分栏

class ClassifyTest(unittest.TestCase):
    def test_each_station_keeps_its_own_rank(self):
        """同一首歌在不同站点各算各的（重音Teto/2024 里 催眠者 就是这样）。"""
        work = _work()
        entries = [vt.HallEntry("催眠者", "催眠者", vt.RANK_HALL, "niconico", "2024"),
                   vt.HallEntry("催眠者", "催眠者", vt.RANK_MYTH, "niconico", "2024"),
                   vt.HallEntry("催眠者", "催眠者", "破亿曲", "YouTube", "2024")]
        facts = {"催眠者": _fact("催眠者", stations=("niconico", "YouTube"))}
        vt.classify(work, entries, facts, ["催眠者"])
        song = work.songs[0]
        self.assertEqual("破亿播放曲目", song.rank)
        self.assertEqual([("破亿播放曲目", "YouTube"), ("神话曲", "niconico")], song.places)
        self.assertEqual(("YouTube",), song.stations)
        self.assertEqual("2024", song.year)
        self.assertFalse(song.flag)

    def test_other_rows_split_by_station(self):
        work = _work()
        facts = {"只上YouTube": _fact("只上YouTube", stations=("YouTube",)),
                 "有b站": _fact("有b站", stations=("niconico", "bilibili")),
                 "查不到": _fact("查不到", stations=())}
        vt.classify(work, [], facts, ["只上YouTube", "有b站", "查不到"])
        others = {song.title: song for song in work.songs}
        self.assertEqual(vt.OTHER_YOUTUBE, others["只上YouTube"].other_kind)
        self.assertEqual(vt.OTHER_UNHALL, others["有b站"].other_kind)
        self.assertEqual([("其他", "niconico"), ("其他", "bilibili")], others["有b站"].places)
        self.assertIn("站点与栏都定不下来", others["查不到"].flag)

    def test_hall_pages_win_over_the_honor_header_and_conflicts_are_flagged(self):
        work = _work()
        entries = [vt.HallEntry("强风大背头", "強風オールバック", vt.RANK_HALL, "niconico", "2023")]
        facts = {"强风大背头": _fact("强风大背头", ja="強風オールバック",
                                 stations=("niconico", "YouTube"),
                                 ranks={"niconico": 2, "YouTube": 4}, date="2023-03-15")}
        vt.classify(work, entries, facts, ["强风大背头"])
        song = work.songs[0]
        # 用户 2026-09-30：**以歌曲页面本身数据为准** —— 条目写 niconico=2 档、YouTube=4 档，
        # 殿堂页只说 niconico 是殿堂 → 按条目算，不再丢待复核
        self.assertEqual([("破亿播放曲目", "YouTube"), ("传说曲", "niconico")], song.places)
        self.assertFalse(song.flag)
        self.assertEqual(0, len(work.flags))
        self.assertIn("按条目", song.note)

    def test_honor_header_defines_the_rank_when_the_hall_pages_miss_it(self):
        """殿堂页里没查到的档也由条目定出来 —— 站上没有「破亿曲」页面，破亿只能看题头。

        实测 `Template:重音Teto/2024` 的「破亿播放曲目」栏就是这么来的。
        """
        work = _work()
        facts = {"某曲": _fact("某曲", stations=("niconico", "YouTube"),
                              ranks={"niconico": 2, "YouTube": 4})}
        vt.classify(work, [], facts, ["某曲"])
        song = work.songs[0]
        self.assertEqual([("破亿播放曲目", "YouTube"), ("传说曲", "niconico")], song.places)
        self.assertEqual("荣誉题头", song.source)
        self.assertEqual("", song.kind)                     # 有荣誉栏就不算「其他」的子栏
        self.assertIn("只有条目里写着", song.note)

    def test_classify_uses_the_version_the_singer_sang(self):
        work = _work()
        fact = vt.song_fact("深海(たると)", MULTI_VERSION_PAGE, vocalist="歌爱雪")
        vt.classify(work, [], {"深海(たると)": fact}, ["深海(たると)"])
        song = work.songs[0]
        self.assertEqual("2015", song.year)
        self.assertEqual([("其他", "niconico")], song.places)
        self.assertEqual("", song.flag)

    def test_youtube_hall_songs_are_not_listed(self):
        """**YouTube 的殿堂曲不进模板**（用户 2026-09-30）：站上「殿堂曲」栏只有
        niconico 与 bilibili（`VOCALOID殿堂曲/YouTube投稿` 自己写着不罗列此列表）。
        """
        work = _work()
        entries = [vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "YouTube", "2019"),
                   vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "niconico", "2019")]
        facts = {"某曲": _fact("某曲", stations=("niconico", "YouTube"))}
        vt.classify(work, entries, facts, ["某曲"])
        song = work.songs[0]
        self.assertEqual([("殿堂曲", "niconico")], song.places)
        self.assertIn("YouTube 上的殿堂曲不在模板里列", song.note)

    def test_youtube_only_hall_songs_fall_back_to_other(self):
        work = _work()
        entries = [vt.HallEntry("只发YT", "只发YT", vt.RANK_HALL, "YouTube", "2019")]
        facts = {"只发YT": _fact("只发YT", stations=("YouTube",))}
        vt.classify(work, entries, facts, ["只发YT"])
        song = work.songs[0]
        self.assertEqual([("其他", "YouTube")], song.places)
        self.assertEqual(vt.OTHER_YOUTUBE, song.kind)
        self.assertIn("归入「其他」", song.note)

    def test_matched_by_japanese_name(self):
        work = _work()
        entries = [vt.HallEntry("强风大背头", "強風オールバック", vt.RANK_LEGEND, "niconico", "2023")]
        facts = {"強風オールバック": _fact("強風オールバック", ja="強風オールバック",
                                       stations=("niconico",), date="2023-03-15")}
        vt.classify(work, entries, facts, ["強風オールバック"])
        self.assertEqual("传说曲", work.songs[0].rank)

    def test_a_short_japanese_name_does_not_match_another_song(self):
        """日文名兜底只认「殿堂页本来就拿日文名当标题」的那种（用户 2026-09-30）。

        实测 `歌爱雪` 的 `N(take)`（日文名只有一个字母 `N`）会被按日文名错配到
        `N(水母P)`（另一个人写的另一首歌，日文名恰好也是 `N`）的殿堂记录上 ——
        而站上 `Template:歌爱雪/2012` 是把 `N(take)` 放在「其他」栏的。
        """
        work = _work()
        entries = [vt.HallEntry("N(水母P)", "N", vt.RANK_HALL, "niconico", "2017")]
        facts = {"N(take)": _fact("N(take)", ja="N", stations=("niconico",))}
        vt.classify(work, entries, facts, ["N(take)"])
        self.assertEqual([("其他", "niconico")], work.songs[0].places)

    def test_a_bare_japanese_entry_still_matches(self):
        """殿堂页里写成裸日文名的（`{{lj|パラオナボーイ}}`，标题=日文名）照旧能兜底。"""
        work = _work()
        entries = [vt.HallEntry("パラオナボーイ", "パラオナボーイ", vt.RANK_HALL, "niconico", "2009")]
        facts = {"Paraona Boy": _fact("Paraona Boy", ja="パラオナボーイ",
                                     stations=("niconico",))}
        vt.classify(work, entries, facts, ["Paraona Boy"])
        self.assertEqual([("殿堂曲", "niconico")], work.songs[0].places)

    def test_earliest_year_wins(self):
        work = _work()
        entries = [vt.HallEntry("A", "A", vt.RANK_HALL, "niconico", "2023"),
                   vt.HallEntry("A", "A", vt.RANK_HALL, "niconico", "2022")]
        vt.classify(work, entries, {"A": _fact("A", stations=("niconico",))}, ["A"])
        self.assertEqual("2022", work.songs[0].year)

    def test_missing_entry_is_flagged(self):
        work = _work()
        vt.classify(work, [], {"A": _fact("A", exists=False)}, ["A"])
        self.assertIn("条目不存在（红链）", work.songs[0].flag)


# ============================================================ 翻唱记号 / 红链与「无法收录」

class MultiVersionHonorTest(unittest.TestCase):
    """多版本条目里，殿堂/传说记录写的是**别人的版本** → 这一版按翻唱处理。

    用户 2026-12-13 报的 `Template:SF-A2开发代号miki` rev 298724：
    `[[你不知道的故事/Ciel|君の知らない物語]]` 的传说曲记录写的是 GUMI 版 `sm8899411`，
    miki 版是 `sm9173955` —— 站上把 miki 这版放进「其他」栏并写 `*`。
    """

    PAGE = """{{标题替换|{{lj|君の知らない物語}}}}
{{tabs
|bt1 = 原版
|tab1 = {{VOCALOID_Songbox
|演唱 = [[GUMI]]
|歌曲名称 = {{lj|君の知らない物語}}
|P主 = {{lj|[[Ciel]]}}
|投稿 = {{VOCALOID Songbox/card|nnd|sm8899411|2009年11月23日}}
}}
|bt2 = miki
|tab2 = {{VOCALOID_Songbox
|演唱 = [[SF-A2开发代号miki]]
|歌曲名称 = {{lj|君の知らない物語}}
|P主 = {{lj|[[Ciel]]}}
|投稿 = {{VOCALOID Songbox/card|nnd|sm9173955|2009年12月23日}}
}}
}}
"""

    def test_song_versions_are_split_apart(self):
        versions = vt.song_versions(self.PAGE)
        self.assertEqual(2, len(versions))
        self.assertEqual((("niconico", "sm8899411"),), versions[0].pvs)
        self.assertEqual((("niconico", "sm9173955"),), versions[1].pvs)
        self.assertEqual("2009-12-23", versions[1].date)

    def test_a_honor_won_by_another_version_makes_this_one_a_cover(self):
        work = _work("SF-A2开发代号miki")
        fact = vt.song_fact("君の知らない物語", self.PAGE, vocalist="SF-A2开发代号miki")
        entries = [vt.HallEntry("君の知らない物語", "君の知らない物語", vt.RANK_LEGEND,
                                "niconico", "2009", pvs=(("niconico", "sm8899411"),))]
        vt.classify(work, entries, {"君の知らない物語": fact}, ["君の知らない物語"])
        song = work.songs[0]
        self.assertTrue(song.cover)
        self.assertEqual([("其他", "niconico")], song.places)
        self.assertEqual("2009", song.year)
        self.assertIn("别的版本", song.note)

    def test_a_honor_won_by_this_version_is_kept(self):
        work = _work("SF-A2开发代号miki")
        fact = vt.song_fact("君の知らない物語", self.PAGE, vocalist="SF-A2开发代号miki")
        entries = [vt.HallEntry("君の知らない物語", "君の知らない物語", vt.RANK_LEGEND,
                                "niconico", "2009", pvs=(("niconico", "sm9173955"),))]
        vt.classify(work, entries, {"君の知らない物語": fact}, ["君の知らない物語"])
        song = work.songs[0]
        self.assertFalse(song.cover)
        self.assertEqual([("传说曲", "niconico")], song.places)


class CoverAndRedLinkTest(unittest.TestCase):
    """两件站上一定会写、我们以前会丢掉的东西（用户 2026-10-01）。

    * 「翻唱曲目添加「*」号」：殿堂页写 `(翻)`，模板里写 `*`；
    * 红链与「无法收录」的曲子（`{{假链|条目名|理由}}` / `{{lj|パラオナボーイ}}*`）——
      它们不在 `Category:<歌姬>歌曲` 里，光看分类重建就会整批消失。
    """

    def test_cover_mark_is_read_from_the_hall_page(self):
        page = ("{{Temple Song\n|nnd_id = sm22863738\n|投稿时间 = 2014-02-11\n"
                "|曲目 = [[凤仙花|{{lj|鳳仙花}}]](翻)\n}}\n"
                "{{Temple Song\n|nnd_id = sm1\n|曲目 = [[夜晚的梦]]\n}}\n")
        entries = vt.parse_hall_page("VOCALOID殿堂曲/2014年投稿", page)
        self.assertEqual([True, False], [entry.cover for entry in entries])

    def test_entry_cover_category_marks_a_cover(self):
        """条目分类写着 `[[Category:翻唱歌曲]]`、殿堂页没给 `(翻)` 时也算翻唱。

        实测 `VOCALOIDでニコニコ動画流星群`（2008 传说）殿堂页曲目没有 `(翻)`，
        条目分类是翻唱歌曲，站上 `Template:KAITO/2008` 也给它标 `*`
        （用户 2026-12-15 对照《MEIKO歌曲总表.xlsx》的「翻唱」列）。
        """
        page = ("{{VOCALOID Songbox\n|演唱 = [[MEIKO]]、[[KAITO]]\n"
                "|nnd_id = sm3968759\n|投稿时间 = 2008-08-31\n}}\n"
                "[[Category:翻唱歌曲]]\n")
        fact = vt.song_fact("VOCALOID的niconico动画流星群", page, vocalist="MEIKO")
        self.assertTrue(fact.cover)
        work = _work()
        entries = [vt.HallEntry("VOCALOID的niconico动画流星群", "VOCALOID的niconico动画流星群",
                                vt.RANK_LEGEND, "niconico", "2008")]
        vt.classify(work, entries, {"VOCALOID的niconico动画流星群": fact},
                    ["VOCALOID的niconico动画流星群"])
        self.assertTrue(work.songs[0].cover)

    def test_song_without_the_cover_category_is_not_a_cover(self):
        page = ("{{VOCALOID Songbox\n|演唱 = [[MEIKO]]\n"
                "|nnd_id = sm3968759\n|投稿时间 = 2008-08-31\n}}\n"
                "[[分类:MEIKO歌曲]]\n")
        fact = vt.song_fact("原创曲", page, vocalist="MEIKO")
        self.assertFalse(fact.cover)

    def test_deleted_card_in_another_singers_tab_does_not_count(self):
        """删稿卡片只看这位歌姬自己的 Songbox。

        实测 `番凩`：tab1 是 MEIKO×KAITO 的本曲（活），tab2 是猫村伊吕波的《独凩》
        带 `class=deleted` 卡片 —— 全页扫会把 MEIKO 的本曲也标成删稿。
        """
        page = ("{{tabs\n|bt1 = 番凩\n|tab1 = {{VOCALOID Songbox\n|演唱 = [[MEIKO]]、[[KAITO]]\n"
                "|歌曲名称 = {{ruby|番凩|つがゐこがらし|Ja}}\n"
                "|投稿 = {{VOCALOID Songbox/card|nnd|sm4794708|2008-10-01}}\n}}\n"
                "|bt2 = 独凩\n|tab2 = {{VOCALOID Songbox\n|演唱 = [[猫村伊吕波|猫村いろは]]\n"
                "|歌曲名称 = {{ruby|番凩|独凩|Ja}}\n"
                "|投稿 = {{VOCALOID Songbox/card|nnd|sm12916064|2010-12-02|class=deleted}}\n}}\n"
                "}}\n[[Category:MEIKO歌曲]]\n")
        fact = vt.song_fact("番凩", page, vocalist="MEIKO")
        self.assertFalse(fact.deleted)
        self.assertEqual((), fact.deleted_pvs)
        work = _work()
        entries = [vt.HallEntry("番凩", "番凩", vt.RANK_LEGEND, "niconico", "2008",
                                pvs=(("niconico", "sm4794708"),))]
        vt.classify(work, entries, {"番凩": fact}, ["番凩"])
        self.assertFalse(work.songs[0].deleted)

    def test_deleted_card_in_her_own_songbox_counts(self):
        page = ("{{VOCALOID Songbox\n|演唱 = [[MEIKO]]\n|歌曲名称 = {{lj|忘却心中}}\n"
                "|投稿 = {{VOCALOID Songbox/card|nnd|sm1304245|2007-10-18|class=deleted}}\n"
                "{{VOCALOID Songbox/card|nnd|sm1587618|2007-11-22}}\n}}\n"
                "[[Category:MEIKO歌曲]]\n")
        fact = vt.song_fact("遗忘殉情", page, vocalist="MEIKO")
        self.assertTrue(fact.deleted)
        self.assertEqual(("sm1304245",), fact.deleted_pvs)

    def test_fake_link_entry_keeps_the_japanese_name(self):
        """殿堂页写 `{{假链|Paraona Boy|…}} (翻)` 时：条目名是 `Paraona Boy`、
        日文名在脚注里，而且是「翻唱」+「不给链接」。"""
        page = ("{{Temple Song\n|nnd_id = sm41628309\n|投稿时间 = 2023-01-09 16:23\n"
                "|曲目 = {{假链|Paraona Boy|由于歌词为AI自动生成，不符合收录条件，无法收录。}}"
                " (翻)<ref>《[[パラオナボーイ]]》原稿（sm41628309）已被作者删除。</ref>\n}}\n")
        entry = vt.parse_hall_page("VOCALOID殿堂曲/2023年投稿", page)[0]
        self.assertEqual(("Paraona Boy", "パラオナボーイ"), (entry.title, entry.ja))
        self.assertTrue(entry.cover)
        self.assertTrue(entry.unlinked)

    def test_cover_song_gets_a_star_in_the_list(self):
        """翻唱曲目在曲目后面写 `*`（用户 2026-10-01）—— 记号本身从既有模板的 `*` 来。"""
        work = _work(split=True)
        work.songs = [vt.VocalistSong(title="凤仙花", ja="鳳仙花", year="2014", cover=True,
                                      places=[(vt.RANK_HALL, vt.STATION_NICO)])]
        self.assertIn("{{lj|[[凤仙花|鳳仙花]]*}}", vt._songs_line(work.songs))
        self.assertIn("{{lj|[[凤仙花|鳳仙花]]*}}", vt.build_year_page(work, "2014"))
        self.assertNotIn("*", vt.build_year_page(work, "2013"))      # 别的年份页不受影响

    def test_unlinked_song_is_written_without_a_link(self):
        """站上按「无法收录」处理的曲子：只写日文名，不给链接（旧模板里就是
        `{{lj|パラオナボーイ}}*`）。"""
        work = _work()
        entries = [vt.HallEntry("Paraona Boy", "パラオナボーイ", vt.RANK_HALL, "niconico",
                                "2023", cover=True, unlinked=True)]
        facts = {"Paraona Boy": _fact("Paraona Boy", ja="パラオナボーイ",
                                     stations=("niconico",), date="2023-01-09")}
        vt.classify(work, entries, facts, ["Paraona Boy"])
        song = work.songs[0]
        self.assertTrue(song.unlinked)
        self.assertEqual("{{lj|パラオナボーイ}}", song.link)
        self.assertIn("{{lj|<!--01-09-->パラオナボーイ*}}", vt._songs_line([song]))

    def test_continuation_lines_are_read(self):
        """曲目一条一行，续行以 `-->` 开头 —— 不接回上一条 `|listN` 就会只读到第一首。"""
        entries = vt.template_song_entries(OLD_STYLE_TEMPLATE)
        self.assertEqual(["凤仙花", "夜晚的梦", "パラオナボーイ", "Five Nights At Freddy's Song",
                          "此岸花"], [entry["title"] or entry["ja"] for entry in entries])

    def test_related_people_are_not_taken_as_songs(self):
        entries = vt.template_song_entries(OLD_STYLE_TEMPLATE)
        names = [entry["title"] or entry["ja"] for entry in entries]
        self.assertNotIn("冰山清辉", names)
        self.assertNotIn("miki", names)

    def test_existing_template_positions_are_kept(self):
        entries = {entry["title"] or entry["ja"]: entry
                   for entry in vt.template_song_entries(OLD_STYLE_TEMPLATE)}
        self.assertEqual(("殿堂曲", "niconico", "2014", True),
                         (entries["凤仙花"]["rank"], entries["凤仙花"]["station"],
                          entries["凤仙花"]["year"], entries["凤仙花"]["cover"]))
        self.assertEqual(("殿堂曲", "niconico", "2023", True, True),
                         (entries["パラオナボーイ"]["rank"], entries["パラオナボーイ"]["station"],
                          entries["パラオナボーイ"]["year"], entries["パラオナボーイ"]["cover"],
                          entries["パラオナボーイ"]["unlinked"]))
        # 「其他」栏是平铺的（没有年份小格）：拿不到年份，站点按子栏算
        self.assertEqual(("其他", "YouTube", ""),
                         (entries["Five Nights At Freddy's Song"]["rank"],
                          entries["Five Nights At Freddy's Song"]["station"],
                          entries["Five Nights At Freddy's Song"]["year"]))

    def test_existing_songs_are_carried_over_on_load(self):
        work = _work(split=True)
        work.songs = [vt.VocalistSong(title="夜晚的梦", ja="よるのゆめ", year="2014")]
        pages = {"Template:歌爱雪": OLD_STYLE_TEMPLATE}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        by_title = {song.title or song.ja: song for song in work.songs}
        self.assertTrue(by_title["凤仙花"].cover)                 # 翻唱记号搬过来了
        self.assertEqual([("殿堂曲", "niconico")], by_title["凤仙花"].places)
        self.assertEqual("2014", by_title["凤仙花"].year)
        # 红链与「无法收录」的曲子也搬过来了，而且位置照旧
        self.assertEqual("{{lj|パラオナボーイ}}", by_title["パラオナボーイ"].link)
        self.assertEqual("鳳仙花", by_title["凤仙花"].ja)
        # 没有年份的（旧模板「其他」栏是平铺的）要挂待复核
        self.assertIn("取不到投稿年", by_title["Five Nights At Freddy's Song"].flag)
        # 已经有的歌不会被重复搬一遍
        self.assertEqual(1, len([song for song in work.songs if song.title == "夜晚的梦"]))
        self.assertIn("从既有模板补了", work.summary)

    def test_split_template_falls_back_to_an_earlier_revision(self):
        """主模板已拆成「年份转接行」、里面没有曲目名单时，往前翻最近一版带名单的当「原模板」。

        实测 `Template:歌爱雪` 就是这个情形：拆分后主模板只剩转接行，年份子页里是我们按
        分类生成的名单 —— 手写版里的红链与翻唱得从历史版本里捞回来。
        """
        split_template = ("{{Navbox\n|name = 歌爱雪\n"
                          "|title = {{coloredlink|#333333|歌爱雪}}\n"
                          "|list1 = {{歌爱雪/2014|nocate=1|state=uncollapsed|child|noabove}}\n}}\n")
        work = _work(split=True)
        work.songs = [vt.VocalistSong(title="夜晚的梦", ja="よるのゆめ", year="2014")]
        pages = {"Template:歌爱雪": split_template}
        history = [{"revid": 252330, "content": split_template, "timestamp": "t2",
                    "user": "辅助工具"},
                   {"revid": 251675, "content": OLD_STYLE_TEMPLATE, "timestamp": "t1",
                    "user": "人间百态"}]
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "recent_revision_texts",
                                  return_value=history), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        by_title = {song.title or song.ja: song for song in work.songs}
        self.assertIn("凤仙花", by_title)
        self.assertTrue(by_title["凤仙花"].cover)
        self.assertIn("251675", by_title["凤仙花"].note)      # 说明是从哪一版捞回来的
        self.assertIn("パラオナボーイ", by_title)

    def test_existing_redirect_names_are_matched(self):
        """既有模板里的重定向名（`再见_97` → `再见 97`）不能当成新歌补一遍。"""
        template = ("{{#invoke:Nav|box\n|list1 = {{#invoke:Nav|box|subgroup\n"
                    "|title = 歌曲\n|group1 = 殿堂曲\n|list1 = [[再见_97|Sayonara_97]]\n}}\n}}")
        work = _work()
        work.songs = [vt.VocalistSong(title="再见 97", ja="Sayonara_97", year="2012")]
        pages = {"Template:歌爱雪": template}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets",
                                  return_value={"再见_97": "再见 97"}) as redirects:
            vt.load_existing(work)
        self.assertEqual(["再见 97"], [song.title for song in work.songs])
        redirects.assert_called_once()


# ============================================================ 红链 → VocaDB

class VocadbFillTest(unittest.TestCase):
    """用户 2026-10-01：红链先在 VocaDB 搜原始名补数据（查不到才放复核）；殿堂页里的红链合唱曲
    用 VocaDB 的歌姬名单确认收不收。"""

    def _found(self, **kwargs):
        base = {"name": "某曲", "date": "2018-12-19", "year": "2018", "favorited": 23,
                "rating": 183, "singers": (), "pvs": (("NicoNicoDouga", "sm1"),), "url": ""}
        return {**base, **kwargs}

    def test_red_link_song_gets_its_year_from_vocadb(self):
        work = _work(split=True)
        song = vt.VocalistSong(title="", ja="浮遊月光街", page_exists=False,
                               places=[(vt.RANK_HALL, vt.STATION_NICO)])
        song.flag = ("既有模板里列着这首歌，但分类里没有 —— 按原样搬过来；"
                     "取不到投稿年（拆分成年份子页时要你指定）")
        work.songs = [song]
        work.flags = [{"title": "", "ja": "浮遊月光街", "reason": song.flag,
                       "rank": vt.RANK_HALL, "station": "niconico", "year": ""}]
        with mock.patch.object(vt, "vocadb_song",
                               return_value=self._found(name="浮遊月光街")), \
                mock.patch.object(vt, "play_counts", create=True,
                                  return_value=["nico 1,081,622"]):
            self.assertEqual(0, vt.fill_from_vocadb(work))
        self.assertEqual("2018", song.year)
        self.assertEqual("2018-12-19", song.date)
        self.assertIn("VocaDB", song.note)
        self.assertIn("播放量 nico 1,081,622", song.note)
        self.assertNotIn("取不到投稿年", song.flag)
        self.assertEqual("2018", work.flags[0]["year"])

    def test_play_counts_read_nico_and_bilibili(self):
        payload = mock.Mock()
        payload.raise_for_status = mock.Mock()
        payload.json.return_value = {"code": 0, "data": {"stat": {"view": 987654}}}
        with mock.patch.object(vt.nicolog, "fetch") as fetch, \
                mock.patch("utils.source_filler.bilibili_view",
                           return_value={"stat": {"view": 12345}}), \
                mock.patch("models.video.get_yt_info") as yt, \
                mock.patch.object(vt, "http_get", return_value=payload) as http_get:
            fetch.return_value = mock.Mock(views=1081622)
            yt.return_value = mock.Mock(views=7654321)
            counts = vt.play_counts((("Youtube", "Jhw7Hum-eLw"),
                                     ("Youtube", "kD951HMCT7s"),
                                     ("NicoNicoDouga", "sm34347007"),
                                     ("Bilibili", "BV1Yo4y1Y75k"),
                                     ("Bilibili", "38760155"),
                                     ("NicoNicoDouga", "")))
        self.assertEqual(["YouTube 7,654,321", "nico 1,081,622", "bilibili 12,345"], counts)
        self.assertEqual(1, yt.call_count)                 # 同一站点只查一个 PV
        http_get.assert_not_called()                       # 这条 BV 已经代表 b 站了

    def test_play_counts_accepts_a_numeric_bilibili_aid(self):
        """VocaDB 的 Bilibili PV 有时给的是数字 aid（实测 浮遊月光街 = 38760155）。"""
        payload = mock.Mock()
        payload.raise_for_status = mock.Mock()
        payload.json.return_value = {"code": 0, "data": {"stat": {"view": 224089}}}
        with mock.patch.object(vt, "http_get", return_value=payload) as http_get:
            self.assertEqual(["bilibili 224,089"],
                             vt.play_counts((("Bilibili", "38760155"),)))
        self.assertIn("aid=38760155", http_get.call_args[0][0])

    def test_play_counts_swallow_failures(self):
        with mock.patch.object(vt.nicolog, "fetch", side_effect=RuntimeError("boom")):
            self.assertEqual([], vt.play_counts((("NicoNicoDouga", "sm1"),)))
        self.assertEqual([], vt.play_counts(("Youtube",)))          # 畸形条目不报错

    def test_red_link_choral_song_is_added_when_vocadb_lists_the_singer(self):
        work = _work()
        entries = [vt.HallEntry("白色幸福", "白色幸福", vt.RANK_LEGEND, "bilibili", "2022",
                                singer="初音未来、歌爱雪、VY1、POYOROID")]
        with mock.patch.object(vt.wiki_api, "pages_exist",
                               return_value={"白色幸福": False}), \
                mock.patch.object(vt, "vocadb_song", return_value=self._found(
                    name="白色幸福", date="2022-03-01", year="2022",
                    singers=("初音ミク", "歌愛ユキ"))) as lookup:
            self.assertEqual(1, vt.fill_from_vocadb(work, entries))
        lookup.assert_called_once()
        song = work.songs[0]
        self.assertEqual(("白色幸福", "2022", "传说曲"), (song.title, song.year, song.rank))
        self.assertIn("VocaDB 歌姬名单里有 歌爱雪", song.note)
        self.assertEqual(1, len(work.flags))

    def test_red_link_choral_song_without_our_singer_is_skipped(self):
        work = _work()
        entries = [vt.HallEntry("别人合唱", "别人合唱", vt.RANK_HALL, "bilibili", "2022",
                                singer="初音未来、歌爱雪")]
        with mock.patch.object(vt.wiki_api, "pages_exist",
                               return_value={"别人合唱": False}), \
                mock.patch.object(vt, "vocadb_song", return_value=self._found(
                    name="别人合唱", singers=("初音ミク",))):
            self.assertEqual(0, vt.fill_from_vocadb(work, entries))
        self.assertEqual([], work.songs)

    def test_existing_pages_are_not_looked_up(self):
        """条目已经建好的不走合唱那条路（分类那条路管它们）。"""
        work = _work()
        entries = [vt.HallEntry("已建条目", "已建条目", vt.RANK_HALL, "bilibili", "2022",
                                singer="歌爱雪")]
        with mock.patch.object(vt.wiki_api, "pages_exist",
                               return_value={"已建条目": True}), \
                mock.patch.object(vt, "vocadb_song") as lookup:
            self.assertEqual(0, vt.fill_from_vocadb(work, entries))
        self.assertEqual([], work.songs)
        lookup.assert_not_called()

    def test_lookup_failure_is_swallowed(self):
        work = _work()
        song = vt.VocalistSong(title="查不到的歌", year="", page_exists=False)
        work.songs = [song]
        with mock.patch.object(vt, "vocadb_song", return_value=None):
            self.assertEqual(0, vt.fill_from_vocadb(work))
        self.assertEqual("", song.year)


class RedLinkHallSongTest(unittest.TestCase):
    """用户 2026-10-12：殿堂 / 传说页上的**红链**曲子（条目还没建、殿堂页又没写 `|歌手 =`）也要
    进模板 —— 做法是拿殿堂页给的 PV 编号去 VocaDB 核对该歌姬的曲库
    （`fill_red_links_from_vocadb()`）。实测 `Template:歌爱雪/2010` 的 `炎上的christmas`
    （nnd_id sm13107727）就是这么认出来的。"""

    def setUp(self):
        # 这一组只测「按 PV 编号在 VocaDB 曲库里认」，thumbinfo 兜底那条路不该上网
        self._thumbinfo_patch = mock.patch.object(vt, "_thumbinfo", return_value=None)
        self._thumbinfo_patch.start()
        self.addCleanup(self._thumbinfo_patch.stop)

    PAGE = ("{{Temple Song\n|nnd_id = sm13107727\n"
            "|再生数量 = {{NiconicoCount|id=sm13107727}}\n|P主 = {{lj|かごめP}}\n"
            "|投稿时间 = 2010-12-23 23:01\n|曲目 = [[炎上的christmas]]\n}}\n")

    def _entries(self, page: str = ""):
        return vt.parse_hall_page("VOCALOID殿堂曲/2010年投稿", page or self.PAGE)

    def _catalog(self, **kwargs):
        entry = {"name": "炎上のメリークリスマス", "date": "2010-12-23",
                 "singers": ("歌愛ユキ", "SF-A2 開発コード miki"),
                 "pvs": (("NicoNicoDouga", "sm13107727"), ("Youtube", "aBcD"))}
        return [{**entry, **kwargs}]

    def test_hall_page_keeps_the_pv_ids(self):
        """`|nnd_id` 要收下来（`|再生数量 = {{NiconicoCount|id=…}}` 里那个 id 不算）。"""
        self.assertEqual((("niconico", "sm13107727"),), self._entries()[0].pvs)

    def test_letter_case_of_the_pv_id_does_not_matter(self):
        work = _work()
        entries = [vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "niconico", "2020",
                                pvs=(("niconico", "SM1"),))]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 1, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=[{"name": "某曲", "date": "2020-01-01",
                                                 "singers": ("歌愛ユキ",),
                                                 "pvs": (("NicoNicoDouga", "sm1"),)}]), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, entries))
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], work.songs[0].places)

    def test_matched_by_pv_id_and_added(self):
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists",
                                  return_value=[{"id": 191, "name": "歌愛ユキ"}]) as find, \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=self._catalog()) as catalog, \
                mock.patch.object(vt.wiki_api, "pages_exist",
                                  return_value={"炎上的christmas": False}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, self._entries()))
        find.assert_called_once_with(["歌愛ユキ", "歌爱雪"],
                                     vt._red_link_artist_limit())   # 中文条目名 → 先试日文名
        self.assertEqual(6000, catalog.call_args.kwargs["limit"])   # 配置里最多翻多少首
        song = work.songs[0]
        # 殿堂曲的注释日期取殿堂页的投稿时间（`2010-12-23 23:01`），不是条目/VocaDB 的日期
        # 2026-12-15 起：殿堂页的中文名 `炎上的christmas` 按 VocaDB 的日文原名做红链目标、
        # 显示名也用日文原名（不再写 `[[炎上的christmas|炎上のメリークリスマス]]`）
        self.assertEqual(("炎上のメリークリスマス", "炎上のメリークリスマス", "2010",
                          "2010-12-23 23:01"),
                         (song.title, song.ja, song.year, song.date))
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], song.places)
        self.assertIn("VocaDB", song.note)
        self.assertIn("按日文原名改成", song.note)
        self.assertEqual(1, len(work.flags))                 # 补进来的一律进待复核
        self.assertIn("{{lj|<!--12-23 23:01-->[[炎上のメリークリスマス]]}}",
                      vt._songs_line([song]))

    def test_cover_mark_on_the_matching_entry_is_kept(self):
        """殿堂页这条记录标了 `(翻)`、PV 又对得上她 → 这一版就是她的翻唱，模板里写 `*`。"""
        work = _work()
        entries = self._entries(self.PAGE.replace("|曲目 = [[炎上的christmas]]",
                                                 "|曲目 = [[炎上的christmas]](翻)"))
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=self._catalog()), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            vt.fill_red_links_from_vocadb(work, entries)
        self.assertTrue(work.songs[0].cover)
        self.assertIn("]]*}}", vt._songs_line([work.songs[0]]))

    def test_song_where_the_vocalist_is_not_a_singer_is_skipped(self):
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=self._catalog(singers=("初音ミク",))), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        self.assertEqual([], work.songs)

    def test_entry_with_an_article_is_still_added_with_a_note(self):
        """站上已有条目 ≠ 收过本歌姬：原曲条目在站上、这位歌姬还没收录时照样收（方案 A）。

        实测（用户 2026-12-15）东北切蒲英的 `[[剪切线]](翻)`、`[[吃苹果之歌|まわすんごのうた]]`
        都指向站上已有的原曲条目 —— 旧逻辑 `if exists.get(title): continue` 把它们静默丢掉了。
        这条有 VocaDB 的日文原名，目标是红链 `炎上のメリークリスマス`、备注写明原曲条目已在站上。
        """
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=self._catalog()), \
                mock.patch.object(vt.wiki_api, "pages_exist",
                                  return_value={"炎上的christmas": True}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, self._entries()))
        song = work.songs[0]
        # 站上已有 `炎上的christmas` 这个条目、殿堂页也没给另一个日文写法的二创名 →
        # 保留原条目链接（同曲翻唱），显示名用 VocaDB 的日文原名
        self.assertEqual(("炎上的christmas", "炎上のメリークリスマス"),
                         (song.title, song.ja))
        self.assertTrue(song.page_exists)
        self.assertIn("站上已经有「炎上的christmas」这个条目，但还没收录歌爱雪", song.note)
        self.assertIn("{{lj|<!--12-23 23:01-->[[炎上的christmas|炎上のメリークリスマス]]}}",
                      vt._songs_line([song]))

    def test_songs_already_in_the_work_are_not_looked_up(self):
        """分类 / 既有模板里已经有的曲子不算红链（`known` 里就不该再查一遍）。"""
        work = _work()
        work.songs = [vt.VocalistSong(title="炎上的christmas", ja="炎上のメリークリスマス")]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists") as find:
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        find.assert_not_called()

    def test_entries_without_pv_ids_are_not_looked_up(self):
        """殿堂页没给 PV 编号时无从核对 —— 这一步**只按编号认**，不按歌名猜。"""
        work = _work()
        entries = [vt.HallEntry("红链歌", "红链歌", vt.RANK_HALL, "niconico", "2010")]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists") as find:
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, entries))
        find.assert_not_called()

    def test_turning_the_catalog_off_skips_the_lookup(self):
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=0), \
                mock.patch.object(vt, "_red_link_full_catalog", return_value=False), \
                mock.patch.object(vt.vocadb, "find_artists") as find:
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        find.assert_not_called()

    def test_unknown_artist_or_blocked_vocadb_does_not_break_the_run(self):
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[]), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}), \
                mock.patch.object(vt.vocadb, "artist_catalog") as catalog:
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        catalog.assert_not_called()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists",
                                  side_effect=vt.vocadb.VocadbBlocked("blocked")), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        self.assertEqual([], work.songs)

    def test_song_already_known_under_another_hall_name_is_not_added_twice(self):
        """殿堂页把已建条目换了名字写（实测 `Sing a song` 就是 `Singason`）→ 别再补一条。"""
        work = _work()
        work.songs = [vt.VocalistSong(title="Singason", ja="シンガソン")]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=self._catalog(
                    name="シンガソン")), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, self._entries()))
        self.assertEqual(["Singason"], [song.title for song in work.songs])

    def test_the_same_vocadb_song_under_two_hall_names_is_added_once(self):
        """同一首 VocaDB 曲目在殿堂页上有两个红链名字（`青蓝光芒` / `青く青く光る`）→ 只补一条。"""
        work = _work()
        entries = [vt.HallEntry("青蓝光芒", "青く青く光る", vt.RANK_HALL, "niconico", "2023",
                                page="VOCALOID殿堂曲/2023年投稿",
                                pvs=(("niconico", "sm1"),)),
                   vt.HallEntry("青く青く光る", "青く青く光る", vt.RANK_HALL, "YouTube", "2023",
                                page="VOCALOID殿堂曲/YouTube投稿/2023年投稿",
                                pvs=(("YouTube", "abc"),))]
        catalog = [{"name": "青く青く光る", "id": 12345, "date": "2023-01-01",
                    "singers": ("歌愛ユキ",),
                    "pvs": (("NicoNicoDouga", "sm1"), ("Youtube", "abc"))}]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=catalog), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, entries))
        # 2026-12-15 起目标用 VocaDB 的日文原名（`青蓝光芒` 是殿堂页上的中文写法）
        self.assertEqual(["青く青く光る"], [song.title for song in work.songs])

    def test_youtube_only_temple_red_link_is_not_added(self):
        """只上了 YouTube 殿堂页的红链**不收**（用户 2026-12-14 人工修正 `Template:东北切蒲英`）。

        `攻击战`（攻撃戦だ）/`苏维埃进行曲` 只上了 `NEUTRINO殿堂曲/YouTube投稿`，被
        `_drop_youtube_hall()` 一退再退兜进「其他 → 部分YouTube投稿」；人工把这两行删了，
        因为「其他」栏写明只收 Vocawiki 已有条目、YouTube 殿堂又不列 —— 红链两头都不沾。
        已有条目的 YouTube 殿堂曲（分类那条路）照旧退进「其他」，见
        `test_youtube_only_hall_songs_fall_back_to_other`。
        """
        work = _work()
        entries = [vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "YouTube", "2020",
                                page="VOCALOID殿堂曲/YouTube投稿/2020年投稿",
                                pvs=(("YouTube", "abcd"),))]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 1, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=[{"name": "某曲", "id": 7, "date": "2020-01-01",
                                                 "singers": ("歌愛ユキ",),
                                                 "pvs": (("Youtube", "abcd"),)}]), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(0, vt.fill_red_links_from_vocadb(work, entries))
        self.assertEqual([], work.songs)
        self.assertEqual([], work.flags)
        self.assertIn("只上了 YouTube 殿堂页，站上不列、未收", work.summary)

    def test_youtube_legend_red_link_is_kept(self):
        """YouTube 的**传说曲**（100 万起）站上是列的 → 红链照收。"""
        work = _work()
        entries = [vt.HallEntry("某曲", "某曲", vt.RANK_LEGEND, "YouTube", "2022",
                                page="VOCALOID传说曲/YouTube投稿/2022年投稿",
                                pvs=(("YouTube", "abcd"),))]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 1, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=[{"name": "某曲", "id": 8, "date": "2022-01-01",
                                                 "singers": ("歌愛ユキ",),
                                                 "pvs": (("Youtube", "abcd"),)}]), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, entries))
        self.assertEqual([(vt.RANK_LEGEND, vt.STATION_YOUTUBE)], work.songs[0].places)
        self.assertNotIn("只上了 YouTube 殿堂页", work.summary)

    def test_red_link_keeps_its_niconico_hall_even_with_youtube_hall(self):
        """同一首红链既上了 niconico 殿堂、又上了 YouTube 殿堂 → 留 niconico 殿堂那条，照收。"""
        work = _work()
        entries = [vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "niconico", "2020",
                                page="VOCALOID殿堂曲/2020年投稿",
                                pvs=(("niconico", "sm9"),)),
                   vt.HallEntry("某曲", "某曲", vt.RANK_HALL, "YouTube", "2020",
                                page="VOCALOID殿堂曲/YouTube投稿/2020年投稿",
                                pvs=(("YouTube", "abcd"),))]
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 1, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog",
                                  return_value=[{"name": "某曲", "id": 9, "date": "2020-01-01",
                                                 "singers": ("歌愛ユキ",),
                                                 "pvs": (("NicoNicoDouga", "sm9"),
                                                         ("Youtube", "abcd"))}]), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(1, vt.fill_red_links_from_vocadb(work, entries))
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], work.songs[0].places)

    def test_choral_red_link_only_on_youtube_hall_is_not_added(self):
        """`|歌手 =` 写着她的红链合唱曲，若只上了 YouTube 殿堂页，同样不收。"""
        work = _work()
        entries = [vt.HallEntry("某合唱", "某合唱", vt.RANK_HALL, "YouTube", "2020",
                                page="NEUTRINO殿堂曲/YouTube投稿",
                                singer="歌愛ユキ",
                                pvs=(("YouTube", "abcd"),))]
        found = {"id": 10, "name": "某合唱", "year": "2020", "date": "2020-01-01",
                 "singers": ("歌愛ユキ",), "pvs": (("Youtube", "abcd"),)}
        with mock.patch.object(vt, "vocadb_song", return_value=found), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(0, vt._add_red_link_choral_songs(work, "歌愛ユキ", entries))
        self.assertEqual([], work.songs)
        self.assertIn("合唱红链只上了 YouTube 殿堂页", work.summary)

    def test_fill_from_vocadb_runs_the_hall_lookup_too(self):
        """整条链路：`fill_from_vocadb()` 的第三步就是它。"""
        work = _work()
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists", return_value=[{"id": 191, "name": "歌愛ユキ"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=self._catalog()), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}):
            self.assertEqual(1, vt.fill_from_vocadb(work, self._entries()))
        self.assertEqual(["炎上のメリークリスマス"], [song.title for song in work.songs])
        self.assertIn("VocaDB 核出 1 首红链殿堂 / 传说曲", work.summary)


class AlbumOnlyTest(unittest.TestCase):
    """只收在专辑里的曲子不进模板（用户 2026-10-01）。

    实测 `八十八键的宇宙`：信息框写着 `|收录专辑 = [[SEASIDE SOLILOQUIES]]`，却一个投稿 ID
    都没有 —— 这种「专辑曲」没有自己的投稿页，模板里不该收（与 P主模板的专辑处理一致）。
    """

    ALBUM_PAGE = ("{{VOCALOID Songbox\n|演唱 = [[歌爱雪]]\n"
                  "|歌曲名称 = {{lj|八十八鍵の宇宙}}\n|P主 = [[Orangestar]]\n"
                  "|收录专辑 = [[SEASIDE SOLILOQUIES]]\n}}\n")
    NORMAL_PAGE = ("{{VOCALOID Songbox\n|演唱 = [[歌爱雪]]\n"
                   "|歌曲名称 = {{lj|強風オールバック}}\n|P主 = {{lj|ゆこぴ}}\n"
                   "|收录专辑 = [[专辑名]]\n|nnd_id = sm41926207\n}}\n")

    def test_album_only_page_is_detected(self):
        self.assertTrue(vt.song_fact("八十八键的宇宙", self.ALBUM_PAGE,
                                     vocalist="歌爱雪").album_only)
        # 有投稿 ID 的（专辑只是顺带写着）不算专辑曲
        self.assertFalse(vt.song_fact("强风大背头", self.NORMAL_PAGE,
                                      vocalist="歌爱雪").album_only)

    def test_album_only_song_is_left_out_of_the_template(self):
        work = _work()
        fact = vt.song_fact("八十八键的宇宙", self.ALBUM_PAGE, vocalist="歌爱雪")
        vt.classify(work, [], {"八十八键的宇宙": fact}, ["八十八键的宇宙"])
        self.assertEqual([], work.songs)
        self.assertEqual([], work.flags)

    def test_infobox_song_album_page_is_left_out(self):
        """`Captain little` 那种用的信息框是 `{{Infobox Song}}`（不是 Songbox），同样是专辑曲。"""
        page = ("{{Infobox Song\n|歌曲名={{lj|キャプテンリトル}}<br/>Captain little\n"
                "|演唱=[[IA]]\n|作词={{lj|[[じん]]}}\n"
                "|收录专辑=《'''[[IA THE WORLD ～光～]]'''》\n}}\n")
        fact = vt.song_fact("Captain little", page, vocalist="IA")
        self.assertTrue(fact.is_song)                  # 认得出这是歌曲页
        self.assertTrue(fact.album_only)
        work = vt.VocalistWork(name="IA", engine="VOCALOID")
        vt.classify(work, [], {"Captain little": fact}, ["Captain little"])
        self.assertEqual([], work.songs)

    # 实测 `超次元爱歌`（用户 2026-10-01 报的）：信息框里**没有**「专辑」参数，专辑写在
    # **正文**里（「收录于专辑《未完成エイトビーツ》中」），而原来那个 niconico 投稿
    # （`二次元の女の子に恋をしてしまって辛い…w`）已被作者删除 —— 页面里一个投稿 ID 都没有，
    # 只有专辑版的 `{{music163}}`，同样不该进模板。
    PROSE_ALBUM_PAGE = (
        "{{VOCALOID Songbox\n|image = 未完成エイトビーツ.jpeg\n"
        "|颜色 = #b7d07a; color:#FFF\n|演唱 = [[IA]]\n"
        "|歌曲名称 = {{lj|超次元愛歌}}<br>'''超次元爱歌'''\n|P主 = [[Orangestar]]\n}}\n"
        "《'''{{lj|超次元愛歌}}'''》是[[Orangestar]]创作的[[VOCALOID]]日语原创歌曲，"
        "由[[IA]]演唱，收录于专辑'''{{lj|[[未完成エイトビーツ]]}}'''中。\n"
        "Orangestar曾将本曲以'''二次元の女の子に恋をしてしまって辛い…w '''的歌名投稿至"
        "niconico，后{{黑幕|因其为黑历史而}}删除。\n\n== 歌曲 ==\n'''专辑版'''\n"
        "{{music163|id=31830618}}\n[[Category:IA歌曲]]\n")

    def test_prose_album_page_is_detected(self):
        fact = vt.song_fact("超次元爱歌", self.PROSE_ALBUM_PAGE, vocalist="IA")
        self.assertTrue(fact.is_song)
        self.assertTrue(fact.album_only)

    def test_prose_album_song_is_left_out_of_the_template(self):
        work = _work(name="IA")
        fact = vt.song_fact("超次元爱歌", self.PROSE_ALBUM_PAGE, vocalist="IA")
        vt.classify(work, [], {"超次元爱歌": fact}, ["超次元爱歌"])
        self.assertEqual([], work.songs)
        self.assertEqual([], work.flags)

    def test_hall_song_is_kept_even_when_the_page_mentions_an_album(self):
        """上了殿堂页的歌照样收 —— 条目的信息框漏写投稿 ID 时，年份还能从殿堂页拿到。"""
        entries = [vt.HallEntry(title="超次元爱歌", ja="超次元愛歌", rank=vt.RANK_HALL,
                               station=vt.STATION_NICO, year="2015",
                               page="VOCALOID殿堂曲/2015年投稿")]
        work = _work(name="IA")
        fact = vt.song_fact("超次元爱歌", self.PROSE_ALBUM_PAGE, vocalist="IA")
        vt.classify(work, entries, {"超次元爱歌": fact}, ["超次元爱歌"])
        self.assertEqual(["超次元爱歌"], [song.title for song in work.songs])


class AlbumCreditSingerTest(unittest.TestCase):
    """「演唱」里把她**只写在专辑 / 精选碟**上 → 不算她的曲子（用户 2026-10-01）。

    实测 `黎明与萤火`（`夜明けと蛍`）：条目 `|演唱 = {{lj|[[初音ミク]]}}（投稿）、[[IA]]（IA精选碟）`
    —— IA 只是收了专辑版，没给这首歌投稿；站上 `Template:IA/2014` rev 255012 把它删了
    （我们的工具当时还留着）。反过来，`|演唱 = [[初音ミク]]（投稿）、[[IA]]` 这种正常写法照收。
    """

    PAGE = ("{{VOCALOID Songbox\n|演唱 = {{lj|[[初音ミク]]}}（投稿）、[[IA]]（IA精选碟）\n"
            "|歌曲名称 = {{lj|夜明けと蛍}}\n|P主 = {{lj|[[ナブナ]]}}\n"
            "|nnd_id = sm24626484\n|nnd_date = 2014-11-27\n}}\n")

    def test_album_only_credit_is_recognized(self):
        fact = vt.song_fact("黎明与萤火", self.PAGE, vocalist="IA")
        self.assertEqual(("IA",), fact.album_singers)
        self.assertIn("IA", fact.singers)                  # 「她」还是在演唱那一栏里的

    def test_the_same_writing_without_the_album_note_is_normal(self):
        page = self.PAGE.replace("[[IA]]（IA精选碟）", "[[IA]]")
        fact = vt.song_fact("黎明与萤火", page, vocalist="IA")
        self.assertEqual((), fact.album_singers)

    def test_song_is_dropped_for_that_singer(self):
        fact = vt.song_fact("黎明与萤火", self.PAGE, vocalist="IA")
        entries = [vt.HallEntry(title="黎明与萤火", ja="夜明けと蛍", rank=vt.RANK_LEGEND,
                                station=vt.STATION_NICO, year="2014",
                                page="VOCALOID传说曲/2014年投稿")]
        work = _work(name="IA", split=True)
        vt.classify(work, entries, {"黎明与萤火": fact}, ["黎明与萤火"])
        song = work.songs[0]
        self.assertTrue(song.album_credit)
        self.assertFalse(song.own_version)
        self.assertEqual(["黎明与萤火"], vt.prune_cover_mismatch(work))
        self.assertEqual([], work.songs)
        self.assertEqual(["黎明与萤火"], vt.dropped_titles(work))

    def test_the_other_singer_still_gets_it(self):
        """投稿的那位（初音ミク）照样收 —— 专辑说明只影响她一个。"""
        fact = vt.song_fact("黎明与萤火", self.PAGE, vocalist="初音ミク")
        self.assertEqual(("IA",), fact.album_singers)      # 页面上的事实不变
        work = _work(name="初音ミク", split=True)
        vt.classify(work, [], {"黎明与萤火": fact}, ["黎明与萤火"])
        self.assertEqual(["黎明与萤火"], [song.title for song in work.songs])
        self.assertFalse(work.songs[0].album_credit)


class StationYearTest(unittest.TestCase):
    """一个站一年：各站点只上它**自己投稿那一年**的年份子页（用户 2026-10-01）。

    实测 `六兆年零一夜的故事`：niconico 2012-04-11、YouTube 2013-01-07 —— 站上
    `Template:IA/2012` 只在**神话曲/niconico** 里列它、`Template:IA/2013` 只在
    **神话曲/YouTube** 里列它（用户拿这两页的两个修订指出来的）。以前是「这首歌跨到的
    年份各来一份、每个站点都写一遍」，于是同一首在两个年份页里都挂在两个站下。
    """

    PAGE = ("{{虚拟歌手歌曲荣誉题头|VOCALOID|nrank=3|yrank=3}}\n"
            "{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
            "|歌曲名称 = {{lj|{{lang|ja|六兆年と一夜物語}}}}\n|P主 = {{lj|kemu}}\n"
            "|nnd_id = sm17520464\n|nnd_date = 2012-04-11\n"
            "|yt_id = 8ZIeJR5o5uQ\n|yt_date = 2013-01-07\n}}\n")

    def _work(self):
        fact = vt.song_fact("六兆年零一夜的故事", self.PAGE, vocalist="IA")
        entries = [
            vt.HallEntry(title="六兆年零一夜的故事", ja="六兆年と一夜物語", rank=vt.RANK_MYTH,
                         station=vt.STATION_NICO, year="2012", page="VOCALOID传说曲/2012年投稿"),
            vt.HallEntry(title="六兆年零一夜的故事", ja="六兆年と一夜物語", rank=vt.RANK_MYTH,
                         station=vt.STATION_YOUTUBE, year="2013",
                         page="VOCALOID传说曲/YouTube投稿/2013年投稿")]
        work = _work(name="IA", split=True)
        vt.classify(work, entries, {"六兆年零一夜的故事": fact}, ["六兆年零一夜的故事"])
        return work

    def test_station_dates_are_read_from_the_infobox(self):
        fact = vt.song_fact("六兆年零一夜的故事", self.PAGE, vocalist="IA")
        self.assertEqual({"niconico": "2012", "YouTube": "2013"}, fact.station_years)
        self.assertEqual(("2012", "2013"), fact.years)

    def test_each_place_lands_on_its_own_year(self):
        song = self._work().songs[0]
        self.assertEqual(["2012", "2013"], song.all_years)
        self.assertEqual([(vt.RANK_MYTH, vt.STATION_NICO)], song.places_in("2012"))
        self.assertEqual([(vt.RANK_MYTH, vt.STATION_YOUTUBE)], song.places_in("2013"))
        self.assertEqual("2012", song.year_of(vt.RANK_MYTH, vt.STATION_NICO))
        self.assertEqual("2013", song.year_of(vt.RANK_MYTH, vt.STATION_YOUTUBE))

    def test_the_two_year_pages_differ(self):
        work = self._work()
        page2012, page2013 = vt.build_year_page(work, "2012"), vt.build_year_page(work, "2013")
        for page in (page2012, page2013):
            self.assertIn("六兆年と一夜物語", page)
            self.assertIn("神话曲", page)
        self.assertIn("|group1 = niconico", page2012)
        self.assertNotIn("YouTube", page2012)          # 2013 年的 YouTube 不该出现在 2012 页
        self.assertIn("|group1 = YouTube", page2013)
        self.assertNotIn("niconico", page2013)

    def test_the_writeback_writes_both_year_calls(self):
        """条目里写的是两条调用（站上 `舞蹈着言语的行星` 就是 `{{IA/2019}}` + `{{IA/2021}}`）。"""
        work = self._work()
        self.assertEqual(["IA/2012", "IA/2013"],
                         vt.template_calls_for(work, "六兆年零一夜的故事"))

    def test_revision_style_cards_keep_station_years_for_writeback(self):
        page = ("{{VOCALOID_Songbox\n|演唱 = [[可不]]\n|投稿 =\n"
                "{{VOCALOID Songbox/card|nnd|sm42552106|2023/8/4|class=deleted}}\n"
                "{{VOCALOID Songbox/card|yt|0To1x0BNhBw|2023/8/5|class=deleted}}\n}}")
        fact = vt.song_fact("希望夏天能够延续", page, vocalist="可不")
        self.assertEqual({"niconico": "2023", "YouTube": "2023"}, fact.station_years)
        song = vt.VocalistSong(
            title=fact.title, year=fact.year,
            places=[(vt.RANK_OTHER, vt.STATION_NICO),
                    (vt.RANK_OTHER, vt.STATION_YOUTUBE)],
            place_years={(vt.RANK_OTHER, station): year
                         for station, year in fact.station_years.items()})
        work = vt.VocalistWork(name="可不", split=True, songs=[song])
        self.assertEqual(["可不/2023"], vt.template_calls_for(work, fact.title))

    def test_the_writeback_ignores_years_for_removed_stations(self):
        """移除一个投稿站后，回链不能再带上那个站遗留的年份。"""
        work = self._work()
        song = work.songs[0]
        song.places = [(vt.RANK_MYTH, vt.STATION_NICO)]
        self.assertEqual(["IA/2012"],
                         vt.template_calls_for(work, "六兆年零一夜的故事"))

    def test_unknown_station_year_stays_on_the_earliest_page(self):
        """殿堂页跟信息框都说不出这一站是哪年时 → 只挂在最早那一年，不跨年重复。"""
        song = vt.VocalistSong(title="某曲", ja="某曲", year="2012",
                               places=[(vt.RANK_OTHER, vt.STATION_NICO),
                                       (vt.RANK_OTHER, vt.STATION_BILIBILI)])
        song.place_years[(vt.RANK_OTHER, vt.STATION_NICO)] = "2012"
        song.place_years[(vt.RANK_OTHER, vt.STATION_BILIBILI)] = "2020"
        song.years = ["2012", "2020"]
        self.assertEqual([(vt.RANK_OTHER, vt.STATION_NICO)], song.places_in("2012"))
        self.assertEqual([(vt.RANK_OTHER, vt.STATION_BILIBILI)], song.places_in("2020"))


class CoverYearTest(unittest.TestCase):
    """翻唱曲：**条目「演唱」栏里认不出这位歌姬就整首不收**（用户 2026-10-01）。

    实测（`Template:IA/2012` 的 255000 那笔编辑）：
    * `视力检查` 的条目写的是 `|演唱 = [[Megpoid|GUMI]]`，殿堂页里那两条 `(翻)` 是别人的
      翻唱版 → 站上把它删了；
    * `magnet` 的条目写的是 `|演唱 = [[初音未来]]、[[巡音流歌]]`（原曲）→ 同样删了；
    * 反面例子 `Ave Maria` / `Historia:opening theme`：`|演唱 = [[IA]]` → 留着；
    * `夜咄ディセイブ` 这种条目本来就是这位歌姬唱的，殿堂页里那些 `(翻)` 是**别人翻的**，
      不影响它自己的位置。
    """

    ORIGINAL = vt.HallEntry(title="magnet", ja="magnet", rank=vt.RANK_LEGEND,
                            station=vt.STATION_NICO, year="2009", page="VOCALOID传说曲/2009年投稿")
    COVER = vt.HallEntry(title="magnet", ja="magnet", rank=vt.RANK_HALL,
                         station=vt.STATION_NICO, year="2012", cover=True,
                         page="VOCALOID殿堂曲/2012年投稿")

    # `magnet` / `视力检查` 的条目写的是**原曲**（初音未来 × 巡音流歌 / GUMI）
    OTHER_PAGE = ("{{VOCALOID Songbox\n|演唱 = [[初音未来]]、[[巡音流歌]]\n"
                  "|歌曲名称 = [[magnet]]\n|P主 = {{lj|流星P}}\n"
                  "|nnd_id = sm6909505\n|nnd_date = 2009-05-01\n}}\n")
    IA_PAGE = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
               "|歌曲名称 = [[夜咄ディセイブ]]\n|P主 = {{lj|Jin}}\n"
               "|nnd_id = sm20116702\n|nnd_date = 2013/2/17\n}}\n")

    def _classify(self, entries, page=None, title="magnet", prune=True):
        fact = vt.song_fact(title, page or self.OTHER_PAGE, vocalist="IA")
        work = _work(name="IA", split=True)
        vt.classify(work, entries, {title: fact}, [title])
        if prune:                                  # 剔除在 `load_existing()` 末尾跑（认得出混音版）
            vt.prune_cover_mismatch(work)
        return work.songs

    def test_cover_without_the_singer_is_skipped(self):
        """歌唱栏里是别人（原曲 + 别人的翻唱记录）→ 整首不收。"""
        self.assertEqual([], self._classify([self.ORIGINAL, self.COVER]))

    def test_remix_cover_is_kept(self):
        """混音版（名字里带 Remix / リミックス）在站上是**另一首独立的歌**，照样收。"""
        work = _work(name="IA", split=True)
        song = vt.VocalistSong(title="透明哀歌", ja="透明エレジー -Morimoto hiroCt Remix-",
                              year="2014", cover=True, own_version=False,
                              places=[(vt.RANK_HALL, vt.STATION_NICO)],
                              place_years={(vt.RANK_HALL, vt.STATION_NICO): "2014"})
        work.songs = [song]
        self.assertEqual([], vt.prune_cover_mismatch(work))
        self.assertEqual(["透明哀歌"], [item.title for item in work.songs])

    def test_song_without_any_cover_record_is_kept(self):
        """没有 `(翻)` 记录（就是她自己那首，只是条目漏写投稿 ID）→ 照收。"""
        songs = self._classify([self.ORIGINAL])
        self.assertEqual(1, len(songs))
        self.assertFalse(songs[0].cover)
        self.assertEqual([(vt.RANK_LEGEND, vt.STATION_NICO)], songs[0].places)
        self.assertEqual(["2009"], songs[0].all_years)

    def test_skipped_covers_are_not_imported_back_from_the_existing_template(self):
        """既有页面里还写着它时也不能按「以模板为准」搬回来。"""
        work = _work(name="IA", split=True)
        work.skipped_covers = ["magnet"]
        page = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = niconico\n|list1 = [[magnet]]*{{W}}<!--\n"
                "          -->[[Ave Maria]]*\n  }}\n}}\n")
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2012": page}, ["2012"])
        titles = [song.title for song in work.songs]
        self.assertNotIn("magnet", titles)
        self.assertIn("Ave Maria", titles)                     # 别的照旧搬

    def test_own_version_ignores_other_peoples_covers(self):
        """条目本来就是这位歌姬唱的（`夜咄ディセイブ`）→ 殿堂页里那些 `(翻)` 是别人翻的，不算。"""
        entry = vt.HallEntry(title="夜谈欺骗", ja="夜咄ディセイブ", rank=vt.RANK_LEGEND,
                             station=vt.STATION_NICO, year="2013",
                             page="VOCALOID传说曲/2013年投稿")
        other = vt.HallEntry(title="夜谈欺骗", ja="夜咄ディセイブ", rank=vt.RANK_HALL,
                             station=vt.STATION_NICO, year="2015", cover=True,
                             page="VOCALOID殿堂曲/2015年投稿")
        song = self._classify([entry, other], page=self.IA_PAGE, title="夜谈欺骗")[0]
        self.assertFalse(song.cover)
        self.assertEqual([(vt.RANK_LEGEND, vt.STATION_NICO)], song.places)
        self.assertEqual(["2013"], song.all_years)

    def test_cover_with_the_singer_is_kept(self):
        """`Ave Maria` 那种：条目 `|演唱 = [[IA]]` + 殿堂页里带 `(翻)` → 留着，按条目的年份。"""
        page = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n|歌曲名称 = [[Ave Maria]]\n"
                "|P主 = {{lj|kz}}\n|nnd_id = sm17083937\n|nnd_date = 2012-02-10\n}}\n")
        entry = vt.HallEntry(title="Ave Maria", ja="Ave Maria", rank=vt.RANK_HALL,
                             station=vt.STATION_NICO, year="2012", cover=True,
                             page="VOCALOID殿堂曲/2012年投稿")
        song = self._classify([entry], page=page, title="Ave Maria")[0]
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], song.places)
        self.assertEqual(["2012"], song.all_years)


class CoverExistingPlaceTest(unittest.TestCase):
    """既有年份子页里校对过的翻唱位置优先（`_merge_existing_songs()`）。"""

    def test_existing_year_page_placement_wins_for_covers(self):
        work = _work(name="IA", split=True)
        song = vt.VocalistSong(title="magnet", ja="magnet", year="2009",
                               places=[(vt.RANK_LEGEND, vt.STATION_NICO)],
                               place_years={(vt.RANK_LEGEND, vt.STATION_NICO): "2009"},
                               years=["2009"], source="殿堂页")
        work.songs = [song]
        page = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = niconico\n|list1 = [[magnet]]*\n  }}\n}}\n")
        texts = {"Template:IA/2012": page}
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, texts, ["2012"])
        self.assertTrue(song.cover)
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], song.places)
        self.assertEqual(["2012"], song.all_years)
        self.assertEqual("2012", song.year_of(vt.RANK_HALL, vt.STATION_NICO))

    def test_non_cover_songs_keep_our_placement(self):
        work = _work(name="IA", split=True)
        song = vt.VocalistSong(title="某曲", ja="某曲", year="2013",
                               places=[(vt.RANK_MYTH, vt.STATION_YOUTUBE)],
                               place_years={(vt.RANK_MYTH, vt.STATION_YOUTUBE): "2013"},
                               years=["2013"])
        work.songs = [song]
        page = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = niconico\n|list1 = [[某曲]]\n  }}\n}}\n")
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2012": page}, ["2012"])
        self.assertFalse(song.cover)                            # 不是翻唱就不动位置
        self.assertEqual([(vt.RANK_MYTH, vt.STATION_YOUTUBE)], song.places)


class DuplicateEntryTest(unittest.TestCase):
    """同一首曲子在同一个格子里只列一次（用户 2026-10-01 手工删过 `Template:IA/2012` 里重复的
    `视力检查` / `Historia:opening theme`）。

    来源：既有页面里同一首歌可能在**两张年份子页**上各写了一遍 —— 采下来的位置不去重，
    页面上就会列两遍。
    """

    PAGE = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
            "    |group1 = niconico\n|list1 = {{lj|[[视力检查|シリョクケンサ]]}}*\n  }}\n}}\n")

    def test_places_are_deduped_by_place(self):
        work = _work(name="IA", split=True)
        song = vt.VocalistSong(title="视力检查", ja="シリョクケンサ", year="2012",
                               places=[(vt.RANK_HALL, vt.STATION_NICO)],
                               place_years={(vt.RANK_HALL, vt.STATION_NICO): "2012"},
                               years=["2012"], cover=True)
        work.songs = [song]
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2011": self.PAGE,
                                            "Template:IA/2012": self.PAGE}, ["2011", "2012"])
        self.assertEqual([(vt.RANK_HALL, vt.STATION_NICO)], song.places)

    def test_render_never_lists_a_song_twice_in_one_cell(self):
        song = vt.VocalistSong(title="某曲", ja="某曲", year="2012",
                               places=[(vt.RANK_HALL, vt.STATION_NICO)],
                               place_years={(vt.RANK_HALL, vt.STATION_NICO): "2012"})
        page = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = niconico\n|list1 = [[某曲]]\n  }}\n}}\n")
        work = _work(name="IA", split=True)
        work.songs = [song]
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2012": page}, ["2012"])
        work.songs = [song, song]                  # 同一首歌被收了两遍
        text = vt.build_year_page(work, "2012")
        self.assertEqual(1, text.count("[[某曲"))


class SecondaryCreationTest(unittest.TestCase):
    """条目「== 二次创作 ==」段落里点到这位歌姬 → 收，链接挂 `#二次创作`（用户 2026-10-01）。

    实测 `胸部××××`：信息框 `|演唱 = [[初音未来]]`，但「二次创作」那段写着
    「由[[初音ミク]]…，[[IA]]，IA（Rock），[[GUMI]]…演唱」→ 站上 `Template:IA/2023` 里
    写的是 `{{lj|[[胸部××××#二次创作|胸部××××]]}}*`；
    `视力检查` / `magnet` 的那一段里没有 IA → 整首不收。
    """

    PAGE = ("{{VOCALOID Songbox\n|演唱 = [[初音未来]]\n"
            "|歌曲名称 = {{lj|おっぱい××××}}\n|P主 = {{lj|CヰEL}}\n"
            "|nnd_id = sm36746450\n|nnd_date = 2020-07-19\n}}\n"
            "\n== 二次创作 ==\n"
            "由[[初音ミク]]（Sweet），[[IA]]，IA（Rock），[[GUMI]]演唱的版本。\n"
            "{{bv|BV1v54y1w7qt}}\n\n== 注释 ==\n{{reflist}}\n")
    PLAIN_PAGE = ("{{VOCALOID Songbox\n|演唱 = [[Megpoid|GUMI]]\n"
                  "|歌曲名称 = {{lj|シリョクケンサ}}\n|nnd_id = sm15230821\n"
                  "|nnd_date = 2011-08-06\n}}\n"
                  "\n== 二次创作 ==\n'''DECO*27 ver.'''\n"
                  "{{VOCALOID Small Songbox\n|演唱 = [[Megpoid|GUMI]]\n}}\n")

    ENTRY = vt.HallEntry(title="胸部××××", ja="胸部××××", rank=vt.RANK_HALL,
                         station=vt.STATION_BILIBILI, year="2023", cover=True,
                         page="VOCALOID殿堂曲/bilibili投稿/2023年投稿")

    def test_secondary_section_names_the_singer(self):
        fact = vt.song_fact("胸部××××", self.PAGE, vocalist="IA")
        self.assertTrue(fact.secondary)
        self.assertFalse(vt.song_fact("视力检查", self.PLAIN_PAGE, vocalist="IA").secondary)

    def test_song_is_kept_with_the_anchor(self):
        fact = vt.song_fact("胸部××××", self.PAGE, vocalist="IA")
        work = _work(name="IA", split=True)
        vt.classify(work, [self.ENTRY], {"胸部××××": fact}, ["胸部××××"])
        self.assertEqual([], vt.prune_cover_mismatch(work))       # 不收的会被剔掉 → 空表
        song = work.songs[0]
        self.assertEqual("二次创作", song.anchor)
        self.assertTrue(song.cover)
        # 锚点挂在链接上（显示名照站上惯例用日文名；站上那一格写的是 `[[胸部××××#二次创作|胸部××××]]`）
        self.assertTrue(song.link.startswith("{{lj|[[胸部××××#二次创作|"), song.link)
        self.assertTrue(song.link.endswith("]]}}"), song.link)

    def test_section_without_the_singer_is_still_dropped(self):
        fact = vt.song_fact("视力检查", self.PLAIN_PAGE, vocalist="IA")
        work = _work(name="IA", split=True)
        entry = vt.HallEntry(title="视力检查", ja="シリョクケンサ", rank=vt.RANK_LEGEND,
                             station=vt.STATION_NICO, year="2012", cover=True,
                             page="VOCALOID传说曲/2012年投稿")
        vt.classify(work, [entry], {"视力检查": fact}, ["视力检查"])
        self.assertEqual(["视力检查"], vt.prune_cover_mismatch(work))
        self.assertEqual([], work.songs)

    def test_anchor_from_the_existing_page_is_kept(self):
        """既有页面里已经是 `[[胸部××××#二次创作|胸部××××]]` → 再生成时别写成 `#二次创作#二次创作`。"""
        page = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = bilibili\n"
                "    |list1 = {{lj|[[胸部××××#二次创作|胸部××××]]}}*\n  }}\n}}\n")
        entries = vt.template_song_entries(page, default_year="2023")
        self.assertEqual(("胸部××××", "二次创作"), (entries[0]["title"], entries[0]["anchor"]))
        work = _work(name="IA", split=True)
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2023": page}, ["2023"])
        self.assertEqual("{{lj|[[胸部××××#二次创作|胸部××××]]}}*", work.songs[0].link + "*")


class RemixEntryTitleTest(unittest.TestCase):
    """混音版曲目的条目名写 `<原曲>/<remixer>`（用户 2026-10-01 的 `Template:IA/2014` 修订）。

    实测：`{{lj|[[Antibeat|アンチビート／DIVELA REMIX]]}}*` →
    `{{lj|[[Antibeat/DIVELA|アンチビート／DIVELA REMIX]]}}*`（254876），
    `ロストワンの号哭／DIVELA REMIX` → `Lost one的号哭/DIVELA`。
    """

    TEMPLATE = ("{{Navbox\n|group1 = 殿堂曲\n|list1 = {{Navbox subgroup\n"
                "    |group1 = niconico\n"
                "    |list1 = {{lj|[[Antibeat|アンチビート／DIVELA REMIX]]}}*{{W}}<!--\n"
                "          -->{{lj|[[Lost one的号哭|ロストワンの号哭／DIVELA REMIX]]}}*{{W}}<!--\n"
                "          -->{{lj|[[透明哀歌|透明エレジー -Morimoto hiroCt Remix-]]}}*\n"
                "  }}\n}}\n")

    def _songs(self):
        work = _work(name="IA", split=True)
        with mock.patch("utils.wiki_api.redirect_targets", return_value={}):
            vt._merge_existing_songs(work, {"Template:IA/2014": self.TEMPLATE}, ["2014"])
        return work.songs

    def test_remix_gets_the_subpage_title(self):
        titles = [song.title for song in self._songs()]
        self.assertIn("Antibeat/DIVELA", titles)
        self.assertIn("Lost one的号哭/DIVELA", titles)
        self.assertIn("透明哀歌", titles)          # 连字符写法（`-X Remix-`）站上没改，不动

    def test_display_name_and_marks_are_kept(self):
        song = next(item for item in self._songs() if item.title == "Antibeat/DIVELA")
        self.assertEqual("アンチビート／DIVELA REMIX", song.ja)   # 显示还是原样
        self.assertTrue(song.cover)                               # `*` 保留
        self.assertEqual("2014", song.year)
        self.assertEqual("{{lj|[[Antibeat/DIVELA|アンチビート／DIVELA REMIX]]}}*", song.link + "*")

    def test_plain_titles_are_untouched(self):
        self.assertEqual("Antibeat", vt._remix_entry_title("Antibeat", "アンチビート"))
        self.assertEqual("某曲", vt._remix_entry_title("某曲", "某曲"))


class CategoryRereadTest(unittest.TestCase):
    """分类成员比上次少就读重一次（用户 2026-10-01）。

    实测 `Category:IA歌曲` 偶尔只回 512 条（应为 514），`magnet` 就这样漏过一次。
    """

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        vt._category_cache = {}
        self.addCleanup(setattr, vt, "_category_cache", None)
        self.path = mock.patch.object(vt, "get_output_path",
                                      return_value=self.folder.name)
        self.path.start()
        self.addCleanup(self.path.stop)

    def _read(self, *results):
        with mock.patch.object(vt.wiki_api, "category_members",
                               side_effect=list(results)) as fetch:
            titles = vt.fetch_category_titles("Category:IA歌曲", 2500)
        return titles, fetch

    def test_shorter_list_is_read_again(self):
        """上次那趟里还有 `magnet`，这次没读到 → 重读一次把它找回来。"""
        vt._category_cache = {"Category:IA歌曲": ["A", "B", "magnet"]}
        titles, fetch = self._read(["A", "B"], ["A", "B", "magnet"])
        self.assertEqual(["A", "B", "magnet"], titles)
        self.assertEqual(2, fetch.call_count)

    def test_full_list_is_not_read_twice(self):
        vt._category_cache = {"Category:IA歌曲": ["A", "B"]}
        titles, fetch = self._read(["A", "B"])
        self.assertEqual(["A", "B"], titles)
        self.assertEqual(1, fetch.call_count)

    def test_真被移出分类时保留新结果(self):
        vt._category_cache = {"Category:IA歌曲": ["A", "B", "C"]}
        titles, fetch = self._read(["A", "B"], ["A", "B"])
        self.assertEqual(["A", "B"], titles)          # 重读后还是少 → 旧的就不要了
        self.assertEqual(2, fetch.call_count)

    def test_名单写进缓存文件(self):
        self._read(["A", "B"])
        with io.open(Path(self.folder.name) / vt.CATEGORY_CACHE_NAME, encoding="utf-8") as fh:
            saved = json.loads(fh.read())
        self.assertEqual(["A", "B"], saved["Category:IA歌曲"])


class SongNameCleaningTest2(unittest.TestCase):
    """信息框里 `|歌曲名称 =` 的别名串要剥干净（用户 2026-10-01 的 `Template:IA/2013` 修订）。"""

    def test_slash_alias_chain_is_cut(self):
        """`'''夜咄ディセイブ'''/夜咄Deceive/夜谈欺骗` → `夜咄ディセイブ`。"""
        page = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
                "|歌曲名称 = '''夜咄ディセイブ'''/夜咄Deceive/夜谈欺骗<br />"
                "'''09:{{lj|目を欺く話}}(欺骗双目的故事)'''\n"
                "|nnd_id = sm20116702\n|nnd_date = 2013/2/17\n}}\n")
        self.assertEqual("夜咄ディセイブ", vt.song_fact("夜谈欺骗", page, vocalist="IA").ja)

    def test_ascii_alias_chain_is_cut_too(self):
        """`マトリョシカ/Matryoshka` → `マトリョシカ`（`前线` 那一类的中英混排也一样）。"""
        page = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
                "|歌曲名称 = {{lj|マトリョシカ/Matryoshka}}\n|nnd_id = sm11784443\n"
                "|nnd_date = 2010-08-19\n}}\n")
        self.assertEqual("マトリョシカ", vt.song_fact("俄罗斯套娃", page, vocalist="IA").ja)

    def test_bracket_alias_before_the_slash_cut(self):
        """`{{lj|如月アテンション}}(如月Attention/如月专注)`：括号里的斜杠不能先切。"""
        page = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
                "|歌曲名称 = '''{{lj|如月アテンション}}'''(如月Attention/如月专注)\n"
                "|nnd_id = sm17814127\n|nnd_date = 2012-05-27\n}}\n")
        self.assertEqual("如月アテンション", vt.song_fact("如月专注", page, vocalist="IA").ja)

    def test_lang_ja_wrapper_is_unwrapped(self):
        """`{{lj|{{lang|ja|六兆年と一夜物語}}}}` → `六兆年と一夜物語`。"""
        page = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
                "|歌曲名称 = {{lj|{{lang|ja|六兆年と一夜物語}}}}\n|nnd_id = sm17520464\n"
                "|nnd_date = 2012-04-11\n}}\n")
        self.assertEqual("六兆年と一夜物語", vt.song_fact("六兆年零一夜的故事", page,
                                                        vocalist="IA").ja)


class LinksTemplateTest(unittest.TestCase):
    """站上把一长串曲目打包的 `{{Links|条目{{!}}日文|条目2}}` 要摊开。

    实测 `Template:IA`：不摊开的话整串被当成一首曲子 —— 认不出名字、又跟分类里同一首歌
    对不上号，于是 `六兆年と一夜物語` 会被当成新歌补一遍并丢进人工复核（用户 2026-10-01）。
    """

    TEMPLATE = ("{{Navbox\n|list1 = {{Navbox subgroup\n|title = 歌曲\n|group1 = 神话曲\n"
                "|list1 = {{lj|{{Links|六兆年零一夜的故事{{!}}六兆年と一夜物語|"
                "明日的夜空哨戒班{{!}}アスノヨゾラ哨戒班}}}}\n}}\n}}")

    def test_links_template_is_expanded(self):
        entries = vt.template_song_entries(self.TEMPLATE)
        self.assertEqual([("六兆年零一夜的故事", "六兆年と一夜物語"),
                          ("明日的夜空哨戒班", "アスノヨゾラ哨戒班")],
                         [(entry["title"], entry["ja"]) for entry in entries])

    def test_expanded_songs_match_the_category(self):
        work = _work(name="IA")
        work.songs = [vt.VocalistSong(title="六兆年零一夜的故事", ja="六兆年と一夜物語",
                                      year="2012")]
        pages = {"Template:IA": self.TEMPLATE}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        titles = sorted(song.title for song in work.songs)
        self.assertEqual(["六兆年零一夜的故事", "明日的夜空哨戒班"], titles)
        self.assertEqual(1, len([song for song in work.songs
                                 if song.title == "六兆年零一夜的故事"]))
        self.assertFalse([flag for flag in work.flags if "六兆年" in str(flag.get("title"))])

    def test_html_header_row_is_not_taken_as_a_song(self):
        """模板里手写的 HTML 表头不是曲目（用户 2026-10-01 在人工复核里看到的那条空白条目）。

        实测 `Template:IA`：`<tr><th class="mw-customtoggle-1 navbox-title" …>其他歌曲
        <sub>(点击展开)</sub></th></tr><!-- 此处按条目首字添加未殿堂的已创建条目的歌曲`
        夹在曲目行中间，旧代码把它当一首无名曲子 → 复核弹窗里就是一条空白标题 +「取不到投稿年」。
        """
        template = ("{{Navbox\n|list1 = {{Navbox subgroup\n|title = 歌曲\n|group1 = 殿堂曲\n"
                    "|list1 = [[某曲]]{{W}}<!--\n"
                    " <tr><th class=\"mw-customtoggle-1 navbox-title\" style=\"cursor:pointer;\">"
                    "其他歌曲<sub>(点击展开)</sub></th></tr><!-- 此处按条目首字添加"
                    "未殿堂的已创建条目的歌曲\n"
                    "-->[[另一曲]]\n}}\n}}")
        entries = vt.template_song_entries(template)
        self.assertEqual(["某曲", "另一曲"],
                         [entry["title"] or entry["ja"] for entry in entries])

    def test_template_only_song_without_a_year_is_still_flagged(self):
        work = _work(name="IA")
        pages = {"Template:IA": self.TEMPLATE}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        self.assertTrue(all("取不到投稿年" in song.flag for song in work.songs))


class ExtraGroupsTest(unittest.TestCase):
    """拆分子页后，主模板里「演唱会 / 官方专辑」这两栏要保留（用户 2026-10-01）。"""

    TEMPLATE = ("{{#invoke:Nav|box\n|title = IA\n"
                "|list1 = {{#invoke:Nav|box|subgroup\n"
                "         |title = 相关人物\n         |list1 = [[じん]]\n         }}\n"
                "|list2 = {{#invoke:Nav|box|subgroup\n"
                "         |title = 演唱会\n         |list1 = [[IA 1st LIVE]]\n         }}\n"
                "|list3 = {{#invoke:Nav|box|subgroup\n"
                "         |title = 官方专辑\n         |list1 = [[IA THE WORLD]]\n         }}\n"
                "|list4 = {{#invoke:Nav|box|subgroup\n"
                "         |title = 歌曲\n         |list1 = [[某曲]]\n         }}\n}}")

    def test_extra_groups_are_inherited_and_rendered(self):
        work = vt.VocalistWork(name="IA", engine="VOCALOID", split=True)
        work.songs = [vt.VocalistSong(title="某曲", year="2012",
                                      places=[(vt.RANK_HALL, vt.STATION_NICO)])]
        pages = {"Template:IA": self.TEMPLATE}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        self.assertEqual(["演唱会", "官方专辑"], [title for title, _block in work.extra_groups])
        text = vt.build_main_template(work)
        self.assertIn("|title = 演唱会", text)
        self.assertIn("|title = 官方专辑", text)
        self.assertIn("{{IA/2012|nocate=1", text)


# ============================================================ 上标（`<sup>CeVIO</sup>`）

class SuperScriptTest(unittest.TestCase):
    """曲目后面的上标要保留（用户 2026-10-01：拆 `Template:IA` 时那些 CeVIO 版的上标）。

    站上写法：`[[脑内disco|ノウナイディスコ]]<sup>CeVIO</sup>`、
    `[[鸟之诗|鳥之詩]]<sup>CeVIO</sup>*`（上标在 `*` **前面**）。
    """

    TEMPLATE = ("{{Navbox\n|list1 = {{Navbox subgroup\n|title = 歌曲\n|group1 = 殿堂曲\n"
                "|list1 = [[脑内disco|ノウナイディスコ]]<sup>CeVIO</sup> • <!--\n"
                "         -->[[鸟之诗|鳥之詩]]<sup>CeVIO</sup>* • <!--\n"
                "         -->[[普通歌|普通歌]]\n}}\n}}")

    def test_superscript_is_parsed_from_the_existing_template(self):
        entries = {entry["title"]: entry for entry in vt.template_song_entries(self.TEMPLATE)}
        self.assertEqual("CeVIO", entries["脑内disco"]["engine"])
        self.assertEqual("", entries["普通歌"]["engine"])
        self.assertTrue(entries["鸟之诗"]["cover"])          # 上标 + `*` 同时有

    def test_superscript_is_carried_over_and_rendered_before_the_star(self):
        work = _work(name="IA")
        work.songs = [vt.VocalistSong(title="鸟之诗", ja="鳥之詩", year="2023",
                                      places=[(vt.RANK_HALL, vt.STATION_NICO)])]
        pages = {"Template:IA": self.TEMPLATE}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            vt.load_existing(work)
        song = work.songs[0]
        self.assertEqual("CeVIO", song.super_engine)
        self.assertTrue(song.cover)
        self.assertIn("{{lj|[[鸟之诗|鳥之詩]]<sup>CeVIO</sup>*}}", vt._songs_line([song]))
        self.assertIn("<sup>CeVIO</sup>*", vt.build_year_page(work, "2023"))

    def test_superscript_comes_from_the_honor_header_engine(self):
        fact = vt.song_fact("某曲", "{{虚拟歌手歌曲荣誉题头|CeVIO|nrank=1}}\n", vocalist="IA")
        self.assertEqual(("CeVIO",), fact.engines)
        main = vt.VocalistWork(name="IA", engine="VOCALOID")
        vt.classify(main, [], {"某曲": fact}, ["某曲"])
        self.assertEqual("CeVIO", main.songs[0].super_engine)
        same = vt.VocalistWork(name="IA", engine="CeVIO")
        vt.classify(same, [], {"某曲": fact}, ["某曲"])
        self.assertEqual("", same.songs[0].super_engine)     # 与主引擎一样就不用标

    def test_vocaloid_leading_honor_header_gets_no_superscript(self):
        """题头第一个非主引擎是 VOCALOID 时不标上标。

        那种题头是翻唱里夹着 VOCALOID 版（别人唱的），不是这位歌姬自己的版本拿到的荣誉。
        实测人工版 `Template:东北切蒲英`：`昏暗City Life` 题头
        `{{虚拟歌手歌曲荣誉题头|VOCALOID|UTAU|VOICEROID|nrank=1|yrank=2}}` 没有上标，
        而 `{{…|NEUTRINO|nrank=1}}` 的曲目都标了 `<sup>NEUTRINO</sup>`。
        """
        page = "{{虚拟歌手歌曲荣誉题头|VOCALOID|UTAU|VOICEROID|nrank=1|yrank=2}}\n"
        fact = vt.song_fact("昏暗City Life", page, vocalist="东北切蒲英")
        self.assertEqual(("VOCALOID", "UTAU", "VOICEROID"), fact.engines)
        work = vt.VocalistWork(name="东北切蒲英", engine="CeVIO")
        vt.classify(work, [], {"昏暗City Life": fact}, ["昏暗City Life"])
        self.assertEqual("", work.songs[0].super_engine)
        neutrino = vt.song_fact("深红", "{{虚拟歌手歌曲荣誉题头|NEUTRINO|nrank=1}}\n",
                                vocalist="东北切蒲英")
        other = vt.VocalistWork(name="东北切蒲英", engine="CeVIO")
        vt.classify(other, [], {"深红": neutrino}, ["深红"])
        self.assertEqual("NEUTRINO", other.songs[0].super_engine)

    def test_multi_version_page_does_not_add_a_superscript(self):
        """多版本条目的荣誉题头说的往往是另一个版本。

        实测 `相思相爱`：题头写 `UTAU|yrank=1`，可页里同时有初音未来 ver 与 IA ver ——
        用户 2026-10-01 指出它是 VOCALOID 曲目，不该标 UTAU。
        """
        page = ("{{虚拟歌手歌曲荣誉题头|UTAU|yrank=1}}\n{{tabs\n"
                "|bt1=初音未来 ver\n|tab1={{VOCALOID_Songbox|演唱=[[初音未来]]|"
                "歌曲名称={{lj|相思相愛}}|bb_id=BV1}}\n"
                "|bt2=IA ver\n|tab2={{VOCALOID_Songbox|演唱=[[IA]]|"
                "歌曲名称={{lj|相思相愛}}|yt_id=abc}}\n}}\n")
        fact = vt.song_fact("相思相爱", page, vocalist="IA")
        self.assertTrue(fact.multi_version)
        work = vt.VocalistWork(name="IA", engine="VOCALOID")
        vt.classify(work, [], {"相思相爱": fact}, ["相思相爱"])
        self.assertEqual("", work.songs[0].super_engine)


class SongNameCleaningTest(unittest.TestCase):
    """条目信息框里的名字要收拾干净（用户 2026-10-01）。"""

    PAGE = ("{{VOCALOID Songbox\n|演唱 = [[IA]]\n"
            "|歌曲名称 = '''{{lj|如月アテンション}}'''(如月Attention/如月专注)"
            "<br />'''07:{{lj|目を奪う話}}(夺去目光的故事)'''\n|nnd_id = sm17930619\n}}\n")

    def test_alias_and_bold_are_stripped_from_the_declared_name(self):
        self.assertEqual("如月アテンション", vt._declared_ja(self.PAGE))
        fact = vt.song_fact("如月专注", self.PAGE, vocalist="IA")
        self.assertEqual("如月アテンション", fact.ja)

    def test_ruby_is_unwrapped(self):
        self.assertEqual("塵塵呪詛", vt.clean_title("{{ruby|塵塵呪詛|チリチリジュソ}}"))
        page = self.PAGE.replace("'''{{lj|如月アテンション}}'''(如月Attention/如月专注)",
                                 "{{ruby|塵塵呪詛|チリチリジュソ}}")
        self.assertEqual("塵塵呪詛", vt._declared_ja(page))


class TemplateSongNameTest(unittest.TestCase):
    """曲名里带模板时，别名链不能把模板切坏（用户 2026-12-13 的 `歌姬模板_Lily`）。

    那首曲子的页面写的是 `{{标题替换|{{font|…|你的・・・/SAKURA}}}}`：斜杠在模板参数里，
    旧代码按 `/` 切别名链，切出 `{{font|…|你的・・・`（少两个右花括号），写进 Navbox 后
    整张模板在站上变成纯文本、还冒出 `<ol><li>FBF9F0</li></ol>`。
    """

    NAME = "{{font|color=#FFF|css={{文字描边|2=1.5}}|你的・・・/SAKURA}}"
    PAGE = ("{{标题替换|" + NAME + "}}\n"
            "{{VOCALOID Songbox\n|演唱 = [[Lily]]\n"
            "|歌曲名称 = {{lj|キミノ・・・／SAKURA}}<br>你的・・・/SAKURA\n"
            "|nnd_id = nm11873770\n}}\n")

    def test_a_slash_inside_a_template_is_not_an_alias_separator(self):
        # 模板内部的斜杠不能被当成别名分隔符（否则 `{{font|…}}` 会被切掉右花括号）
        self.assertEqual(self.NAME, vt._split_alias_chain(self.NAME))
        self.assertEqual(self.NAME, vt._split_alias_chain(self.NAME))     # 幂等

    def test_the_template_name_stays_balanced(self):
        self.assertEqual(self.NAME.count("{{"), self.NAME.count("}}"))

    def test_bare_link_keeps_the_balanced_template(self):
        song = vt.VocalistSong(title="你的.../SAKURA", ja=self.NAME)
        self.assertEqual(f"[[你的.../SAKURA|{self.NAME}]]", song.bare_link)
        self.assertTrue(song.bare_link.startswith("[[你的.../SAKURA|{{font|"))

    def test_an_unbalanced_name_falls_back_to_plain_text(self):
        broken = self.NAME[:-2]                      # 模拟旧 bug 截断出来的样子
        song = vt.VocalistSong(title="你的.../SAKURA", ja=broken)
        self.assertNotIn("{{", song.bare_link)
        self.assertIn("你的・・・", song.bare_link)


class LyricalTemplateNameTest(unittest.TestCase):
    """排版模板不是歌名（用户 2026-12-13 的第二项要求）。

    `歌姬模板_Lily` 里那首歌的页面同时写了 `{{标题替换|{{font|…|你的・・・/SAKURA}}}}` 和
    `|歌曲名称 = {{lj|キミノ・・・／SAKURA}}`。工具应该输出日文原名
    `キミノ・・・／SAKURA`，而不是排版模板 —— 模板里塞 `{{font|…}}` 既不好看也容易再被切坏。
    """

    def test_the_kana_name_wins_over_the_layout_template(self):
        self.assertEqual("キミノ・・・／SAKURA", vt._declared_ja(TemplateSongNameTest.PAGE))

    def test_song_fact_uses_the_kana_name(self):
        fact = vt.song_fact("你的.../SAKURA", TemplateSongNameTest.PAGE)
        self.assertEqual("キミノ・・・／SAKURA", fact.ja)

    def test_a_full_width_slash_is_part_of_the_title(self):
        """别名链只认半角 `/`；全角 `／` 是歌名本身（`キミノ・・・／SAKURA`）。"""
        self.assertEqual("キミノ・・・／SAKURA", vt._split_alias_chain("キミノ・・・／SAKURA"))

    def test_bare_link_shows_the_kana_name(self):
        fact = vt.song_fact("你的.../SAKURA", TemplateSongNameTest.PAGE)
        song = vt.VocalistSong(title="你的.../SAKURA", ja=fact.ja)
        self.assertEqual("[[你的.../SAKURA|キミノ・・・／SAKURA]]", song.bare_link)


class SinglePageDocTest(unittest.TestCase):
    """不分年份的单页模板也要生成 `/doc`（用户 2026-12-13 报 `Template:Lily` 没文档）。"""

    def _work(self) -> vt.VocalistWork:
        return vt.VocalistWork(name="Lily", engine="VOCALOID", songs=[
            vt.VocalistSong(title="歌A", ja="歌A", year="2019", date="2019-03-12",
                            places=[("传说曲", "YouTube")])])

    def test_the_specs_include_a_doc_page(self):
        work = self._work()
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(work)
        self.assertEqual(["Template:Lily/doc", "Template:Lily"],
                         [spec["name"] for spec in specs])
        self.assertEqual({"doc", "main"}, {spec["kind"] for spec in specs})
        self.assertEqual("歌姬模板_Lily_doc.wikitext", specs[0]["file"].name)

    def test_the_doc_wording_has_no_year_subpages(self):
        doc = vt.build_doc(self._work())
        self.assertIn("本模板收录[[Lily]]演唱的歌曲。", doc)
        self.assertNotIn("按投稿年份拆成子页", doc)
        self.assertNotIn("各年份子页", doc)

    def test_a_hand_written_doc_is_kept(self):
        work = self._work()
        work.existing_doc = "* 人手写的文档\n"
        self.assertEqual("* 人手写的文档\n", vt.build_doc(work))


class LfWriteTest(unittest.TestCase):
    """wikitext 文件统一写 LF（Windows 上默认 `\\n` 会被写成 CRLF）。"""

    def test_pages_are_written_with_lf(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.wikitext"
            vt.write_pages([{"file": path, "text": "{{Navbox\n|group1 = 歌曲\n}}"}])
            self.assertNotIn(b"\r\n", path.read_bytes())


# ============================================================ 继承

class InheritTest(unittest.TestCase):
    def test_styles_come_from_the_head_only(self):
        """内层 subgroup 的 `|groupstyle = …;color:#cccccc` 不能当成外层字色。"""
        styles = vt.parse_styles(EXISTING_TEMPLATE)
        self.assertEqual({"titleBg": "#f38286", "titleFg": "#333333",
                          "groupBg": "#f38286"}, styles)
        self.assertNotIn("groupFg", styles)
        self.assertNotIn("listBg", styles)

    def test_relation_block_is_taken_whole(self):
        block = vt.extract_relation(EXISTING_TEMPLATE)
        self.assertTrue(block.startswith("{{#invoke:Nav|box|subgroup"))
        self.assertIn("|title = 相关人物", block)
        self.assertIn("[[结缘]]", block)
        self.assertNotIn("|title = 歌曲", block)          # 只取「相关人物」那一块
        self.assertTrue(block.endswith("}}"))

    def test_group_style_form(self):
        text = "{{Navbox|group1 = 相关人物|list1 = [[A]] • [[B]]|group2 = 歌曲}}"
        self.assertEqual("[[A]] • [[B]]", vt.extract_relation(text))

    def test_remap_colors_follows_the_style_page(self):
        work = _work()
        work.existing = EXISTING_TEMPLATE
        work.relation = vt.extract_relation(EXISTING_TEMPLATE)
        work.styles = {**vt.parse_styles(EXISTING_TEMPLATE), "groupBg": "#123456"}
        self.assertIn("#123456", vt.relation_text(work))
        self.assertNotIn("#f38286;color:#333333\"", vt.relation_text(work))


# ============================================================ 生成模板

class BuildTemplateTest(unittest.TestCase):
    def setUp(self):
        self.work = vt.VocalistWork(
            name="重音Teto", engine="UTAU", split=True,
            songs=[
                vt.VocalistSong(title="催眠者", ja="メズマライザー", year="2024",
                                date="2024-01-14", places=[("破亿播放曲目", "YouTube"),
                                                           ("神话曲", "niconico")],
                                kind="", source="殿堂页"),
                vt.VocalistSong(title="テトリス", ja="テトリス", year="2024",
                                date="2024-11-18", places=[("殿堂曲", "bilibili")]),
                vt.VocalistSong(title="旧曲", ja="旧曲", year="2008",
                                date="2008-04-01", places=[("其他", "niconico")],
                                kind=vt.OTHER_UNHALL),
            ],
            styles={"titleBg": "#d93a49", "titleFg": "#f2dfe6", "groupBg": "#d93a49"},
            relation="{{#invoke:Nav|box|subgroup|title = 相关人物|list1 = [[呗音Uta]]}}")

    def test_split_main_template_lists_years(self):
        text = vt.build_main_template(self.work)
        self.assertIn("|name = 重音Teto", text)
        # 「相关人物」那一行**不带** `|groupN = 相关人物`（用户 2026-10-01 在
        # `Template:歌爱雪` 上把这个标签删掉了）：那个块自己就是 subgroup，带 |title = 相关人物。
        self.assertNotIn("|group1 = 相关人物", text)
        self.assertIn("|list1 = {{#invoke:Nav|box|subgroup|title = 相关人物", text)
        self.assertIn("|list2 = {{重音Teto/2008|nocate=1|state=uncollapsed|child|noabove}}",
                      text)
        self.assertIn("|list3 = {{重音Teto/2024|nocate=1|state=uncollapsed|child|noabove}}",
                      text)
        self.assertIn("<noinclude>{{Documentation}}[[Category:重音Teto模板]]</noinclude>", text)
        self.assertNotIn("|group2 = 歌曲", text)          # 拆分了就不在里面塞曲目

    def test_year_page_has_rank_and_station_rows(self):
        text = vt.build_year_page(self.work, "2024")
        self.assertIn("|name = 重音Teto/2024", text)
        self.assertIn("年歌曲", text)
        # `|above` 的 `年份=` 填**最早那一年**（用户 2026-09-30 拿 `Template:歌爱雪/2019`、
        # `/2022` 两个修订指出）：`{{虚拟歌姬年份计算}}` 是从这个年份循环到今年的，
        # 填成本页年份的话，这一页的题头就只会列 2024~今年，前面的年份全漏掉。
        self.assertIn("{{虚拟歌姬年份计算|年份=2008|歌姬名=重音Teto|color=#f2dfe6}}", text)
        self.assertIn("|group1 = 破亿播放曲目", text)          # 站上写法：破亿排最前
        self.assertIn("|group2 = 神话曲", text)
        self.assertIn("|group3 = 殿堂曲", text)
        self.assertIn("|group1 = niconico", text)
        self.assertIn("|group1 = bilibili", text)
        self.assertIn("|group1 = YouTube", text)
        self.assertIn("{{lj|<!--01-14-->[[催眠者|メズマライザー]]}}", text)
        self.assertIn("<includeonly>{{#if: {{{ nocate | }}} | | {{ac|重音Teto歌曲}} }}"
                      "</includeonly>", text)

    def test_songs_are_separated_by_w_and_a_comment(self):
        """曲目之间用 `{{W}}<!--\\n<缩进>-->`（用户 2026-10-01 要求；站上 `Template:重音Teto/*`）。

        `{{W}}` 渲染出来就是 ` • `（实测 `Template:W`），但**一首一行** ——
        好比对也好手改，那条注释把换行吃掉，页面上不会多出空白。
        整格只包一层 `{{lj|…}}`（用户 2026-10-28 对照 `Template:IA/2022` 的 276367 版）。
        """
        self.work.songs.append(vt.VocalistSong(title="第二首", ja="二番目", year="2024",
                                              places=[("破亿播放曲目", "YouTube")]))
        text = vt.build_year_page(self.work, "2024")
        # `|list1 = ` 那行缩进 4 格（`    |list1 = …`），`-->` 再深 6 格
        # （列表按投稿日期排，新加的那首没有日期 → 排在前面）
        self.assertIn("{{lj|[[第二首|二番目]]{{W}}<!--\n          01-14-->"
                      "[[催眠者|メズマライザー]]}}", text)
        self.assertNotIn(" • ", text)                  # 老的 ` • ` 写法不再出现

    def test_no_per_item_lj_inside_song_lists(self):
        """整格只包一层 `{{lj|…}}`：`-->` 续行后面不能再跟 `{{lj|`（旧写法会逐项套）。

        用户 2026-10-28 拿 `Template:IA/2022` 的 276359 → 276367 那笔指出：站上把
        `{{lj|[[A|あ]]}} … {{lj|[[B|び]]}}` 改成「整格一个 `{{lj|`、项内裸链接」。
        """
        page = vt.build_year_page(self.work, "2024")
        self.assertNotRegex(page, r"<!--\n[ \t]*-->\{\{lj\|")
        self.assertRegex(page, r"\|list1 = \{\{lj\|<!--")

    def test_longer_lists_indent_their_continuation_lines(self):
        """嵌套更深的列表，`-->` 跟着 `|listN = ` 的缩进走（站上就是这么排的）。"""
        self.work.songs.append(vt.VocalistSong(title="第二首", ja="二番目", year="2008",
                                              places=[("其他", "niconico")]))
        text = vt.build_year_page(self.work, "2008")
        for line in text.split("\n"):
            if line.endswith("{{W}}<!--"):
                indent = len(line) - len(line.lstrip())
                index = text.split("\n").index(line)
                following = text.split("\n")[index + 1]
                self.assertEqual(indent + 6, len(following) - len(following.lstrip()),
                                 f"续行缩进不对：{line!r} → {following!r}")

    def test_every_year_page_uses_the_earliest_year(self):
        """每张年份子页的 `|above` 写的是**同一个**最早年份（站上 `Template:歌爱雪/*` 都写 2009）。"""
        self.assertEqual("2008", vt.first_year(self.work))
        for year in ("2008", "2024"):
            self.assertIn("年份=2008|", vt.build_year_page(self.work, year))
        self.assertNotIn("年份=2024|", vt.build_year_page(self.work, "2024"))

    def test_year_page_follows_an_existing_one(self):
        """标题里名字与年份之间要不要空格、要不要 `|abovestyle`：跟着这位歌姬**已有的**子页走。

        站上两种写法各占一半（实测 50 张：`}}年` 17 张 / `}} 年` 32 张；
        `|abovestyle` 38 张有 12 张没）—— 歌爱雪那套是不带空格、不写 abovestyle
        （用户 2026-09-30 给的两个修订就是这两页）。
        """
        text = vt.build_year_page(self.work, "2024")           # 没参照时：带空格 + 照配色写
        self.assertIn("|title = {{coloredlink|#f2dfe6|重音Teto}} 2024年歌曲", text)
        self.assertIn("|abovestyle = background:#d93a49;color:#f2dfe6", text)
        self.work.existing_year = ("{{Navbox\n|name = 重音Teto/2024\n"
                                   "|title = {{coloredlink|#f2dfe6|重音Teto}}2024年歌曲\n}}\n")
        text = vt.build_year_page(self.work, "2024")
        self.assertIn("|title = {{coloredlink|#f2dfe6|重音Teto}}2024年歌曲", text)
        self.assertNotIn("|abovestyle", text)                   # 既有子页没写 → 不写

    def test_abovestyle_is_copied_from_the_existing_year_page(self):
        self.work.existing_year = ("{{Navbox\n|title = X 2024年歌曲\n"
                                   "|abovestyle = background:#d93a49;color:#f2dfe6\n}}\n")
        text = vt.build_year_page(self.work, "2024")
        self.assertIn("|abovestyle = background:#d93a49;color:#f2dfe6", text)
        self.assertIn("|title = {{coloredlink|#f2dfe6|重音Teto}} 2024年歌曲", text)

    def test_year_page_carries_the_singer_template_category(self):
        """年份子页的分类是「<歌姬>模板」、不是「虚拟歌手模板」（用户 2026-09-30 报的）：

        实测站上 `Template:歌爱雪/2009` / `Template:重音Teto/2024` 都是子分类。
        """
        text = vt.build_year_page(self.work, "2024")
        self.assertIn("[[Category:重音Teto模板]]", text)
        self.assertNotIn("虚拟歌手模板", text)

    def test_year_page_links_the_parent_templates_doc_page(self):
        """年份子页挂**主模板**的文档页（`Template:IA/2011` revid 273247 起）：

        `<noinclude>{{Documentation|Template:IA/doc}}[[Category:IA模板]]</noinclude>`；
        实测 `Template:歌爱雪/2019`、`Template:重音Teto/2024`、`Template:可不/2023` 一样。
        """
        text = vt.build_year_page(self.work, "2024")
        self.assertIn("<noinclude>{{Documentation|Template:重音Teto/doc}}"
                      "[[Category:重音Teto模板]]</noinclude>", text)

    def test_subpages_only_mode_links_the_doc_page_only_when_it_exists(self):
        """只新建年份子页时，文档页不由我们生成：没有 `Template:<歌姬>/doc` 就不链它。"""
        self.work.subpages_only = True
        text = vt.build_year_page(self.work, "2024")
        self.assertNotIn("{{Documentation", text)
        self.assertIn("<noinclude>[[Category:重音Teto模板]]</noinclude>", text)
        self.work.existing_doc = "站上已有文档"
        self.assertIn("{{Documentation|Template:重音Teto/doc}}",
                      vt.build_year_page(self.work, "2024"))

    def test_navbox_head_carries_evenstyle(self):
        """主模板外层也写 `|evenstyle`（`Template:IA/2011` revid 273247 起）：

        奇偶行底色 = 分组底色暗 90 级，和 subgroup 里那条一致。
        """
        for text in (vt.build_main_template(self.work),
                     vt.build_year_page(self.work, "2024")):
            head = text.split("|navbar=")[0]
            self.assertIn("|evenstyle = background:{{ColorOps|-90|#d93a49}}", head)
            self.assertNotIn("{{ColorOps|-90|#d93a49}};", head)   # 站上不带尾分号
        self.work.split = False
        head = vt.build_main_template(self.work).split("|list1 =")[0]
        self.assertIn("|evenstyle = background:{{ColorOps|-90|#d93a49}}", head)

    def test_category_page_matches_the_site(self):
        """分类页照站上 `Category:歌爱雪模板` / `Category:重音Teto模板` 那几页写。"""
        self.assertEqual("Category:重音Teto模板", vt.category_page_title(self.work))
        self.assertEqual("[[Category:重音Teto模板]]", vt.year_category(self.work))
        self.assertEqual("{{catnav|内容模板|虚拟歌手模板}}\n[[Category:虚拟歌手模板]]\n",
                         vt.build_category_page(self.work))

    def test_the_doc_page_is_categorised(self):
        """文档页挂「模板文档」（实测 `Template:重音Teto/doc`）。"""
        self.assertIn("<noinclude>[[Category:模板文档]]</noinclude>", vt.build_doc(self.work))

    def test_non_split_template_nests_years_under_stations(self):
        self.work.split = False
        text = vt.build_main_template(self.work)
        self.assertIn("|list1 = {{#invoke:Nav|box|subgroup|title = 相关人物", text)
        self.assertNotIn("|group1 = 相关人物", text)          # 同上：那一行不带标签
        self.assertIn("|group2 = 歌曲", text)                # 歌曲那一行照旧带标签
        self.assertIn("|group1 = 破亿播放曲目", text)          # 歌曲栏里破亿排最前
        self.assertIn("[[Category:虚拟歌手模板]]", text)     # 不分年份的模板挂站上那个分类

    def test_other_row_uses_the_site_label_and_flat_list_when_only_one_kind(self):
        """「其他」栏按站上写法：栏名带 `{{注||收录Vocawiki已有条目。}}`。

        不管 niconico / bilibili / YouTube，其他栏**一律平铺曲目**，不套任何子栏 ——
        管理员 Zhoumou 2026-12-15 反馈「部分YouTube投稿作用性不大」、站上其它模板
        都已改掉「部分未殿堂曲 / 部分YouTube投稿」两个子栏（`Template:歌爱雪` 旧写法），
        现在平铺成与 重音Teto/2024、巡音流歌/2009、MEIKO/2026 一致的列表。
        """
        self.work.split = False
        text = vt.build_main_template(self.work)
        self.assertIn("|group4 = 其他{{注||收录Vocawiki已有条目。}}", text)
        self.assertIn("|list4 = {{lj|<!--04-01-->[[旧曲]]}}", text)             # 那一行只有其他栏里这一首
        self.assertNotIn("{{mousetext|部分未殿堂曲", text)    # 不再套子栏
        self.assertNotIn("|list1 = [[旧曲]]", text)

    def test_other_kinds_share_one_flat_list_with_youtube_marked(self):
        """niconico+bilibili 的与只发 YouTube 的已有条目合成**一个平铺列表**，
        只发 YouTube 的在日期注释里标 `YouTube`（照 重音Teto/2024、星界、里命）。"""
        self.work.split = False
        self.work.songs.append(vt.VocalistSong(
            title="只发YT", ja="ユーチューブ", year="2019", date="2019-01-01",
            places=[("其他", "YouTube")], kind=vt.OTHER_YOUTUBE))
        text = vt.build_main_template(self.work)
        self.assertIn("|group4 = 其他{{注||收录Vocawiki已有条目。}}", text)
        self.assertIn("|list4 = {{lj|", text)
        self.assertNotIn("{{mousetext|部分未殿堂曲", text)
        self.assertNotIn("部分YouTube投稿", text)
        body = text[text.index("|group4 = 其他"):]
        self.assertNotIn("Navbox subgroup", body)               # 其他栏里不再嵌子栏
        self.assertIn("<!--04-01-->[[旧曲]]", body)
        self.assertIn("YouTube 01-01-->[[只发YT|ユーチューブ]]", body)
        self.assertLess(body.index("[[旧曲]]"), body.index("[[只发YT|ユーチューブ]]"))  # 按日期混排

    def test_youtube_only_other_entries_are_marked_in_the_date_comment(self):
        """只发 YouTube 的「其他」条目：日期注释前标 `YouTube`；多站/纯 niconico 不标；
        没日期只写 `YouTube`；按年份分层时年份下也标。"""
        self.work.split = False
        self.work.songs.append(vt.VocalistSong(
            title="只发YT", ja="ユーチューブ", year="2019", date="2019-01-01",
            places=[("其他", "YouTube")], kind=vt.OTHER_YOUTUBE))
        self.work.songs.append(vt.VocalistSong(
            title="双站", ja="双站", year="2020", date="2020-02-02",
            places=[("其他", "niconico"), ("其他", "YouTube")], kind=vt.OTHER_UNHALL))
        self.work.songs.append(vt.VocalistSong(
            title="无日期", ja="无日期", year="2021", date="",
            places=[("其他", "YouTube")], kind=vt.OTHER_YOUTUBE))
        text = vt.build_main_template(self.work)
        self.assertIn("YouTube 01-01-->[[只发YT|ユーチューブ]]", text)  # 续行：注释里标 YouTube
        self.assertIn("02-02-->[[双站]]", text)                # 有 niconico → 不标 YouTube
        self.assertIn("<!--YouTube-->[[无日期]]", text)         # 没日期、排在最前 → 只写 YouTube
        self.work.other_years = True
        text = vt.build_main_template(self.work)
        body = text[text.index("|group4 = 其他"):]
        self.assertIn("|group2 = 2019年", body)
        self.assertIn("|list2 = {{lj|<!--YouTube 01-01-->[[只发YT|ユーチューブ]]}}", body)

    def test_other_row_can_group_by_year(self):
        """用户 2026-09-30：其他栏也可以**按年份分层**（站上 里命 / 狐子 / 鸣花姬·尊）。"""
        self.work.split = False
        self.work.other_years = True
        self.work.songs.append(vt.VocalistSong(
            title="旧曲二", ja="旧曲二", year="2019", date="2019-02-01",
            places=[("其他", "niconico")], kind=vt.OTHER_UNHALL))
        text = vt.build_main_template(self.work)
        body = text[text.index("|group4 = 其他"):]
        self.assertIn("|group1 = 2008年", body)
        self.assertIn("|list1 = {{lj|<!--04-01-->[[旧曲]]}}", body)
        self.assertIn("|group2 = 2019年", body)
        self.assertIn("|list2 = {{lj|<!--02-01-->[[旧曲二]]}}", body)
        self.assertNotIn("{{mousetext|部分未殿堂曲", body)
        self.assertNotIn("催眠者", body)          # 殿埅曲别混进「其他」的年份小格

    def test_other_by_year_falls_back_to_flat_with_a_single_year(self):
        self.work.split = False
        self.work.other_years = True             # 其他栏只有 2008 年一首
        text = vt.build_main_template(self.work)
        body = text[text.index("|group4 = 其他"):]
        self.assertIn("|list4 = {{lj|<!--04-01-->[[旧曲]]}}", body)
        self.assertNotIn("2008年", body)          # 就一年 → 不再套一层

    def test_the_copy_keeps_the_other_layout(self):
        self.work.other_years = True
        self.assertTrue(self.work.copy().other_years)

    def test_subgroups_close_with_two_braces(self):
        """每个 `{{Navbox subgroup}}` 的收尾必须是**两个** `}}`：

        少一个就会闭合错位（用户 2026-09-30 报的 `Template:弗里摩侠`：`{{Navbox subgroup}}`
        全都只关了一个 `}`）。收尾缩进跟子分组自身一致，最外层收在 2 格 ——
        与用户手改后发到站上的那份逐字一致。
        """
        self.work.split = False
        self.work.other_years = True                    # 「其他」栏按年份分层 → 两层嵌套
        self.work.songs.append(vt.VocalistSong(
            title="旧曲二", ja="旧曲二", year="2019", date="2019-02-01",
            places=[("其他", "niconico")], kind=vt.OTHER_UNHALL))
        text = vt.build_main_template(self.work)
        self.assertEqual(0, _brace_depth(text))
        # 年份小格（缩进 4）→ 其他栏（缩进 0）→ Navbox 三层收尾
        self.assertIn("\n    }}\n  }}\n}}\n", text)

    def test_year_page_braces_are_balanced(self):
        self.assertEqual(0, _brace_depth(vt.build_year_page(self.work, "2024")))
        self.assertEqual(0, _brace_depth(vt.build_main_template(self.work)))

    def test_hall_songs_never_leak_into_the_other_row(self):
        """殿堂 / 传说 / 神话曲的 `kind` 是空的，`other_kind` 会兜底成「部分未殿堂曲」——\
        所以其他栏必须先按**栏**筛一遍，否则整张表会连殿堂曲一起列进「其他」。
        """
        self.work.split = False
        text = vt.build_main_template(self.work)
        other_line = next(line.strip() for line in text.split("\n")
                          if line.strip().startswith("|list4 = "))
        self.assertEqual("|list4 = {{lj|<!--04-01-->[[旧曲]]}}", other_line)
        for title in ("催眠者", "テトリス"):
            self.assertNotIn(title, other_line)

    def test_doc_lists_the_year_pages(self):
        text = vt.build_doc(self.work)
        self.assertIn("[[Template:重音Teto/2024]]", text)
        self.assertIn("{{指定页面编辑按钮|Template:重音Teto/2024|编辑}}", text)
        self.assertIn("[[Template:重音Teto/2008]]", text)

    def test_page_specs_order_and_files(self):
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(self.work)
        # 分类页排最前：年份子页挂的就是它，先建出来子页的分类就不是红链
        self.assertEqual(["Category:重音Teto模板", "Template:重音Teto/2008",
                          "Template:重音Teto/2024", "Template:重音Teto/doc",
                          "Template:重音Teto"],
                         [spec["name"] for spec in specs])
        self.assertEqual("歌姬模板_重音Teto_分类页.wikitext", specs[0]["file"].name)
        self.assertEqual("歌姬模板_重音Teto_2024.wikitext", specs[2]["file"].name)
        self.assertEqual("歌姬模板_重音Teto_doc.wikitext", specs[3]["file"].name)
        self.assertEqual("歌姬模板_重音Teto.wikitext", specs[4]["file"].name)

    def test_page_specs_can_keep_only_the_chosen_years(self):
        """只新建年份子页时可以只建其中几年（用户 2026-12-15）：其余年份、主模板、文档都不出。"""
        work = self.work.copy()
        work.subpages_only = True
        work.only_years = ("2024",)
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(work)
        self.assertEqual(["Category:重音Teto模板", "Template:重音Teto/2024"],
                         [spec["name"] for spec in specs])
        self.assertEqual("year", specs[1]["kind"])
        self.assertEqual("2024", specs[1]["year"])
        # 年份 spec 带 year 字段：替换模板按年份判断要用到它
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            full = vt.page_specs(self.work)
        self.assertEqual(["2008", "2024"],
                         [spec["year"] for spec in full if spec["kind"] == "year"])

    def test_template_links_reads_both_forms(self):
        text = ("{{lj|[[催眠者|メズマライザー]]}} • [[テトリス]] "
                "{{lj|[[テトリス|テトリス]]}} • [[Template:重音Teto/2024]]")
        self.assertEqual(["催眠者", "テトリス"], vt.template_links(text))

    def test_rank_counts_counts_every_placement(self):
        counts = vt.rank_counts(self.work)
        self.assertEqual({"破亿播放曲目": 1, "神话曲": 1, "殿堂曲": 1, "其他": 1}, counts)


class TemplateCallTest(unittest.TestCase):
    """写回条目的写法（用户 2026-09-30 / 2026-10-01 定的）：

    * 曲子条目 → `{{歌姬/年份}}`（**不带 `|collapsed`**：年份子页默认就是折叠的）；
    * 跨年的歌 → 每一年各一条（`面包屑` 就是 `{{歌爱雪/2023}}` + `{{歌爱雪/2026}}`）；
    * 歌姬条目 → `{{歌姬|nocate=1}}`；
    * 不拆时 → `{{歌姬|collapsed}}`（主模板认 `{{{1}}}`）；
    * 位置 → `position="after_producer"`（P主模板后面、活动模板前面）。
    """

    def test_split_uses_the_year_page(self):
        work = vt.VocalistWork(name="重音Teto", split=True, songs=[
            vt.VocalistSong(title="2代目閻魔", year="2024")])
        self.assertEqual(["重音Teto/2024"], vt.template_calls_for(work, "2代目閻魔"))
        self.assertEqual(["重音Teto|nocate=1"], vt.template_calls_for(work, "重音Teto"))

    def test_a_song_uploaded_in_two_years_gets_two_calls(self):
        """跨年的歌要挂两张年份子页（用户 2026-10-01 拿 `面包屑` 指出的）。

        实测 `面包屑`：`nnd_date = 2023/8/4` + `yt_date = 2023/8/5` + `bb_date = 2026/7/10`
        → 站上条目里写着 `{{歌爱雪/2023}}` 与 `{{歌爱雪/2026}}` 两行。
        """
        work = vt.VocalistWork(name="歌爱雪", split=True, songs=[
            vt.VocalistSong(title="面包屑", year="2023", date="2023-08-04",
                            years=["2023", "2026"])])
        self.assertEqual(["歌爱雪/2023", "歌爱雪/2026"], vt.template_calls_for(work, "面包屑"))
        self.assertEqual(["2023", "2026"], work.songs[0].all_years)

    def test_not_split_uses_the_main_template(self):
        work = vt.VocalistWork(name="歌爱雪", split=False)
        self.assertEqual(["歌爱雪|collapsed"], vt.template_calls_for(work, "不去大海"))

    def test_insert_groups_by_year_page(self):
        work = vt.VocalistWork(name="重音Teto", split=True, songs=[
            vt.VocalistSong(title="A", year="2024"), vt.VocalistSong(title="B", year="2023")])
        with mock.patch.object(vt, "insert_into_pages",
                               return_value=[{"title": "x", "ok": True, "count": 1}]) as insert:
            vt.insert_into_pages_for(work, ["A", "B", "重音Teto"])
        calls = {(call.args[0], tuple(call.kwargs.get("call") or [])): call.args[1]
                 for call in insert.call_args_list}
        self.assertIn(("重音Teto", ("重音Teto/2024",)), calls)
        self.assertIn(("重音Teto", ("重音Teto/2023",)), calls)
        self.assertIn(("重音Teto", ("重音Teto|nocate=1",)), calls)
        self.assertEqual(["A"], calls[("重音Teto", ("重音Teto/2024",))])
        self.assertTrue(all(call.kwargs.get("position") == "after_producer"
                            for call in insert.call_args_list))

    def test_explicit_calls_override_the_automatic_ones(self):
        """年份页上替换模板时只写这一年的调用：`calls_by_title` 传进来的优先（用户 2026-12-15）。"""
        work = vt.VocalistWork(name="重音Teto", split=True, songs=[
            vt.VocalistSong(title="A", year="2023", places=[("殿堂曲", "niconico"),
                                                              ("殿堂曲", "YouTube")],
                            place_years={("殿堂曲", "niconico"): "2023",
                                         ("殿堂曲", "YouTube"): "2024"})])
        self.assertEqual(["重音Teto/2023", "重音Teto/2024"],
                         vt.template_calls_for(work, "A"))
        with mock.patch.object(vt, "insert_into_pages",
                               return_value=[{"title": "x", "ok": True, "count": 1}]) as insert:
            vt.insert_into_pages_for(work, ["A"], calls_by_title={"A": ["重音Teto/2024"]})
        calls = [tuple(call.kwargs.get("call") or []) for call in insert.call_args_list]
        self.assertEqual([("重音Teto/2024",)], calls)

    def test_song_pages_lose_the_handwritten_singer_category(self):
        """曲子条目里手写的 `[[分类:<歌姬>歌曲]]` 要删掉（模板自己会加这个分类）。

        用户 2026-09-30 报的：`阿卡贝拉一起唱！！` 里同时有 `{{弗里摩侠|collapsed}}` 与
        `[[分类:弗里摩侠歌曲]]`。歌姬条目那一份带 `nocate=1`，不加分类，也就不删东西。
        """
        work = vt.VocalistWork(name="弗里摩侠", split=False)
        with mock.patch.object(vt, "insert_into_pages",
                               return_value=[{"title": "x", "ok": True, "count": 1}]) as insert:
            vt.insert_into_pages_for(work, ["阿卡贝拉一起唱！！", "弗里摩侠"])
        drops = {tuple(call.kwargs.get("call") or []): call.kwargs.get("drop_category")
                 for call in insert.call_args_list}
        self.assertEqual({("弗里摩侠|collapsed",): "弗里摩侠歌曲",
                          ("弗里摩侠|nocate=1",): ""}, drops)
        # 歌姬模板拆年份后，页面上的旧写法要跟着改写（rewrite=True）
        self.assertTrue(all(call.kwargs.get("rewrite") for call in insert.call_args_list))

    def test_dropped_songs_lose_the_leftover_call(self):
        """不再收录的曲子（`dropped_titles()`）反过来做：把条目里残留的调用删掉。

        用户 2026-10-01 在 `magnet` 上手工删了 `{{IA/2012}}`（该曲已从歌姬模板里撤下）。
        """
        work = vt.VocalistWork(name="IA", split=True, skipped_covers=["magnet"])
        with mock.patch.object(vt, "insert_into_pages",
                               return_value=[{"title": "x", "ok": True, "count": 1}]) as insert, \
                mock.patch.object(vt, "remove_template_from_pages",
                                  return_value=[{"title": "magnet", "ok": True,
                                                 "count": 1}]) as remove:
            vt.insert_into_pages_for(work, ["magnet", "2代目閻魔"])
        self.assertEqual(["magnet"], remove.call_args.args[1])
        inserted = [title for call in insert.call_args_list for title in call.args[1]]
        self.assertEqual(["2代目閻魔"], inserted)              # 不再收录的不进插入那一拨

    def test_album_only_songs_are_also_cleaned_up(self):
        """只收在专辑里的曲子同样记进不再收录名单（条目里残留的调用一并清）。"""
        page = ("{{Infobox Song\n|演唱=[[IA]]\n|收录专辑=《'''[[IA THE WORLD ～光～]]'''》\n}}\n")
        fact = vt.song_fact("Captain little", page, vocalist="IA")
        work = vt.VocalistWork(name="IA", split=True)
        vt.classify(work, [], {"Captain little": fact}, ["Captain little"])
        self.assertEqual(["Captain little"], vt.dropped_titles(work))


class EffectiveStylesTest(unittest.TestCase):
    def test_new_template_starts_from_nothing(self):
        """新建模板的配色从空开始（用户 2026-09-30）—— 不套 P主模板那套蓝黄。"""
        self.assertEqual({}, vt.effective_styles(_work()))

    def test_edited_styles_win_over_defaults(self):
        work = _work()
        work.styles = {"titleBg": "#ff0000"}
        self.assertEqual({"titleBg": "#ff0000"}, vt.effective_styles(work))

    def test_existing_template_style_wins_over_defaults(self):
        work = _work()
        work.existing = EXISTING_TEMPLATE
        styles = vt.effective_styles(work)
        self.assertEqual("#f38286", styles["titleBg"])
        self.assertNotIn("groupFg", styles)               # 没设的别拿默认值顶上

    def test_user_edits_win(self):
        work = _work()
        work.existing = EXISTING_TEMPLATE
        work.styles = {"titleBg": "#000000"}
        self.assertEqual("#000000", vt.effective_styles(work)["titleBg"])


# ============================================================ 抓全流程

class PrepareWorkTest(unittest.TestCase):
    def setUp(self):
        # 分类缓存是全局的：测试里 mock 出来的假分类不能写进真正的 output/category_cache.json
        vt._category_cache = {}
        self.addCleanup(setattr, vt, "_category_cache", None)
        patcher = mock.patch.object(vt, "_category_cache_path", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_prepare_work_end_to_end(self):
        entries = [vt.HallEntry("强风大背头", "強風オールバック", vt.RANK_LEGEND, "niconico",
                                "2023", page="VOCALOID传说曲/2023年投稿")]
        facts = {"强风大背头": _fact("强风大背头", ja="強風オールバック",
                                 stations=("niconico", "YouTube"), date="2023-03-15"),
                 "不去大海": _fact("不去大海", stations=("niconico",), date="2009-12-17")}
        with mock.patch.object(vt.wiki_api, "category_members",
                               return_value=["强风大背头", "不去大海"]), \
                mock.patch.object(vt, "fetch_halls", return_value=(entries, ["P"])), \
                mock.patch.object(vt, "fetch_song_facts", return_value=facts):
            work = vt.prepare_work("歌爱雪", split=True)
        self.assertEqual("VOCALOID", work.engine)
        self.assertEqual(2, len(work.songs))
        self.assertEqual(["2009", "2023"], work.years())
        self.assertIn("2 首曲子", work.summary)
        self.assertEqual("殿堂页：VOCALOID传说曲/2023年投稿", work.songs[0].source)

    def test_only_years_is_kept_on_the_work_and_copied(self):
        """只建部分年份：`only_years` 要存进 work、copy 时带上，page_specs 才能只出那几年。"""
        entries = [vt.HallEntry("强风大背头", "強風オールバック", vt.RANK_LEGEND, "niconico",
                                "2023", page="VOCALOID传说曲/2023年投稿")]
        facts = {"强风大背头": _fact("强风大背头", ja="強風オールバック",
                                 stations=("niconico",), date="2023-03-15"),
                 "不去大海": _fact("不去大海", stations=("niconico",), date="2009-12-17")}
        with mock.patch.object(vt.wiki_api, "category_members",
                               return_value=["强风大背头", "不去大海"]), \
                mock.patch.object(vt, "fetch_halls", return_value=(entries, ["P"])), \
                mock.patch.object(vt, "fetch_song_facts", return_value=facts):
            work = vt.prepare_work("歌爱雪", split=True, only_years=["2023"])
        self.assertEqual(("2023",), work.only_years)
        self.assertEqual(("2023",), work.copy().only_years)
        self.assertEqual(["2009", "2023"], work.years())      # 曲目本身还是全的

    def test_a_redirected_name_follows_to_the_canonical_category(self):
        """`miki` 是重定向时也跟着走（用户 2026-12-13 报 miki 生成不了：分类跟着条目名走）。"""
        def members(title, _limit=0, _progress=None, **kwargs):
            return [] if title.startswith("Category:miki歌曲") else ["A", "B"]
        with mock.patch.object(vt.wiki_api, "category_members", side_effect=members), \
                mock.patch.object(vt, "resolve_vocalist_redirect",
                                  return_value="SF-A2开发代号miki"), \
                mock.patch.object(vt.wiki_api, "fetch_page_facts",
                                  return_value={"ok": True, "exists": True}), \
                mock.patch.object(vt, "fetch_halls", return_value=([], [])), \
                mock.patch.object(vt, "fetch_song_facts", return_value={}):
            work = vt.prepare_work("miki", vocadb=False)
        self.assertEqual("SF-A2开发代号miki", work.name)
        self.assertEqual(2, len(work.songs))

    def test_empty_category_that_does_not_exist(self):
        with mock.patch.object(vt.wiki_api, "category_members", return_value=[]), \
                mock.patch.object(vt, "resolve_vocalist_redirect", return_value=""), \
                mock.patch.object(vt.wiki_api, "search_categories",
                                  return_value=["SF-A2开发代号miki歌曲"]), \
                mock.patch.object(vt.wiki_api, "fetch_page_facts",
                                  return_value={"ok": True, "exists": False}):
            with self.assertRaises(ValueError) as raised:
                vt.prepare_work("不存在的歌姬")
        self.assertIn("没有分类", str(raised.exception))
        self.assertIn("相近的分类有", str(raised.exception))

    def test_empty_category_that_exists(self):
        with mock.patch.object(vt.wiki_api, "category_members", return_value=[]), \
                mock.patch.object(vt, "resolve_vocalist_redirect", return_value=""), \
                mock.patch.object(vt.wiki_api, "fetch_page_facts",
                                  return_value={"ok": True, "exists": True}):
            with self.assertRaises(ValueError) as raised:
                vt.prepare_work("空分类歌姬")
        self.assertIn("是空的", str(raised.exception))

    def test_category_read_failure_is_not_reported_as_missing(self):
        with mock.patch.object(vt.wiki_api, "category_members", return_value=[]), \
                mock.patch.object(vt.wiki_api, "fetch_page_facts",
                                  return_value={"ok": False, "exists": False}):
            with self.assertRaises(ValueError) as raised:
                vt.prepare_work("歌爱雪")
        self.assertIn("读取分类", str(raised.exception))

    def test_too_many_songs_is_refused(self):
        with mock.patch.object(vt.wiki_api, "category_members",
                               return_value=[f"歌{i}" for i in range(10)]):
            with self.assertRaises(ValueError) as raised:
                vt.prepare_work("初音未来", max_songs=5)
        self.assertIn("超过上限", str(raised.exception))

    def test_load_existing_reads_styles_and_relation(self):
        work = _work()
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               return_value={"Template:歌爱雪": EXISTING_TEMPLATE,
                                             "Template:歌爱雪/doc": "文档正文"}):
            vt.load_existing(work)
        self.assertEqual("#f38286", work.styles["titleBg"])
        self.assertIn("相关人物", work.relation)
        self.assertEqual("文档正文", work.existing_doc)

    def test_load_existing_also_reads_a_year_page(self):
        """年份子页的写法（标题空格 / `|abovestyle`）也要读一张回来当参照。"""
        work = _work(split=True)
        work.songs = [vt.VocalistSong(title="歌A", year="2010")]
        pages = {"Template:歌爱雪": EXISTING_TEMPLATE, "Template:歌爱雪/doc": "文档正文",
                 "Template:歌爱雪/2010": "{{Navbox\n|name = 歌爱雪/2010\n"
                                        "|title = {{coloredlink|#333333|歌爱雪}}2010年歌曲\n}}\n"}
        with mock.patch.object(vt.wiki_api, "fetch_pages_text",
                               side_effect=lambda titles: {title: pages[title]
                                                           for title in titles
                                                           if title in pages}):
            vt.load_existing(work)
        self.assertIn("2010年歌曲", work.existing_year)
        self.assertEqual("", vt._year_title_joiner(work))       # 参照的那页没空格
        self.assertEqual("", vt._year_above_style(work))

    def test_footnotes_are_stripped_from_names(self):
        """名字里挂的脚注要剥掉（用户 2026-09-30 拿 `Template:歌爱雪/2019`、`/2022` 指出）。"""
        self.assertEqual("Sayonara_97", vt.clean_title(
            "{{lj|Sayonara_97}}<ref> [[tokumei|NMKK]]在专辑《'''{{lj|やわらかなひめい}}'''》中"
            "对此曲标注“BPM应该是97”。</ref>"))
        self.assertEqual("ᅠᅠᅠᅠᅠᅠᅠ", vt.clean_title("ᅠᅠᅠᅠᅠᅠᅠ{{refn|name=title|niconico标题名称}}"))
        self.assertEqual("ふかみ", vt.clean_title("{{lj|[[深海|ふかみ]]}}"))   # 普通名字不动


class MergedYearPageTest(unittest.TestCase):
    """站上把早年并成一张子页时跟着走（用户 2026-10-03，参照 `Template:可不/2021及以前`）。

    `Template:可不/*` 实测是 `2021及以前` + `2022`…`2026`（2021 及更早全在那一页里，
    页内按年份分小栏）；其余的（歌爱雪 / IA / 重音Teto / Flower）仍是一年一页。
    子页名靠 **联网查**（`template_family_pages()`，`list=allpages&appprefix=`）认出来，
    这样新增 / 拆分后不用一个个手动改。
    """

    def _work(self) -> vt.VocalistWork:
        return vt.VocalistWork(name="可不", engine="CeVIO", split=True, merge_until="2021", songs=[
            vt.VocalistSong(title="夜的规则", ja="ナイトルール", year="2020", date="2020-12-25",
                            places=[(vt.RANK_HALL, vt.STATION_NICO)],
                            place_years={(vt.RANK_HALL, vt.STATION_NICO): "2020"}),
            vt.VocalistSong(title="フォニイ", ja="フォニイ", year="2021", date="2021-06-05",
                            places=[(vt.RANK_MYTH, vt.STATION_NICO)],
                            place_years={(vt.RANK_MYTH, vt.STATION_NICO): "2021"})])

    def test_only_years_keeps_the_merged_page_when_asked(self):
        """只建部分年份时填的是合并页里的某一年（如 2020），也要把合并页 `2021及以前` 建出来。"""
        work = self._work()
        work.subpages_only = True
        work.only_years = ("2020",)
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(work)
        self.assertIn("Template:可不/2021及以前", [spec["name"] for spec in specs])
        self.assertEqual("2021", next(spec["year"] for spec in specs
                                      if spec["kind"] == "year"))

    def test_the_merged_page_name_is_recognized(self):
        self.assertEqual("2021", vt.merge_until_from_pages("可不", [
            "Template:可不/2021及以前", "Template:可不/2022", "Template:可不/doc"]))
        self.assertEqual("", vt.merge_until_from_pages("歌爱雪", [
            "Template:歌爱雪/2009", "Template:歌爱雪/doc"]))
        self.assertEqual("", vt.merge_until_from_pages("可不", ["Template:别的/2021及以前"]))

    def test_years_are_coalesced_into_one_page(self):
        work = self._work()
        self.assertEqual(["2021"], work.years())
        self.assertEqual("2021", work.page_year("2020"))
        self.assertEqual("2021及以前", work.year_suffix("2021"))
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(work)
        self.assertIn("Template:可不/2021及以前", [spec["name"] for spec in specs])
        self.assertIn("2021年及以前", specs[1]["note"])

    def test_the_page_follows_the_site_writing(self):
        page = vt.build_year_page(self._work(), "2021")
        self.assertIn("|name = 可不/2021及以前", page)
        self.assertIn("2021年及以前歌曲", page)
        # 前导=1 + 年份写合并的那一年（照 `Template:可不/2021及以前`）
        self.assertIn("|年份=2021|歌姬名=可不|前导=1|color=", page)
        # 页内按年分小栏（2020 与 2021 都在，且套在站点下面）
        self.assertIn("|group1 = 2020年", page)
        self.assertIn("|group1 = 2021年", page)
        self.assertIn("[[夜的规则|ナイトルール]]", page)

    def test_the_title_joins_like_the_existing_page(self):
        """标题里名字与年份之间写不写空格跟着既有子页 —— 站上 `2021年及以前歌曲` 是不带空格的。"""
        work = self._work()
        work.existing_year = ("{{Navbox\n|title = {{coloredlink|#4d79ff|可不}}2021年及以前歌曲\n}}\n")
        self.assertEqual("", vt._year_title_joiner(work))
        self.assertIn("}}2021年及以前歌曲", vt.build_year_page(work, "2021"))

    def test_backlinks_use_the_merged_page(self):
        work = self._work()
        self.assertEqual(["可不/2021及以前"], vt.template_calls_for(work, "夜的规则"))
        self.assertEqual(["可不/2021及以前"], vt.template_calls_for(work, "フォニイ"))

    def test_load_existing_asks_the_wiki_for_the_subpage_names(self):
        """联网认出合并子页 → `merge_until` 自动填上，不用手动改。"""
        work = vt.VocalistWork(name="可不", engine="CeVIO", split=True, songs=[])
        with mock.patch.object(vt, "template_family_pages",
                               return_value=["Template:可不/2021及以前", "Template:可不/2022"]), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", return_value={}):
            vt.load_existing(work)
        self.assertEqual("2021", work.merge_until)


class SubpagesOnlyTest(unittest.TestCase):
    """「只新建年份子页、不动既有主模板」（用户 2026-09-30）。

    `Template:初音未来` 那种手写大导航框（`{{Navbox with collapsible groups}}` + `|selected`，
    分组是「角色 / 官方专辑 / 2009年…2019年 / 演唱会 …」）不该让工具整个重写：
    只把 `Template:<歌姬>/<年份>` 写好，之后自己把子页挂上去。
    """

    def _big_work(self) -> vt.VocalistWork:
        return vt.VocalistWork(
            name="初音未来", engine="VOCALOID", split=True, subpages_only=True, songs=[
                vt.VocalistSong(title="歌A", ja="歌A", year="2009", date="2009-06-25",
                                places=[("殿堂曲", "niconico")]),
                vt.VocalistSong(title="歌B", ja="歌B", year="2010", date="2010-01-05",
                                places=[("其他", "niconico")], kind=vt.OTHER_UNHALL)])

    def test_only_the_year_pages_are_generated(self):
        work = self._big_work()
        with mock.patch.object(vt, "get_output_path", return_value=Path("/tmp/out")):
            specs = vt.page_specs(work)
        # 分类页也算在建的名单里（年份子页挂着它）
        self.assertEqual(["Category:初音未来模板", "Template:初音未来/2009",
                          "Template:初音未来/2010"],
                         [spec["name"] for spec in specs])
        self.assertEqual({"year", "category"}, {spec["kind"] for spec in specs})
        self.assertEqual("歌姬模板_初音未来_2009.wikitext", specs[1]["file"].name)

    def test_the_doc_page_is_left_alone_too(self):
        """既有模板的文档页可能有自己的内容，这一模式不去动它。"""
        work = self._big_work()
        self.assertNotIn("/doc", [spec["name"] for spec in vt.page_specs(work)])

    def test_split_without_the_flag_still_writes_the_main_template(self):
        work = self._big_work()
        work.subpages_only = False
        names = [spec["name"] for spec in vt.page_specs(work)]
        self.assertEqual(["Category:初音未来模板", "Template:初音未来/2009",
                          "Template:初音未来/2010", "Template:初音未来/doc",
                          "Template:初音未来"], names)

    def test_prepare_work_carries_the_flag(self):
        entries = [vt.HallEntry("歌A", "歌A", vt.RANK_HALL, "niconico", "2009")]
        facts = {"歌A": _fact("歌A", stations=("niconico",), date="2009-06-25")}
        with mock.patch.object(vt.wiki_api, "category_members", return_value=["歌A"]), \
                mock.patch.object(vt, "fetch_halls", return_value=(entries, ["P"])), \
                mock.patch.object(vt, "fetch_song_facts", return_value=facts):
            work = vt.prepare_work("初音未来", True, subpages_only=True)
        self.assertTrue(work.subpages_only)
        self.assertTrue(work.split)
        self.assertIn("1 首曲子", work.summary)
        self.assertIn("自己挂到主模板上", vt.build_doc(work))

    def test_the_copy_keeps_the_mode(self):
        copied = self._big_work().copy()
        self.assertTrue(copied.subpages_only)
        self.assertTrue(copied.split)


if __name__ == "__main__":
    unittest.main()

class PlaceYearGroupingTest(unittest.TestCase):
    """单页模板里各站点的年份小格，用**这个站点自己的投稿年**。

    用户 2026-12-13 报的 Lily：`WAVE` 在 niconico 是 2012 年投稿、YouTube 是 2019、
    bilibili 是 2023，工具却三站全塞进 `2012年` 小格 —— `_by_year()` 原来只看
    歌曲级的最早投稿年（`song.year`），没看 `place_years`。
    """

    def _work(self) -> vt.VocalistWork:
        return vt.VocalistWork(name="Lily", engine="VOCALOID", split=False, songs=[
            vt.VocalistSong(
                title="WAVE", ja="WAVE", year="2012", date="2012-09-22",
                places=[(vt.RANK_LEGEND, vt.STATION_NICO),
                        (vt.RANK_LEGEND, vt.STATION_YOUTUBE),
                        (vt.RANK_LEGEND, vt.STATION_BILIBILI)],
                place_years={(vt.RANK_LEGEND, vt.STATION_NICO): "2012",
                             (vt.RANK_LEGEND, vt.STATION_YOUTUBE): "2019",
                             (vt.RANK_LEGEND, vt.STATION_BILIBILI): "2023"})])

    def test_by_year_uses_the_station_year(self):
        songs = self._work().songs
        self.assertEqual([("2012", songs)], vt._by_year(songs, vt.RANK_LEGEND, vt.STATION_NICO))
        self.assertEqual([("2019", songs)], vt._by_year(songs, vt.RANK_LEGEND, vt.STATION_YOUTUBE))
        self.assertEqual([("2023", songs)], vt._by_year(songs, vt.RANK_LEGEND, vt.STATION_BILIBILI))

    def test_by_year_falls_back_to_the_song_year(self):
        song = vt.VocalistSong(title="旧曲", ja="旧曲", year="2010", date="2010-01-01",
                               places=[(vt.RANK_LEGEND, vt.STATION_YOUTUBE)])
        self.assertEqual([("2010", [song])],
                         vt._by_year([song], vt.RANK_LEGEND, vt.STATION_YOUTUBE))

    def test_station_cell_groups_by_its_own_year(self):
        songs = self._work().songs
        youtube = "".join(vt._station_value(songs, True, {}, "", vt.RANK_LEGEND,
                                           vt.STATION_YOUTUBE))
        self.assertIn("|group1 = 2019年", youtube)
        self.assertNotIn("2012年", youtube)
        bilibili = "".join(vt._station_value(songs, True, {}, "", vt.RANK_LEGEND,
                                             vt.STATION_BILIBILI))
        self.assertIn("|group1 = 2023年", bilibili)
        self.assertNotIn("2012年", bilibili)

    def test_main_template_puts_wave_in_each_stations_year(self):
        text = vt.build_main_template(self._work())
        self.assertIn("2012年", text)
        self.assertIn("2019年", text)
        self.assertIn("2023年", text)
        # YouTube 那一格下面是 2019 年、bilibili 是 2023 年（不是三站都 2012）
        youtube = text[text.index("|group2 = YouTube"):text.index("|group3 = bilibili")]
        self.assertIn("2019年", youtube)
        self.assertNotIn("2012年", youtube)
        bilibili = text[text.index("|group3 = bilibili"):]
        self.assertIn("2023年", bilibili)
        self.assertNotIn("2012年", bilibili)

    def test_merged_page_groups_by_each_stations_year(self):
        songs = self._work().songs
        value = vt._rank_value(vt.RANK_LEGEND, {vt.STATION_YOUTUBE: songs}, {}, by_year=True)
        text = "".join(value)
        self.assertIn("|group1 = 2019年", text)
        self.assertNotIn("2012年", text)



class SingerNameAcrossScriptsTest(unittest.TestCase):
    """`|演唱 =` 里写的是日文名、模板歌姬是中文条目名时也要认出来。"""

    def test_a_name_that_differs_only_in_cjk_characters_counts(self):
        from utils import vocalist_template as vt
        self.assertTrue(vt._singer_matches(["SF-A2 開発コード miki"], "SF-A2开发代号miki"))
        self.assertTrue(vt._singer_matches(["SF-A2 miki"], "SF-A2开发代号miki"))

    def test_two_different_latin_names_do_not_count(self):
        from utils import vocalist_template as vt
        self.assertFalse(vt._singer_matches(["SF-A2 開発コード miki"], "歌愛ユキ"))
        self.assertFalse(vt._singer_matches(["Lily"], "巡音流歌"))


class PlainDisplayTest(unittest.TestCase):
    """曲名里的排版模板/标签要展开成显示文字（用户 2026-12-13 报的 Template:MAYU）。"""

    def test_coloured_name_becomes_plain_text(self):
        body = ("{{VOCALOID Songbox\n"
                "|歌曲名称 = {{lj|{{color|red|夕}}{{color|orange|立}}"
                "{{color|#FFD700|の}}{{color|green|り}}{{color|blue|ぼ}}"
                "{{color|purple|ん}}}}\n}}")
        self.assertEqual(vt.song_fact("雨落如带", body).ja, "夕立のりぼん")

    def test_big_tag_is_stripped(self):
        body = ("{{VOCALOID Songbox\n"
                "|歌曲名称 = <big><big>{{lj|小さな蛹は繭の中}}</big></big>"
                "<br/>小小的蛹身在茧中\n}}")
        self.assertEqual(vt.song_fact("小小的蛹身在茧中", body).ja, "小さな蛹は繭の中")

    def test_split_alias_chain_keeps_html_tags(self):
        raw = "<big><big>{{lj|小さな蛹は繭の中}}</big></big>"
        self.assertEqual(vt._split_alias_chain(raw), raw)

    def test_single_page_main_template_links_its_documentation(self):
        work = vt.VocalistWork(name="MAYU")
        text = vt.build_main_template(work)
        self.assertIn("<noinclude>{{Documentation}}", text)


class SingerKeyTest(unittest.TestCase):
    """同一个歌姬的不同写法要归成一个键（用户 2026-12-14：ONE / 东北切蒲英 的红链全漏了）。

    以前只按拉丁签名比：VocaDB 上 ONE 的实体名叫 `OИE`（西里尔 И，签名 `oe` ≠ `one`）、
    `Fukase (Unknown)` 的签名是 `fukaseunknown`、`GUMI` / `神威がくぽ` / `音街ウナ` 的签名
    跟条目名 `Megpoid` / `Gackpoid` / `音街鳗` 根本不一样 → 一律判「不是这位歌姬」。
    """

    def test_equivalent_spellings_share_one_key(self):
        self.assertEqual(vt._singer_key("OИE"), vt._singer_key("ONE"))
        self.assertEqual(vt._singer_key("Fukase (Unknown)"), vt._singer_key("Fukase"))
        self.assertEqual(vt._singer_key("GUMI"), vt._singer_key("Megpoid"))
        self.assertEqual(vt._singer_key("神威がくぽ"), vt._singer_key("Gackpoid"))
        self.assertEqual(vt._singer_key("音街ウナ"), vt._singer_key("音街鳗"))
        self.assertEqual(vt._singer_key("東北きりたん"), vt._singer_key("东北切蒲英"))

    def test_different_vocalists_keep_different_keys(self):
        self.assertNotEqual(vt._singer_key("ONE"), vt._singer_key("IA"))
        self.assertNotEqual(vt._singer_key("歌愛ユキ"), vt._singer_key("东北切蒲英"))

    def test_matcher_accepts_the_equivalent_spellings(self):
        for singers, wanted in ((("OИE",), "ONE"),
                                (("Fukase (Unknown)",), "Fukase"),
                                (("GUMI",), "Megpoid"),
                                (("神威がくぽ",), "Gackpoid"),
                                (("音街ウナ",), "音街鳗")):
            self.assertTrue(vt._singer_matches(singers, wanted), (singers, wanted))
        # 歌名里提了别人照样不算
        self.assertFalse(vt._singer_matches(("OИE", "初音ミク"), "东北切蒲英"))


class HallEnginesTest(unittest.TestCase):
    """要抓殿堂页的引擎 = 主引擎 + 现有条目荣誉题头里**实际出现**的引擎。

    音街鳗主引擎 VOICEROID、荣誉多在 VOCALOID；东北切蒲英主引擎 CeVIO（`name_converter`
    的 CeVIO 表优先于 NEUTRINO），荣誉全在 NEUTRINO —— 只抓主引擎一张殿堂页都读不到。
    """

    def _facts(self, *engines):
        return {f"曲{index}": vt.SongFact(title=f"曲{index}", engines=tuple(names))
                for index, names in enumerate(engines)}

    def test_honor_header_engines_are_added_after_the_main_one(self):
        facts = self._facts(("VOCALOID",), ("VOCALOID",), ("VOCALOID",), ("Synthesizer V",))
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_hall_extra_engines=2)):
            self.assertEqual(["VOICEROID", "VOCALOID", "Synthesizer V"],
                             vt._hall_engines("VOICEROID", facts))

    def test_extra_engines_can_be_turned_off(self):
        facts = self._facts(("VOCALOID",))
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_hall_extra_engines=0)):
            self.assertEqual(["CeVIO"], vt._hall_engines("CeVIO", facts))

    def test_unknown_engines_and_missing_facts_are_ignored(self):
        facts = self._facts(("胡编的引擎",))
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_hall_extra_engines=2)):
            self.assertEqual(["UTAU"], vt._hall_engines("UTAU", facts))
            self.assertEqual(["UTAU"], vt._hall_engines("UTAU", None))
        self.assertEqual(["VOCALOID"], vt._hall_engines(""))


class MergedHallTest(unittest.TestCase):
    """主引擎 + 荣誉引擎的殿堂页合并：同一条记录、同一个页面只算一次。"""

    ENTRY = dict(title="深红", ja="深紅", rank=vt.RANK_HALL, station=vt.STATION_NICO,
                 year="2008", page="NEUTRINO殿堂曲/2008年投稿")

    def test_the_same_entry_from_two_engines_is_merged(self):
        shared = vt.HallEntry(**self.ENTRY, pvs=(("niconico", "sm36410688"),))
        other = vt.HallEntry(title="花になる", rank=vt.RANK_LEGEND,
                             page="NEUTRINO传说曲/2010年投稿")
        calls = []

        def fake_fetch(engine, progress=None):
            calls.append(engine)
            if engine == "UTAU":
                return [shared], ["NEUTRINO殿堂曲/2008年投稿"]
            return [shared, other], ["NEUTRINO殿堂曲/2008年投稿",
                                     "NEUTRINO传说曲/2010年投稿"]

        with mock.patch.object(vt, "fetch_halls", side_effect=fake_fetch):
            entries, pages = vt._fetch_halls_merged(["UTAU", "NEUTRINO"])
        self.assertEqual(["UTAU", "NEUTRINO"], calls)
        self.assertEqual(["深红", "花になる"], [entry.title for entry in entries])
        self.assertEqual(["NEUTRINO殿堂曲/2008年投稿", "NEUTRINO传说曲/2010年投稿"], pages)


class ThumbinfoTitleTest(unittest.TestCase):
    """标题变体：站上 `sister's noise` 用直引号、殿堂页可能抄成弯引号。"""

    def test_curly_quotes_are_normalised(self):
        self.assertIn("sister's noise", vt._title_variants("sister’s noise"))

    def test_existing_page_under_another_quote_marks_the_title_as_existing(self):
        answers = [{"sister’s noise": False}, {"sister's noise": True}]
        with mock.patch.object(vt.wiki_api, "pages_exist", side_effect=answers):
            self.assertEqual({"sister’s noise": True},
                             vt._pages_exist_loose(["sister’s noise"]))


class ThumbinfoFallbackTest(unittest.TestCase):
    """VocaDB 曲库里也查不到的红链：按 nicovideo 稿件的标题 / 说明核对歌姬。

    东北切蒲英的 NEUTRINO 殿堂红链全是 P 主翻唱（殿堂页不写 `|歌手 =`、VocaDB 也没有），
    唯一能核的就是稿件本身（实测 25 条样本 24 条标题/说明里写着歌姬名）。
    """

    INFO = {"id": "sm36410688", "title": "【AIきりたん】深紅 / 島谷ひとみ【カバー】",
            "description": "きりたんに歌ってもらいました", "date_utc8": "2008-12-01"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="thumbinfo-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _entry(self, video_id="sm36410688"):
        return vt.HallEntry("深红", "深紅", vt.RANK_HALL, vt.STATION_NICO, "2008",
                            page="NEUTRINO殿堂曲/2008年投稿",
                            pvs=(("niconico", video_id),))

    def test_song_is_added_when_the_upload_names_the_vocalist(self):
        work = _work("东北切蒲英")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True)), \
                mock.patch.object(vt, "_thumbinfo", return_value=self.INFO) as thumbinfo, \
                mock.patch.object(vt, "_pages_exist_loose", return_value={"深红": False}):
            added = vt._fill_red_links_from_thumbinfo(work, {"深红": [self._entry()]},
                                                      set(), "东北切蒲英")
        self.assertEqual(1, added)
        thumbinfo.assert_called_once_with("sm36410688")
        song = work.songs[0]
        # 2026-12-15 起：稿件洗净后的日文原名 `深紅` 同时做红链目标与显示名
        self.assertEqual(("深紅", "深紅"), (song.title, song.ja))
        self.assertEqual("殿堂页（稿件核对）", song.source)
        self.assertIn("sm36410688", song.note)
        self.assertIn("标题/说明", song.note)
        self.assertEqual(1, len(work.flags))
        self.assertIn("按稿件信息核出 1 首", work.summary)

    def test_upload_without_the_vocalist_name_is_skipped(self):
        work = _work("东北切蒲英")
        info = dict(self.INFO, title="青く青く光る", description="初音ミク")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True)), \
                mock.patch.object(vt, "_thumbinfo", return_value=info), \
                mock.patch.object(vt, "_pages_exist_loose", return_value={"深红": False}):
            self.assertEqual(0, vt._fill_red_links_from_thumbinfo(
                work, {"深红": [self._entry()]}, set(), "东北切蒲英"))
        self.assertEqual([], work.songs)

    def test_titles_already_checked_by_vocadb_are_skipped(self):
        """VocaDB 那条路已经核过的分桶键 → 不用再查稿件。"""
        work = _work("东北切蒲英")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True)), \
                mock.patch.object(vt, "_thumbinfo") as thumbinfo, \
                mock.patch.object(vt, "_pages_exist_loose", return_value={}):
            self.assertEqual(0, vt._fill_red_links_from_thumbinfo(
                work, {"深红": [self._entry()]}, {"深红"}, "东北切蒲英"))
        thumbinfo.assert_not_called()

    def test_existing_page_is_still_added_with_a_note(self):
        """站上已有条目、但这位歌姬还没收录 → 稿件核到后照样补进模板（方案 A）。

        实测 `キセキ` 指向站上已存在的条目时旧逻辑直接跳过；现在按日文原名补进来并注明。
        """
        work = _work("东北切蒲英")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True)), \
                mock.patch.object(vt, "_thumbinfo", return_value=self.INFO), \
                mock.patch.object(vt, "_pages_exist_loose", return_value={"深红": True}):
            added = vt._fill_red_links_from_thumbinfo(
                work, {"深红": [self._entry()]}, set(), "东北切蒲英")
        self.assertEqual(1, added)
        song = work.songs[0]
        self.assertEqual(("深紅", "深紅"), (song.title, song.ja))
        self.assertTrue(song.page_exists)
        self.assertIn("原曲条目「深红」已在站上", song.note)
        self.assertIn("但没收录东北切蒲英这一版", song.note)

    def test_title_is_cleaned_of_credits_and_original_singer(self):
        """稿件标题里的歌姬标注、说明、原曲歌手不能留在红链的显示名里。

        实测 `キセキ` 的 sm33323972 标题是 `[琴葉茜・葵]　キセキ　[歌うVOICEROID]`，
        人工版写的是 `[[キセキ]]`；`深紅` 的稿件标题带原曲歌手。
        """
        self.assertEqual("キセキ", vt._thumbinfo_song_title(
            {"title": "[琴葉茜・葵]　キセキ　[歌うVOICEROID]"}))
        self.assertEqual("深紅", vt._thumbinfo_song_title(self.INFO))
        self.assertEqual("slight light", vt._thumbinfo_song_title(
            {"title": "【雪歌ユフ】slight light【オリジナル】"}))
        self.assertEqual("Magnet", vt._thumbinfo_song_title(
            {"title": "【UTAU】Magnet【Deon & Mugen】"}))
        self.assertEqual("", vt._thumbinfo_song_title({}))

    def test_latin_names_are_matched_on_word_boundaries(self):
        """`ONE` 不能靠子串匹配 —— `stone` / `Only One` 都会误命中。"""
        self.assertTrue(vt._thumbinfo_mentions("【ONE】夜に駆ける", ["ONE"]))
        self.assertFalse(vt._thumbinfo_mentions("stone in the river", ["ONE"]))
        self.assertFalse(vt._thumbinfo_mentions("Only One", ["ONE"]))     # 短名要求大小写一致
        self.assertTrue(vt._thumbinfo_mentions("歌名 by GUMI", ["GUMI"]))   # 4 字母以上不分大小写
        self.assertFalse(vt._thumbinfo_mentions("gumixyz", ["GUMI"]))
        self.assertTrue(vt._thumbinfo_mentions("【AIきりたん】深紅", ["东北切蒲英", "きりたん"]))
        self.assertFalse(vt._thumbinfo_mentions("初音ミク", ["きりたん"]))

    def test_cache_serialises_datetimes(self):
        """`chart_nico.thumbinfo()` 的投稿日期是 `datetime`，缓存不能因此写崩。"""
        from datetime import datetime
        work = _work("东北切蒲英")
        info = {"id": "sm36410688", "title": "【AIきりたん】深紅",
                "date_utc8": datetime(2008, 12, 1, 0, 0, 0),
                "length": datetime(2008, 12, 1, 0, 4, 3)}
        with mock.patch.object(vt, "get_output_path", return_value=str(self.tmp)), \
                mock.patch.object(vt, "_thumbinfo", return_value=info):
            vt._write_thumbinfo_cache("sm36410688", info)
            cached = vt._read_thumbinfo_cache("sm36410688")
        self.assertEqual("2008-12-01 00:00:00", cached["date_utc8"])   # 存成字符串
        self.assertIn("深紅", cached["title"])

    def test_the_probe_budget_is_shared_across_engines(self):
        """一次生成只查有限首（VOCALOID 殿堂页红链上万条），殿堂页少的引擎先查。"""
        pending = {
            "甲": [self._entry("sm1")],
            "乙": [vt.HallEntry("乙", "乙", vt.RANK_HALL, vt.STATION_NICO, "2009",
                                page="VOCALOID殿堂曲/2009年投稿",
                                pvs=(("niconico", "sm2"),))],
            "丙": [vt.HallEntry("丙", "丙", vt.RANK_HALL, vt.STATION_NICO, "2009",
                                page="VOCALOID殿堂曲/2009年投稿",
                                pvs=(("niconico", "sm3"),))],
        }
        picked, skipped = vt._thumbinfo_budget(pending, 2)
        self.assertEqual(2, len(picked))
        self.assertEqual(1, skipped)
        self.assertIn("甲", picked)                  # NEUTRINO 只有 1 条 → 先挑它
        self.assertEqual(pending, vt._thumbinfo_budget(pending, 0)[0])   # 0 = 不限制

        work = _work("东北切蒲英")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True,
                                                      vocalist_thumbinfo_limit=1)), \
                mock.patch.object(vt, "_thumbinfo") as thumbinfo, \
                mock.patch.object(vt, "_pages_exist_loose",
                                  return_value={"甲": False, "乙": False, "丙": False}):
            self.assertEqual(0, vt._fill_red_links_from_thumbinfo(work, pending, set(),
                                                                 "东北切蒲英"))
        self.assertEqual(1, thumbinfo.call_count)
        self.assertIn("还有2首红链没核", work.summary)

    def test_the_switch_turns_the_probe_off(self):
        work = _work("东北切蒲英")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=False)), \
                mock.patch.object(vt, "_thumbinfo") as thumbinfo:
            self.assertEqual(0, vt._fill_red_links_from_thumbinfo(
                work, {"深红": [self._entry()]}, set(), "东北切蒲英"))
        thumbinfo.assert_not_called()

    def test_cache_write_survives_any_value(self):
        """稿件信息里混进什么怪值都不能把缓存写崩（这次崩的是 `datetime`）。"""
        import json
        from datetime import datetime

        class Opaque:
            def __str__(self):
                return "opaque"

        info = {"id": "sm36410688", "title": "【AIきりたん】深紅",
                "date_jst": datetime(2008, 12, 1, 0, 0, 0),
                "tags": [b"bytes", {"nested": datetime(2009, 1, 2)}],
                "extra": (1, 2, Opaque()), "count": None}
        with mock.patch.object(vt, "get_output_path", return_value=str(self.tmp)):
            vt._write_thumbinfo_cache("sm36410688", info)      # 不抛异常
            cached = vt._read_thumbinfo_cache("sm36410688")
            path = vt._thumbinfo_cache_path("sm36410688")
            raw = json.loads(path.read_text(encoding="utf-8"))  # 文件本身是合法 JSON
        self.assertEqual("2008-12-01 00:00:00", cached["date_jst"])
        self.assertEqual("2009-01-02 00:00:00", cached["tags"][1]["nested"])
        self.assertEqual("opaque", cached["extra"][2])
        self.assertEqual([1, 2], cached["extra"][:2])
        self.assertIsNone(cached["count"])
        self.assertIn("深紅", raw["info"]["title"])

    def test_thumbinfo_returns_serialisable_info(self):
        """`chart_nico.thumbinfo()` 现取的 `datetime` 要归一后再交给缓存与调用方。"""
        from datetime import datetime
        from utils import chart_nico

        raw = {"id": "sm36410688", "title": "【AIきりたん】深紅",
               "date_utc8": datetime(2008, 12, 1)}
        with mock.patch.object(vt, "get_output_path", return_value=str(self.tmp)), \
                mock.patch.object(chart_nico, "thumbinfo", return_value=raw):
            info = vt._thumbinfo("sm36410688")
            cached = vt._read_thumbinfo_cache("sm36410688")
        self.assertEqual("2008-12-01 00:00:00", info["date_utc8"])
        self.assertEqual(info, cached)

    def test_read_cache_ignores_broken_files(self):
        """缓存文件坏了只影响这一次核对，不能抛给上层。"""
        with mock.patch.object(vt, "get_output_path", return_value=str(self.tmp)):
            path = vt._thumbinfo_cache_path("sm1")
            path.parent.mkdir(parents=True, exist_ok=True)
            for broken in ("not json at all", "[1, 2, 3]", '{"at": 0, "info": "x"}'):
                path.write_text(broken, encoding="utf-8")
                self.assertIsNone(vt._read_thumbinfo_cache("sm1"))
            path.write_text('{"at": 0}', encoding="utf-8")         # 缺 info
            self.assertIsNone(vt._read_thumbinfo_cache("sm1"))
            path.write_text('{"at": 0, "info": {"id": "sm1"}}', encoding="utf-8")
            self.assertIsNone(vt._read_thumbinfo_cache("sm1"))     # 过期（at=0）


class RedLinkCleanupTest(unittest.TestCase):
    """用户 2026-12-15 的 NEUTRINO 红链清洗：二创独立成条、同曲合并、色标路不重复。"""

    def _entry(self, title, ja="", video="sm1", year="2020",
               page="NEUTRINO殿堂曲/2020年投稿", colors=()):
        return vt.HallEntry(title, ja, vt.RANK_HALL, vt.STATION_NICO, year, page=page,
                            pvs=(("niconico", video),), colors=tuple(colors))

    def test_derivative_with_own_japanese_name_gets_its_own_red_link(self):
        """`[[吃苹果之歌|まわすんごのうた]]`：原曲条目已在站上，但这是独立的二创 → 用日文原名。"""
        entry = self._entry("吃苹果之歌", "まわすんごのうた", "sm36687739")
        self.assertEqual(("まわすんごのうた", "まわすんごのうた", True),
                         vt._red_link_names(entry, "まわすんごのうた", True,
                                            "まわすんごのうた"))

    def test_derivative_without_japanese_name_keeps_the_original_page(self):
        """`[[吃苹果之歌|brikas之歌]]`：核不到日文原名 → 仍挂原曲条目、显示名写二创名。"""
        entry = self._entry("吃苹果之歌", "brikas之歌", "sm36695679")
        self.assertEqual(("吃苹果之歌", "brikas之歌", False),
                         vt._red_link_names(entry, "", True, ""))

    def test_cover_on_existing_page_keeps_the_link_and_shows_japanese_name(self):
        """`[[剪切线]](翻)`：同曲翻唱保留已有条目链接，显示名用日文原名。"""
        entry = self._entry("剪切线", "剪切线", "sm1")
        self.assertEqual(("剪切线", "キリトリセン", False),
                         vt._red_link_names(entry, "キリトリセン", True, "キリトリセン"))

    def test_marks_skips_buckets_already_consumed_by_vocadb_or_thumbinfo(self):
        """色标那条路要跳过 VocaDB / 稿件已消费的 PV —— NEUTRINO 2020 段成对重复的根因。"""
        work = _work("东北切蒲英")
        work.hall_colors = ("#7F3D61",)
        entries = [self._entry("青苹果", "青苹果", "sm1", colors=("#7F3D61",)),
                   self._entry("红苹果", "红苹果", "sm2", colors=("#7F3D61",))]
        with mock.patch.object(vt, "_pages_exist_loose", return_value={}):
            added, _skipped = vt._fill_red_links_from_marks(
                work, entries, "东北切蒲英", ("#7F3D61",),
                skip_keys={("niconico", "sm1")})
        self.assertEqual(1, added)
        self.assertEqual(["红苹果"], [song.title for song in work.songs])

    def test_thumbinfo_reports_consumed_keys(self):
        """稿件核对命中的桶键要回传，供色标那条路跳过。"""
        work = _work("东北切蒲英")
        info = {"id": "sm36410688", "title": "【AIきりたん】深紅 / 島谷ひとみ【カバー】",
                "description": "きりたんに歌ってもらいました", "date_utc8": "2008-12-01"}
        entry = vt.HallEntry("深红", "深紅", vt.RANK_HALL, vt.STATION_NICO, "2008",
                             page="NEUTRINO殿堂曲/2008年投稿",
                             pvs=(("niconico", "sm36410688"),))
        consumed = []
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_thumbinfo_probe=True)), \
                mock.patch.object(vt, "_thumbinfo", return_value=info), \
                mock.patch.object(vt, "_pages_exist_loose", return_value={"深红": False}):
            added = vt._fill_red_links_from_thumbinfo(
                work, {("niconico", "sm36410688"): [entry]}, set(), "东北切蒲英",
                consumed=consumed)
        self.assertEqual(1, added)
        self.assertEqual([("niconico", "sm36410688")], consumed)

    def test_vocadb_song_without_song_type_borrows_cover_from_upload(self):
        """VocaDB 标 Mashup / 旧缓存缺 songType 时，翻唱与否看稿件标题和标签。

        实测 `对二氯苯×反氯化苯`（281823 是 Mashup，稿件 tags 写「東北きりたんカバー曲」）。
        """
        work = _work("东北切蒲英")
        entry = vt.HallEntry("对二氯苯×反氯化苯", "", vt.RANK_HALL, vt.STATION_NICO, "2020",
                             page="NEUTRINO殿堂曲/2020年投稿",
                             pvs=(("niconico", "sm36853018"),))
        catalog = [{"id": 281823,
                    "name": "パラジクロロベンゼン×アンチクロロベンゼン",
                    "date": "2020-05-13", "singers": ("東北きりたん",),
                    "pvs": (("NicoNicoDouga", "sm36853018"),),
                    "songType": "Mashup"}]
        info = {"id": "sm36853018",
                "title": "【AIきりたん】パラジクロロベンゼン×アンチクロロベンゼン 合わせてみた【ガルナ/オワタP】",
                "tags": "東北きりたんカバー曲 合わせてみた"}
        with mock.patch.object(vt, "_red_link_catalog_limit", return_value=6000), \
                mock.patch.object(vt.vocadb, "find_artists",
                                  return_value=[{"id": 36207, "name": "東北きりたん"}]), \
                mock.patch.object(vt.vocadb, "artist_catalog", return_value=catalog), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value={}), \
                mock.patch.object(vt, "_pages_exist_loose", return_value={}), \
                mock.patch.object(vt, "_thumbinfo", return_value=info):
            added = vt.fill_red_links_from_vocadb(work, [entry])
        self.assertEqual(1, added)
        song = work.songs[0]
        self.assertEqual("パラジクロロベンゼン×アンチクロロベンゼン", song.title)
        self.assertTrue(song.cover)
        self.assertIn("标成翻唱", song.note)


class ForeignNameTest(unittest.TestCase):
    """用户 2026-12-15：bilibili / YouTube 条目的日文原名（待复核清单里写成中文名）。"""

    def _entry(self, title, ja="", station=None, video="BV1test", year="2023",
               rank=vt.RANK_HALL, page="CeVIO殿堂曲/bilibili投稿"):
        station = station or vt.STATION_BILIBILI
        return vt.HallEntry(title, ja, rank, station, year, page=page,
                            pvs=((station, video),))

    def _song(self, title, ja="", page_exists=False, stations=(), note=""):
        return vt.VocalistSong(title=title, ja=ja or title, year="2023",
                               date="2023-03-15", page_exists=page_exists,
                               places=tuple((vt.RANK_HALL, st) for st in stations),
                               source="殿堂页（色标核对）", note=note,
                               flag=note)

    def test_bilibili_title_helpers(self):
        """B 站标题/简介 → 日文原名（实测 2026-12-15 的 16 条）。"""
        cases = [
            (("一边听俊达萌唱「はいよろこんで」一边运动减肥！", ""), "はいよろこんで"),
            (("AIきりたん 红军最强大 日语版 中日字幕【AIきりたんによる赤軍に勝る者なし日本語吹替版】ruse君", ""),
             "赤軍に勝る者なし"),
            (("【中国軍歌(日语中字)】強軍戦歌_强军战歌【東北きりたん切蒲英】", ""), "強軍戦歌"),
            (("トンチンカンフルエンサー ／ 南ノ南 FEAT.くもう&東北きりたん", ""),
             "トンチンカンフルエンサー"),
            (("バイト巫女と純情アクアパッツァ / 南ノ南 feat.東北きりたんxフリモメン", ""),
             "バイト巫女と純情アクアパッツァ"),
            (("【AI KIRITAN】沙丁鱼", "BGM：ころんば4号 - イワシがつちからはえてくるんだ"),
             "イワシがつちからはえてくるんだ"),
            (("ぬぬぬ…＼強風オールバック", ""), "強風オールバック"),
            (("一边听俊达萌唱「超主人公」一边运动减肥！", ""), "超主人公"),
            (("一边听俊达萌唱「ダダダダダル」一边运动减肥！", ""), "ダダダダダル"),
            (("一边听俊达萌唱「どりーむもーど」一边运动减肥！", ""), "どりーむもーど"),
            (("一边听俊达萌唱「次元通信」一边运动减肥！", ""), "次元通信"),
            (("一边听俊达萌唱「アダチ・レイ～kiritan ver～」一边运动减肥！", ""), "アダチ・レイ"),
            # 标题里只有中文/英文说明的，不硬当曲名
            (("【MV还原】Brainrot / Zundamon【NEUTRINO翻唱】Zundamon翻唱", ""), ""),
            (("ぬぬぬ…／社会貢献/ネ土会ェ貝南犬☆カゞんIよ″るノDA!!｡", ""), ""),
        ]
        for args, want in cases:
            self.assertEqual(want, vt._foreign_title_from_bilibili(*args), args[0])

    def test_youtube_title_helpers(self):
        """YouTube（noembed）标题 → 日文原名（实测 2026-12-15 的 10 条）。"""
        cases = [
            ("小さな世界　歌：AIきりたん（歌詞付き）", "小さな世界"),
            ("ドキドキドン！一年生　歌：AIきりたん（歌詞付き）", "ドキドキドン！一年生"),
            ("手のひらを太陽に　歌：AIきりたん（歌詞付き）", "手のひらを太陽に"),
            ("翼をください（混声三部合唱）　歌：AIきりたん、AI謡子（歌詞付き）", "翼をください"),
            ("ドレミのうた　歌：AIきりたん、AI謡子　（歌詞付き）", "ドレミのうた"),
            ("一年生になったら 歌：AIきりたん、AI謡子 （歌詞付き）", "一年生になったら"),
            ("ありがとうさようなら　歌：AIきりたん、AI謡子（歌詞付き）", "ありがとうさようなら"),
            ("さよならぼくたちのほいくえん　歌：AIきりたん（歌詞付き）", "さよならぼくたちのほいくえん"),
            ("はじめの一歩　歌：AIきりたん、AI謡子（歌詞付き）", "はじめの一歩"),
            ("はらぺこあおむし(AIきりたん) 赤ちゃん泣き止む", "はらぺこあおむし"),
        ]
        for title, want in cases:
            self.assertEqual(want, vt._foreign_title_from_youtube(title), title)

    def test_gradient_text_and_fullwidth_cover(self):
        """`{{gradient text|red,gold|{{lj|超主人公}}}}` 能展开；`（翻）` 全角也认。"""
        self.assertEqual("超主人公",
                         vt._plain_display("{{gradient text|red,gold|{{lj|超主人公}}}}"))
        self.assertTrue(vt.HALL_COVER_RE.search("[[强风大背头]]（翻）"))
        self.assertTrue(vt.HALL_COVER_RE.search("[[强风大背头]](翻)"))

    def test_red_link_uses_bilibili_metadata_for_target_and_display(self):
        """红链条目（无页面）：用 B 站视频标题/简介的日文原名当目标和显示名。"""
        work = _work("东北切蒲英")
        song = self._song("世界真细小", stations=(vt.STATION_YOUTUBE,))
        work.songs.append(song)
        work.flags.append({"title": "世界真细小", "ja": "世界真细小", "reason": "红链",
                           "rank": vt.RANK_LEGEND, "station": vt.STATION_YOUTUBE,
                           "year": "2020"})
        entry = self._entry("世界真细小", "世界真细小", station=vt.STATION_YOUTUBE,
                            video="1SNgffRZsRE", year="2020",
                            page="NEUTRINO传说曲/YouTube投稿")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=True)), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", return_value={}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt, "_youtube_oembed",
                                  return_value={"title": "小さな世界　歌：AIきりたん（歌詞付き）",
                                                "author_name": "みんなのおんがくしつ"}):
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(1, changed)
        self.assertEqual("小さな世界", song.title)
        self.assertEqual("小さな世界", song.ja)
        self.assertFalse(song.page_exists)
        self.assertIn("YouTube 视频标题", song.note)
        self.assertIn("小さな世界", song.note)
        self.assertEqual("小さな世界", work.flags[0]["title"])

    def test_existing_page_keeps_link_and_shows_declared_japanese_name(self):
        """站上已有中文页（`强风大背头`）：链接仍指原页，显示名写条目的日文原名。"""
        work = _work("东北切蒲英")
        song = self._song("强风大背头", page_exists=True,
                          stations=(vt.STATION_BILIBILI,))
        work.songs.append(song)
        entry = self._entry("强风大背头", "强风大背头", video="BV19k4y1K7iE")
        page = ("{{标题替换|{{lj|強風オールバック}}}}\n"
                "{{VOCALOID Songbox|歌曲名称 = {{lj|強風オールバック}}<br/>强风大背头}}")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=True)), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text",
                                  return_value={"强风大背头": page}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}):
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(1, changed)
        self.assertEqual("强风大背头", song.title)
        self.assertEqual("強風オールバック", song.ja)
        self.assertTrue(song.page_exists)
        self.assertIn("站上已有条目「强风大背头」", song.note)

    def test_redirect_uses_canonical_page_name(self):
        """重定向页（`超主人公` → `超级主角`）：目标用真页名，显示名仍是日文原名。"""
        work = _work("东北切蒲英")
        song = self._song("超主人公", page_exists=True,
                          stations=(vt.STATION_BILIBILI,))
        work.songs.append(song)
        entry = self._entry("超主人公", "超主人公", video="BV1vK5DzHECs", year="2025")
        page = ("{{标题替换|{{gradient text|red,gold|{{lj|超主人公}}}}}}\n"
                "{{VOCALOID Songbox|歌曲名称 = {{lj|超主人公}}}}")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=True)), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text",
                                  return_value={"超主人公": page}), \
                mock.patch.object(vt.wiki_api, "redirect_targets",
                                  return_value={"超主人公": "超级主角"}):
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(1, changed)
        self.assertEqual("超级主角", song.title)
        self.assertEqual("超主人公", song.ja)

    def test_confirmed_override_for_quoted_cover(self):
        """`这么可爱真是抱歉`（B 站 view 取不到）：按用户确认的映射写 `可愛くてごめん`。"""
        work = _work("东北切蒲英")
        song = self._song("这么可爱真是抱歉", stations=(vt.STATION_BILIBILI,))
        work.songs.append(song)
        entry = self._entry("这么可爱真是抱歉", video="BV1zG4y1U7pR", year="2023",
                            rank=vt.RANK_LEGEND)
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=True)), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", return_value={}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt, "_foreign_bilibili_view", return_value={}):
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(1, changed)
        self.assertEqual("可愛くてごめん", song.title)
        self.assertEqual("可愛くてごめん", song.ja)
        self.assertIn("按用户确认的日文原名", song.note)

    def test_unknown_metadata_keeps_chinese_name(self):
        """外站信息取不到、页面也没有：保留中文名，不乱改。"""
        work = _work("东北切蒲英")
        song = self._song("没名曲", ja="没名曲", stations=(vt.STATION_BILIBILI,))
        work.songs.append(song)
        entry = self._entry("没名曲", video="BV1unknown")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=True)), \
                mock.patch.object(vt.wiki_api, "fetch_pages_text", return_value={}), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt, "_foreign_bilibili_view", return_value={}):
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(0, changed)
        self.assertEqual("没名曲", song.title)
        self.assertEqual("没名曲", song.ja)

    def test_switch_off_leaves_names_alone(self):
        """`vocalist_foreign_names=False` 时整条路不跑。"""
        work = _work("东北切蒲英")
        song = self._song("世界真细小", stations=(vt.STATION_YOUTUBE,))
        work.songs.append(song)
        entry = self._entry("世界真细小", station=vt.STATION_YOUTUBE, video="1SNgffRZsRE")
        with mock.patch.object(vt, "get_config",
                               return_value=mock.Mock(vocalist_foreign_names=False)), \
                mock.patch.object(vt, "_youtube_oembed") as oembed:
            changed = vt._fill_foreign_names(work, [entry], "东北切蒲英")
        self.assertEqual(0, changed)
        self.assertEqual("世界真细小", song.title)
        oembed.assert_not_called()


class HallVersionTest(unittest.TestCase):
    """多版本条目：殿堂页 `(5人版)` 这类版本尾注保留在显示名里（用户 2026-12-16）。

    实测 MEIKO 2008 的 `卑怯戦隊うろたんだー` 有两条：`01-25 04:52` 五人版、
    `09-18 23:34` がくぽ×ＫＡＩＴＯ＋α 翻唱；`_placements()` 以前按 `(title, ja)`
    去重，把 09-18 整条吞了，2007 传说那行也看不到版本身份。
    """

    PAGE = (
        "{{Temple Song\n|nnd_id = sm2129043\n|P主 = {{lj|シンP}}\n"
        "|投稿时间 = 2008-01-25 04:52\n|曲目 = [[卑怯战队UROTANDA]](5人版)\n}}\n"
        "{{Temple Song\n|nnd_id = sm4666952\n|P主 = kobapie\n"
        "|投稿时间 = 2008-09-18 23:34\n|曲目 = [[卑怯战队UROTANDA]](翻)\n}}\n"
    )

    def test_version_suffixes_are_recognized(self):
        self.assertEqual("(5人版)", vt._hall_version("[[卑怯战队UROTANDA]](5人版)"))
        self.assertEqual(" (short ver.)", vt._hall_version("[[Nostalogic]] (short ver.)"))
        self.assertEqual("(初版)", vt._hall_version("[[某曲]](初版)<ref>备注</ref>"))
        self.assertEqual("(填词)", vt._hall_version("{{lj|[[某曲]]}}(填词)"))
        self.assertEqual("", vt._hall_version("[[某曲]](翻)"))
        self.assertEqual("", vt._hall_version("[[某曲]](livetune)"))
        self.assertEqual("", vt._hall_version("[[某曲]]"))

    def test_parse_hall_page_keeps_the_version_suffix(self):
        entries = vt.parse_hall_page("VOCALOID殿堂曲/2008年投稿", self.PAGE)
        self.assertEqual(2, len(entries))
        self.assertEqual("(5人版)", entries[0].version)
        self.assertFalse(entries[0].cover)
        self.assertEqual("", entries[1].version)
        self.assertTrue(entries[1].cover)

    def test_red_link_display_name_keeps_the_version_suffix(self):
        entry = vt.HallEntry("卑怯战队UROTANDA", "卑怯战队UROTANDA", vt.RANK_HALL,
                             "niconico", "2008", version="(5人版)")
        target, ja, renamed = vt._red_link_names(
            entry, "卑怯戦隊うろたんだー", "卑怯战队UROTANDA", "卑怯戦隊うろたんだー")
        self.assertEqual("卑怯战队UROTANDA", target)
        self.assertEqual("卑怯戦隊うろたんだー(5人版)", ja)
        self.assertFalse(renamed)

    def test_placements_keep_two_versions_with_different_pvs(self):
        base = dict(title="卑怯战队UROTANDA", ja="卑怯戦隊うろたんだー", year="2008",
                    places=[(vt.RANK_HALL, vt.STATION_NICO)],
                    place_years={(vt.RANK_HALL, vt.STATION_NICO): "2008"})
        first = vt.VocalistSong(date="2008-01-25 04:52", pvs=(("niconico", "sm2129043"),),
                                **base)
        second = vt.VocalistSong(date="2008-09-18 23:34", pvs=(("niconico", "sm4666952"),),
                                 cover=True, **base)
        placements = vt._placements([first, second], year="2008")
        items = placements[0][1][vt.STATION_NICO]
        self.assertEqual([first, second], items)

    def test_placements_still_dedupe_the_same_pv(self):
        base = dict(title="卑怯战队UROTANDA", ja="卑怯戦隊うろたんだー", year="2008",
                    places=[(vt.RANK_HALL, vt.STATION_NICO)],
                    place_years={(vt.RANK_HALL, vt.STATION_NICO): "2008"})
        first = vt.VocalistSong(date="2008-01-25 04:52", pvs=(("niconico", "sm2129043"),),
                                **base)
        twin = vt.VocalistSong(date="2008-01-25 04:52", pvs=(("niconico", "sm2129043"),),
                               **base)
        placements = vt._placements([first, twin], year="2008")
        self.assertEqual([first], placements[0][1][vt.STATION_NICO])


class ReviewNoiseTest(unittest.TestCase):
    """待复核降噪（用户 2026-12-16）：日文汉字曲名 / `#` 开头 / 版括号不再误报。"""

    def test_true_japanese_titles_are_not_flagged(self):
        self.assertTrue(vt._looks_japanese_title("深紅"))
        self.assertTrue(vt._looks_japanese_title("強軍戦歌"))
        self.assertTrue(vt._looks_japanese_title("管理"))
        self.assertFalse(vt._looks_japanese_title("红辣椒"))
        self.assertFalse(vt._looks_japanese_title("brikas之歌"))
        self.assertFalse(vt._looks_japanese_title("Get_Down舞"))

    def test_hash_at_start_and_version_brackets_are_not_suspicious(self):
        self.assertFalse(vt._is_suspect_wiki_target("#超絶KawaiiDJターン"))
        self.assertFalse(vt._is_suspect_wiki_target("序曲(ドリンゴ食エスト)"))
        self.assertFalse(vt._is_suspect_wiki_target("青鸟(火影忍者)"))
        self.assertTrue(vt._is_suspect_wiki_target("红辣椒(歌曲)"))
        self.assertTrue(vt._is_suspect_wiki_target("崖上的波妞#相关音乐"))
        self.assertTrue(vt._is_suspect_wiki_target("Get_Down舞"))

    def test_audit_skips_auto_checked_flags(self):
        work = _work("东北切蒲英")
        work.songs = [
            vt.VocalistSong(title="サクラ", ja="サクラ", year="2021",
                            places=[(vt.RANK_HALL, vt.STATION_NICO)], page_exists=False,
                            flag="自动"),
            vt.VocalistSong(title="深紅", ja="深紅", year="2020",
                            places=[(vt.RANK_HALL, vt.STATION_NICO)], page_exists=False,
                            flag="人工"),
        ]
        work.flags = [
            {"title": "サクラ", "ja": "サクラ", "reason": "自动", "auto": True},
            {"title": "深紅", "ja": "深紅", "reason": "人工", "auto": False},
        ]
        rows = vt.audit_red_links(work)
        self.assertEqual([("深紅", "还没人工复核")],
                         [(row["title"], row["problem"]) for row in rows])


class InferCoverTest(unittest.TestCase):
    """殿堂页漏写 `(翻)` 的翻唱：按 VocaDB 同名曲目补 `*`（用户 2026-12-16）。"""

    def _work(self):
        work = _work("东北切蒲英")
        work.songs = []
        work.flags = []
        return work

    def _song(self, **kw):
        base = dict(title="好饿好饿的毛毛虫", ja="はらぺこあおむし", year="2021",
                    date="2021-05-19", places=[(vt.RANK_LEGEND, vt.STATION_YOUTUBE)],
                    source="殿堂页（色标核对）", page_exists=False,
                    pvs=(("YouTube", "bcqkppqnrq4"),))
        base.update(kw)
        return vt.VocalistSong(**base)

    def test_earlier_same_name_original_by_another_singer_is_a_cover(self):
        work = self._work()
        song = self._song()
        work.songs = [song]
        work.flags = [{"title": song.title, "ja": song.ja, "reason": "殿堂页（色标核对）"}]
        result = {"name": "はらぺこあおむし", "songType": "Original",
                  "singers": ("イア", "神威がくぽ"),
                  "pvs": (("NicoNicoDouga", "sm25652427"),), "date": "2015-02-24"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[result]) as search:
            changed = vt._infer_covers_by_song_name(work)
        self.assertEqual(1, changed)
        self.assertTrue(song.cover)
        self.assertIn("更早的投稿", song.note)
        self.assertIn("sm25652427", work.flags[0]["reason"])
        search.assert_called_once_with("はらぺこあおむし")

    def test_own_original_song_is_not_marked_as_cover(self):
        """`トンチンカンフルエンサー` / `バイト巫女と純情アクアパッツァ`：同名曲目是她自己的原曲。"""
        work = self._work()
        song = self._song(title="トンチンカンフルエンサー", ja="トンチンカンフルエンサー",
                          year="2025", date="2025-04-25",
                          places=[(vt.RANK_HALL, vt.STATION_BILIBILI)],
                          pvs=(("bilibili", "BV1HAWLehEuw"),))
        work.songs = [song]
        result = {"name": "トンチンカンフルエンサー", "songType": "Original",
                  "singers": ("くもう", "東北きりたん"),
                  "pvs": (("bilibili", "113004968608347"),), "date": "2025-04-25"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[result]):
            changed = vt._infer_covers_by_song_name(work)
        self.assertEqual(0, changed)
        self.assertFalse(song.cover)

    def test_cover_type_or_same_pv_or_later_original_is_not_inferred(self):
        work = self._work()
        song = self._song()
        work.songs = [song]
        cover_item = {"name": "はらぺこあおむし", "songType": "Cover", "singers": ("别人",),
                      "pvs": (("NicoNicoDouga", "sm25652427"),), "date": "2015-02-24"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[cover_item]):
            self.assertEqual(0, vt._infer_covers_by_song_name(work))
        same_pv = {"name": "はらぺこあおむし", "songType": "Original", "singers": ("别人",),
                   "pvs": (("YouTube", "bcqkppqnrq4"),), "date": "2015-02-24"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[same_pv]):
            self.assertEqual(0, vt._infer_covers_by_song_name(work))
        later = {"name": "はらぺこあおむし", "songType": "Original", "singers": ("别人",),
                 "pvs": (("NicoNicoDouga", "sm25652427"),), "date": "2024-01-01"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[later]):
            self.assertEqual(0, vt._infer_covers_by_song_name(work))
        self.assertFalse(song.cover)


    def test_kanji_only_name_is_not_inferred(self):
        """纯汉字曲名（`星火`）同名曲目常是另一首歌，不按曲名瞎推断（MEIKO 实测）。"""
        work = self._work()
        song = self._song(title="星火", ja="星火", year="2026", date="2026-05-27 12:00")
        work.songs = [song]
        with mock.patch.object(vt.vocadb, "search_songs") as search:
            self.assertEqual(0, vt._infer_covers_by_song_name(work))
        search.assert_not_called()
        self.assertFalse(song.cover)

    def test_voice_bank_singer_name_blocks_inference(self):
        """VocaDB 歌手写 `MEIKO V3 (Straight)`：同名曲目是这位歌姬自己的原曲，不标翻唱。"""
        work = self._work()
        work.name = "MEIKO"
        song = self._song(title="演奏", ja="プレイオン", year="2025", date="2025-08-26 18:00")
        work.songs = [song]
        result = {"name": "プレイオン", "songType": "Original",
                  "singers": ("MEIKO V3 (Straight)", "初音ミク NT (Original＋)"),
                  "pvs": (("YouTube", "SFZ2-4M9DEk"),), "date": "2025-08-26"}
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[result]):
            changed = vt._infer_covers_by_song_name(work)
        self.assertEqual(0, changed)
        self.assertFalse(song.cover)


class YouTubeTitleTest(unittest.TestCase):
    """YouTube 标题里的「歌：AIきりたん」标签要去掉，剩日文原名。"""

    def test_singer_and_label_are_dropped(self):
        self.assertEqual("ヒロイン育成計画",
                         vt._foreign_title_from_youtube("【AIきりたん】ヒロイン育成計画 【HoneyWorks】"))
        self.assertEqual("ヒロイン育成計画",
                         vt._foreign_title_from_youtube(
                             "ヒロイン育成計画　歌：AIきりたん（歌詞付き）"))


class DisplayNameFromVocadbTest(unittest.TestCase):
    """已有条目、页面名是中文 → 显示名按 VocaDB 日文原名写（用户 2026-12-16）。"""

    def test_existing_page_chinese_title_gets_japanese_display(self):
        work = _work("东北切蒲英")
        work.songs = [vt.VocalistSong(
            title="女主角育成计划", ja="女主角育成计划", year="2020", date="2020-02-27",
            places=[(vt.RANK_OTHER, vt.STATION_YOUTUBE)], kind=vt.OTHER_UNHALL,
            page_exists=True, source="殿堂页（色标核对）",
            pvs=(("YouTube", "ro9EVlv6Nvs"),))]
        work.flags = [{"title": "女主角育成计划", "ja": "女主角育成计划", "reason": "x"}]
        with mock.patch.object(vt.vocadb, "search_songs", return_value=[
                {"name": "ヒロイン育成計画", "songType": "Cover", "singers": ("HoneyWorks",),
                 "pvs": (("YouTube", "ro9EVlv6Nvs"),), "date": "2018-11-08"}]):
            changed = vt._fill_display_names_from_vocadb(work)
        self.assertEqual(1, changed)
        self.assertEqual("女主角育成计划", work.songs[0].title)
        self.assertEqual("ヒロイン育成計画", work.songs[0].ja)
        self.assertIn("按 VocaDB 的日文原名", work.songs[0].note)

    def test_pure_kanji_japanese_title_is_left_alone(self):
        work = _work("东北切蒲英")
        work.songs = [vt.VocalistSong(
            title="管理", ja="管理", year="2020", places=[(vt.RANK_OTHER, vt.STATION_YOUTUBE)],
            kind=vt.OTHER_UNHALL, page_exists=True, source="殿堂页（色标核对）")]
        with mock.patch.object(vt.vocadb, "search_songs") as search:
            self.assertEqual(0, vt._fill_display_names_from_vocadb(work))
        search.assert_not_called()
