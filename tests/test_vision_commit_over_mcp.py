"""commit_vision and metadata publishing through the media_analysis tool, on fakes."""
import asyncio
import json
import os
import unittest
from unittest import mock

from src import server as s
from src.utils import media_analysis
from tests._analysis_folder import analysis_folder
from tests.test_media_analysis import MarkerMediaPoolStub

TOKEN = "0123456789abcdef"
VISUAL = {"clip_summary": "A red door.", "editing_notes": {"search_tags": ["door"]},
          "shot_descriptions": [{"shot_index": 0, "time_seconds_start": 0.0, "time_seconds_end": 6.0,
                                 "description": "A red door."}]}


class Clip:
    def __init__(self, path, metadata=None):
        self.path, self.metadata, self.written = path, {} if metadata is None else metadata, {}

    def GetUniqueId(self):
        return "clip-1"

    GetMediaId = GetUniqueId

    def GetName(self):
        return "door.mp4"

    def GetClipProperty(self, key=""):
        props = {"File Path": self.path, "FPS": "24", "Duration": "00:00:06:00", "Type": "Video"}
        return props.get(key, "") if key else props

    def GetMetadata(self, key=""):
        return dict(self.metadata) if isinstance(self.metadata, dict) else self.metadata

    def GetThirdPartyMetadata(self, key=""):
        return {}

    def SetMetadata(self, key, value):
        self.written[key] = value
        return True

    def SetThirdPartyMetadata(self, key, value):
        self.written[key] = value
        return True

    def GetMarkers(self):
        return {}

    def AddMarker(self, *args):
        self.written["marker"] = args
        return True


class Project:
    def __init__(self, clip):
        self.pool = MarkerMediaPoolStub([clip])

    def GetMediaPool(self):
        return self.pool

    def GetName(self):
        return "P"

    def GetUniqueId(self):
        return "p-1"


