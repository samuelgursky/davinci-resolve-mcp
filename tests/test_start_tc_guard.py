"""Start TC on a clip that is in use asks first, on both servers (issue #447)."""

from __future__ import annotations

import unittest
from unittest import mock

from src.utils import start_tc_guard


class _Clip:
    def __init__(self, usage="3", tc="01:00:00:00"):
        self.props = {"Usage": usage, "Start TC": tc, "File Path": "/media/A001.mov"}
        self.writes = []

    def GetUniqueId(self):
        return "clip-1"

    def GetName(self):
        return "A001"

    def GetClipProperty(self, key):
        return self.props.get(key)

    def SetClipProperty(self, key, value):
        self.writes.append((key, value))
        self.props[key] = value
        return True


class _Item:
    def __init__(self, clip):
        self.clip = clip

    def GetMediaPoolItem(self):
        return self.clip


class _Timeline:
    def __init__(self, name, clips):
        self.name, self.items = name, [_Item(c) for c in clips]

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return f"id-{self.name}"

    def GetTrackCount(self, kind):
        return 1 if kind == "video" else 0

    def GetItemListInTrack(self, kind, track):
        return self.items


class _Project:
    def __init__(self, timelines):
        self.timelines = timelines

    def GetName(self):
        return "Show"

    def GetUniqueId(self):
        return "project-1"

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1]


def _project(clip):
    # A generator has no pool item; a second timeline does not use the clip.
    return _Project([_Timeline("Day 1", [clip, None, clip]), _Timeline("Day 2", [None])])


class GateMixin:
    def test_a_used_clip_is_not_written_and_the_timelines_are_named(self):
        clip = _Clip()
        result = self.call(clip)
        self.assertEqual(clip.writes, [])
        self.assertEqual(result["status"], "confirmation_required")
        preview = result["preview"]
        self.assertEqual(preview["used_in"]["timelines"], [{"name": "Day 1", "id": "id-Day 1", "items": 2}])
        self.assertTrue(preview["used_in"]["complete"])
        self.assertEqual(preview["start_tc"], {"current": "01:00:00:00", "new": "02:00:00:00"})

    def test_the_token_applies_the_write_once(self):
        clip = _Clip()
        token = self.call(clip)["confirm_token"]
        result = self.call(clip, token=token)
        self.assertTrue(result["success"], result)
        self.assertEqual(clip.writes, [("Start TC", "02:00:00:00")])
        self.assertEqual(result["start_tc"], {"before": "01:00:00:00", "after": "02:00:00:00"})
        clip.props["Start TC"] = "01:00:00:00"
        self.assertFalse(self.call(clip, token=token).get("success"))
        self.assertEqual(len(clip.writes), 1)

    def test_a_token_for_another_value_is_refused(self):
        clip = _Clip()
        token = self.call(clip)["confirm_token"]
        self.assertFalse(self.call(clip, value="03:00:00:00", token=token).get("success"))
        self.assertEqual(clip.writes, [])

    def test_an_empty_token_does_not_skip_the_question(self):
        clip = _Clip()
        # Refused like every other gate here, not answered with a new preview.
        result = self.call(clip, token="")
        self.assertTrue(result.get("error"), result)
        self.assertNotIn("status", result)
        self.assertEqual(clip.writes, [])

    def test_unreadable_usage_asks(self):
        for usage in (None, "", "n/a"):
            with self.subTest(usage=usage):
                clip = _Clip(usage=usage)
                self.assertEqual(self.call(clip)["status"], "confirmation_required")
                self.assertEqual(clip.writes, [])

    def test_unused_clips_same_value_and_other_keys_are_written_directly(self):
        for clip, key, value in ((_Clip(usage="0"), "Start TC", "02:00:00:00"),
                                 (_Clip(), "Start TC", "01:00:00:00"),
                                 (_Clip(), "Comments", "x")):
            with self.subTest(key=key, value=value):
                self.assertTrue(self.call(clip, key=key, value=value)["success"])
                self.assertEqual(clip.writes, [(key, value)])

    def test_key_case_does_not_skip_the_question(self):
        clip = _Clip()
        self.assertEqual(self.call(clip, key="start tc")["status"], "confirmation_required")


class MainServerTest(GateMixin, unittest.TestCase):
    def call(self, clip, key="Start TC", value="02:00:00:00", token=None):
        from src import server
        params = {"clip_id": "clip-1", "key": key, "value": value}
        if token is not None:
            params["confirm_token"] = token
        with mock.patch.object(server, "_get_mp", return_value=(None, _project(clip), mock.Mock(), None)), \
                mock.patch.object(server, "_find_clip", return_value=clip), \
                mock.patch.object(server, "_confirm_target_project", return_value={"name": "Show", "id": "project-1"}), \
                mock.patch.object(server, "_confirm_token_required", return_value=True):
            return server.media_pool_item("set_clip_property", params)


class GranularServerTest(GateMixin, unittest.TestCase):
    def call(self, clip, key="Start TC", value="02:00:00:00", token=None):
        from src.granular import common, media_pool_item
        with mock.patch.object(media_pool_item, "_get_mp", return_value=(_project(clip), mock.Mock(), None)), \
                mock.patch.object(media_pool_item, "_find_clip_by_id", return_value=clip), \
                mock.patch.object(common, "_confirm_token_required", return_value=True):
            return media_pool_item.set_clip_property("clip-1", key, value, confirm_token=token)


class PreviewTest(unittest.TestCase):
    def test_a_scan_that_runs_out_of_time_says_so(self):
        clip = _Clip()
        uses = start_tc_guard.find_timeline_uses(_project(clip), "clip-1", seconds=-1)
        self.assertEqual((uses["scanned"], uses["total"], uses["complete"]), (0, 2, False))

    def test_usage_that_no_timeline_explains_is_noted(self):
        preview = start_tc_guard.build_preview("op", _Project([]), _Clip(), "02:00:00:00")
        self.assertIn("compound or multicam", " ".join(preview["notes"]))

    def test_an_unreadable_timeline_makes_the_list_incomplete(self):
        project = _project(_Clip())
        project.timelines[0].GetTrackCount = mock.Mock(side_effect=RuntimeError)
        self.assertFalse(start_tc_guard.find_timeline_uses(project, "clip-1")["complete"])


if __name__ == "__main__":
    unittest.main()
