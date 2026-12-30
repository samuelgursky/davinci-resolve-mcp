"""Moving a marker deletes only what arrived, and an empty selector selects nothing.

Resolve answers False or drops the write without raising, so each test makes a
call fail that way and then reads the markers themselves.
"""

import ast
import os
import unittest
from unittest import mock

from src import server as s
from src.granular import media_pool_item as g_clip
from src.granular import timeline as g_tl
from src.granular import timeline_item as g_item


def _marker(name, color="Blue", custom=""):
    return {"color": color, "name": name, "note": "", "duration": 1, "customData": custom}


class Markers:
    """Markers as Resolve keeps them: one per frame; an empty custom data matches the first without any."""

    def __init__(self, uid="obj", markers=None):
        self.uid, self.markers = uid, {f: dict(m) for f, m in (markers or {}).items()}
        self.refuse_add, self.alter_add, self.refuse_delete = set(), set(), set()
        self.flags = ["Red"]
        self.clip_color = "Teal"
        self.deletes = []

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return self.uid

    def GetMarkers(self):
        return {frame: dict(data) for frame, data in self.markers.items()}

    def AddMarker(self, frame, color, name, note, duration, custom=""):
        if frame in self.refuse_add or frame in self.markers:
            return False
        self.markers[frame] = {"color": color, "name": name[:3] if frame in self.alter_add else name,
                               "note": note, "duration": duration, "customData": custom}
        return True

    def GetMarkerByCustomData(self, custom):
        return next(({f: m} for f, m in self.markers.items() if m["customData"] == custom), {})

    def UpdateMarkerCustomData(self, frame, custom):
        self.markers[frame]["customData"] = custom
        return True

    def DeleteMarkerAtFrame(self, frame):
        self.deletes.append(("frame", frame))
        return frame not in self.refuse_delete and self.markers.pop(frame, None) is not None

    def DeleteMarkerByCustomData(self, custom):
        self.deletes.append(("custom_data", custom))
        frame = next((f for f, m in self.markers.items() if m["customData"] == custom), None)
        return self.markers.pop(frame, None) is not None

    def DeleteMarkersByColor(self, color):
        self.deletes.append(("color", color))
        self.markers = {f: m for f, m in self.markers.items() if color not in ("All", "") and m["color"] != color}
        return True

    def GetFlagList(self):
        return list(self.flags)

    def AddFlag(self, color):
        return True

    def ClearFlags(self, color):
        self.flags = []
        return True

    def GetClipColor(self):
        return self.clip_color

    def SetClipColor(self, color):
        return True

    def ClearClipColor(self):
        self.clip_color = ""
        return True


THREE = {10: _marker("first"), 20: _marker("second", "Red", "m2"), 30: _marker("third", "Green")}


class MovingAnnotations(unittest.TestCase):
    def _move(self, prepare=None, **params):
        source, target = Markers("tl", THREE), Markers("item")
        if prepare:
            prepare(source, target)
        with mock.patch.object(s, "_get_item", return_value=(source, target, None)):
            out = s._copy_annotations(source, {"source": {"scope": "timeline"},
                                               "target": {"scope": "timeline_item"}, **params}, move=True)
        return source, target, out

    def test_a_marker_that_was_not_copied_stays(self):
        source, target, out = self._move(lambda src, dst: dst.refuse_add.add(20))
        self.assertEqual(sorted(source.markers), [20])
        self.assertEqual(sorted(target.markers), [10, 30])
        self.assertFalse(out["success"])
        self.assertEqual([row["frame"] for row in out["not_moved"]], [20])

    def test_a_frame_the_target_already_uses_keeps_both(self):
        source, target, out = self._move(lambda src, dst: dst.markers.update({20: _marker("theirs")}))
        self.assertEqual(sorted(source.markers), [20])
        self.assertEqual(target.markers[20]["name"], "theirs")

    def test_a_marker_that_arrived_altered_stays_and_the_copy_goes(self):
        source, target, out = self._move(lambda src, dst: dst.alter_add.add(10))
        self.assertEqual(sorted(source.markers), [10])
        self.assertEqual(sorted(target.markers), [20, 30])

    def test_a_marker_that_cannot_be_deleted_is_not_left_twice(self):
        source, target, out = self._move(lambda src, dst: src.refuse_delete.add(30))
        self.assertEqual((sorted(source.markers), sorted(target.markers)), ([30], [10, 20]))
        self.assertFalse(out["success"])

    def test_moving_onto_itself_deletes_nothing(self):
        source = Markers("tl", THREE)
        out = s._copy_annotations(source, {"source": {"scope": "timeline"}, "target": {"scope": "timeline"}},
                                  move=True)
        self.assertEqual(sorted(source.markers), [10, 20, 30])
        self.assertFalse(out["success"])

    def test_a_complete_move_moves_everything(self):
        source, target, out = self._move()
        self.assertEqual((source.markers, sorted(target.markers)), ({}, [10, 20, 30]))
        self.assertTrue(out["success"] and out["cleared_source"], out)
        self.assertEqual(out["copied"], 3)

    def test_clear_color_still_narrows_what_is_removed(self):
        source, target, out = self._move(clear_color="Red")
        self.assertEqual((sorted(source.markers), sorted(target.markers)), ([10, 30], [10, 20, 30]))
        self.assertTrue(out["success"], out)

    def test_a_copy_leaves_the_source(self):
        source, target = Markers("tl", THREE), Markers("item")
        with mock.patch.object(s, "_get_item", return_value=(source, target, None)):
            out = s._copy_annotations(source, {"target": {"scope": "timeline_item"}})
        self.assertEqual((sorted(source.markers), sorted(target.markers)), ([10, 20, 30], [10, 20, 30]))
        self.assertTrue(out["success"])


