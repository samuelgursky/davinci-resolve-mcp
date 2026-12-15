"""A still grab puts the user back on their page.

Measured on Studio 19.1.3.7 by the live safety round: Timeline.GrabStill moves
Resolve to the Color page from Edit, Cut, Fairlight and Deliver. The tools that
grab stills read the page first and open it again afterwards.
"""
import unittest
from unittest import mock

import src.server as s
from src.granular import timeline as granular_timeline
from tests.test_page_restore import _Resolve


class _Timeline:
    def __init__(self, resolve, gives=True):
        self.resolve, self.gives = resolve, gives

    def GrabStill(self):
        self.resolve.page = "color"
        return object() if self.gives else None

    def GrabAllStills(self, source):
        self.resolve.page = "color"
        return [object(), object()] if self.gives else None


class GrabStillPageTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("src.utils.page_lock.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_compound(self, action, page="edit", gives=True):
        resolve = _Resolve(page=page)
        tl = _Timeline(resolve, gives)
        with mock.patch.object(s, "get_resolve", return_value=resolve), \
                mock.patch.object(s, "_get_tl", return_value=(object(), tl, None)):
            out = s.timeline_ai(action, {})
        return out, resolve

    def run_granular(self, call, page="edit", gives=True):
        resolve = _Resolve(page=page)
        tl = _Timeline(resolve, gives)
        with mock.patch.object(granular_timeline, "get_resolve", return_value=resolve), \
                mock.patch.object(granular_timeline, "_get_timeline", return_value=(object(), tl, None)):
            out = call()
        return out, resolve

    def test_the_compound_still_grab_goes_back_to_the_page(self):
        for page in ("edit", "cut", "fairlight", "deliver"):
            with self.subTest(page=page):
                out, resolve = self.run_compound("grab_still", page)
                self.assertTrue(out.get("success"), out)
                self.assertEqual(resolve.page, page)

    def test_the_compound_grab_of_every_still_goes_back_to_the_page(self):
        out, resolve = self.run_compound("grab_all_stills", "fairlight")
        self.assertEqual(out["count"], 2)
        self.assertEqual(resolve.page, "fairlight")

    def test_a_still_that_did_not_come_still_goes_back(self):
        out, resolve = self.run_compound("grab_still", "edit", gives=False)
        self.assertIn("error", out)
        self.assertEqual(resolve.page, "edit")

    def test_on_the_color_page_nothing_is_switched(self):
        out, resolve = self.run_compound("grab_still", "color")
        self.assertEqual(resolve.page, "color")
        self.assertEqual(resolve.opened, [])

    def test_the_full_servers_still_grabs_go_back_to_the_page(self):
        for name, call in (("grab one", granular_timeline.timeline_grab_still),
                           ("grab all", lambda: granular_timeline.timeline_grab_all_stills(1))):
            with self.subTest(name):
                out, resolve = self.run_granular(call, "cut")
                self.assertTrue(out.get("success"), out)
                self.assertEqual(resolve.page, "cut")


if __name__ == "__main__":
    unittest.main()
