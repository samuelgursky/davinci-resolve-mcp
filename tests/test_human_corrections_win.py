"""What an editor corrected stays corrected, whatever the analysis does next."""
import copy
import json
import os
import unittest
from unittest import mock

from src import analysis_dashboard
from src.utils import analysis_store, media_analysis, strata, timeline_brain_db
from tests._analysis_folder import analysis_folder
from tests.test_analysis_store import make_report

CLIP_ID = "11111111-2222-3333-4444-555555555555"
CLIP_DIR = "sample-clip-aaaaaaaaaaaa"
CORRECTED = [{"index": 0, "start_seconds": 0.0, "end_seconds": 4.0, "text": "hello they're",
              "words": [{"word": "hello", "start_seconds": 0.0, "end_seconds": 0.5},
                        {"word": "they're", "start_seconds": 0.6, "end_seconds": 1.0}]}]


def read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class Folder(unittest.TestCase):
    def setUp(self):
        folder = analysis_folder()
        self.root = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        self.clip_dir = os.path.join(self.root, "clips", CLIP_DIR)
        os.makedirs(self.clip_dir)
        self.report = make_report()
        self.report["transcription"]["segments"][0]["words"] = [
            {"word": "hello", "start": 0.0, "end": 0.5}, {"word": "there", "start": 0.6, "end": 1.0}]
        self.clip = self.analyse(self.report)["clip_uuid"]

    def write(self, name, data):
        with open(os.path.join(self.clip_dir, name), "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def analyse(self, report):
        self.write("analysis.json", report)
        result = analysis_store.ingest_report(self.root, report, clip_dir=self.clip_dir)
        self.assertTrue(result["success"], result)
        return result

    def rows(self, sql, *args):
        return [r[0] for r in timeline_brain_db.connect(self.root).execute(sql, args)]

    def segments(self):
        return self.rows("SELECT text FROM transcript_segments WHERE clip_uuid = ? ORDER BY segment_index", self.clip)

    def words(self):
        return self.rows("SELECT word FROM transcript_words WHERE clip_uuid = ? ORDER BY id", self.clip)


class TranscriptTests(Folder):
    def correct(self):
        result = analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {"segments": CORRECTED})
        self.assertTrue(result["db"]["success"], result)

    def assert_corrected(self, after):
        with self.subTest(after):
            self.assertEqual(self.segments(), ["hello they're"])
            self.assertEqual(self.words(), ["hello", "they're"])

    def test_correct_analyse_rebuild_backfill_repair(self):
        self.correct()
        self.assert_corrected("correct")
        self.analyse(copy.deepcopy(self.report))
        self.assert_corrected("analyse again")
        media_analysis.build_analysis_index(self.root)
        self.assert_corrected("rebuild")
        strata.backfill_transcript_words(self.root)
        self.assert_corrected("backfill")
        self.assertTrue(analysis_store.ingest_project(self.root)["success"])
        self.assert_corrected("repair")

    def test_transcribing_again_replaces_the_correction_only_when_asked(self):
        self.correct()
        fresh = {"success": True, "backend": "fake", "segments": [{"start": 0.0, "end": 4.0, "text": "hullo there"}]}
        source = os.path.join(self.root, "a.mov")
        with open(source, "w", encoding="utf-8"):
            pass
        self.report["source_file"] = source
        self.write("analysis.json", self.report)
        with mock.patch.object(media_analysis, "_transcribe", return_value=fresh), \
                mock.patch.object(media_analysis, "detect_capabilities", return_value={}):
            refused = analysis_dashboard.regenerate_clip_transcript(self.root, CLIP_ID)
            self.assertEqual(refused.get("code"), "TRANSCRIPT_EDITED", refused)
            self.assert_corrected("a refused transcribe again")
            result = analysis_dashboard.regenerate_clip_transcript(self.root, CLIP_ID, replace_edits=True)
        self.assertTrue(result["success"], result)
        self.assertEqual(self.segments(), ["hullo there"])
        self.analyse(read(os.path.join(self.clip_dir, "analysis.json")))
        self.assertEqual(self.segments(), ["hullo there"], "the replaced correction came back")

    def test_a_cleared_correction_stays_cleared(self):
        self.correct()
        analysis_dashboard.save_clip_transcript_corrections(self.root, CLIP_ID, {"clear": True})
        self.analyse(copy.deepcopy(self.report))
        strata.backfill_transcript_words(self.root)
        self.assertEqual(self.segments(), ["hello there", "general kenobi"])
        self.assertEqual(self.words(), ["hello", "there"])

    def test_a_correction_file_the_database_never_saw_is_taken_in(self):
        self.write("transcript-corrections.json", {"updated_at": "2026-06-11T00:00:00Z", "segments": CORRECTED})
        self.analyse(copy.deepcopy(self.report))
        self.assert_corrected("analyse with an older correction file")

    def test_every_segment_deleted_is_a_correction_too(self):
        analysis_dashboard.save_clip_transcript_corrections(
            self.root, CLIP_ID, {"segments": [], "deleted_indices": [0, 1]})
        self.analyse(copy.deepcopy(self.report))
        self.assertEqual((self.segments(), self.words()), ([], []))

    def test_without_a_correction_the_new_transcript_is_used(self):
        report = copy.deepcopy(self.report)
        report["transcription"]["segments"] = [{"start": 0.0, "end": 1.0, "text": "new"}]
        self.analyse(report)
        self.assertEqual(self.segments(), ["new"])


