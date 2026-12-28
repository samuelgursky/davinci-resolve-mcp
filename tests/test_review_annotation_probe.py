import unittest
from unittest.mock import patch

from src.server import (
    _annotation_capabilities,
    _copy_annotations,
    _export_review_report,
    _normalize_marker_payload_action,
    _probe_annotations,
    _sync_marker_custom_data,
    timeline_markers,
)


class AnnotationTargetStub:
    def __init__(self, name="Target"):
        self.name = name
        self.markers = {
            12: {
                "color": "Blue",
                "name": "Review",
                "note": "Check this",
                "duration": 2,
                "customData": "review-12",
            }
        }
        self.flags = ["Blue"]
        self.clip_color = "Blue"
        self.updated_custom_data = {}

    def GetMarkers(self):
        return dict(self.markers)

    def AddMarker(self, frame, color, name, note, duration, custom_data=""):
        self.markers[frame] = {
            "color": color,
            "name": name,
            "note": note,
            "duration": duration,
            "customData": custom_data,
        }
        return True

    def UpdateMarkerCustomData(self, frame, custom_data):
        self.updated_custom_data[frame] = custom_data
        if frame in self.markers:
            self.markers[frame]["customData"] = custom_data
        return True

    def DeleteMarkersByColor(self, color):
        self.markers.clear()
        return True

    def GetFlagList(self):
        return list(self.flags)

    def AddFlag(self, color):
        self.flags.append(color)
        return True

    def ClearFlags(self, color):
        self.flags.clear()
        return True

    def GetClipColor(self):
        return self.clip_color

    def SetClipColor(self, color):
        self.clip_color = color
        return True

    def ClearClipColor(self):
        self.clip_color = None
        return True

    def GetUniqueId(self):
        return f"id-{self.name}"

    def GetName(self):
        return self.name


class TimelineStub(AnnotationTargetStub):
    def __init__(self):
        super().__init__("Timeline")
        self.current_item = None

    def GetSetting(self, name):
        if name == "timelineFrameRate":
            return "24"
        return ""

    def GetCurrentTimecode(self):
        return "01:00:00:12"

    def GetCurrentVideoItem(self):
        return self.current_item


