"""export_timeline_checked refuses unresolved export constants loudly (E105).

Measured: a made-up EXPORT_CMX_3600 reached Timeline.Export as a string and
came back as a bare success:false with no reason; the real constant is
EXPORT_EDL. Offline, on a fake that has the export constants and not that one.
"""

import os
import tempfile
import unittest

import src.server as compound
from tests.fake_resolve import FakeResolve


class ExportTypeRefusalTest(unittest.TestCase):
    def setUp(self):
        self._orig = compound.get_resolve
        self.resolve = FakeResolve()
        # Fetching a timeline is what makes Resolve register its export constants.
        self.timeline = self.resolve.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        compound.get_resolve = lambda: self.resolve

    def tearDown(self):
        compound.get_resolve = self._orig

    def test_unknown_constant_refuses_with_vocabulary(self):
        out = compound._export_timeline_checked(self.timeline, {
            # The system temp dir: the export makedirs the folder first, and a
            # literal /tmp would create a drive-root tmp folder on Windows.
            "path": os.path.join(tempfile.gettempdir(), "x.edl"),
            "require_temp_path": False, "export_type": "EXPORT_CMX_3600",
        })
        self.assertIn("error", out)
        msg = out["error"]["message"] if isinstance(out["error"], dict) else str(out["error"])
        self.assertIn("EXPORT_CMX_3600", msg)
        self.assertIn("EXPORT_EDL", msg)
        self.assertEqual(self.resolve.calls["Timeline.Export"], 0)


if __name__ == "__main__":
    unittest.main()