class FieldTests(Folder):
    def correct(self, shot, value, field="description"):
        result = analysis_store.record_human_correction(
            self.root, clip_ref=self.clip, entity_type="shot", entity_uuid=shot, field_path=field,
            value=value, author="editor")
        self.assertTrue(result["success"], result)

    def shown(self):
        shots = analysis_store.export_report(self.root, self.clip)["visual"]["shot_descriptions"]
        return {s["shot_index"]: s["description"] for s in shots}

    def recut(self, *bounds):
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"] = [
            {"shot_index": i, "time_seconds_start": a, "time_seconds_end": b, "description": f"new {i}"}
            for i, (a, b) in enumerate(bounds, 1)]
        return report

    def test_correct_analyse_rebuild_backfill_repair(self):
        self.correct(2, "mine")
        steps = [
            ("correct", lambda: None),
            ("analyse again", lambda: self.analyse(self.recut((0.0, 2.0), (2.0, 4.6), (4.6, 13.5), (13.5, 20.0)))),
            ("rebuild", lambda: media_analysis.build_analysis_index(self.root)),
            ("backfill", lambda: strata.backfill_transcript_words(self.root)),
            ("repair", lambda: analysis_store.ingest_project(self.root)),
        ]
        for name, step in steps:
            step()
            with self.subTest(name):
                shown = self.shown()
                self.assertEqual([i for i, text in shown.items() if text == "mine"], [2 if name == "correct" else 3])

    def test_a_saved_correction_file_follows_its_footage(self):
        self.write("corrections.json", {"current": {"shot:2:description": {
            "value": "mine", "source": "human", "author": "editor", "timestamp": "2026-06-11T00:00:00Z"}}})
        report = self.recut((0.0, 2.0), (2.0, 4.6), (4.6, 13.5), (13.5, 20.0))
        self.analyse(report)
        self.assertEqual(self.shown()[2], "new 2")
        self.assertEqual(self.shown()[3], "mine")
        self.analyse(report)
        self.assertEqual(self.shown()[3], "mine")

    def test_agreeing_with_the_machine_protects_the_value(self):
        self.correct(2, "Medium shot, subject talks.")
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"][1]["description"] = "Something else."
        self.analyse(report)
        self.assertEqual(self.shown()[2], "Medium shot, subject talks.")

    def test_a_partial_answer_keeps_human_links_and_corrections(self):
        shots = self.rows("SELECT shot_uuid FROM shots ORDER BY shot_index")
        with timeline_brain_db.transaction(self.root) as conn:
            for target, source in ((shots[1], "human"), (shots[2], "vision_relationship_v1")):
                conn.execute(
                    "INSERT INTO shot_relationships (source_shot_uuid, target_shot_uuid, relationship_type, source, "
                    "author, timestamp) VALUES (?, ?, 'same_setup_as', ?, 'a', 't')", (shots[0], target, source))
        result = self.analyse(self.recut((0.0, 5.2)))
        self.assertEqual(self.rows("SELECT source FROM shot_relationships"), ["human"])
        self.assertEqual((result["shots_kept_for_human"], result["shots_retired"]), (1, 1))
        # Re-cut: the link follows the footage to the new shot.
        self.analyse(self.recut((0.0, 4.4), (4.4, 13.0), (13.0, 20.0)))
        linked = self.rows("SELECT s.shot_index FROM shot_relationships r JOIN shots s "
                           "ON s.shot_uuid IN (r.source_shot_uuid, r.target_shot_uuid) ORDER BY 1")
        self.assertEqual(linked, [1, 2])

    def test_reverting_after_a_new_analysis_shows_the_machine_again(self):
        self.correct(2, "mine")
        exported = analysis_store.export_report(self.root, self.clip)
        exported["visual"]["shot_descriptions"][1]["extra"] = 1
        self.analyse(exported)  # a report file that shows the correction
        self.assertEqual(self.shown()[2], "mine")
        result = analysis_store.clear_human_field(
            self.root, clip_ref=self.clip, entity_type="shot", entity_uuid=2, field_path="description")
        self.assertEqual(result["cleared"], 1)
        self.assertEqual(self.shown()[2], "Medium shot, subject talks.")
        current = self.rows("SELECT value_json FROM subjective_fields WHERE superseded_at IS NULL AND "
                            "field_path = 'description' AND entity_uuid = ?", result["entity_uuid"])
        self.assertEqual(current, ['"Medium shot, subject talks."'])

    def test_reverting_in_a_database_that_saved_the_correction_as_the_machines(self):
        self.correct(2, "mine")
        report = copy.deepcopy(self.report)
        report["visual"]["shot_descriptions"][1]["description"] = "mine"
        self.analyse(report)  # no record of what "mine" covered, as older versions wrote it
        analysis_store.clear_human_field(
            self.root, clip_ref=self.clip, entity_type="shot", entity_uuid=2, field_path="description")
        self.assertEqual(self.shown()[2], "Medium shot, subject talks.")

    def test_repair_does_not_put_an_older_file_over_the_database(self):
        older = self.recut((0.0, 20.0))
        older["analyzed_at"] = "2026-01-01T00:00:00Z"
        self.write("analysis.json", older)
        result = analysis_store.ingest_project(self.root)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["kept_newer"], [CLIP_DIR])
        self.assertEqual(len(self.shown()), 3)

    def test_repair_takes_a_newer_file(self):
        newer = self.recut((0.0, 20.0))
        newer["analyzed_at"] = "2026-07-01T00:00:00Z"
        self.write("analysis.json", newer)
        self.assertEqual(analysis_store.ingest_project(self.root)["kept_newer"], [])
        self.assertEqual(self.shown(), {1: "new 1"})


