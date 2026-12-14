"""The granular project setters and readers, against a project that knows only real settings.

They sent names Resolve does not have (`superScaleEnabled`, `timelineColorSpace`), numbers
where a word is the value (`colorScienceMode`), and read an error back as "enabled".
"""

from __future__ import annotations

import unittest

from src.utils import project_properties as pp


class FakeProject:
    """Takes the settings it has, as strings (superScale as its documented number)."""

    def __init__(self, broken=False, refuses=(), **settings):
        self.broken = broken
        self.refuses = refuses
        self.settings = {
            "timelineFrameRate": "24", "timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080",
            "timelineInterlaceProcessing": "0", "colorScienceMode": "davinciYRGB",
            "colorSpaceTimeline": "Rec.709 (Scene)", "superScale": 1, **settings}

    def GetSetting(self, name=""):
        if self.broken:
            raise RuntimeError("gone")
        return self.settings.get(name, "") if name else dict(self.settings)

    def SetSetting(self, name, value):
        wanted = int if name == "superScale" else str
        if name not in self.settings or name in self.refuses or type(value) is not wanted:
            return False
        self.settings[name] = value
        return True


class SettersTests(unittest.TestCase):
    def test_values_are_sent_as_strings(self) -> None:
        project = FakeProject()
        for name, value, stored in (("timelineResolutionWidth", 3840, "3840"), ("timelineFrameRate", 25.0, "25"),
                                    ("timelineFrameRate", 23.976, "23.976"), ("timelineInterlaceProcessing", True, "1"),
                                    ("timelineFrameRate", "29.97 DF", "29.97 DF")):
            with self.subTest(name=name, value=value):
                self.assertEqual(pp.set_project_property(project, name, value), {"success": True, "verified": True})
                self.assertEqual(project.settings[name], stored)

    def test_the_format_says_what_was_left_undone(self) -> None:
        self.assertEqual(pp.set_timeline_format(FakeProject(), 3840, 2160, 25.0)["failed"], [])
        out = pp.set_timeline_format(FakeProject(refuses=("timelineFrameRate",)), 3840, 2160, 25.0)
        self.assertEqual(out["failed"], ["timelineFrameRate"])
        self.assertIn("timelineResolutionWidth", out["set"])

    def test_superscale_uses_the_documented_setting(self) -> None:
        project = FakeProject()
        for enabled, quality, stored in ((True, 0, 0), (True, 2, 2), (True, 4, 4), (False, 0, 1)):
            with self.subTest(enabled=enabled, quality=quality):
                self.assertTrue(pp.set_superscale_settings(project, enabled, quality)["verified"])
                self.assertEqual(project.settings["superScale"], stored)
                self.assertIs(pp.get_superscale_settings(project)["enabled"], enabled)
        for quality in (1, 5, -1):
            self.assertFalse(pp.set_superscale_settings(project, True, quality)["success"])

    def test_colour_science_is_set_by_its_name(self) -> None:
        project = FakeProject()
        for mode, stored, name in (("ACEScct", "acescct", "ACEScct"), (1, "davinciYRGBColorManagedv2", "DaVinci YRGB Color Managed"),
                                   ("0", "davinciYRGB", "DaVinci YRGB")):
            with self.subTest(mode=mode):
                self.assertTrue(pp.set_color_science_mode(project, mode)["verified"])
                self.assertEqual(project.settings["colorScienceMode"], stored)
                self.assertEqual(pp.get_color_settings(project)["colorScienceName"], name)
        self.assertFalse(pp.set_color_science_mode(project, "nonsense")["success"])

    def test_the_timeline_colour_space_reaches_its_setting(self) -> None:
        project = FakeProject()
        self.assertTrue(pp.set_color_space(project, "Rec.2020")["verified"])
        self.assertEqual(project.settings["colorSpaceTimeline"], "Rec.2020")
        self.assertEqual(pp.get_color_settings(project)["colorSpaceTimeline"], "Rec.2020")


class ReadersTests(unittest.TestCase):
    def test_an_error_is_not_enabled(self) -> None:
        self.assertIsNone(pp.get_superscale_settings(FakeProject(broken=True))["enabled"])
        self.assertIsNone(pp.get_superscale_settings(FakeProject(superScale=""))["enabled"])

    def test_drop_frame_is_not_guessed_from_the_rate(self) -> None:
        for rate, drop in (("29.97", None), ("29.97 DF", True), ("59.94", None), ("59.94 DF", True), ("24", False)):
            with self.subTest(rate=rate):
                self.assertIs(pp.get_timeline_format_settings(FakeProject(timelineFrameRate=rate))["isDropFrame"], drop)


if __name__ == "__main__":
    unittest.main()
