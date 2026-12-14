"""A film handoff is only as good as the evidence it was checked against.

The stem return and the preflight must notice a recut, a hidden shot, a changed
file and a track list that moved, and must keep accepting an untouched one.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from src import server
from src.utils import edit_handles, film_picture_changes, film_stem_return as mod
from src.utils.film_preflight import add_visibility, preflight
from tests import test_film_preflight as preflight_tests, test_film_stem_return as return_tests


class PictureTimeline(return_tests.Timeline):
    """One video track beside the audio tracks the stem tests already fake."""

    def __init__(self):
        super().__init__()
        shot = return_tests.Item(return_tests.Media("/shots/a.mov", fps=24), 86400, 48)
        shot.source_start = 0
        shot.GetSourceStartFrame = lambda: shot.source_start
        self.shots = [shot]

    def GetTrackCount(self, kind):
        return 1 if kind == "video" else super().GetTrackCount(kind)

    def GetItemListInTrack(self, kind, index):
        return list(self.shots) if kind == "video" else super().GetItemListInTrack(kind, index)


class StemReturnIsBoundToThePicture(unittest.TestCase):
    def setUp(self):
        self.case = return_tests.FilmStemReturnTests("preview")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.tl = self.case.project.tl = self.case.project.pool.tl = PictureTimeline()

    def test_a_recut_after_the_preview_makes_it_stale(self):
        def trim():
            self.tl.shots[0].duration = 36

        def slip():
            self.tl.shots[0].source_start = 10

        for change in (trim, slip):
            with self.subTest(change.__name__):
                self.setUp()
                preview = self.case.preview()
                change()
                with self.assertRaisesRegex(ValueError, "stale"):
                    self.case.apply(preview)
                self.assertEqual(self.case.project.pool.imports, [])

    def test_control_an_unchanged_picture_imports(self):
        self.assertEqual(self.case.apply(self.case.preview())["status"], "imported")

    def test_a_new_track_that_landed_elsewhere_is_never_renamed(self):
        real_add = self.tl.AddTrack

        def insert_first(kind, options):
            real_add(kind, options)
            self.tl.tracks.insert(0, self.tl.tracks.pop())
            return True

        self.tl.AddTrack = insert_first
        result = self.case.apply(self.case.preview())
        self.assertEqual(result["status"], "partial_failure")
        self.assertIn("Dialogue", [name for name, _ in self.tl.tracks])
        self.assertEqual(self.case.project.pool.appends, [])

    def test_the_package_audit_does_not_need_the_removed_path_method(self):
        with patch.object(Path, "is_reserved", create=True, side_effect=AttributeError("removed")):
            self.assertEqual(mod.audit_package(str(self.case.root))["status"], "passed")

    def test_a_windows_device_name_is_still_refused_there(self):
        with patch.object(mod, "_ON_WINDOWS", True):
            self.assertTrue(mod._reserved_name("COM1"))
            self.assertFalse(mod._reserved_name("music"))
        with patch.object(mod, "_ON_WINDOWS", False):
            self.assertFalse(mod._reserved_name("aux"))

    def test_a_pipe_is_refused_not_read_forever(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("no named pipes here")
        pipe = self.case.root / "pipe.wav"
        os.mkfifo(pipe)
        with self.assertRaises((ValueError, OSError)):
            mod.file_hash(str(pipe))


class PreflightEvidence(unittest.TestCase):
    def setUp(self):
        self.case = preflight_tests.FilmPreflightTests("run_check")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def _loudness(self, measured=None, **targets):
        path = self.case.root / "music.wav"

        def measure(_path):
            if measured == "tamper":
                path.write_bytes(path.read_bytes() + b"x")
            return {"integrated_lufs": -23, "true_peak_dbtp": -2}

        with patch("src.utils.mix_plan.measure", side_effect=measure):
            result = self.case.run_check(loudness_path=str(path), **targets)
        return self.case.check(result, "loudness")["status"]

    def test_a_file_that_changed_while_it_was_measured_fails(self):
        self.assertEqual(self._loudness("tamper", target_lufs=-23, true_peak_max=-1), "fail")

    def test_a_target_that_is_not_a_number_fails(self):
        self.assertEqual(self._loudness(target_lufs="loud", true_peak_max=-1), "fail")

    def test_control_good_and_unavailable_measurements_read_as_before(self):
        self.assertEqual(self._loudness(target_lufs=-23, true_peak_max=-1), "pass")
        with patch("src.utils.mix_plan.measure", side_effect=RuntimeError("no ffmpeg")):
            result = self.case.run_check(loudness_path=str(self.case.root / "music.wav"))
        self.assertEqual(self.case.check(result, "loudness")["status"], "unknown")

    def test_hiding_a_shot_or_its_track_changes_the_picture(self):
        class Live:
            shot = track = True

            def GetItemListInTrack(self, kind, index):
                outer = self

                class Shot:
                    def GetClipEnabled(self):
                        return outer.shot
                return [Shot()]

            def GetIsTrackEnabled(self, kind, index):
                return self.track

        def fingerprint(shot, track):
            live = Live()
            live.shot, live.track = shot, track
            snapshot = copy.deepcopy(self.case.snapshot)
            add_visibility(live, snapshot)
            return preflight(self.case.sheet, snapshot, self.case.missing)["picture_fingerprint"]

        shown = fingerprint(True, True)
        self.assertNotEqual(shown, fingerprint(False, True))
        self.assertNotEqual(shown, fingerprint(True, False))
        self.assertEqual(shown, fingerprint(True, True))

    def test_a_shot_whose_track_was_hidden_affects_its_cues(self):
        sheet = self.case.sheet
        sheet["cues"][0]["name"] = "Entrance"
        before = {"id": "tl", "name": "Film", "start_frame": 86400, "tracks": {"video": {
            "track_count": 1, "tracks": [{"track_index": 1, "item_count": 1, "enabled": True, "items": [
                {"start": 86400, "end": 86500, "source_start": 0, "source_end": 100, "source_fps": 24,
                 "file_path": "video.mov"}]}]}}}
        after = copy.deepcopy(before)
        after["tracks"]["video"]["tracks"][0]["enabled"] = False
        impact = film_picture_changes.compare_picture_impact(sheet, sheet, before, after, {})
        self.assertEqual(impact["after_affected_cue_ids"], ["cue1"])
        same = film_picture_changes.compare_picture_impact(sheet, sheet, before, copy.deepcopy(before), {})
        self.assertEqual(same["after_affected_cue_ids"], [])


class UnreadableTracksAreNotAnEmptyPicture(unittest.TestCase):
    class _Live:
        count, items = 1, []

        def GetTrackCount(self, kind):
            if isinstance(self.count, Exception):
                raise self.count
            return self.count

        def GetItemListInTrack(self, kind, index):
            return self.items

        GetName = GetUniqueId = GetStartTimecode = lambda self: "x"
        GetStartFrame = GetEndFrame = lambda self: 0

    def _unknowns(self, count, items):
        live = self._Live()
        live.count, live.items = count, items
        snapshot = server._timeline_conform_snapshot(live, {"include_markers": False})
        unknowns = []
        film_picture_changes._picture_snapshot(
            snapshot, {"timeline": {"start_frame": 0, "name": "x"}}, "before", unknowns)
        return unknowns

    def test_a_track_read_that_failed_is_unknown(self):
        for count, items in ((None, []), (False, []), (RuntimeError("gone"), []), (1, None)):
            with self.subTest(count=count, items=items):
                self.assertTrue(self._unknowns(count, items))

    def test_control_an_empty_track_is_an_empty_picture(self):
        self.assertEqual(self._unknowns(1, []), [])


class WordLevelHandles(unittest.TestCase):
    def test_a_join_short_for_sound_is_reported(self):
        # 0.5 s: enough for a picture dissolve, a quarter of what sound needs.
        report = edit_handles.check_seconds_ranges([{"start": 0.5, "end": 9.5}], source_duration_seconds=10.0)
        self.assertTrue(report["clean"])
        self.assertFalse(report["audio"]["clean"])
        self.assertEqual(report["audio"]["required_seconds"], 2.0)

    def test_control_a_join_with_room_for_sound_is_clean(self):
        report = edit_handles.check_seconds_ranges([{"start": 3, "end": 7}], source_duration_seconds=10.0)
        self.assertTrue(report["clean"] and report["audio"]["clean"])


if __name__ == "__main__":
    unittest.main()
