"""Analysis calls that would replace or delete saved analysis are refused.

* build_index must not write its index over another file in the analysis root,
  above all the analysis database.
* A session-only run deletes its output folder when it ends, so it must not run
  in a folder that already holds analysis.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from src.utils import media_analysis as ma


def _tree(root):
    found = {}
    for base, _, files in os.walk(root):
        for name in files:
            path = os.path.join(base, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, root)] = handle.read()
    return found


class BuildIndexPathTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="index-path-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        registry = mock.patch.object(ma, "update_analysis_registry", return_value={"success": True})
        registry.start()
        self.addCleanup(registry.stop)
        os.makedirs(os.path.join(self.root, "_soul"))
        self.db = os.path.join(self.root, "_soul", "timeline_brain.sqlite")
        conn = sqlite3.connect(self.db)
        conn.execute("create table human_corrections(t)")
        conn.execute("insert into human_corrections values('keep me')")
        conn.commit()
        conn.close()

    def test_index_path_on_the_database_is_refused(self):
        before = _tree(self.root)
        result = ma.build_analysis_index(self.root, index_path=self.db)
        self.assertFalse(result["success"])
        self.assertIn("index_path", result["error"])
        self.assertEqual(_tree(self.root), before)

    def test_any_other_index_path_is_refused(self):
        result = ma.build_analysis_index(self.root, index_path=os.path.join(self.root, "other.sqlite"))
        self.assertFalse(result["success"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "other.sqlite")))

    def test_control_default_and_explicit_default_path_build(self):
        default = os.path.join(self.root, ma.ANALYSIS_INDEX_FILENAME)
        for index_path in (None, default):
            result = ma.build_analysis_index(self.root, index_path=index_path)
            self.assertTrue(result["success"], result)
            self.assertTrue(os.path.isfile(default))


class SessionOnlyExistingRootTests(unittest.TestCase):
    def setUp(self):
        self.work = os.path.realpath(tempfile.mkdtemp(prefix="session-existing-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.root = os.path.join(self.work, "analysis", "project")

    def _run(self, **params):
        plan = {"success": True, "depth": "quick", "clips": [],
                "output_root": {"project_root": self.root}}
        return asyncio.run(ma.execute_plan_async(plan, params=params, capabilities={}))

    def _save_earlier_work(self):
        folder = os.path.join(self.root, "clips", "older-clip")
        os.makedirs(folder)
        with open(os.path.join(folder, "analysis.json"), "w", encoding="utf-8") as handle:
            handle.write('{"saved": "earlier work"}')

    def test_session_only_in_a_folder_with_analysis_is_refused_and_changes_nothing(self):
        self._save_earlier_work()
        before = _tree(self.root)
        result = self._run(session_only=True)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "session_root_in_use")
        self.assertIn("persist=true", result["error"])
        self.assertEqual(_tree(self.root), before)

    def test_a_lookalike_temp_base_does_not_unlock_an_existing_folder(self):
        self.root = os.path.join(self.work, "davinci-resolve-mcp-analysis-session-x", "project")
        self._save_earlier_work()
        before = _tree(self.root)
        result = self._run(session_only=True, _session_temp_base_root=os.path.dirname(self.root))
        self.assertFalse(result["success"])
        self.assertEqual(_tree(self.root), before)

    def test_control_session_only_in_a_new_or_empty_folder_runs_and_cleans_up(self):
        for make_first in (False, True):
            if make_first:
                os.makedirs(self.root)
            result = self._run(session_only=True)
            self.assertTrue(result["success"], result)
            self.assertFalse(os.path.exists(self.root))

    def test_control_a_deep_run_can_still_be_confirmed(self):
        plan = {"success": True, "depth": "deep", "clips": [], "output_root": {"project_root": self.root}}
        with mock.patch.object(ma, "vision_uses_chat_context", return_value=True):
            asked = asyncio.run(ma.execute_plan_async(plan, params={"session_only": True}, capabilities={}))
            self.assertEqual(asked["status"], "confirmation_required")
            ran = asyncio.run(ma.execute_plan_async(
                plan, params={"session_only": True, "confirm_deep": True}, capabilities={}))
        self.assertNotEqual(ran.get("status"), "session_root_in_use")
        self.assertTrue(ran["success"], ran)

    def test_control_saved_run_and_keep_artifacts_leave_earlier_work(self):
        self._save_earlier_work()
        for params in ({"session_only": False}, {"session_only": True, "keep_artifacts": True}):
            result = self._run(**params)
            self.assertTrue(result["success"], result)
            self.assertTrue(os.path.isfile(os.path.join(self.root, "clips", "older-clip", "analysis.json")))


if __name__ == "__main__":
    unittest.main()
