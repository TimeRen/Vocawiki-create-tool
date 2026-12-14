"""曲库分片缓存（`vocadb.artist_catalog()`）与多声库实体（`vocadb.find_artists()`）。

用户 2026-12-14：「生成流程也要走全量，如果不能请解决该问题」。曲库大的歌姬（镜音铃
3.3 万首）以前只翻最早的 6000 首、而且**翻完才写缓存** —— 中途断网 / 超时就整份白读，
生成一次要重读一遍。现在按 100 首一片落盘到 `output/vocadb/artist-<id>/`，断了能接着读。

同一趟排查还发现 VocaDB 把一位歌姬按声库拆成好几个「唱的人」实体（音街鳗 6 个、
東北きりたん 10 个），只挑一个会把曲库砍掉大半（`find_artists()`）。
"""
import io
import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase, mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["VOCAWIKI_NO_BROWSER_FETCH"] = "1"

from utils import vocadb                                            # noqa: E402


def _response(payload):
    response = mock.Mock()
    response.json.return_value = payload
    return response


def _song(song_id, name, singers=("歌愛ユキ",), date="2010-01-01"):
    return {"id": song_id, "name": name, "publishDate": date + " 00:00:00",
            "artists": [{"name": singer, "artistType": "Vocaloid",
                         "artist": {"id": 100 + index, "name": singer,
                                    "artistType": "Vocaloid"}}
                        for index, singer in enumerate(singers)],
            "pvs": [{"service": "NicoNicoDouga", "pvId": f"sm{song_id}"}]}


def _artist(artist_id, name, artist_type, aliases=""):
    return {"id": artist_id, "name": name, "artistType": artist_type,
            "additionalNames": aliases}


