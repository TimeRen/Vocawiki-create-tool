"""外部资料补全的测试（#68 第 1 名：画面里没有的数字只能靠补录）。"""

import json
import tempfile
import unittest
from pathlib import Path

from utils import chart_external


class FakeRow:
    def __init__(self, **kwargs):
        self.rank = kwargs.pop("rank", "1")
        self.title = kwargs.pop("title", "")
        self.video_id = kwargs.pop("video_id", "")
        self.score = kwargs.pop("score", "")
        self.view = kwargs.pop("view", "")
        self.comment = kwargs.pop("comment", "")
        self.mylist = kwargs.pop("mylist", "")
        self.weight = kwargs.pop("weight", "")
        self.last = kwargs.pop("last", "")
        self.badge = kwargs.pop("badge", "")
        self.note = kwargs.pop("note", "")
        for key, value in kwargs.items():
            setattr(self, key, value)


def _load_folder(payload, name="external-utau-68.json"):
    folder = Path(tempfile.mkdtemp())
    (folder / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return folder


class LoadTest(unittest.TestCase):
    def test_loads_this_issue_and_global_files_with_issue_specific_first(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "external-utau-68.json").write_text(json.dumps(
            {"source": "站外甲", "rows": [{"id": "sm9774361", "得点": 5688}]},
            ensure_ascii=False), encoding="utf-8")
        (folder / "external.json").write_text(json.dumps(
            {"source": "站外乙", "rows": [{"曲名": "别的曲子", "再生": 10}]},
            ensure_ascii=False), encoding="utf-8")
        data = chart_external.load(_spec(), 68, folder)
        self.assertEqual(data["source"], "站外甲")
        self.assertEqual(len(data["rows"]), 2)

    def test_a_broken_file_is_ignored(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "external-utau-68.json").write_text("{不是JSON", encoding="utf-8")
        self.assertEqual(chart_external.load(_spec(), 68, folder)["rows"], [])


class ApplyTest(unittest.TestCase):
    def test_fills_empty_fields_by_video_id_and_marks_the_note(self):
        row = FakeRow(title="Still Alive In Love", video_id="sm9774361")
        data = {"source": "萌娘百科冠军曲表", "rows": [{"id": "sm9774361", "得点": 5688}]}
        filled = chart_external.apply([row], data)
        self.assertEqual(filled, 1)
        self.assertEqual(row.score, "5688")
        self.assertIn("按外部资料补", row.note)
        self.assertIn("萌娘百科冠军曲表", row.note)

    def test_does_not_overwrite_numbers_read_from_the_picture(self):
        row = FakeRow(title="Still Alive In Love", video_id="sm9774361", score="5000")
        data = {"rows": [{"id": "sm9774361", "得点": 5688}]}
        self.assertEqual(chart_external.apply([row], data), 0)
        self.assertEqual(row.score, "5000")

    def test_matches_by_title_when_the_video_id_is_missing(self):
        row = FakeRow(title="Ｓｔｉｌｌ Alive In Love", video_id="")
        data = {"rows": [{"曲名": "still alive in love", "得点": 5688}]}
        self.assertEqual(chart_external.apply([row], data), 1)
        self.assertEqual(row.score, "5688")

    def test_unknown_rows_and_empty_values_do_nothing(self):
        row = FakeRow(title="别的曲子", video_id="sm1")
        data = {"rows": [{"id": "sm9774361", "得点": 5688}, {"id": "sm1", "得点": ""}]}
        self.assertEqual(chart_external.apply([row], data), 0)
        self.assertEqual(row.note, "")

    def test_filling_the_score_clears_the_old_no_number_warning(self):
        row = FakeRow(title="Still Alive In Love", video_id="sm9774361",
                      note="画面里没读到这张卡的数字，请对照正片补")
        data = {"source": "站外", "rows": [{"id": "sm9774361", "得点": 5688}]}
        chart_external.apply([row], data)
        self.assertNotIn("画面里没读到", row.note)
        self.assertIn("按外部资料补", row.note)

    def test_applying_twice_does_not_duplicate_the_note(self):
        row = FakeRow(title="Still Alive In Love", video_id="sm9774361")
        data = {"source": "站外", "rows": [{"id": "sm9774361", "得点": 5688}]}
        chart_external.apply([row], data)
        chart_external.apply([row], data)
        self.assertEqual(row.note.count("按外部资料补"), 1)


def _spec():
    from utils import chart_nico
    return chart_nico.CHARTS["utau"]


if __name__ == "__main__":
    unittest.main()