class StoreTests(Folder):
    def test_a_second_source_does_not_double_the_quality_notes(self):
        count = "SELECT COUNT(*) FROM qc_observations"
        before = self.rows(count)
        for _ in range(2):
            analysis_store.ingest_report(self.root, self.report, clip_dir=self.clip_dir, source="vision_deep_v1")
        self.assertEqual(self.rows(count), before)

    def test_text_frame_rates_are_read(self):
        for text, rate in (("23.976", 23.976), ("29.97 DF", 29.97), ("30000/1001", 30000 / 1001), (25, 25.0),
                           ("", None), ("auto", None), ("nan", None)):
            with self.subTest(text):
                report = copy.deepcopy(self.report)
                report["clip"]["fps"] = text
                self.analyse(report)
                self.assertEqual(self.rows("SELECT fps FROM clips"), [rate])

    def test_shots_in_one_second_keep_their_ids_in_any_order(self):
        def shots(*order):
            return [{"shot_index": i, "time_seconds_start": a, "time_seconds_end": b, "description": ""}
                    for i, (a, b) in enumerate(order, 1)]
        first, second = (10.1, 10.4), (9.6, 10.4)
        found = []
        for order in ((first, second), (second, first), (second,)):
            report = copy.deepcopy(self.report)
            report["visual"]["shot_descriptions"] = shots(*order)
            self.analyse(report)
            found.append(self.rows("SELECT shot_uuid FROM shots WHERE time_seconds_start = 9.6")[0])
        self.assertEqual(len(set(found)), 1)


class AliasTests(Folder):
    def setUp(self):
        super().setUp()
        self.relinked = copy.deepcopy(self.report)
        self.relinked["clip"]["file_path"] = "/media/other file.mp4"
        self.relinked["clip"]["media_id"] = "cccc"
        other = os.path.join(self.root, "clips", "other-clip-bbbbbbbbbbbb")
        os.makedirs(other)
        with open(os.path.join(other, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump(self.relinked, handle)
        self.other = analysis_store.ingest_report(self.root, self.relinked, clip_dir=other)["clip_uuid"]
        self.assertNotEqual(self.other, self.clip)

    def test_an_id_two_clips_share_is_refused_by_name(self):
        result = analysis_store.record_human_correction(
            self.root, clip_ref=CLIP_ID, entity_type="clip", entity_uuid=CLIP_ID, field_path="clip_summary", value="x")
        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "AMBIGUOUS_CLIP")
        self.assertEqual({c["clip_uuid"] for c in result["clips"]}, {self.clip, self.other})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM subjective_fields WHERE source = 'human'"), [0])

    def test_exact_references_still_resolve(self):
        conn = timeline_brain_db.connect(self.root)
        for ref in (self.clip, CLIP_DIR, self.clip_dir, "/media/sample clip.mp4", "aaaa-bbbb"):
            with self.subTest(ref):
                self.assertEqual(analysis_store.resolve_clip_uuid(conn, ref), self.clip)
        self.assertEqual(analysis_store.resolve_clip_uuid(conn, "/media/other file.mp4"), self.other)

    def test_files_not_yet_in_the_database_follow_the_same_rule(self):
        timeline_brain_db.reset_for_test(self.root)
        conn = timeline_brain_db.connect(self.root)
        find = analysis_store.resolve_clip_uuid_ingesting
        for empty in (None, "", " "):
            self.assertIsNone(find(self.root, conn, empty))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM clips"), [0])
        self.assertEqual(find(self.root, conn, "/media/./sample clip.mp4"), self.clip)
        timeline_brain_db.reset_for_test(self.root)
        conn = timeline_brain_db.connect(self.root)
        self.assertIsNone(find(self.root, conn, CLIP_ID))
        self.assertEqual(find(self.root, conn, "other-clip-bbbbbbbbbbbb"), self.other)


if __name__ == "__main__":
    unittest.main()
