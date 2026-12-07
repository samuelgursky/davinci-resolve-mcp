"""A failed database ingest is reported, and readers stop serving the stale row.

Analysis and vision commits write the brain DB first and analysis.json second,
and a DB failure was only a `db_ingest_error` inside a clip result (or a
`db_ingest` block nobody checked on commit_vision). Readers prefer the DB, so
after a failed ingest they kept serving the previous analysis. Now the failure
is reported at the top level, a reader serves analysis.json when it is newer
than the DB row and says so, and coverage_report lists such clips.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from src.utils import analysis_store, media_analysis, timeline_brain_db
from tests.test_analysis_store import make_report

CLIP_DIR = "clip-a-aaaaaaaaaaaa"


class ReadersPreferTheNewerRecord(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ingest-failure-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(timeline_brain_db.close_all)
        self.report = make_report()
        result = analysis_store.ingest_report(self.root, self.report, clip_dir=os.path.join(self.root, "clips", CLIP_DIR))
        self.assertTrue(result["success"], result)
        self.clip = result["clip_uuid"]
        self.sidecar = os.path.join(self.root, "clips", CLIP_DIR, "analysis.json")
        os.makedirs(os.path.dirname(self.sidecar), exist_ok=True)

    def _write_sidecar(self, report: dict) -> None:
        with open(self.sidecar, "w", encoding="utf-8") as handle:
            json.dump(report, handle)

    def test_matching_sidecar_serves_the_database_without_a_flag(self) -> None:
        self._write_sidecar(self.report)
        exported = analysis_store.export_report(self.root, self.clip)
        self.assertNotIn("_store_divergence", exported)
        self.assertEqual(analysis_store.store_divergence(self.root), [])

    def test_older_sidecar_serves_the_database(self) -> None:
        older = copy.deepcopy(self.report)
        older["analyzed_at"] = "2026-01-01T00:00:00Z"
        older["summary"] = "an older analysis"
        self._write_sidecar(older)
        exported = analysis_store.export_report(self.root, self.clip)
        self.assertEqual(exported["summary"], self.report["summary"])
        self.assertNotIn("_store_divergence", exported)

    def test_newer_analysis_in_the_sidecar_is_served_and_flagged(self) -> None:
        newer = copy.deepcopy(self.report)
        newer["analyzed_at"] = "2026-07-01T00:00:00Z"
        newer["summary"] = "the re-analysis whose DB write failed"
        self._write_sidecar(newer)
        exported = analysis_store.export_report(self.root, self.clip)
        self.assertEqual(exported["summary"], "the re-analysis whose DB write failed")
        self.assertEqual(exported["_store_divergence"]["served"], "sidecar")
        self.assertEqual(exported["_store_divergence"]["sidecar_revision"], "2026-07-01T00:00:00Z")
        listed = analysis_store.store_divergence(self.root)
        self.assertEqual([row["clip_uuid"] for row in listed], [self.clip])

    def test_a_vision_commit_newer_than_the_row_counts(self) -> None:
        committed = copy.deepcopy(self.report)
        committed["vision_committed_at"] = "2026-06-11T00:00:00Z"
        committed["visual"]["clip_summary"] = "committed vision"
        self._write_sidecar(committed)
        exported = analysis_store.export_report(self.root, self.clip)
        self.assertEqual(exported["visual"]["clip_summary"], "committed vision")

    def test_human_corrections_still_overlay_a_served_sidecar(self) -> None:
        corr = analysis_store.record_human_correction(
            self.root, clip_ref=self.clip, entity_type="shot", entity_uuid=2,
            field_path="description", value="Human fix.", author="editor")
        self.assertTrue(corr["success"], corr)
        newer = copy.deepcopy(self.report)
        newer["analyzed_at"] = "2026-07-01T00:00:00Z"
        self._write_sidecar(newer)
        exported = analysis_store.export_report(self.root, self.clip)
        self.assertIn("_store_divergence", exported)
        self.assertEqual(exported["visual"]["shot_descriptions"][1]["description"], "Human fix.")

    def test_a_db_write_that_raises_is_returned_not_swallowed(self) -> None:
        with mock.patch.object(analysis_store, "ingest_report", side_effect=RuntimeError("disk I/O error")):
            result = media_analysis._ingest_report_into_db(self.root, self.report, self.sidecar)
        self.assertFalse(result["ok"])
        summary = media_analysis._db_ingest_summary(result)
        self.assertFalse(summary["ok"])
        self.assertIn("disk I/O error", summary["error"])
        self.assertIn("db_ingest", summary["effect"])

    def test_a_successful_ingest_reports_ok(self) -> None:
        result = media_analysis._ingest_report_into_db(self.root, self.report, self.sidecar)
        self.assertTrue(result["ok"])
        self.assertEqual(media_analysis._db_ingest_summary(result), {"ok": True})


if __name__ == "__main__":
    unittest.main()
