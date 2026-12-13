"""media_pool.apply_clip_data: per-clip Start TC and metadata in one call (#444)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import src.server as server


class _Clip:
    def __init__(self, clip_id, name, usage="0", tc="00:00:00:00", accept=True):
        self.id, self.name, self.accept = clip_id, name, accept
        self.props = {"Usage": usage, "Start TC": tc, "FPS": 24.0}
        self.metadata, self.writes = {}, []

    def GetUniqueId(self):
        return self.id

    def GetName(self):
        return self.name

    def GetClipProperty(self, key):
        return self.props.get(key)

    def SetClipProperty(self, key, value):
        self.writes.append((key, value))
        if self.accept:
            self.props[key] = value
        return True

    def GetMetadata(self, key=""):
        return dict(self.metadata)

    def SetMetadata(self, values, value=None):
        if isinstance(values, str):
            values = {values: value}
        if "Not A Field" in values:
            return False
        if values.get("Scene") == "boom":
            raise RuntimeError("bridge lost")
        self.writes.append(("metadata", dict(values)))
        self.metadata.update(values)
        return True


class _Folder:
    def __init__(self, clips, subs=()):
        self.clips, self.subs = clips, list(subs)

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return self.subs


ENTRY = {"start_tc": "14:30:07:00", "metadata": {"Scene": "199A", "Take": "1"}}


class ApplyClipDataTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = _Clip("id-a", "A.mp4"), _Clip("id-b", "B.mp4")
        self.root = _Folder([self.a], [_Folder([self.b])])

    def call(self, clips, **params):
        mp = SimpleNamespace(GetRootFolder=lambda: self.root)
        with mock.patch.object(server, "_get_mp", return_value=(None, mock.Mock(), mp, None)), \
                mock.patch.object(server, "_confirm_token_required", return_value=True):
            return server.media_pool("apply_clip_data", {"clips": clips, **params})

    def test_writes_by_name_and_id_and_a_second_run_skips(self):
        clips = {"A.mp4": ENTRY, "id-b": {"tc": "01:00:00:00", "meta": {"Scene": "2"}}}
        result = self.call(clips)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["counts"], {"written": 2, "unchanged": 0, "failed": 0})
        self.assertEqual(self.a.props["Start TC"], "14:30:07:00")
        self.assertEqual(self.b.metadata, {"Scene": "2"})
        self.a.writes.clear()
        again = self.call(clips)
        self.assertEqual(again["counts"], {"written": 0, "unchanged": 2, "failed": 0})
        self.assertEqual(self.a.writes, [])

    def test_bad_entries_fail_alone(self):
        self.root.clips.append(_Clip("id-b2", "B.mp4"))
        result = self.call({
            "A.mp4": ENTRY, "id-a": ENTRY, "B.mp4": ENTRY, "gone.mp4": ENTRY,
            "id-b": {"start_tc": "1430"}, "id-b2": {"metadata": {"Start TC": "01:00:00:00"}},
            "x": {"scene": "1"}, "y": {}, "z": "text"})
        self.assertFalse(result["success"])
        self.assertEqual(result["counts"], {"written": 1, "unchanged": 0, "failed": 8})
        rows = {row["clip"]: row for row in result["results"]}
        self.assertEqual(sorted(rows["B.mp4"]["clip_ids"]), ["id-b", "id-b2"])
        self.assertIn("also given as 'A.mp4'", rows["id-a"]["error"])
        self.assertEqual(self.b.writes, [])

    def test_one_question_before_anything_is_written(self):
        self.b.props["Usage"] = "3"
        clips = {"A.mp4": ENTRY, "B.mp4": ENTRY}
        asked = self.call(clips)
        self.assertEqual(asked["status"], "confirmation_required")
        self.assertEqual([c["clip"] for c in asked["preview"]["clips_in_use"]], ["B.mp4"])
        self.assertEqual(self.a.writes + self.b.writes, [])
        self.assertTrue(self.call(clips, confirm_token="").get("error"))
        self.assertEqual(self.a.writes + self.b.writes, [])
        done = self.call(clips, confirm_token=asked["confirm_token"])
        self.assertEqual(done["counts"]["written"], 2, done)

    def test_metadata_on_a_used_clip_does_not_ask(self):
        self.b.props["Usage"] = "3"
        self.assertTrue(self.call({"B.mp4": {"metadata": {"Scene": "1"}}})["success"])

    def test_dry_run_writes_nothing(self):
        self.b.props["Usage"] = "3"
        for name in ("dry_run", "dryRun"):
            result = self.call({"A.mp4": ENTRY, "B.mp4": ENTRY}, **{name: True})
            self.assertEqual(result["counts"].get("would_write"), 2, result)
        self.assertEqual(self.a.writes + self.b.writes, [])

    def test_a_value_that_does_not_stick_and_a_raise_are_reported_per_clip(self):
        self.a.accept = False
        result = self.call({"A.mp4": ENTRY, "B.mp4": {"metadata": {"Scene": "boom"}}})
        rows = {row["clip"]: row for row in result["results"]}
        self.assertEqual(result["counts"]["failed"], 2)
        self.assertIn("reads '00:00:00:00'", rows["A.mp4"]["error"])
        self.assertIn("bridge lost", rows["B.mp4"]["error"])

    def test_one_unknown_field_does_not_lose_the_others(self):
        row = self.call({"A.mp4": {"metadata": {"Scene": "9", "Not A Field": "x"}}})["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("refused these metadata fields: Not A Field", row["error"])
        self.assertEqual(self.a.metadata, {"Scene": "9"})

    def test_a_frame_the_rate_does_not_have_is_refused(self):
        self.assertEqual(self.call({"A.mp4": {"tc": "01:00:00:24"}})["counts"]["failed"], 1)
        self.assertEqual(self.a.writes, [])
        self.assertTrue(self.call({"A.mp4": {"tc": "01:00:00:23"}})["success"])

    def test_clips_must_be_a_map(self):
        for bad in (None, [], {}, "A.mp4"):
            self.assertEqual(self.call(bad)["error"]["category"], "invalid_input")


if __name__ == "__main__":
    unittest.main()
