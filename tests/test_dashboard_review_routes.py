"""Cards and exports for analyzed clips in the control panel's Review section."""
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

import src.analysis_dashboard as dash


def _project(root, clip, **visual):
    folder = Path(root, "clips", "beach-1a2b")
    folder.mkdir(parents=True)
    (folder / "analysis.json").write_text(json.dumps({"clip": clip, "visual": visual}), encoding="utf-8")


class FilePathClips(unittest.TestCase):
    def test_a_clip_without_a_resolve_id_can_be_opened_from_its_card(self):
        with tempfile.TemporaryDirectory() as root:
            _project(root, {"file_path": "/media/beach.mov"}, clip_summary="A beach.")
            card = dash.list_analyzed_clips(root)["clips"][0]
            self.assertEqual(card["clip_id"], "beach-1a2b")
            self.assertEqual(dash.get_analyzed_clip(root, card["clip_id"])["clip_summary"], "A beach.")

    def test_a_resolve_id_is_kept(self):
        with tempfile.TemporaryDirectory() as root:
            _project(root, {"clip_id": "uuid-1", "clip_name": "Beach"})
            self.assertEqual(dash.list_analyzed_clips(root)["clips"][0]["clip_id"], "uuid-1")


class CsvExport(unittest.TestCase):
    def _row(self, **visual):
        with tempfile.TemporaryDirectory() as root:
            _project(root, {"clip_id": "c", "clip_name": visual.pop("name")}, **visual)
            raw, _, _ = dash.export_clip_selection(root, ["c"], "csv")
        return next(csv.DictReader(io.StringIO(raw.decode("utf-8"))))

    def test_text_a_spreadsheet_would_run_is_marked_as_text(self):
        for text in ("=HYPERLINK(1)", "+1", "-1+2", "@SUM(A1)", "\t=1", " =1"):
            with self.subTest(text=text):
                row = self._row(name=text, clip_summary=text)
                self.assertEqual(row["clip_name"], "'" + text)
                self.assertEqual(row["clip_summary"], "'" + text)

    def test_ordinary_text_is_unchanged(self):
        row = self._row(name="Tom & Jerry <3 = a - b", clip_summary="Wide, then close.")
        self.assertEqual(row["clip_name"], "Tom & Jerry <3 = a - b")
        self.assertEqual(row["clip_summary"], "Wide, then close.")


if __name__ == "__main__":
    unittest.main()
