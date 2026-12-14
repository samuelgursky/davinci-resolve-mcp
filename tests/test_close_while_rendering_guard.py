"""Closing or deleting a project mid-render wedges Resolve (api_truth,
measured live on Studio 19.1.3.7): the orphaned render's flag sticks True,
new jobs sit at 0%, and Quit is refused. These guards make that unreachable
through this server's own tools."""
import unittest
from unittest import mock

from src import server
from src.utils.project_cleanup import delete_project_safely, stop_render_before_close
from tests.fake_resolve import FakeResolve


def _resolve(*, rendering, stuck=False):
    """`stuck` is the wedge: the flag stays up whatever StopRendering does."""
    resolve = FakeResolve("SCRATCH")
    project = resolve.project
    if rendering:
        project.SetRenderSettings({"TargetDir": "out"})
        assert project.StartRendering(project.AddRenderJob())
    if stuck:
        resolve.answer("Project.IsRenderingInProgress", True)
    return resolve


class StopRenderBeforeCloseTest(unittest.TestCase):
    def test_idle_project_is_immediately_safe(self):
        state = stop_render_before_close(_resolve(rendering=False).project)
        self.assertTrue(state["safe"])
        self.assertFalse(state["was_rendering"])

    def test_render_that_stops_is_safe_and_stopped(self):
        resolve = _resolve(rendering=True)
        state = stop_render_before_close(resolve.project, wait_seconds=2)
        self.assertTrue(state["safe"])
        self.assertTrue(state["was_rendering"])
        self.assertEqual(resolve.calls["Project.StopRendering"], 1)

    def test_stuck_flag_is_refused_with_the_wedge_named(self):
        state = stop_render_before_close(_resolve(rendering=True, stuck=True).project, wait_seconds=1)
        self.assertFalse(state["safe"])
        self.assertIn("wedge", state["detail"])
        self.assertIn("restarting Resolve", state["detail"])


class DeleteProjectSafelyRenderGuardTest(unittest.TestCase):
    def test_deleting_the_current_project_stops_its_render_first(self):
        resolve = _resolve(rendering=True)
        result = delete_project_safely(resolve.manager, "SCRATCH", close_current=True)
        self.assertTrue(result["success"])
        self.assertEqual(resolve.calls["Project.StopRendering"], 1)
        self.assertEqual(resolve.calls["ProjectManager.CloseProject"], 1)
        self.assertFalse(resolve.render_wedged)

    def test_stuck_flag_refuses_the_delete_before_any_close(self):
        resolve = _resolve(rendering=True, stuck=True)
        result = delete_project_safely(resolve.manager, "SCRATCH", close_current=True)
        self.assertFalse(result["success"])
        self.assertIn("wedge", result["detail"])
        self.assertEqual(resolve.calls["ProjectManager.CloseProject"], 0)
        self.assertEqual(resolve.calls["ProjectManager.DeleteProject"], 0)


class CloseActionRenderGuardTest(unittest.TestCase):
    def _close(self, resolve, params=None):
        with mock.patch.object(server, "_pm_check", create=True), \
             mock.patch.object(server, "get_resolve", return_value=resolve):
            return server.project_manager("close", params or {}), resolve.calls["ProjectManager.CloseProject"]

    def test_close_mid_render_is_refused_with_remediation(self):
        result, closes = self._close(_resolve(rendering=True, stuck=True))
        self.assertIn("error", result)
        self.assertIn("stop_render", str(result))
        self.assertEqual(closes, 0)

    def test_stop_render_true_stops_and_closes(self):
        result, closes = self._close(_resolve(rendering=True), {"stop_render": True})
        self.assertTrue(result.get("success"), result)
        self.assertEqual(closes, 1)

    def test_idle_close_is_unchanged(self):
        result, closes = self._close(_resolve(rendering=False))
        self.assertTrue(result.get("success"), result)
        self.assertEqual(closes, 1)


if __name__ == "__main__":
    unittest.main()
