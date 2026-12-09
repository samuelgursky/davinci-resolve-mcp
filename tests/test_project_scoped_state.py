"""Process-local state is keyed by project, not shared across projects.

The current analysis run was one value per process: a run opened in project A
absorbed the edits made after switching to project B, stamping B's rows with a
run id that exists only in A's database. Confirm tokens were bound to an action,
its params and (for timeline actions) the timeline, but not the project, so a
token issued in A could be spent in B whenever the params matched.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from src import server
from src.utils import analysis_runs, timeline_brain_db


class RunsArePerProjectTest(unittest.TestCase):
    def setUp(self) -> None:
        analysis_runs._reset_for_test()
        self.tmp = tempfile.mkdtemp(prefix="project_scoped_")
        self.a = os.path.join(self.tmp, "A")
        self.b = os.path.join(self.tmp, "B")
        os.makedirs(self.a)
        os.makedirs(self.b)

    def tearDown(self) -> None:
        analysis_runs._reset_for_test()
        timeline_brain_db.close_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _runs_in(self, root):
        return {r["id"] for r in analysis_runs.list_runs(project_root=root)}

    def test_interleaved_projects_each_attribute_to_their_own_run(self):
        run_a = analysis_runs.begin_run(project_root=self.a, label="A work")["analysis_run_id"]
        run_b = analysis_runs.ensure_auto_run_for_destructive(project_root=self.b)
        self.assertNotEqual(run_b, run_a, "project B reused project A's run")
        self.assertIn(run_b, self._runs_in(self.b))
        self.assertEqual(analysis_runs.current_run_id(self.a), run_a)
        self.assertEqual(analysis_runs.current_run_id(self.b), run_b)
        # Back in A: still A's run.
        self.assertEqual(analysis_runs.ensure_auto_run_for_destructive(project_root=self.a), run_a)

    def test_ending_one_projects_run_leaves_the_others(self):
        run_a = analysis_runs.begin_run(project_root=self.a)["analysis_run_id"]
        analysis_runs.begin_run(project_root=self.b)
        analysis_runs.end_run(project_root=self.b)
        self.assertIsNone(analysis_runs.current_run_id(self.b))
        self.assertEqual(analysis_runs.current_run_id(self.a), run_a)

    def test_idle_timers_are_per_project(self):
        stale_b = analysis_runs.ensure_auto_run_for_destructive(project_root=self.b)
        with analysis_runs._LOCK:
            analysis_runs._LAST_DESTRUCTIVE_AT[os.path.realpath(self.b)] = time.time() - 600
        # Activity in A must not keep B's idle run alive.
        analysis_runs.ensure_auto_run_for_destructive(project_root=self.a)
        fresh_b = analysis_runs.ensure_auto_run_for_destructive(project_root=self.b, idle_timeout_seconds=90)
        self.assertNotEqual(fresh_b, stale_b)

    def test_rootless_read_is_the_project_touched_last(self):
        analysis_runs.begin_run(project_root=self.a)
        run_b = analysis_runs.begin_run(project_root=self.b)["analysis_run_id"]
        self.assertEqual(analysis_runs.current_run_id(), run_b)

    def test_initiator_is_per_project(self):
        analysis_runs.begin_run(project_root=self.a, initiator="control_panel")
        analysis_runs.begin_run(project_root=self.b, initiator="agent.batch")
        self.assertEqual(analysis_runs.current_run_initiator(self.a), "control_panel")
        self.assertEqual(analysis_runs.current_run_initiator(self.b), "agent.batch")


class TokensAreBoundToTheProjectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.project = mock.Mock()
        self.project.GetName.return_value = "Show A"
        self.project.GetUniqueId.return_value = "proj-a"
        fake = mock.Mock()
        fake.GetProjectManager.return_value.GetCurrentProject.side_effect = lambda: self.project
        patches = [mock.patch.object(server, "resolve", fake),
                   mock.patch.object(server, "_confirm_token_required", lambda: True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.params = {"name": "Old Cuts"}

    def _issue(self):
        out = server._issue_confirm_token(action="project_manager_folders.delete",
                                          params=self.params, preview={})
        return out["confirm_token"]

    def _consume(self, token):
        return server._consume_confirm_token(action="project_manager_folders.delete",
                                             params={**self.params, "confirm_token": token})

    def test_a_token_from_another_project_is_refused(self):
        token = self._issue()
        other = mock.Mock()
        other.GetName.return_value = "Show B"
        other.GetUniqueId.return_value = "proj-b"
        self.project = other
        err = self._consume(token)
        self.assertIsNotNone(err)
        blob = str(err)
        self.assertIn("PROJECT_CHANGED", blob)
        self.assertIn("Show A", blob)

    def test_the_same_project_redeems_it(self):
        self.assertIsNone(self._consume(self._issue()))

    def test_no_project_known_binds_nothing(self):
        """Control: with no project to read (offline, a stale handle), tokens work as before."""
        self.project = None
        self.assertIsNone(self._consume(self._issue()))


if __name__ == "__main__":
    unittest.main()