class EmptySelectorsSelectNothing(unittest.TestCase):
    EMPTY = ({}, {"custom_data": ""}, {"custom_data": None}, {"customData": ""}, {"custom_data": "  "})

    def _tool(self, tool, action, params):
        obj = Markers("obj", THREE)
        obj.GetCurrentTimeline = lambda: obj
        proj = mock.MagicMock()
        with mock.patch.object(s, "_check", return_value=(mock.Mock(), proj, None)), \
             mock.patch.object(s, "_get_tl", return_value=(proj, obj, None)), \
             mock.patch.object(s, "_get_item", return_value=(mock.Mock(), obj, None)), \
             mock.patch.object(s, "_get_mp", return_value=(None, proj, mock.MagicMock(), None)), \
             mock.patch.object(s, "_find_clip", return_value=obj), \
             mock.patch.object(s, "_confirm_token_required", return_value=False), \
             mock.patch.object(s, "get_resolve", return_value=None):
            out = getattr(s, tool)(action, {"clip_id": "c", **params})
        return obj, out

    TOOLS = ("timeline_markers", "timeline_item_markers", "media_pool_item_markers")

    def test_delete_by_custom_data_refuses(self):
        for tool in self.TOOLS:
            for params in self.EMPTY:
                with self.subTest(tool=tool, params=params):
                    obj, out = self._tool(tool, "delete_by_custom_data", params)
                    self.assertIn("error", out)
                    self.assertEqual((obj.deletes, len(obj.markers)), ([], 3))

    def test_delete_by_color_refuses(self):
        for tool in self.TOOLS:
            for params in ({}, {"color": ""}, {"color": None}):
                with self.subTest(tool=tool, params=params):
                    obj, out = self._tool(tool, "delete_by_color", params)
                    self.assertIn("error", out)
                    self.assertEqual(obj.deletes, [])

    def test_update_custom_data_without_a_value_refuses(self):
        for tool in self.TOOLS:
            with self.subTest(tool=tool):
                obj, out = self._tool(tool, "update_custom_data", {"frame": 20})
                self.assertIn("error", out)
                self.assertEqual(obj.markers[20]["customData"], "m2")
        obj = Markers("tl", THREE)
        self.assertIn("error", s._sync_marker_custom_data(obj, {"frame": 20}))
        self.assertEqual(obj.markers[20]["customData"], "m2")

    def test_the_named_marker_is_still_deleted_and_updated(self):
        for tool in self.TOOLS:
            with self.subTest(tool=tool):
                obj, out = self._tool(tool, "delete_by_custom_data", {"custom_data": "m2"})
                self.assertTrue(out["success"], out)
                self.assertEqual(sorted(obj.markers), [10, 30])
                obj, out = self._tool(tool, "delete_by_color", {"color": "Red"})
                self.assertEqual(sorted(obj.markers), [10, 30])
                obj, out = self._tool(tool, "update_custom_data", {"frame": 20, "custom_data": ""})
                self.assertTrue(out["success"], out)
                self.assertEqual(obj.markers[20]["customData"], "")

    def test_clear_annotations_needs_a_selector(self):
        for params in ({}, {"custom_data": ""}, {"color": ""}, {"all": False}):
            with self.subTest(params=params):
                obj = Markers("tl", THREE)
                out = s._clear_annotations_by_scope(obj, {"scope": "timeline", **params})
                self.assertIn("error", out)
                self.assertEqual(obj.deletes, [])

    def test_clear_annotations_clears_what_it_is_told_to(self):
        for params, left in (({"all": True}, []), ({"color": "All"}, []), ({"color": "Red"}, [10, 30]),
                             ({"custom_data": "m2"}, [10, 30]), ({"clear_flags": True}, [10, 20, 30])):
            with self.subTest(params=params):
                obj = Markers("tl", THREE)
                out = s._clear_annotations_by_scope(obj, {"scope": "timeline", **params})
                self.assertTrue(out["success"], out)
                self.assertEqual(sorted(obj.markers), left)
                self.assertEqual(obj.flags, [] if "clear_flags" in params else ["Red"])

    def test_separate_tools_refuse_an_empty_selector_too(self):
        obj = Markers("obj", THREE)
        calls = [
            (g_tl, "timeline_delete_marker_by_custom_data", {"custom_data": ""}),
            (g_tl, "timeline_delete_markers_by_color", {"color": ""}),
            (g_item, "ti_delete_marker_by_custom_data", {"custom_data": ""}),
            (g_item, "ti_delete_markers_by_color", {"color": ""}),
            (g_clip, "delete_clip_marker_by_custom_data", {"clip_id": "c", "custom_data": ""}),
            (g_clip, "delete_clip_markers_by_color", {"clip_id": "c", "color": ""}),
        ]
        with mock.patch.object(g_tl, "_get_timeline", return_value=(None, obj, None)), \
             mock.patch.object(g_item, "_get_timeline_item", return_value=(obj, None)), \
             mock.patch.object(g_clip, "_get_mp", return_value=(None, mock.MagicMock(), None)), \
             mock.patch.object(g_clip, "_find_clip_by_id", return_value=obj):
            for module, name, params in calls:
                with self.subTest(tool=name):
                    out = getattr(module, name).__wrapped__(**params)
                    self.assertIn("error", out)
                    self.assertEqual(obj.deletes, [])
            self.assertTrue(g_tl.timeline_delete_marker_by_custom_data.__wrapped__(custom_data="m2")["success"])
            self.assertTrue(g_tl.timeline_delete_markers_by_color.__wrapped__(color="All")["success"])
        self.assertEqual(obj.markers, {})


