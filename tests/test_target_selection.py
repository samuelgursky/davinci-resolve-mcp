"""What a tool acts on is what the caller named, never a neighbour of it."""

import unittest
from unittest import mock

import src.server as s


class SelectedTimelineItemsTest(unittest.TestCase):
    class Timeline:
        def __init__(self, answer):
            self.answer = answer

        def GetSelectedClips(self):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        def GetCurrentVideoItem(self):
            return "clip under the playhead"

    def test_an_empty_selection_is_not_the_clip_under_the_playhead(self):
        for answer in ([], None, RuntimeError("busy")):
            with self.subTest(answer=answer):
                items, warnings = s._get_selected_timeline_items(self.Timeline(answer))
                self.assertEqual(items, [])
                self.assertTrue(warnings)

    def test_a_selection_is_returned(self):
        self.assertEqual(s._get_selected_timeline_items(self.Timeline(["a"]))[0], ["a"])


class AnalysisTargetTest(unittest.TestCase):
    def test_a_bin_given_as_text_honours_recursive_false(self):
        for text in ("bin:Master/Day 1", "bin", "folder"):
            for spelled in (False, "false"):
                with self.subTest(text=text, recursive=spelled):
                    target = s._media_analysis_target_dict(text, {"recursive": spelled})
                    self.assertFalse(target["recursive"])
            self.assertTrue(s._media_analysis_target_dict(text, {})["recursive"])
        self.assertFalse(s._media_analysis_target_dict("project", {"recursive": False})["recursive"])

    def test_timeline_index_zero_is_refused_not_the_current_timeline(self):
        project = mock.MagicMock()
        project.GetTimelineByIndex.return_value = None
        for target, params in (({"timeline_index": 0}, {}), ({}, {"timelineIndex": 0})):
            *_rest, err = s._media_analysis_timeline_records(project, target, params)
            self.assertIsNotNone(err)
            self.assertIn("0", s.json.dumps(err))
        project.GetCurrentTimeline.assert_not_called()

    def test_no_index_still_means_the_current_timeline(self):
        project = mock.MagicMock()
        project.GetCurrentTimeline.return_value.GetTrackCount.return_value = 0
        s._media_analysis_timeline_records(project, {}, {})
        project.GetCurrentTimeline.assert_called()


class CompactManifestTest(unittest.TestCase):
    def test_database_failures_and_the_deep_estimate_reach_the_caller(self):
        out = s._compact_manifest_for_response({
            "success": True, "status": "confirmation_required", "reason": "deep_depth_cost_estimate",
            "estimate": {"estimated_vision_tokens": 9}, "note": "Re-call with confirm_deep=true",
            "db_ingest_failed_clips": ["c1"],
            "clips": [{"success": True, "db_ingest": {"ok": False}, "db_ingest_error": "disk full",
                       "visual": {"prompt": "x" * 9000}}],
        })
        self.assertEqual(out["reason"], "deep_depth_cost_estimate")
        self.assertEqual(out["estimate"], {"estimated_vision_tokens": 9})
        self.assertIn("confirm_deep", out["note"])
        self.assertEqual(out["db_ingest_failed_clips"], ["c1"])
        self.assertEqual(out["clips"][0]["db_ingest_error"], "disk full")
        self.assertNotIn("x" * 9000, s.json.dumps(out))


class SetCdlValidationTest(unittest.TestCase):
    def _set(self, cdl):
        item = mock.MagicMock()
        item.SetCDL.return_value = True
        with mock.patch.object(s, "_get_item", return_value=(mock.MagicMock(), item, None)), \
                mock.patch.object(s, "_check", return_value=(None, mock.MagicMock(), None)):
            return s.timeline_item_color("set_cdl", {"cdl": cdl}), item

    def test_a_malformed_cdl_never_reaches_resolve(self):
        out, item = self._set({"NodeIndex": 1, "Slope": "bad", "Offset": [0, 0, 0], "Power": [1, 1, 1], "Saturation": 1})
        self.assertFalse(out["success"], out)
        self.assertTrue(out["validation"]["errors"])
        item.SetCDL.assert_not_called()

    def test_a_valid_cdl_does(self):
        out, item = self._set({"NodeIndex": 1, "Slope": [1, 1, 1], "Offset": [0, 0, 0], "Power": [1, 1, 1], "Saturation": 1})
        self.assertTrue(out["success"], out)
        item.SetCDL.assert_called_once()


if __name__ == "__main__":
    unittest.main()
