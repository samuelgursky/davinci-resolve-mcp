"""Hand-edited transcripts and field corrections survive everything else the panel does."""
from __future__ import annotations

import glob
import json
import os
import threading
import time
import unittest
from unittest import mock

import src.analysis_dashboard as dash
from src.utils import analysis_store, timeline_brain_db
from tests._analysis_folder import analysis_folder
from tests.test_analysis_store import make_report

CLIP_ID = "11111111-2222-3333-4444-555555555555"
CLIP_DIR = "sample-clip-aaaaaaaaaaaa"


class TranscriptCase(unittest.TestCase):
    def setUp(self):
        folder = analysis_folder()
        self.base = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        self.root = os.path.join(self.base, "show")
        self.media = os.path.join(self.base, "clip.wav")
        with open(self.media, "wb"):
            pass
        self.clip_dir = self.add_clip(self.root)

    def add_clip(self, root):
        report = make_report()
        report["source_file"] = self.media
        report["transcription"]["segments"][0]["speaker"] = "ANNA"
        clip_dir = os.path.join(root, "clips", CLIP_DIR)
        os.makedirs(clip_dir)
        with open(os.path.join(clip_dir, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        result = analysis_store.ingest_report(root, report, clip_dir=clip_dir)
        self.assertTrue(result["success"], result)
        return clip_dir

    def rows(self):
        conn = timeline_brain_db.connect(self.root)
        return [(r["text"], r["speaker_id"]) for r in conn.execute(
            "SELECT text, speaker_id FROM transcript_segments ORDER BY segment_index")]

    def read(self):
        return dash.get_analyzed_clip_transcript(self.root, CLIP_ID)

    def save(self, text, **extra):
        return dash.save_clip_transcript_corrections(self.root, CLIP_ID, {
            "segments": [{"index": 0, "start_seconds": 0.0, "end_seconds": 4.0, "text": text, "speaker": "ANNA"}],
            "edited_count": 1, **extra})

    def transcribe(self, during=None, **kwargs):
        def engine(*_args, **_kwargs):
            if during:
                during()
            return {"success": True, "backend": "fake", "segments": [{"start": 0.0, "end": 4.0, "text": "machine again"}]}

        with mock.patch("src.utils.media_analysis._transcribe", side_effect=engine) as ran, \
                mock.patch("src.utils.media_analysis.detect_capabilities", return_value={}):
            result = dash.regenerate_clip_transcript(self.root, CLIP_ID, **kwargs)
        return result, ran.call_count


class Saving(TranscriptCase):
    def test_a_save_made_from_an_old_copy_is_refused(self):
        first = self.read()["revision"]
        self.assertTrue(self.save("from window one", base_revision=first)["success"])
        late = self.save("from window two", base_revision=first)
        self.assertEqual((late["success"], late.get("code")), (False, "TRANSCRIPT_CHANGED"))
        self.assertEqual(self.read()["segments"][0]["text"], "from window one")
        self.assertEqual(self.rows()[0][0], "from window one")

    def test_saving_again_from_the_current_copy_works(self):
        self.assertTrue(self.save("one", base_revision=self.read()["revision"])["success"])
        self.assertTrue(self.save("two", base_revision=self.read()["revision"])["success"])
        self.assertTrue(self.save("a caller that names no copy")["success"])
        self.assertEqual(self.rows()[0][0], "a caller that names no copy")

    def test_the_speaker_is_kept(self):
        self.assertEqual(self.read()["segments"][0].get("speaker"), "ANNA")
        self.save("hello")
        self.assertEqual(self.read()["segments"][0].get("speaker"), "ANNA")
        self.assertEqual(self.rows()[0], ("hello", "ANNA"))

    def test_saves_at_the_same_time_leave_file_and_database_alike(self):
        real, order = dash._transcript_to_db, []

        def slow(*args, **kwargs):
            if not order:
                order.append(1)
                time.sleep(0.3)
            return real(*args, **kwargs)

        with mock.patch.object(dash, "_transcript_to_db", side_effect=slow):
            first = threading.Thread(target=self.save, args=("one",))
            first.start()
            deadline = time.monotonic() + 30
            while not order and time.monotonic() < deadline:
                time.sleep(0.005)
            self.save("two")
            first.join()
        self.assertEqual(self.rows()[0][0], self.read()["segments"][0]["text"])


class TranscribingAgain(TranscriptCase):
    def test_edits_are_not_replaced_without_being_asked(self):
        self.save("mine")
        result, ran = self.transcribe()
        self.assertEqual((result["success"], result.get("code"), ran), (False, "TRANSCRIPT_EDITED", 0))
        self.assertEqual(self.rows()[0][0], "mine")

    def test_replaced_edits_are_set_aside_and_the_new_text_shows(self):
        for round_ in range(2):
            self.save(f"mine {round_}")
            self.assertTrue(self.transcribe(replace_edits=True)[0]["success"])
            self.assertEqual(self.read()["segments"][0]["text"], "machine again")
            self.assertEqual(self.rows()[0][0], "machine again")
        kept = []
        for path in glob.glob(os.path.join(glob.escape(self.clip_dir), "transcript-corrections.replaced-*.json")):
            with open(path, encoding="utf-8") as handle:
                kept.append(json.load(handle)["segments"][0]["text"])
        self.assertEqual(sorted(kept), ["mine 0", "mine 1"])

    def test_edits_saved_meanwhile_win(self):
        result, _ = self.transcribe(during=lambda: self.save("typed meanwhile"))
        self.assertTrue(result["edits_kept"])
        self.assertEqual(self.read()["segments"][0]["text"], "typed meanwhile")
        self.assertEqual(self.rows()[0][0], "typed meanwhile")

    def test_a_failed_run_leaves_the_edits(self):
        self.save("mine")
        with mock.patch("src.utils.media_analysis._transcribe", return_value={"success": False, "error": "no model"}), \
                mock.patch("src.utils.media_analysis.detect_capabilities", return_value={}):
            self.assertFalse(dash.regenerate_clip_transcript(self.root, CLIP_ID, replace_edits=True)["success"])
        self.assertEqual(self.read()["segments"][0]["text"], "mine")

    def test_an_unedited_transcript_is_simply_replaced(self):
        self.assertTrue(self.transcribe()[0]["success"])
        self.assertEqual(self.rows()[0][0], "machine again")


class AnotherProjectsReport(TranscriptCase):
    def test_it_can_be_read_but_not_changed(self):
        other = self.add_clip(os.path.join(self.base, "other"))
        before = {name: os.path.getmtime(os.path.join(other, name)) for name in os.listdir(other)}
        with mock.patch.object(dash, "_v2_find_clip_dir", return_value=other):
            self.assertTrue(self.read()["success"])
            for result in (self.save("mine"), self.save("", clear=True), self.transcribe()[0]):
                self.assertFalse(result["success"])
                self.assertIn("another project", result["error"])
        self.assertEqual({name: os.path.getmtime(os.path.join(other, name)) for name in os.listdir(other)}, before)


class Corrections(TranscriptCase):
    def test_corrections_made_together_are_all_kept(self):
        fields = [f"editing_notes.note_{n}" for n in range(12)]
        results = []

        def correct(field):
            results.append(dash.apply_clip_correction(self.root, CLIP_ID, {
                "entity_type": "clip", "entity_uuid": CLIP_ID, "field_path": field, "new_value": field}))

        threads = [threading.Thread(target=correct, args=(field,)) for field in fields]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([r.get("success") for r in results], [True] * len(fields), results)
        current = dash.get_analyzed_clip(self.root, CLIP_ID)["corrections"]["current"]
        self.assertEqual(sorted(entry["value"] for entry in current.values()), sorted(fields))


if __name__ == "__main__":
    unittest.main()