class CatalogIsolationMixin:
    """把分片目录 / 旧缓存 / 限速隔离到临时目录。"""

    def _isolate(self, budget=1200):
        folder = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, folder, True)
        self.output = Path(folder)
        patchers = [
            mock.patch.object(vocadb, "get_output_path", return_value=self.output),
            mock.patch.object(vocadb, "_cache_path",
                              return_value=self.output / "vocadb_cache.json"),
            mock.patch.object(vocadb, "get_config", return_value=mock.Mock(
                vocadb_daily_budget=budget, vocalist_vocadb_full=True,
                vocalist_vocadb_artists=8)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        vocadb._cache = None
        self.addCleanup(setattr, vocadb, "_cache", None)
        vocadb.reset_block()
        self.addCleanup(vocadb.reset_block)

    def _chunk_files(self, artist_id):
        folder = self.output / vocadb.ARTIST_CHUNK_DIR / f"artist-{artist_id}"
        return sorted(folder.glob("chunk-*.json")) if folder.is_dir() else []


class FindArtistsTest(CatalogIsolationMixin, TestCase):
    """一位歌姬在 VocaDB 上的多个声库实体要全部找出来。"""

    def setUp(self):
        self._isolate()

    def _patch(self, items):
        patcher = mock.patch.object(vocadb, "vocadb_get",
                                    return_value=_response({"items": items}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_all_voice_entities_are_returned(self):
        """实测音街鳗有 6 个实体，`find_artist()` 挑中的那个只有 7 首。"""
        self._patch([
            _artist(49701, "音街ウナ", "Vocaloid", "音街鳗"),
            _artist(153606, "音街ウナ (AIVOICE)", "AIVOICE"),
            _artist(147883, "音街ウナ (Synthesizer V)", "SynthesizerV"),
            _artist(999, "音街ウナP", "Producer"),        # P 主不要
        ])
        found = vocadb.find_artists(["音街ウナ", "音街鳗"])
        # 完全相等的排第一，其余按引擎主流程度（Synthesizer V 在 A.I.VOICE 之前）
        self.assertEqual([49701, 147883, 153606], [artist["id"] for artist in found])
        # 名字完全相等的排在前面
        self.assertEqual("Vocaloid", found[0]["type"])

    def test_voice_bank_suffix_still_matches(self):
        """`Fukase (Unknown)` 这种带声库括注的实体也要合并进来。"""
        self._patch([_artist(40866, "Fukase (Unknown)", "Vocaloid"),
                     _artist(46460, "Fukase (English)", "Vocaloid")])
        found = vocadb.find_artists(["Fukase"])
        self.assertEqual([40866, 46460], [artist["id"] for artist in found])

    def test_limit_and_empty_result(self):
        self._patch([_artist(1, "ONE", "CeVIO"), _artist(2, "OИE", "CeVIO")])
        self.assertEqual(1, len(vocadb.find_artists(["ONE"], limit=1)))
        self._patch([])
        self.assertEqual([], vocadb.find_artists(["这种歌姬不存在"]))


class HomoglyphTest(TestCase):
    """西里尔同形字：VocaDB 上 ONE 的实体名是 `OИE`，以前签名是 `oe` 认不出来。"""

    def test_cyrillic_is_folded_to_latin(self):
        self.assertEqual("one", vocadb.latin_signature("OИE"))
        self.assertEqual("miku", vocadb.latin_signature("МIКU"))
        self.assertEqual("A", vocadb.normalize_homoglyphs("А"))
        self.assertEqual("a", vocadb.normalize_homoglyphs("а"))

    def test_plain_names_are_unchanged(self):
        # 拉丁签名会把「SF-A2」也留下来，这是既有行为
        self.assertEqual("sfa2miki", vocadb.latin_signature("SF-A2 開発コード miki"))


class ArtistCatalogTest(CatalogIsolationMixin, TestCase):
    """分片落盘 + 断点续读（用户 2026-12-14：生成流程也要走全量）。"""

    def setUp(self):
        self._isolate()

    def _patch(self, total, items_by_start):
        calls = []

        def fake_get(url, params=None, **_kwargs):
            params = dict(params or {})
            if url == vocadb.VOCADB_ARTIST_QUERY_URL:
                return _response({"items": [_artist(14, "鏡音リン", "Vocaloid")]})
            start = int(params.get("start") or 0)
            width = int(params.get("maxResults") or vocadb.ARTIST_SONG_BATCH)
            if width > 1:            # `_artist_total()` 用 maxResults=1，不算读曲库
                calls.append(start)
            items = items_by_start.get(start, [])
            # 真实接口按 maxResults 切片（最后一片不满 100）
            return _response({"items": items[:max(0, min(width, total - start))],
                              "totalCount": total})

        patcher = mock.patch.object(vocadb, "vocadb_get", side_effect=fake_get)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_full_read_writes_one_chunk_per_100_songs(self):
        songs = {start: [_song(start + index, f"曲{start + index}") for index in range(100)]
                 for start in (0, 100, 200)}
        calls = self._patch(250, songs)
        catalog = vocadb.artist_catalog(14, full=True)
        self.assertEqual(250, len(catalog))
        self.assertEqual([0, 100, 200], calls)
        self.assertEqual(3, len(self._chunk_files(14)))

    def test_second_run_does_not_request_again(self):
        self._patch(100, {0: [_song(index, f"曲{index}") for index in range(100)]})
        vocadb.artist_catalog(14, full=True)
        calls = self._patch(100, {0: []})
        catalog = vocadb.artist_catalog(14, full=True)
        self.assertEqual(100, len(catalog))
        self.assertEqual([], calls)          # 已有分片直接读，不再发请求

    def test_budget_stops_and_resumes_next_time(self):
        songs = {start: [_song(start + index, f"曲{start + index}") for index in range(100)]
                 for start in (0, 100, 200)}
        self._patch(250, songs)
        # 读完第一片后当日预算耗尽 → 停在 100 首
        with mock.patch.object(vocadb, "_budget_left", side_effect=[1, 0]):
            first = vocadb.artist_catalog(14, full=True)
        self.assertEqual(100, len(first))
        calls = self._patch(250, songs)
        second = vocadb.artist_catalog(14, full=True)
        self.assertEqual(250, len(second))
        self.assertEqual([100, 200], calls)  # 接着读，不重复读第一片

    def test_legacy_whole_cache_is_migrated_to_chunks(self):
        vocadb._load_cache()["artists"]["14:150"] = {
            "at": __import__("time").time(),
            "value": [{"name": f"曲{index}", "id": index} for index in range(150)],
        }
        vocadb._save_cache()
        with mock.patch.object(vocadb, "vocadb_get",
                               side_effect=[_response({"totalCount": 150}),
                                            AssertionError("迁移后不该再请求曲库")]):
            catalog = vocadb.artist_catalog(14, full=True)
        self.assertEqual(150, len(catalog))
        # 旧的整份缓存 key 已经删掉
        self.assertNotIn("14:150", vocadb._load_cache()["artists"])

    def test_offline_legacy_cache_is_read_without_network(self):
        """断网时（用户 2026-12-14 现场就是这样）旧版整份缓存也要能直接迁移着用。"""
        vocadb._load_cache()["artists"]["14:6000"] = {
            "at": __import__("time").time(),
            "value": [{"name": f"曲{index}", "id": index} for index in range(1786)],
        }
        vocadb._save_cache()
        with mock.patch.object(vocadb, "vocadb_get",
                               side_effect=AssertionError("旧缓存完整时不该联网")):
            catalog = vocadb.artist_catalog(14, full=True)
        self.assertEqual(1786, len(catalog))
        self.assertEqual(18, len(self._chunk_files(14)))
        manifest = json.loads((self.output / vocadb.ARTIST_CHUNK_DIR / "artist-14"
                               / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(1786, manifest["total"])

    def test_limit_reads_the_earliest_songs(self):
        songs = {start: [_song(start + index, f"曲{start + index}") for index in range(100)]
                 for start in (0, 100, 200)}
        calls = self._patch(250, songs)
        catalog = vocadb.artist_catalog(14, limit=150)
        self.assertEqual(150, len(catalog))      # 最早的 150 首
        self.assertEqual([100, 200], calls)


class ArtistCatalogCliTest(CatalogIsolationMixin, TestCase):
    """`python -m utils.vocadb --status` 只读本地进度、不联网。"""

    def setUp(self):
        self._isolate()

    def test_status_reports_local_progress(self):
        folder = self.output / vocadb.ARTIST_CHUNK_DIR / "artist-14"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(
            {"version": 1, "artistId": "14", "total": 250,
             "chunks": {"0": 100, "100": 100}}), encoding="utf-8")
        with mock.patch.object(vocadb, "_resolve_artist_argument",
                               return_value={"id": 14, "name": "鏡音リン"}):
            self.assertEqual(0, vocadb.main(["--status", "镜音铃"]))

    def test_status_offline_lists_what_is_cached(self):
        """断网换不了 artist id 时，`--status` 也要把本地读过的歌姬列出来。"""
        folder = self.output / vocadb.ARTIST_CHUNK_DIR / "artist-14"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(
            {"version": 1, "artistId": "14", "total": 250,
             "chunks": {"0": 100, "100": 100}}), encoding="utf-8")
        with mock.patch.object(vocadb, "_resolve_artist_argument",
                               side_effect=vocadb.VocadbOffline("连不上VocaDB")), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(1, vocadb.main(["--status", "镜音铃"]))
        self.assertIn("artist 14", out.getvalue())
        self.assertIn("200/250", out.getvalue())