class CommitTests(unittest.TestCase):
    def setUp(self):
        folder = analysis_folder()
        self.root = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        prefs = os.path.join(self.root, "prefs.json")
        patcher = mock.patch.dict(os.environ, {s._MEDIA_ANALYSIS_PREFS_ENV: prefs})
        patcher.start()
        self.addCleanup(patcher.stop)
        media = os.path.join(self.root, "media")
        os.makedirs(media)
        self.media = os.path.join(media, "door.mp4")
        with open(self.media, "wb") as handle:
            handle.write(b"x")
        self.project_root = os.path.join(self.root, "project")
        self.report_path = os.path.join(self.project_root, "clips", "door-aaaaaaaaaaaa", "analysis.json")
        os.makedirs(os.path.dirname(self.report_path))
        self.clip = Clip(self.media)

    def waiting(self, **extra):
        with open(self.report_path, "w", encoding="utf-8") as handle:
            json.dump({"success": True, "analyzed_at": "2026-06-10T00:00:00Z", "source_file": self.media,
                       "clip": {"clip_id": "clip-1", "clip_name": "door.mp4", "file_path": self.media},
                       "motion": {"analysis_keyframes": []}, "analysis_profile": {"vision_enabled": True},
                       "visual": {"success": True, "status": "pending_host_analysis", "vision_token": TOKEN},
                       "vision_status": "pending_host_analysis", "vision_token": TOKEN, **extra}, handle)

    def stored(self):
        with open(self.report_path, encoding="utf-8") as handle:
            return json.load(handle)

    def commit(self, **params):
        with mock.patch.object(s, "_check", return_value=(None, Project(self.clip), None)):
            return s._media_analysis_sync("commit_vision", {
                "analysis_root": self.project_root, "clip_id": "clip-1", "vision_token": TOKEN, "visual": VISUAL,
                "timed_markers": "no", "fields": ["Description"], **params})

    def test_dry_run_shows_the_result_and_stores_nothing(self):
        self.waiting()
        for spelling in ({"dry_run": True}, {"dryRun": "true"}):
            with self.subTest(spelling):
                result = self.commit(**spelling)
                self.assertTrue(result["success"], result)
                self.assertTrue(result["dry_run"])
                row = result["metadata_publish"]["results"][0]
                self.assertIn("red door", row["metadata_writes"]["Description"])
                self.assertEqual(self.clip.written, {})
                self.assertEqual(self.stored()["vision_token"], TOKEN)
                self.assertEqual(os.listdir(os.path.dirname(self.report_path)), ["analysis.json"])
        self.assertTrue(self.commit()["success"])
        self.assertIn("red door", self.clip.written["Description"])

    def test_the_choice_made_at_analysis_time_holds(self):
        for asked, written in (({"publish_metadata": False}, False), ({"dry_run": True}, False), ({}, True)):
            with self.subTest(asked):
                self.clip.written.clear()
                self.waiting(writeback_request=asked)
                self.assertTrue(self.commit()["success"])
                self.assertEqual(bool(self.clip.written), written)

    def test_the_commits_own_choice_beats_the_earlier_one(self):
        self.waiting(writeback_request={"publish_metadata": False})
        self.assertTrue(self.commit(write_metadata=True)["success"])
        self.assertTrue(self.clip.written)

    def test_unreadable_metadata_is_not_taken_for_empty(self):
        self.clip.metadata = False
        self.waiting()
        result = self.commit()
        self.assertTrue(result["success"])
        self.assertFalse(result["metadata_publish"]["success"])
        self.assertEqual(result["metadata_publish"]["results"][0]["code"], "METADATA_UNREADABLE")
        self.assertEqual(self.clip.written, {})

    def test_a_clip_that_answers_but_has_no_metadata_takes_its_first_write(self):
        for answer in (None, "", {}):
            with self.subTest(answer=answer):
                self.clip.written.clear()
                self.clip.metadata = answer
                self.waiting()
                self.assertTrue(self.commit()["success"])
                self.assertIn("red door", self.clip.written.get("Description", ""))

    def test_a_relinked_clip_does_not_get_the_old_files_description(self):
        self.waiting()
        self.clip.path = os.path.join(self.root, "window.mp4")
        result = self.commit()
        self.assertEqual(result["metadata_publish"]["results"][0]["code"], "CLIP_RELINKED")
        self.assertEqual(self.clip.written, {})

    def test_an_analysis_run_records_what_was_asked(self):
        frame = os.path.join(self.root, "frame.jpg")
        with open(frame, "wb") as handle:
            handle.write(b"x")
        motion = {"success": True, "analysis_keyframes": [{"index": 1, "time_seconds": 0.5, "frame_path": frame}]}
        params = {"analysis_root": self.project_root, "vision": {"enabled": True}, "transcription": {"enabled": False},
                  "publishMetadata": False, "source_trust": "high", "analysis_summary_style": "concise"}
        record = {"clip_id": "clip-1", "clip_name": "door.mp4", "file_path": self.media}
        caps = {"tools": {"ffmpeg": {"available": True}, "ffprobe": {"available": True}},
                "vision": {"available": True, "provider": "host_chat_paths"}}
        plan = media_analysis.build_plan(project_name="P", records=[record], target={}, params=params, capabilities=caps)
        self.assertTrue(plan["success"], plan)
        with mock.patch.object(media_analysis, "_ffprobe", return_value={
                "success": True, "summary": {"video": [{"duration_seconds": 6.0}], "audio": []}}), \
                mock.patch.object(media_analysis, "_readthrough_analysis", return_value={"success": True}), \
                mock.patch.object(media_analysis, "_motion_and_keyframes", return_value=motion):
            manifest = asyncio.run(media_analysis.execute_plan_async(plan, params=params, capabilities=caps))
        row = manifest["clips"][0]
        self.assertTrue(row["success"], row)
        self.assertEqual(row["visual"]["source_trust"], "high")
        with open(row["analysis_json"], encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["writeback_request"], {"publish_metadata": False})


