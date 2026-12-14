"""Tests for the media-pool clip walk: lazy iteration + eager list compatibility.

The lazy iterator must yield in the same pre-order as the eager list and must
stop walking as soon as a consumer breaks (so find-by-name doesn't traverse the
whole project).
"""
import unittest

from src.granular import common
from tests.fake_resolve import FakeResolve


def _tree():
    resolve = FakeResolve(timeline=None)
    root = resolve.project.root
    root.add_clip("r1")
    a, b = root.add_folder("a"), root.add_folder("b")
    a.add_clip("a1")
    a.add_clip("a2")
    b.add_clip("b1")
    b.add_folder("c").add_clip("c1")
    return resolve


class MediaPoolWalkTest(unittest.TestCase):
    def test_eager_list_preorder(self):
        mp = _tree().project.pool
        names = [c.GetName() for c in common.get_all_media_pool_clips(mp)]
        self.assertEqual(names, ["r1", "a1", "a2", "b1", "c1"])

    def test_iter_matches_eager(self):
        mp = _tree().project.pool
        eager = [c.GetName() for c in common.get_all_media_pool_clips(mp)]
        lazy = [c.GetName() for c in common.iter_all_media_pool_clips(mp)]
        self.assertEqual(lazy, eager)

    def test_early_break_stops_the_walk(self):
        resolve = _tree()
        # Consume until we find "a1", then break — as the find-by-name sites do.
        for clip in common.iter_all_media_pool_clips(resolve.project.pool):
            if clip.GetName() == "a1":
                break
        # Folders B and C are never inspected because we stopped early.
        self.assertEqual(resolve.calls["Folder.GetClipList"], 2)

    def test_empty_root_yields_nothing(self):
        resolve = _tree()
        resolve.answer("MediaPool.GetRootFolder", None)
        mp = resolve.project.pool
        self.assertEqual(list(common.iter_all_media_pool_clips(mp)), [])
        self.assertEqual(common.get_all_media_pool_clips(mp), [])


if __name__ == "__main__":
    unittest.main()