class ReviewAnnotationProbeTest(unittest.TestCase):
    def test_annotation_capabilities_lists_scopes_and_aliases(self):
        capabilities = _annotation_capabilities()

        self.assertTrue(capabilities["scopes"]["timeline"]["markers"])
        self.assertTrue(capabilities["scopes"]["timeline_item"]["flags"])
        self.assertIn("frameId", capabilities["frame_aliases"])

    def test_normalize_marker_payload_accepts_aliases(self):
        result = _normalize_marker_payload_action(
            TimelineStub(),
            {"frameId": "24", "color": "green", "label": "QC", "comment": "Looks good", "customData": "qc-24"},
        )

        self.assertEqual(result["marker"]["frame"], 24)
        self.assertEqual(result["marker"]["color"], "Green")
        self.assertEqual(result["marker"]["name"], "QC")
        self.assertEqual(result["marker"]["custom_data"], "qc-24")

    def test_sync_marker_custom_data_updates_timeline_marker(self):
        timeline = TimelineStub()
        result = _sync_marker_custom_data(timeline, {"scope": "timeline", "frame": 12, "custom_data": "updated"})

        self.assertTrue(result["success"])
        self.assertEqual(timeline.updated_custom_data[12], "updated")

    def test_copy_annotations_from_timeline_to_timeline_item(self):
        timeline = TimelineStub()
        target = AnnotationTargetStub("Item")

        with patch("src.server._get_item", return_value=(timeline, target, None)):
            result = _copy_annotations(
                timeline,
                {"source": {"scope": "timeline"}, "target": {"scope": "timeline_item"}},
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["copied"], 1)
        self.assertEqual(target.markers[12]["customData"], "review-12")
        self.assertIn("Blue", target.flags)

    def _copy_from_item_without_markers(self, action="copy_annotations", **params):
        """The current item, flagged and colored but without markers, onto its media pool clip."""
        timeline, item, media = TimelineStub(), AnnotationTargetStub("Item"), AnnotationTargetStub("Media")
        item.markers, item.flags, item.clip_color = {}, ["Red", "Green"], "Orange"
        media.markers, media.flags, media.clip_color = {}, [], ""
        item.GetMediaPoolItem = lambda: media
        timeline.current_item = item
        with patch("src.server._get_tl", return_value=(None, timeline, None)), \
             patch("src.server._get_mp", return_value=(None, None, None, None)), \
             patch("src.server.get_resolve", return_value=None):
            result = timeline_markers(action, {
                "source": {"scope": "timeline_item", "current": True},
                "target": {"scope": "media_pool_item"},
                **params,
            })
        return result, item, media

    def test_flags_and_clip_color_are_copied_from_a_source_without_markers(self):
        for action in ("copy_annotations", "move_annotations"):
            with self.subTest(action=action):
                result, item, media = self._copy_from_item_without_markers(action)
                self.assertEqual((media.flags, media.clip_color), (["Red", "Green"], "Orange"))
                self.assertEqual((item.flags, item.clip_color), (["Red", "Green"], "Orange"))
                self.assertTrue(result["success"], result)
                self.assertEqual(result["copied"], 0)
                self.assertIn("only flags and clip color", result["warnings"][0])

    def test_a_source_without_markers_still_honours_the_include_switches(self):
        result, _, media = self._copy_from_item_without_markers(include_flags=False, include_clip_color=False)
        self.assertEqual((media.flags, media.clip_color), ([], ""))
        self.assertTrue(result["success"], result)

    def test_flag_or_color_refusal_is_not_a_successful_copy_or_move(self):
        for action in ("copy_annotations", "move_annotations"):
            for method in ("AddFlag", "SetClipColor"):
                with self.subTest(action=action, method=method), patch.object(
                    AnnotationTargetStub, method, return_value=False
                ):
                    result, item, media = self._copy_from_item_without_markers(action)
                    self.assertFalse(result["success"], result)
                    self.assertTrue(result["partial"])
                    self.assertFalse(result["error"]["retryable"])
                    self.assertEqual(result["copied"], 0)
                    self.assertEqual((item.flags, item.clip_color), (["Red", "Green"], "Orange"))
                    # A failed write must not skip the remaining annotations.
                    self.assertEqual(media.flags, [] if method == "AddFlag" else item.flags)
                    self.assertEqual(media.clip_color, "" if method == "SetClipColor" else "Orange")

    def test_no_marker_and_no_successful_writes_reports_each_failure(self):
        with patch.object(AnnotationTargetStub, "AddFlag", return_value=False), \
             patch.object(AnnotationTargetStub, "SetClipColor", return_value=False):
            result, _, media = self._copy_from_item_without_markers()
        self.assertFalse(result["success"], result)
        self.assertEqual((media.flags, media.clip_color), ([], ""))
        self.assertFalse(result.get("partial"))
        self.assertEqual(result["error"]["code"], "ANNOTATION_WRITE_FAILED")
        failures = [w for w in result["warnings"] if isinstance(w, dict)]
        self.assertEqual([w.get("flag") or w.get("clip_color") for w in failures], ["Red", "Green", "Orange"])

    def test_clip_color_not_applied_keeps_the_successful_marker_count(self):
        source, target = TimelineStub(), AnnotationTargetStub("Item")
        source.clip_color, target.clip_color = "Orange", "Blue"
        target.markers = {}
        with patch("src.server._get_item", return_value=(source, target, None)), \
             patch.object(target, "SetClipColor", return_value=True):
            result = _copy_annotations(source, {})
        self.assertFalse(result["success"], result)
        self.assertEqual(result["copied"], 1)
        self.assertEqual(target.markers[12]["customData"], "review-12")
        self.assertEqual(target.clip_color, "Blue")
        self.assertEqual(result["error"]["code"], "WRITE_NOT_APPLIED")
        self.assertEqual(result["warnings"][0]["clip_color"], "Orange")
        self.assertEqual(result["warnings"][0]["observed"], "Blue")
        self.assertTrue(result["partial"])

    def test_an_accepted_flag_write_missing_on_readback_is_not_applied(self):
        with patch.object(AnnotationTargetStub, "AddFlag", return_value=True):
            result, _, media = self._copy_from_item_without_markers()
        self.assertFalse(result["success"], result)
        self.assertEqual(result["error"]["code"], "WRITE_NOT_APPLIED")
        self.assertEqual([f["flag"] for f in result["not_applied"]], ["Red", "Green"])
        self.assertEqual((media.flags, media.clip_color), ([], "Orange"))

    def test_already_present_values_do_not_hide_a_missing_flag(self):
        source, target = TimelineStub(), AnnotationTargetStub("Item")
        source.flags = ["Blue", "Green"]
        target.markers = {}
        with patch("src.server._get_item", return_value=(source, target, None)), \
             patch.object(target, "AddFlag", return_value=False), \
             patch.object(target, "SetClipColor", return_value=False):
            result = _copy_annotations(source, {})
        self.assertFalse(result["success"], result)
        self.assertTrue(result["partial"])
        self.assertEqual([w["flag"] for w in result["warnings"]], ["Green"])

    def test_probe_annotations_includes_current_item_and_media_pool_item(self):
        timeline = TimelineStub()
        item = AnnotationTargetStub("Item")
        media = AnnotationTargetStub("Media")
        item.GetMediaPoolItem = lambda: media
        timeline.current_item = item

        result = _probe_annotations(timeline, {})

        self.assertEqual(result["count"], 3)
        self.assertEqual([scope["scope"] for scope in result["scopes"]], ["timeline", "timeline_item", "media_pool_item"])

    def test_export_review_report_is_read_only_shape(self):
        report = _export_review_report(TimelineStub(), {"title": "Daily Review"})

        self.assertEqual(report["title"], "Daily Review")
        self.assertIn("generated_at", report)
        self.assertIn("capabilities", report)
        self.assertEqual(report["annotations"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
