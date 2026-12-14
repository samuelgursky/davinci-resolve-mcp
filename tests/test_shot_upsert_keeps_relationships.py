"""Re-ingesting a clip's analysis keeps its shot relationships.

`ingest_report` deleted every shot row for the clip and re-inserted them.
`shot_relationships` cascades from `shots` on both ends, so each
`commit_vision`, deep-vision pass or re-analysis silently deleted every
relationship for the clip, human-confirmed ones included. Shots are now
updated in place and only shots missing from the new report are removed.
"""

from __future__ import annotations

import copy
import shutil
import tempfile
import unittest

from src.utils import analysis_store, timeline_brain_db
from tests.test_analysis_store import make_report


class ShotUpsertKeepsRelationships(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="shot-upsert-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(timeline_brain_db.close_all)
        self.report = make_report()
        first = analysis_store.ingest_report(self.root, self.report, clip_dir="clip-a-aaaaaaaaaaaa")
        self.clip = first["clip_uuid"]
        self.shots = self._shots()
        self.assertEqual(len(self.shots), 3)

    def _shots(self) -> dict:
        conn = timeline_brain_db.connect(self.root)
        return {int(r["shot_index"]): str(r["shot_uuid"]) for r in conn.execute(
            "SELECT shot_uuid, shot_index FROM shots WHERE clip_uuid = ?", (self.clip,))}

    def _relate(self, a: int, b: int, kind: str = "same_setup_as",
                source: str = "human") -> None:
        with timeline_brain_db.transaction(self.root) as txn:
            txn.execute(
                "INSERT INTO shot_relationships (source_shot_uuid, target_shot_uuid, relationship_type,"
                " confidence, source, author, timestamp) VALUES (?, ?, ?, 'high', ?, 'editor',"
                " '2026-12-07T00:00:00Z')",
                (self.shots[a], self.shots[b], kind, source),
            )

    def _relationship_count(self) -> int:
        conn = timeline_brain_db.connect(self.root)
        return int(conn.execute("SELECT COUNT(*) FROM shot_relationships").fetchone()[0])

    def _reingest(self, report: dict) -> dict:
        return analysis_store.ingest_report(self.root, report, clip_dir="clip-a-aaaaaaaaaaaa")

    def test_identical_reingest_keeps_human_relationship(self) -> None:
        self._relate(1, 3)
        result = self._reingest(copy.deepcopy(self.report))
        self.assertEqual(self._relationship_count(), 1)
        self.assertEqual((result["shots_kept"], result["shots_added"], result["shots_retired"]), (3, 0, 0))
        self.assertEqual(result["relationships_lost"], 0)
        self.assertEqual(self._shots(), self.shots)

    def test_removed_shot_takes_only_its_relationships(self) -> None:
        self._relate(1, 3)
        self._relate(1, 2, "continues_from", source="vision_relationship_v1")
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"] = [
            s for s in report["visual"]["shot_descriptions"] if s["shot_index"] != 2
        ]
        result = self._reingest(report)
        self.assertEqual(self._relationship_count(), 1)
        self.assertEqual(result["shots_retired"], 1)
        self.assertEqual(result["relationships_lost"], 1)
        self.assertNotIn(self.shots[2], self._shots().values())

    def test_reindexed_shots_update_in_place(self) -> None:
        # A new shot inserted at the front shifts every index by one; the
        # UNIQUE(clip_uuid, shot_index) constraint must not trip and the kept
        # shots keep their uuids and relationships.
        self._relate(1, 3)
        report = copy.deepcopy(self.report)
        shots = report["visual"]["shot_descriptions"]
        for s in shots:
            s["shot_index"] += 1
        shots.insert(0, {"shot_index": 1, "time_seconds_start": 30.0, "time_seconds_end": 32.0,
                         "frame_indices_used": [], "description": "Pickup.", "qc_flags": []})
        result = self._reingest(report)
        self.assertEqual((result["shots_kept"], result["shots_added"]), (3, 1))
        self.assertEqual(self._relationship_count(), 1)
        now = self._shots()
        self.assertEqual(now[2], self.shots[1])
        self.assertEqual(now[4], self.shots[3])

    def test_description_change_is_written(self) -> None:
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"][0]["description"] = "Revised wide shot."
        self._reingest(report)
        conn = timeline_brain_db.connect(self.root)
        desc = conn.execute("SELECT description FROM shots WHERE shot_uuid = ?",
                            (self.shots[1],)).fetchone()[0]
        self.assertEqual(desc, "Revised wide shot.")

    def _no_parked_rows(self) -> None:
        conn = timeline_brain_db.connect(self.root)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM shots WHERE shot_index < -1000").fetchone()[0], 0)

    def test_report_without_shot_list_leaves_shots_alone(self) -> None:
        # Vision pending: the report has no shot_descriptions. That says
        # nothing about shots, so nothing is retired.
        self._relate(1, 3)
        report = copy.deepcopy(self.report)
        del report["visual"]["shot_descriptions"]
        result = self._reingest(report)
        self.assertTrue(result["shots_untouched"])
        self.assertEqual(result["relationships_lost"], 0)
        self.assertEqual(self._relationship_count(), 1)
        self.assertEqual(self._shots(), self.shots)
        conn = timeline_brain_db.connect(self.root)
        self.assertEqual(conn.execute("SELECT shot_count FROM clips WHERE clip_uuid = ?",
                                      (self.clip,)).fetchone()[0], 3)
        # The later commit with the shot list re-attaches to the same shots.
        self._reingest(copy.deepcopy(self.report))
        self.assertEqual(self._relationship_count(), 1)

    def test_swapped_indices_keep_ids(self) -> None:
        self._relate(1, 3)
        report = copy.deepcopy(self.report)
        shots = report["visual"]["shot_descriptions"]
        shots[0]["shot_index"], shots[2]["shot_index"] = 3, 1
        result = self._reingest(report)
        self.assertEqual(result["shots_kept"], 3)
        self.assertEqual(self._relationship_count(), 1)
        now = self._shots()
        self.assertEqual((now[3], now[1]), (self.shots[1], self.shots[3]))
        self._no_parked_rows()

    def test_negative_indices_neither_raise_nor_destroy(self) -> None:
        self._relate(1, 3)
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"][0]["shot_index"] = -3
        result = self._reingest(report)  # stored row now at -3
        self.assertEqual(result["shots_kept"], 3)
        report["visual"]["shot_descriptions"][1]["shot_index"] = -2
        result = self._reingest(report)  # must not raise or delete a kept shot
        self.assertEqual((result["shots_kept"], result["relationships_lost"]), (3, 0))
        self.assertEqual(self._relationship_count(), 1)
        self._no_parked_rows()

    def test_entries_without_index_do_not_collapse(self) -> None:
        self._relate(1, 3)
        report = copy.deepcopy(self.report)
        for s in report["visual"]["shot_descriptions"]:
            del s["shot_index"]
        result = self._reingest(report)
        self.assertEqual((result["shots_kept"], result["shots_retired"]), (3, 0))
        self.assertEqual(self._relationship_count(), 1)
        self.assertEqual(self._shots(), self.shots)

    def test_created_at_kept_and_superseded_rows_not_counted_as_lost(self) -> None:
        conn = timeline_brain_db.connect(self.root)
        created = conn.execute("SELECT created_at FROM shots WHERE shot_uuid = ?",
                               (self.shots[1],)).fetchone()[0]
        self._relate(1, 2)
        with timeline_brain_db.transaction(self.root) as txn:
            txn.execute("UPDATE shot_relationships SET superseded_at = '2026-12-07T01:00:00Z'")
        self._relate(2, 3, "continues_from", source="vision_relationship_v1")
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"] = report["visual"]["shot_descriptions"][::2]
        result = self._reingest(report)
        self.assertEqual(result["relationships_lost"], 1)
        self.assertEqual(conn.execute("SELECT created_at FROM shots WHERE shot_uuid = ?",
                                      (self.shots[1],)).fetchone()[0], created)


if __name__ == "__main__":
    unittest.main()
