"""A marker looked up by custom data has to be named: "" matches every marker that has none."""

import unittest
from unittest import mock

from src import server

TOOLS = ("timeline_markers", "timeline_item_markers", "media_pool_item_markers")


class Marked:
    def __init__(self):
        self.calls = []
        self.markers = {0: {"color": "Blue", "customData": ""}, 5: {"color": "Red", "customData": "mine"}}

    def GetMarkers(self):
        return {frame: dict(marker) for frame, marker in self.markers.items()}

    def GetMarkerByCustomData(self, custom):
        self.calls.append(("get", custom))
        return next((marker for marker in self.markers.values() if marker["customData"] == custom), {})

    def GetMarkerCustomData(self, frame):
        return self.markers[frame]["customData"]

    def UpdateMarkerCustomData(self, frame, custom):
        self.calls.append(("update", frame, custom))
        self.markers[frame]["customData"] = custom
        return True

    def DeleteMarkerByCustomData(self, custom):
        self.calls.append(("delete", custom))
        frame = next((f for f, marker in self.markers.items() if marker["customData"] == custom), None)
        return self.markers.pop(frame, None) is not None

    def DeleteMarkerAtFrame(self, frame):
        self.calls.append(("delete_at", frame))
        return self.markers.pop(frame, None) is not None

    def DeleteMarkersByColor(self, color):
        self.calls.append(("colour", color))
        self.markers.clear()
        return True


class CustomDataHasToBeSaid(unittest.TestCase):
    def call(self, tool, action, params):
        marked = Marked()
        function = getattr(server, tool)
        while hasattr(function, "__wrapped__"):
            function = function.__wrapped__
        with mock.patch.object(server, "_get_item", return_value=(None, marked, None)), \
                mock.patch.object(server, "_get_tl", return_value=(None, marked, None)), \
                mock.patch.object(server, "_get_mp", return_value=(None, None, mock.Mock(), None)), \
                mock.patch.object(server, "_find_clip", return_value=marked), \
                mock.patch.object(server, "_marker_frame_from_params", return_value=(5, None)):
            return function(action, {"clip_id": "c", **params}), marked

    def test_a_missing_or_empty_one_deletes_and_finds_nothing(self):
        for tool in TOOLS:
            for action in ("delete_by_custom_data", "get_by_custom_data"):
                for params in ({}, {"custom_data": ""}, {"customData": None}):
                    with self.subTest(tool=tool, action=action, params=params):
                        answer, marked = self.call(tool, action, params)
                        self.assertIn("custom_data", str(answer.get("error")))
                        self.assertEqual(marked.calls, [])

    def test_a_named_one_is_deleted(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                answer, marked = self.call(tool, "delete_by_custom_data", {"custom_data": "mine"})
                self.assertTrue(answer["success"], answer)
                self.assertEqual(list(marked.markers), [0])

    def test_an_update_clears_only_when_told_to(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                answer, marked = self.call(tool, "update_custom_data", {"frame": 5})
                self.assertIn("error", answer)
                self.assertEqual(marked.calls, [])
                answer, marked = self.call(tool, "update_custom_data", {"frame": 5, "custom_data": ""})
                self.assertTrue(answer["success"], answer)
                self.assertEqual(marked.markers[5]["customData"], "")

    def test_clearing_by_an_empty_one_does_not_clear_everything(self):
        for params in ({"custom_data": ""}, {"customData": None}):
            marked = Marked()
            with mock.patch.object(server, "_annotation_target", return_value=(marked, None)):
                answer = server._clear_annotations_by_scope(None, params)
            self.assertIn("error", answer)
            self.assertEqual(len(marked.markers), 2)

    def test_a_replacement_that_cannot_be_added_puts_the_old_marker_back(self):
        class Picky(Marked):
            def AddMarker(self, frame, color, name, note, duration, custom=""):
                if frame in self.markers or name == "refused":
                    return False
                self.markers[frame] = {"color": color, "name": name, "note": note, "duration": duration,
                                       "customData": custom}
                return True

        new = {"frame": 9, "color": "Green", "name": "new", "note": "", "duration": 1, "custom_data": "mine"}
        for change, landed in (({}, True), ({"name": "refused"}, False), ({"frame": 0}, False)):
            with self.subTest(change=change):
                marked = Picky()
                marked.markers[5].update(name="old", note="keep", duration=3)
                answer = server._apply_media_analysis_clip_markers(
                    marked, [{**new, **change}], {"replace_existing": True})
                self.assertIs(answer["success"], landed, answer)
                if landed:
                    self.assertEqual(sorted(marked.markers), [0, 9])
                else:
                    self.assertTrue(answer["failed"][0]["result"]["old_marker_restored"])
                    self.assertEqual(marked.markers[5]["note"], "keep")
                    self.assertEqual(marked.markers[5]["duration"], 3)


if __name__ == "__main__":
    unittest.main()
