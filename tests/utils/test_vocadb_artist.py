"""`vocadb.find_artist()`：VocaDB 上的歌姬 / P主 名字解析。

用户 2026-12-13 报「Lily 的歌姬模板只有 Vocawiki 有条目的曲子」：Lily 的红链殿堂曲要
按 PV 编号去 VocaDB 核对，而这一步先要 `find_artist()` 找到 artist id。VocaDB 上
VOCALOID 的 Lily 是 artist 139：`name = Lily`、`additionalNames = リリィ`、
`artistType = Vocaloid` —— `nameMatchMode=Auto` 的前 25 条里没有她，以前的实现又只认
「名字与候选名完全相等」，于是找不到、整条红链通道静默跳过。

现在的规则：名字相等**或**候选名出现在别名里都算命中；先查 Auto、没有「唱的人」再查
Exact；候选择优按「唱的人优先、名字完全相等优先」。
"""
import os
from unittest import TestCase, mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["VOCAWIKI_NO_BROWSER_FETCH"] = "1"

from tests.utils.test_vocadb_song import CacheIsolationMixin        # noqa: E402
from utils import vocadb                                            # noqa: E402


def _response(items):
    """够 `vocadb_get().json()` 用的假响应。"""
    response = mock.Mock()
    response.json.return_value = {"items": items}
    return response


def _artist(artist_id, name, artist_type, aliases=""):
    return {"id": artist_id, "name": name, "artistType": artist_type,
            "additionalNames": aliases}


class FindArtistTest(CacheIsolationMixin, TestCase):
    """名字 → artist id。"""

    def setUp(self):
        self._isolate_cache()

    def _patch(self, by_mode):
        """按 `nameMatchMode` 返回不同结果的 `vocadb_get`。"""
        calls = []

        def fake_get(url, params=None, **_kwargs):
            mode = (params or {}).get("nameMatchMode")
            calls.append(((params or {}).get("query"), mode))
            return _response(by_mode.get(mode, []))

        patcher = mock.patch.object(vocadb, "vocadb_get", side_effect=fake_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_an_exact_voice_artist_is_found(self):
        self._patch({"Auto": [_artist(191, "歌愛ユキ", "Vocaloid")]})
        found = vocadb.find_artist(["歌愛ユキ"])
        self.assertEqual(found["id"], 191)
        self.assertEqual(found["type"], "Vocaloid")

    def test_auto_results_without_the_voice_artist_fall_back_to_exact(self):
        """Auto 的前几条只有同名的 P主 / 画师，Exact 才把 Vocaloid 带出来（Lily 的情况）。"""
        self._patch({
            "Auto": [_artist(101118, "Lily", "Producer")],
            "Exact": [_artist(139, "Lily", "Vocaloid", "リリィ")],
        })
        found = vocadb.find_artist(["Lily"])
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 139)
        self.assertEqual(found["type"], "Vocaloid")

    def test_an_alias_matches_the_artist(self):
        """候选名是别名（リリィ）、VocaDB 上的名字是 Lily。"""
        self._patch({"Auto": [_artist(139, "Lily", "Vocaloid", "リリィ")]})
        found = vocadb.find_artist(["リリィ"])
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 139)

    def test_a_voice_artist_beats_a_same_named_producer(self):
        self._patch({"Auto": [
            _artist(101118, "Lily", "Producer"),
            _artist(139, "Lily", "Vocaloid", "リリィ"),
        ]})
        found = vocadb.find_artist(["Lily"])
        self.assertEqual(found["id"], 139)

    def test_an_exact_name_beats_another_artists_alias(self):
        """别名命中只当兜底：同一批结果里既有精确同名、又有别人拿这个当别名时，取精确的。"""
        self._patch({"Auto": [
            _artist(195798, "LilyP", "Illustrator", "Lily"),
            _artist(18486, "Lily", "Illustrator"),
        ]})
        found = vocadb.find_artist(["Lily"])
        self.assertEqual(found["id"], 18486)

    def test_results_are_cached(self):
        calls = self._patch({"Auto": [_artist(191, "歌愛ユキ", "Vocaloid")]})
        vocadb.find_artist(["歌愛ユキ"])
        vocadb.find_artist(["歌愛ユキ"])
        self.assertEqual(len(calls), 1)

    def test_an_unknown_name_returns_none(self):
        self._patch({"Auto": [], "Exact": []})
        self.assertIsNone(vocadb.find_artist(["这种歌姬不存在"]))


class LatinSignatureTest(CacheIsolationMixin, TestCase):
    """中日文写法不同、拉丁部分相同也算同一个人（miki 的情况）。"""

    def setUp(self):
        self._isolate_cache()

    def test_the_signature_keeps_only_latin_letters_and_digits(self):
        self.assertEqual(vocadb.latin_signature("SF-A2 開発コード miki"), "sfa2miki")
        self.assertEqual(vocadb.latin_signature("SF-A2开发代号miki"), "sfa2miki")
        self.assertEqual(vocadb.latin_signature("初音未来"), "")

    def test_a_name_that_differs_only_in_cjk_characters_is_found(self):
        """站上「SF-A2开发代号miki」、VocaDB「SF-A2 開発コード miki」：精确名/别名全不相等。"""
        calls = []

        def fake_get(url, params=None, **_kwargs):
            query = (params or {}).get("query")
            calls.append(query)
            if query in ("SF-A2", "miki"):
                return _response([_artist(146, "SF-A2 開発コード miki", "Vocaloid",
                                         "SF-A2 Kaihatsu Code miki, miki")])
            return _response([])

        patcher = mock.patch.object(vocadb, "vocadb_get", side_effect=fake_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        found = vocadb.find_artist(["SF-A2开发代号miki"])
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 146)
        self.assertEqual(found["type"], "Vocaloid")
        self.assertIn("miki", calls)

    def test_a_latin_match_must_be_a_voice_artist(self):
        def fake_get(url, params=None, **_kwargs):
            query = (params or {}).get("query")
            if query in ("SF-A2", "miki"):
                return _response([_artist(999, "SF-A2 miki", "Producer")])
            return _response([])

        patcher = mock.patch.object(vocadb, "vocadb_get", side_effect=fake_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertIsNone(vocadb.find_artist(["SF-A2开发代号miki"]))
