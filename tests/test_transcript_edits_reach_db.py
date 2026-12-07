"""Transcript edits land where the tighten planners read.

The panel's transcript corrections went to transcript-corrections.json, and a
re-transcribe patched analysis.json, but plan_tighten and
plan_transcript_tighten read the SQLite transcript_segments / transcript_words
rows, which neither touched. Both now rewrite those rows.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from src import analysis_dashboard
from src.utils import analysis_store, timeline_brain_db
from tests.test_analysis_store import make_report

CLIP_ID = "11111111-2222-3333-4444-555555555555"
CLIP_DIR = "sample-clip-aaaaaaaaaaaa"


class TranscriptEditsReachTheDb(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="transcript-db-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(timeline_brain_db.close_all)
        report = make_report()
        report["transcription"]["segments"][0]["words"] = [
            {"word": "hello", "start": 0.0, "end": 0.5}, {"word": "there", "start": 0.6, "end": 1.0}]
        clip_dir = os.path.join(self.root, "clips", CLIP_DIR)
        os.makedirs(clip_dir)
        with open(os.path.join(clip_dir, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        result = analysis_store.ingest_report(self.root, report, clip_dir=clip_dir)
        self.assertTrue(result["success"], result)
        self.clip = result["clip_uuid"]

    def _segments(self) -> list:
        conn = timeline_brain_db.connect(self.root)
        return [r["text"] for r in conn.execute(
            "SELECT text FROM transcript_segments WHERE clip_uuid = ? ORDER BY segment_index", (self.clip,))]

    def _words(self) -> list:
        conn = timeline_brain_db.connect(self.root)
        return [r["word"] for r in conn.execute(
            "SELECT word FROM transcript_words WHERE clip_uuid = ? ORDER BY segment_index, word_index", (self.clip,))]

    def test_ingest_baseline(self) -> None:
        self.assertEqual(self._segments(), ["hello there", "general kenobi"])
        self.assertEqual(self._words(), ["hello", "there"])

    def test_a_saved_correction_rewrites_the_rows(self) -> None:
        result = analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {
            "segments": [
                {"index": 0, "start_seconds": 0.0, "end_seconds": 4.0, "text": "hello they're",
                 "words": [{"word": "hello", "start_seconds": 0.0, "end_seconds": 0.5},
                           {"word": "they're", "start_seconds": 0.6, "end_seconds": 1.0}]},
                {"index": 1, "start_seconds": 4.0, "end_seconds": 9.5, "text": "general kenobi"},
            ],
            "edited_count": 1,
        })
        self.assertTrue(result["success"], result)
        self.assertTrue(result["db"]["success"], result["db"])
        self.assertEqual(result["db"]["source"], "human")
        self.assertEqual(self._segments(), ["hello they're", "general kenobi"])
        self.assertEqual(self._words(), ["hello", "they're"])

    def test_a_deleted_segment_leaves_the_rows(self) -> None:
        analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {
            "segments": [{"index": 1, "start_seconds": 4.0, "end_seconds": 9.5, "text": "general kenobi"}],
            "deleted_indices": [0],
        })
        self.assertEqual(self._segments(), ["general kenobi"])
        self.assertEqual(self._words(), [])

    def test_clearing_corrections_restores_the_machine_transcript(self) -> None:
        analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {
            "segments": [{"index": 0, "start_seconds": 0.0, "end_seconds": 4.0, "text": "edited"}]})
        result = analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {"clear": True})
        self.assertTrue(result["db"]["success"], result)
        self.assertEqual(self._segments(), ["hello there", "general kenobi"])
        self.assertEqual(self._words(), ["hello", "there"])


if __name__ == "__main__":
    unittest.main()