class ReplacingAnalysisMarkers(unittest.TestCase):
    """Publishing analysis again replaces the marker with the same custom data."""

    def _replace(self, frame, prepare=None):
        clip = Markers("clip", {10: _marker("old", custom="mcp:1"), 40: _marker("mine")})
        if prepare:
            prepare(clip)
        out = s._apply_media_analysis_clip_markers(
            clip, [{"frame": frame, "color": "Blue", "name": "new", "note": "", "duration": 1,
                    "custom_data": "mcp:1"}], {"replace_existing": True})
        return clip, out

    def test_the_old_marker_survives_a_refused_new_one(self):
        for frame, prepare in ((40, None), (25, lambda c: c.refuse_add.add(25))):
            with self.subTest(frame=frame):
                clip, out = self._replace(frame, prepare)
                self.assertEqual(clip.markers[10]["name"], "old")
                self.assertEqual(clip.markers[40]["name"], "mine")
                self.assertFalse(out["success"])

    def test_the_old_marker_is_put_back_when_the_same_frame_refuses(self):
        def prepare(clip):
            real = clip.AddMarker
            clip.AddMarker = lambda f, c, name, *rest: name != "new" and real(f, c, name, *rest)
        clip, out = self._replace(10, prepare)
        self.assertEqual(clip.markers[10]["name"], "old")
        self.assertFalse(out["success"])

    def test_duplicate_custom_data_never_selects_an_arbitrary_marker(self):
        def duplicate(clip):
            clip.markers[20] = _marker("other", custom="mcp:1")
            clip.AddMarker = mock.Mock(wraps=clip.AddMarker)

        for frame in (10, 20, 25):
            with self.subTest(frame=frame):
                clip, out = self._replace(frame, duplicate)
                self.assertEqual(clip.deletes, [])
                clip.AddMarker.assert_not_called()
                self.assertEqual({f: m["name"] for f, m in clip.markers.items()},
                                 {10: "old", 20: "other", 40: "mine"})
                self.assertFalse(out["success"], out)

    def test_a_replacement_replaces(self):
        for frame in (10, 25):
            with self.subTest(frame=frame):
                clip, out = self._replace(frame)
                self.assertTrue(out["success"], out)
                self.assertEqual({f: m["name"] for f, m in clip.markers.items()}, {frame: "new", 40: "mine"})


class SelectorGuard(unittest.TestCase):
    """A new caller that can pass an empty custom data to a delete fails here."""

    def test_custom_data_deletes_check_the_selector_first(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        offenders = []
        for path in ("server.py", "granular/timeline.py", "granular/timeline_item.py",
                     "granular/media_pool_item.py"):
            with open(os.path.join(root, path), encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                names = {(c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", None))
                         for c in ast.walk(node) if isinstance(c, ast.Call)}
                # The server's deletes go through _write(obj, "DeleteMarkerByCustomData", ...).
                deletes = names | {c.value for c in ast.walk(node) if isinstance(c, ast.Constant)
                                   and isinstance(c.value, str)}
                if deletes & {"DeleteMarkerByCustomData", "DeleteMarkersByColor"} and not (
                        names & {"empty_selector_error", "_marker_custom_data"}):
                    offenders.append(f"{path}:{node.name}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
