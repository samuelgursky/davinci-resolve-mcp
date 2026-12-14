"""Off-by-one: granular/timeline and utils/project_properties report
duration as ``GetEndFrame() - GetStartFrame() + 1``, one frame more than the
real value.  server.py and scripts/render_stress.py both use the correct
``GetEndFrame() - GetStartFrame()`` form, and the Resolve mock in
test_variant_audio_accounting derives GetEndFrame from an item whose
``GetEnd() - GetStart() == GetDuration()`` — no +1.

A timeline spanning frames 86400..87000 has 600 frames; the buggy path
reports 601.
"""

import unittest

import src.granular.timeline as gtimeline
import src.granular.common  as gcommon
import src.utils.project_properties as pp
from tests.fake_resolve import FakeResolve


def _project():
    """One timeline spanning frames 86400..87000."""
    project = FakeResolve().project
    project.current.add_item("shot", 86400, 600)
    return project


# ── Tests ────────────────────────────────────────────────────────────────────


class GranularTimelineDurationTest(unittest.TestCase):
    """get_current_timeline must report duration == EndFrame - StartFrame."""

    def setUp(self):
        self._proj = _project()
        self._tl = self._proj.current
        self._orig = gcommon.get_current_project
        gcommon.get_current_project = lambda: (object(), self._proj)
        # The granular module imports get_current_project via star-import,
        # so patch it there too.
        gtimeline.get_current_project = gcommon.get_current_project

    def tearDown(self):
        gcommon.get_current_project = self._orig
        gtimeline.get_current_project = self._orig

    def test_duration_equals_end_minus_start(self):
        out = gtimeline.get_current_timeline()
        expected = self._tl.GetEndFrame() - self._tl.GetStartFrame()  # 600
        self.assertEqual(out["duration"], expected,
                         f"duration should be {expected}, got {out['duration']}")


class ProjectPropertiesDurationTest(unittest.TestCase):
    """get_project_info must report duration == EndFrame - StartFrame."""

    def setUp(self):
        self._proj = _project()
        self._tl = self._proj.current

    def test_duration_equals_end_minus_start(self):
        info = pp.get_project_info(self._proj)
        expected = self._tl.GetEndFrame() - self._tl.GetStartFrame()  # 600
        tl_entry = info["timelines"][0]
        self.assertEqual(tl_entry["duration"], expected,
                         f"duration should be {expected}, got {tl_entry['duration']}")


if __name__ == "__main__":
    unittest.main()
