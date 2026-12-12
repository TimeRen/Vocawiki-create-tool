# -*- coding: utf-8 -*-
"""巡音流歌模板的「逐字节回放」：用站上正文当夹具，生成结果必须跟夹具一模一样。

夹具 `tests/data/vocalist/luka/` 是 2026-12-12 从 voca.wiki 取下来的
`Template:巡音流歌`、`Template:巡音流歌/2009` … `/2026`、`/doc` 的正文。
要求「质量和站上一样」时，最直接的验收就是：把站上的数据喂回去，
生成结果**一个字符都不差**（含 ∞ 图标、`{{#invoke:Nav|box`、样式串、
投稿时间注释、`<del>`、分类写法）。
"""
import unittest
from pathlib import Path
from unittest import mock

from utils import vocalist_template as vt

DATA = Path(__file__).resolve().parents[1] / "data" / "vocalist" / "luka"
NAME = "巡音流歌"
TITLE = f"Template:{NAME}"
YEARS = [str(year) for year in range(2009, 2027)]


def fixtures():
    """标题 → 站上正文。"""
    data = {f"{TITLE}/{year}": (DATA / f"{year}.txt").read_text(encoding="utf-8")
            for year in YEARS}
    data[TITLE] = (DATA / "main.txt").read_text(encoding="utf-8")
    data[f"{TITLE}/doc"] = (DATA / "doc.txt").read_text(encoding="utf-8")
    return data


def seed_songs(data):
    """站上正文里的曲目 → `VocalistSong`（模拟「数据源给出的曲目」）。"""
    songs = {}
    for year in YEARS:
        for entry in vt.template_song_entries(data[f"{TITLE}/{year}"], year):
            title = str(entry["title"] or "")
            ja = str(entry["ja"] or "")
            key = title or ja
            song = songs.get(key)
            if song is None:
                song = vt.VocalistSong(title=title or ja, ja=ja or title, year=year,
                                       kind=str(entry.get("kind") or ""),
                                       cover=bool(entry.get("cover")),
                                       unlinked=bool(entry.get("unlinked")),
                                       deleted=bool(entry.get("deleted")),
                                       super_engine=str(entry.get("engine") or ""),
                                       anchor=str(entry.get("anchor") or ""),
                                       source="夹具")
                songs[key] = song
            place = (str(entry["rank"] or vt.RANK_OTHER), str(entry["station"]))
            if place not in song.places:
                song.places.append(place)
            song.place_years[place] = year
            song.years = sorted(set(song.years) | {year})
    return list(songs.values())


class LukaGoldenTest(unittest.TestCase):
    """巡音流歌：站上页面回放必须逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.data = fixtures()

        def fake_fetch(titles, refresh=False):
            return {title: cls.data[title] for title in titles if title in cls.data}

        with mock.patch.object(vt.wiki_api, "fetch_pages_text", side_effect=fake_fetch), \
                mock.patch.object(vt, "template_family_pages",
                                  return_value=[f"{TITLE}/{year}" for year in YEARS]), \
                mock.patch.object(vt.wiki_api, "recent_revision_texts", return_value=[]), \
                mock.patch.object(vt.wiki_api, "redirect_targets", return_value={}), \
                mock.patch.object(vt.wiki_api, "pages_exist", return_value=set()), \
                mock.patch.object(vt, "merge_until_from_pages", return_value=""):
            work = vt.VocalistWork(name=NAME, engine="VOCALOID", split=True,
                                   songs=seed_songs(cls.data))
            vt.load_existing(work)
            cls.specs = {spec["name"]: spec["text"] for spec in vt.page_specs(work)}

    def test_every_existing_page_is_byte_identical(self):
        for key, expected in self.data.items():
            self.assertIn(key, self.specs, f"没有生成这一页：{key}")
            self.assertEqual(self.specs[key], expected, f"{key} 跟站上不一致")

    def test_generated_pages_never_use_the_broken_br(self):
        for title, text in self.specs.items():
            self.assertNotIn("</br>", text, title)

    def test_the_infinity_icon_survives(self):
        for text in self.specs.values():
            if NAME in text and "|title = " in text:
                self.assertIn("∞</span>", text)


class RebuildKeepsHandWrittenFormatTest(unittest.TestCase):
    """有新增曲目时页面会重排，但格式（注释、`<del>`、∞、样式）要跟站上同款。"""

    def _work(self):
        work = vt.VocalistWork(name=NAME, engine="VOCALOID", split=True,
                               songs=[vt.VocalistSong(title="新曲", ja="新曲",
                                                     year="2009", date="2009-02-03 04:05")],
                               styles={"titleBg": "#FFB6C1", "titleFg": "#FFFFFF"})
        work.existing = (DATA / "main.txt").read_text(encoding="utf-8")
        work.existing_year = (DATA / "2009.txt").read_text(encoding="utf-8")
        work.existing_doc = (DATA / "doc.txt").read_text(encoding="utf-8")
        return work

    def test_new_song_line_carries_its_post_time_and_the_site_style(self):
        text = vt.build_year_page(self._work(), "2009")
        self.assertIn("| {{#ifeq:{{{1}}}|child|child|}}", text)
        self.assertIn("{{lj|<!--02-03 04:05-->[[", text)

    def test_main_template_keeps_the_infinity_title(self):
        text = vt.build_main_template(self._work())
        self.assertIn("{{#invoke:Nav|box", text)
        self.assertIn("∞</span>", text)


if __name__ == "__main__":
    unittest.main()
