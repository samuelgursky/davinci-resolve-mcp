"""Regression contracts for three granular-server bugs.

No Resolve connection: the real handlers run against narrow stubs.

1. set_timeline_item_audio forwarded ``pan`` to TimelineItem.SetProperty("Pan"),
   which is the video transform pan -- the write succeeded and shifted the
   picture while reporting a successful audio pan.
2. save_project referenced an undefined module-level ``project_manager``, so
   every save path raised NameError and the tool never saved.
3. SetProperty rejects numeric strings ("1.5") without writing; clients that
   send untyped arguments as strings got a silent ``success: False``.
"""
import unittest
from unittest.mock import patch

from src.granular import project as project_tools
from src.granular import timeline_item as item_tools
from src.utils.property_values import coerce_property_value
from tests.test_granular_item_types import Item, Project


class AudioPanTests(unittest.TestCase):
    def invoke(self, item, **kwargs):
        with patch.object(item_tools, "get_current_project", return_value=(None, Project(item))):
            return item_tools.set_timeline_item_audio("item", **kwargs)

    def test_pan_is_refused_without_writing(self):
        item = Item("video")
        item.GetMediaType = lambda: "audio"
        result = self.invoke(item, pan=0.5)
        self.assertTrue(result.startswith("Error"))
        self.assertIn("video transform pan", result)
        self.assertEqual(item.writes, [])

    def test_pan_with_volume_writes_nothing(self):
        item = Item("video")
        item.GetMediaType = lambda: "audio"
        self.invoke(item, volume=0.8, pan=-0.3)
        self.assertEqual(item.writes, [])


class PM:
    def __init__(self, result=True):
        self.result = result
        self.calls = 0

    def SaveProject(self):
        self.calls += 1
        return self.result

    def GetCurrentProject(self):
        return Proj()


class Proj:
    def GetName(self):
        return "Demo"


class SaveProjectTests(unittest.TestCase):
    def run_save(self, pm):
        with patch.object(project_tools, "get_current_project", return_value=(pm, Proj())):
            return project_tools.save_project()

    def test_saves_through_project_manager(self):
        pm = PM(True)
        result = self.run_save(pm)
        self.assertEqual(pm.calls, 1)
        self.assertIn("Successfully saved project 'Demo'", result)

    def test_reports_a_declined_save(self):
        result = self.run_save(PM(False))
        self.assertTrue(result.startswith("Error"))
        self.assertNotIn("project_manager", result)


class CoercePropertyValueTests(unittest.TestCase):
    def test_numeric_strings(self):
        self.assertEqual(coerce_property_value("2"), 2)
        self.assertIsInstance(coerce_property_value("2"), int)
        self.assertEqual(coerce_property_value(" 1.5 "), 1.5)
        self.assertEqual(coerce_property_value("-0.25"), -0.25)

    def test_other_values_unchanged(self):
        for value in ("Linear", "", "nan", "inf", 1.5, 3, True, None):
            with self.subTest(value=value):
                self.assertIs(coerce_property_value(value), value)

    def test_granular_set_property_writes_a_number(self):
        item = Item("video")
        with patch.object(item_tools, "_get_timeline_item", return_value=(item, None)):
            result = item_tools.ti_set_property("ZoomX", "1.5")
        self.assertTrue(result["success"])
        self.assertEqual(item.writes, [("ZoomX", 1.5)])


if __name__ == "__main__":
    unittest.main()
