"""Two shots inside one second both persist.

`shot_uuid_for` rounds bounds to whole seconds, so two distinct shots such as
10.1-10.4 s and 9.6-10.4 s (both 10:10) shared
a uuid and the second replaced the first. A colliding later entry now gets a
uuid from millisecond bounds; reports without collisions keep today's uuids.
"""

from __future__ import annotations

import copy
import shutil
import tempfile
import unittest

from src.utils import analysis_store, timeline_brain_db
from tests.test_analysis_store import make_report


def _shot(index: int, start: float, end: float) -> dict:
    return {"shot_index": index, "time_seconds_start": start, "time_seconds_end": end,
            "frame_indices_used": [], "description": f"shot {index}", "qc_flags": []}


class ShotUuidCollisions(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="shot-collide-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(timeline_brain_db.close_all)

    def _ingest(self, shots: list) -> dict:
        report = make_report()
        report["visual"]["shot_descriptions"] = shots
        return analysis_store.ingest_report(self.root, report, clip_dir="clip-a-aaaaaaaaaaaa")

    def _rows(self, clip: str) -> dict:
        conn = timeline_brain_db.connect(self.root)
        return {int(r["shot_index"]): str(r["shot_uuid"]) for r in conn.execute(
            "SELECT shot_uuid, shot_index FROM shots WHERE clip_uuid = ?", (clip,))}

    def test_two_shots_rounding_to_one_uuid_both_persist(self) -> None:
        # 10.1-10.4 and 9.6-10.4 both round to 10:10.
        result = self._ingest([_shot(1, 10.1, 10.4), _shot(2, 9.6, 10.4)])
        rows = self._rows(result["clip_uuid"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(result.get("shot_uuid_collisions"), 1)
        self.assertNotEqual(rows[1], rows[2])
        self.assertEqual(rows[1], analysis_store.shot_uuid_for(result["clip_uuid"], 10.1, 10.4))

    def test_collision_ids_are_stable_across_reingest(self) -> None:
        shots = [_shot(1, 10.1, 10.4), _shot(2, 9.6, 10.4)]
        first = self._ingest(copy.deepcopy(shots))
        before = self._rows(first["clip_uuid"])
        second = self._ingest(copy.deepcopy(shots))
        self.assertEqual(self._rows(second["clip_uuid"]), before)
        self.assertEqual(second["shots_kept"], 2)

    def test_no_collisions_keeps_todays_uuids(self) -> None:
        report = make_report()
        expected = [analysis_store.shot_uuid_for("x", s["time_seconds_start"], s["time_seconds_end"])
                    for s in report["visual"]["shot_descriptions"]]
        uuids, collisions = analysis_store.shot_uuids_for_entries(
            "x", report["visual"]["shot_descriptions"])
        self.assertEqual((uuids, collisions), (expected, 0))

    def test_identical_bounds_are_one_shot(self) -> None:
        uuids, collisions = analysis_store.shot_uuids_for_entries(
            "x", [_shot(1, 3.0, 4.0), _shot(2, 3.0, 4.0), "junk"])
        self.assertEqual(collisions, 0)
        self.assertEqual(uuids[0], uuids[1])
        self.assertIsNone(uuids[2])

    def test_frames_map_to_the_collided_shot(self) -> None:
        report = make_report()
        report["visual"]["shot_descriptions"] = [_shot(1, 0.1, 0.4), _shot(2, 0.2, 0.45)]
        report["motion"]["analysis_keyframes"] = [{"index": 9, "time_seconds": 0.42}]
        result = analysis_store.ingest_report(self.root, report, clip_dir="clip-a-aaaaaaaaaaaa")
        self.assertEqual(result["shot_uuid_collisions"], 1)
        conn = timeline_brain_db.connect(self.root)
        frame_shot = conn.execute("SELECT shot_uuid FROM frames WHERE frame_index = 9").fetchone()[0]
        self.assertEqual(frame_shot, self._rows(result["clip_uuid"])[2])


if __name__ == "__main__":
    unittest.main()
