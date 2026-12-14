"""capture_media_template must SAVE the current project before it switches away.

Measured 2026-09-01 (E108, Studio 19.1.3.7): ProjectManager.CreateProject
replaces the current project, and a current project that was never saved is
simply gone afterwards — the capture's restore could not LoadProject the name
and Resolve fell back to a transient "Untitled Project". A freshly created
scratch project with two imported timelines vanished this way.
"""
import os
import unittest

import src.server as server
from tests.fake_resolve import FakeResolve


def _unsaved():
    """CreateProject answers None, which stops the capture right after the switch attempt."""
    resolve = FakeResolve("_mcp_unsaved")
    resolve.answer("ProjectManager.CreateProject", None)
    return resolve


def _writes(resolve):
    return [(name, args) for name, args in resolve.log if name.endswith((".SaveProject", ".CreateProject"))]


class CaptureSavesFirst(unittest.TestCase):
    def test_saves_the_current_project_before_creating_the_scratch(self):
        resolve = _unsaved()
        res = server._capture_media_template(None, resolve.manager, {"media_path": os.path.abspath(__file__)})
        save, create = _writes(resolve)
        self.assertEqual(save[0], "ProjectManager.SaveProject")
        self.assertEqual(create[0], "ProjectManager.CreateProject")
        self.assertTrue(create[1][0].startswith("_mcp_media_tpl_"))
        # The fake scratch creation fails by design — the capture reports that, not a lost project.
        self.assertIn("scratch project", str(res.get("error", res)))

    def test_refuses_when_the_current_project_cannot_be_saved(self):
        resolve = _unsaved()
        resolve.answer("ProjectManager.SaveProject", False)
        res = server._capture_media_template(None, resolve.manager, {"media_path": os.path.abspath(__file__)})
        self.assertEqual(_writes(resolve), [("ProjectManager.SaveProject", ())],
                         "must not create the scratch when the save failed")
        msg = str(res.get("error", res))
        self.assertIn("_mcp_unsaved", msg)
        self.assertIn("save", msg.lower())


if __name__ == "__main__":
    unittest.main()
