"""What conform_lint reads from a timeline. Fakes only; no Resolve."""

import unittest

import src.server as server


class FakeClip:
    def __init__(self, **props):
        self.props = {"File Path": "/m/a.mov", "FPS": "24", **props}
        self.read = []

    def GetUniqueId(self):
        return "clip-1"

    def GetClipProperty(self, key=None):
        self.read.append(key)
        return self.props.get(key, "")


class FakeItem:
    def __init__(self, clip, start=0, end=48, opacity=100.0):
        self.clip, self.start, self.end, self.opacity, self.read = clip, start, end, opacity, []

    def GetName(self):
        return "item"

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end

    def GetSourceStartFrame(self):
        return 10

    def GetMediaPoolItem(self):
        return self.clip

    def GetProperty(self, key):
        self.read.append(key)
        return self.opacity if key == "Opacity" else None


class FakeTimeline:
    def __init__(self, *tracks):
        self.tracks = tracks

    def GetTrackCount(self, kind):
        return len(self.tracks) if kind == "video" else 0

    def GetItemListInTrack(self, kind, index):
        return self.tracks[index - 1] if kind == "video" else []


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.low = FakeItem(FakeClip(**{"Online Status": "Offline"}))
        self.high = FakeItem(FakeClip(**{"Online Status": "Online"}), opacity=40.0)
        self.timeline = FakeTimeline([self.low], [self.high])

    def test_the_lint_snapshot_carries_status_and_the_opacity_of_covering_layers(self):
        low, high = server._edit_engine_collect_items(self.timeline, for_lint=True)
        self.assertEqual((low["online_status"], high["online_status"]), ("Offline", "Online"))
        self.assertNotIn("opacity", low)
        self.assertEqual(high["opacity"], 40.0)
        self.assertEqual(self.low.read, [], "nothing is under the first track, so its opacity is not read")

    def test_other_plans_do_not_pay_for_those_reads(self):
        server._edit_engine_collect_items(self.timeline)
        self.assertNotIn("Online Status", self.low.clip.read)
        self.assertEqual(self.high.read, [])

    def test_a_status_that_cannot_be_read_is_absent(self):
        def refuse(key=None):
            raise RuntimeError("no such property")

        self.low.clip.GetClipProperty = refuse
        low = server._edit_engine_collect_items(self.timeline, for_lint=True)[0]
        self.assertNotIn("online_status", low)


if __name__ == "__main__":
    unittest.main()