class SavedPolicyTests(unittest.TestCase):
    def apply(self, policy, **params):
        prefs = {**s._media_analysis_effective_preferences(), "metadata_overwrite_policy": policy}
        with mock.patch.object(s, "_media_analysis_effective_preferences", return_value=prefs):
            p = s._media_analysis_apply_setup_defaults("publish_clip_metadata", params)
            return s._media_analysis_merge_metadata_field("Description", "typed by a person", "machine", p)["value"]

    def test_an_explicit_choice_beats_the_saved_one(self):
        self.assertEqual(self.apply("overwrite_all", merge_policy="fill_empty"), "typed by a person")
        self.assertEqual(self.apply("overwrite_all", mergePolicy="fill_empty"), "typed by a person")
        self.assertEqual(self.apply("overwrite_all", overwrite=False, merge_policy="fill_empty"), "typed by a person")
        self.assertEqual(self.apply("fill_empty", overwrite=True), "machine")

    def test_the_saved_choice_holds_when_nothing_is_said(self):
        self.assertEqual(self.apply("overwrite_all"), "machine")
        self.assertEqual(self.apply("fill_empty"), "typed by a person")


class FieldCorrectionTests(unittest.TestCase):
    def setUp(self):
        folder = analysis_folder()
        self.root = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        for name, ident in (("a-111111111111", "one"), ("b-222222222222", "two"), ("c-333333333333", "two")):
            os.makedirs(os.path.join(self.root, "clips", name))
            self.shots(name, ident, (0.0, 2.0), (2.0, 6.0))

    def shots(self, name, ident, *bounds):
        with open(os.path.join(self.root, "clips", name, "analysis.json"), "w", encoding="utf-8") as handle:
            json.dump({"clip": {"clip_id": ident}, "visual": {"shot_descriptions": [
                {"shot_index": i, "time_seconds_start": a, "time_seconds_end": b} for i, (a, b) in enumerate(bounds)]}},
                handle)

    def fields(self, name="a-111111111111"):
        with open(os.path.join(self.root, "clips", name, "corrections.json"), encoding="utf-8") as handle:
            return json.load(handle)["current"]

    def update(self, ident="one", **params):
        return s._v2_update_field(self.root, {"clip_id": ident, "field_path": "description", "new_value": "mine",
                                              **params}, entity_type="shot")

    def test_shot_zero_is_a_shot(self):
        self.assertTrue(self.update(shot_index=0)["success"])
        self.assertEqual(list(self.fields()), ["shot:0:description"])
        self.assertIn("error", self.update())

    def test_a_shot_that_got_another_number_is_still_found(self):
        self.update(shot_index=1)
        self.shots("a-111111111111", "one", (0.0, 1.0), (1.0, 2.0), (2.0, 6.0))
        self.update(shot_index=1, new_value="other shot")
        self.update(shot_index=2, new_value="mine again")
        values = {tuple(e["shot_time"]): e["value"] for e in self.fields().values()}
        self.assertEqual(values, {(2.0, 6.0): "mine again", (1.0, 2.0): "other shot"})
        params = {"clip_id": "one", "entity_type": "shot", "entity_uuid": 1, "field_path": "description"}
        self.assertTrue(s._v2_revert_field(self.root, params)["success"])
        self.assertEqual([e["value"] for e in self.fields().values()], ["mine again"])

    def test_an_id_two_clips_share_is_refused(self):
        with self.assertRaises(s._OutputPathRefused) as caught:
            self.update("two", shot_index=0)
        self.assertIn("b-222222222222, c-333333333333", str(caught.exception))
        self.assertTrue(self.update("two", clip_dir="c-333333333333", shot_index=0)["success"])

    def test_a_file_with_the_wrong_shape_is_not_overwritten(self):
        path = os.path.join(self.root, "clips", "a-111111111111", "corrections.json")
        for text in ("[]", '{"current": []}', '{"current": {}, "changelog": {}}', "null"):
            with self.subTest(text):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(text)
                self.assertIn("error", self.update(shot_index=0))
                with open(path, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), text)


if __name__ == "__main__":
    unittest.main()
