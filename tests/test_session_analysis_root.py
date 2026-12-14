"""A session-only analysis run deletes only a folder it made for itself.

Session-only runs throw their output away when they finish. Before this, the
folder they threw away was whatever the plan pointed at, which could be the
project's saved analysis (an explicit analysis_root, or a metadata preview with
no root of its own). A run now writes into a fresh session root with a random
name and a marker file, and deletion needs the marker, the temp folder as
parent and no database left inside. Anything it cannot prove is its own is
refused, not deleted.

A batch job resumed from jobs.sqlite recomputes its output paths and refuses
when the saved ones differ, so an edited jobs database cannot point writes or
deletions somewhere else.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from src import server
from src.utils import media_analysis as ma
from src.utils import media_analysis_jobs as jobs
from src.utils import timeline_brain_db


def _tree(root):
    found = {}
    for base, dirs, files in os.walk(root):
        for name in dirs:
            found[os.path.relpath(os.path.join(base, name), root) + os.sep] = None
        for name in files:
            path = os.path.join(base, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, root)] = handle.read()
    return found


class _TempParent(unittest.TestCase):
    """Session roots go under tempfile.gettempdir(); point that at a test folder."""

    def setUp(self):
        self.work = os.path.realpath(tempfile.mkdtemp(prefix="session-root-test-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.tmp_parent = os.path.join(self.work, "tmp")
        os.makedirs(self.tmp_parent)
        patcher = mock.patch.object(tempfile, "tempdir", self.tmp_parent)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(timeline_brain_db.close_all)

    def _saved_project_root(self, base):
        """A project analysis root holding earlier work, including its database."""
        root = os.path.join(base, "project")
        folder = os.path.join(root, "clips", "older-clip")
        os.makedirs(folder)
        with open(os.path.join(folder, "analysis.json"), "w", encoding="utf-8") as handle:
            handle.write('{"saved": "earlier work"}')
        os.makedirs(os.path.join(root, "_soul"))
        conn = sqlite3.connect(os.path.join(root, "_soul", "timeline_brain.sqlite"))
        conn.execute("create table human_corrections(t)")
        conn.execute("insert into human_corrections values('keep me')")
        conn.commit()
        conn.close()
        return root

    def _run_engine(self, output_root, **params):
        plan = {"success": True, "depth": "quick", "clips": [],
                "output_root": {"project_root": output_root}}
        return asyncio.run(ma.execute_plan_async(plan, params=params, capabilities={}))


class EngineSessionRootTests(_TempParent):
    def test_session_only_over_a_saved_root_is_refused_and_changes_nothing(self):
        root = self._saved_project_root(os.path.join(self.work, "analysis"))
        before = _tree(root)
        result = self._run_engine(root, session_only=True)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "session_root_refused")
        self.assertEqual(_tree(root), before)

    def test_an_empty_folder_the_server_did_not_make_is_refused(self):
        root = os.path.join(self.work, "analysis", "project")
        os.makedirs(root)
        result = self._run_engine(root, session_only=True)
        self.assertFalse(result["success"])
        self.assertTrue(os.path.isdir(root))

    def test_a_lookalike_name_without_the_marker_is_refused(self):
        base = os.path.join(self.tmp_parent, ma.SESSION_ROOT_PREFIX + "lookalike")
        root = self._saved_project_root(base)
        before = _tree(base)
        result = self._run_engine(root, session_only=True, _session_temp_base_root=base)
        self.assertFalse(result["success"])
        self.assertEqual(_tree(base), before)

    def test_a_marked_root_in_the_wrong_parent_is_refused(self):
        real = ma.create_session_root()
        moved = os.path.join(self.work, os.path.basename(real))
        shutil.move(real, moved)
        output = os.path.join(moved, "project")
        result = self._run_engine(output, session_only=True, _session_temp_base_root=moved)
        self.assertFalse(result["success"])
        self.assertTrue(os.path.isdir(moved))

    def test_a_marked_root_that_already_holds_files_is_refused(self):
        base = ma.create_session_root()
        root = self._saved_project_root(base)
        before = _tree(base)
        result = self._run_engine(root, session_only=True, _session_temp_base_root=base)
        self.assertFalse(result["success"])
        self.assertEqual(_tree(base), before)

    def test_a_marker_that_is_not_an_object_is_refused(self):
        root = ma.create_session_root()
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, ma.SESSION_ROOT_MARKER), "w", encoding="utf-8") as handle:
            handle.write("[]")
        token, reason = ma._session_root_token(root, root)
        self.assertIsNone(token)
        self.assertIn("invalid session marker", reason)

    def test_control_a_real_session_root_is_removed(self):
        base = ma.create_session_root()
        self.assertTrue(os.path.basename(base).startswith(ma.SESSION_ROOT_PREFIX))
        self.assertTrue(os.path.isfile(os.path.join(base, ma.SESSION_ROOT_MARKER)))
        output = os.path.join(base, "project")
        result = self._run_engine(output, session_only=True, _session_temp_base_root=base)
        self.assertTrue(result["success"], result)
        self.assertTrue(result["artifacts_cleaned_up"], result)
        self.assertFalse(os.path.exists(base))

    def test_control_the_runs_own_database_does_not_block_removal(self):
        base = ma.create_session_root()
        output = os.path.join(base, "project")
        plan = {"success": True, "depth": "quick", "clips": [], "output_root": {"project_root": output}}

        real_write = ma._write_json

        def write_and_ingest(path, payload):
            if os.path.basename(path) == "manifest.json":
                timeline_brain_db.connect(output)  # the run's own brain DB, as a real clip ingest makes
            return real_write(path, payload)

        with mock.patch.object(ma, "_write_json", write_and_ingest):
            result = asyncio.run(ma.execute_plan_async(
                plan, params={"session_only": True, "_session_temp_base_root": base}, capabilities={}))
        self.assertTrue(result["artifacts_cleaned_up"], result)
        self.assertFalse(os.path.exists(base))

    def test_a_database_that_is_not_the_runs_own_stops_removal(self):
        base = ma.create_session_root()
        output = os.path.join(base, "project")
        plan = {"success": True, "depth": "quick", "clips": [], "output_root": {"project_root": output}}
        stray = os.path.join(base, "elsewhere", "kept.data")

        real_write = ma._write_json

        def write_and_add_db(path, payload):
            if os.path.basename(path) == "manifest.json":
                os.makedirs(os.path.dirname(stray), exist_ok=True)
                conn = sqlite3.connect(stray)
                conn.execute("create table t(x)")
                conn.commit()
                conn.close()
            return real_write(path, payload)

        with mock.patch.object(ma, "_write_json", write_and_add_db):
            result = asyncio.run(ma.execute_plan_async(
                plan, params={"session_only": True, "_session_temp_base_root": base}, capabilities={}))
        self.assertFalse(result["artifacts_cleaned_up"])
        self.assertTrue(os.path.isfile(stray))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_removal_does_not_follow_a_symlink_out_of_the_session_root(self):
        outside = self._saved_project_root(os.path.join(self.work, "analysis"))
        before = _tree(outside)
        base = ma.create_session_root()
        output = os.path.join(base, "project")
        plan = {"success": True, "depth": "quick", "clips": [], "output_root": {"project_root": output}}

        real_write = ma._write_json

        def write_and_link(path, payload):
            if os.path.basename(path) == "manifest.json":
                os.symlink(outside, os.path.join(output, "link-out"))
            return real_write(path, payload)

        with mock.patch.object(ma, "_write_json", write_and_link):
            result = asyncio.run(ma.execute_plan_async(
                plan, params={"session_only": True, "_session_temp_base_root": base}, capabilities={}))
        self.assertTrue(result["artifacts_cleaned_up"], result)
        self.assertFalse(os.path.exists(base))
        self.assertEqual(_tree(outside), before)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlinked_session_root_is_refused(self):
        outside = self._saved_project_root(os.path.join(self.work, "analysis"))
        before = _tree(outside)
        link = os.path.join(self.tmp_parent, ma.SESSION_ROOT_PREFIX + "link")
        os.symlink(os.path.dirname(outside), link)
        with open(os.path.join(os.path.dirname(outside), ma.SESSION_ROOT_MARKER), "w", encoding="utf-8") as handle:
            json.dump({"kind": "davinci-resolve-mcp-analysis-session", "token": "x" * 32}, handle)
        result = self._run_engine(os.path.join(link, "project"), session_only=True, _session_temp_base_root=link)
        self.assertFalse(result["success"])
        self.assertEqual(_tree(outside), before)

    def test_control_keep_artifacts_and_saved_runs_leave_the_root(self):
        root = self._saved_project_root(os.path.join(self.work, "analysis"))
        for params in ({"session_only": False}, {"session_only": True, "keep_artifacts": True}):
            result = self._run_engine(root, **params)
            self.assertTrue(result["success"], result)
            self.assertTrue(os.path.isfile(os.path.join(root, "clips", "older-clip", "analysis.json")))

    def test_control_a_deep_run_can_still_be_confirmed(self):
        base = ma.create_session_root()
        output = os.path.join(base, "project")
        params = {"session_only": True, "_session_temp_base_root": base}
        plan = {"success": True, "depth": "deep", "clips": [], "output_root": {"project_root": output}}
        with mock.patch.object(ma, "vision_uses_chat_context", return_value=True):
            asked = asyncio.run(ma.execute_plan_async(plan, params=params, capabilities={}))
            self.assertEqual(asked["status"], "confirmation_required")
            ran = asyncio.run(ma.execute_plan_async(plan, params={**params, "confirm_deep": True}, capabilities={}))
        self.assertTrue(ran["success"], ran)
        self.assertFalse(os.path.exists(base))


class _Project:
    def __init__(self):
        self.mp = mock.Mock()

    def GetMediaPool(self):
        return self.mp

    def GetName(self):
        return "Session Root Project"

    def GetUniqueId(self):
        return "project-session-root"


class EntryPointTests(_TempParent):
    """Each server entry into a session-only run leaves a saved root byte-identical."""

    def setUp(self):
        super().setUp()
        self.analysis_base = os.path.join(self.work, "analysis")
        project_dir = ma.project_directory_name("Session Root Project", "project-session-root")
        self.saved = self._saved_project_root(self.analysis_base)
        os.rename(self.saved, os.path.join(self.analysis_base, project_dir))
        self.saved = os.path.join(self.analysis_base, project_dir)
        self.before = _tree(self.saved)
        self.seen_roots = []
        real_execute = ma.execute_plan_async

        async def recording_execute(plan, params=None, **kwargs):
            self.seen_roots.append(plan["output_root"]["project_root"])
            return await real_execute(plan, params=params, **kwargs)

        records = ([], {"type": "clip", "clip_id": "c1"}, [], None)
        for target, value in (
            ("_media_analysis_records_from_target", mock.Mock(return_value=records)),
            ("_media_analysis_capabilities_for_request", mock.Mock(return_value={"tools": {}})),
            ("execute_media_analysis_plan_async", recording_execute),
        ):
            patcher = mock.patch.object(server, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _assert_saved_root_untouched_and_session_root_gone(self):
        self.assertEqual(_tree(self.saved), self.before)
        self.assertTrue(self.seen_roots, "the analysis did not run")
        for root in self.seen_roots:
            self.assertFalse(ma._is_relative_to(root, self.saved), root)
            self.assertFalse(os.path.exists(root), root)
        self.assertEqual(os.listdir(self.tmp_parent), [])

    def test_publish_preview_runs_in_a_session_root(self):
        with mock.patch.dict(os.environ, {ma.ENV_ANALYSIS_ROOT: self.analysis_base}):
            result = asyncio.run(server._publish_clip_metadata_from_analysis(
                _Project(), {"dry_run": True, "target": {"type": "clip", "clip_id": "c1"}}, None))
        self.assertNotEqual(result.get("status"), "session_root_refused", result)
        self._assert_saved_root_untouched_and_session_root_gone()

    def test_publish_with_an_explicit_saved_root_runs_in_a_session_root(self):
        result = asyncio.run(server._publish_clip_metadata_from_analysis(
            _Project(), {"dry_run": True, "session_only": True, "analysis_root": self.saved,
                         "target": {"type": "clip", "clip_id": "c1"}}, None))
        self.assertNotEqual(result.get("status"), "session_root_refused", result)
        self._assert_saved_root_untouched_and_session_root_gone()

    def _plan_action(self, params):
        proj = _Project()
        with mock.patch.object(server, "_check", return_value=(mock.Mock(), proj, None)), \
                mock.patch.object(server, "_media_analysis_apply_setup_defaults", lambda action, p: p):
            return server._media_analysis_sync("plan", params)

    def test_plan_action_with_an_explicit_saved_root_runs_in_a_session_root(self):
        result = self._plan_action({"dry_run": False, "session_only": True, "analysis_root": self.saved,
                                    "sampling_mode": "fixed", "target": {"type": "clip", "clip_id": "c1"}})
        self.assertTrue(result.get("success"), result)
        self._assert_saved_root_untouched_and_session_root_gone()

    def test_control_plan_action_without_a_root_still_cleans_up(self):
        with mock.patch.dict(os.environ, {ma.ENV_ANALYSIS_ROOT: self.analysis_base}):
            result = self._plan_action({"dry_run": False, "sampling_mode": "fixed",
                                        "target": {"type": "clip", "clip_id": "c1"}})
        self.assertTrue(result.get("success"), result)
        self._assert_saved_root_untouched_and_session_root_gone()


class BatchResumePathTests(unittest.TestCase):
    def setUp(self):
        self.work = os.path.realpath(tempfile.mkdtemp(prefix="batch-resume-test-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        source = os.path.join(self.work, "source", "clip.mov")
        os.makedirs(os.path.dirname(source))
        with open(source, "wb") as handle:
            handle.write(b"not media")
        caps = {"tools": {"ffprobe": {"available": True}, "ffmpeg": {"available": True}},
                "transcription": {"available": False}, "vision": {"available": False}}
        created = jobs.create_batch_job(
            project_name="Batch Project", project_id="batch-1",
            records=[{"clip_id": "c1", "clip_name": "clip.mov", "file_path": source}],
            target={"type": "file", "path": source},
            params={"analysis_root": os.path.join(self.work, "analysis"), "depth": "standard",
                    "transcription": {"enabled": False}, "reuse_existing": False},
            capabilities=caps,
        )
        self.assertTrue(created["success"], created)
        self.job_id = created["job"]["job_id"]
        self.root = created["plan"]["output_root"]["project_root"]
        self.elsewhere = os.path.join(self.work, "elsewhere")
        os.makedirs(os.path.join(self.elsewhere, "frames"))
        with open(os.path.join(self.elsewhere, "frames", "keep.jpg"), "wb") as handle:
            handle.write(b"keep")
        self.before = _tree(self.elsewhere)
        self.execute = mock.Mock(return_value={"success": True, "clips": [{"success": True}]})
        patcher = mock.patch.object(jobs, "execute_plan", self.execute)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _edit(self, sql, *args):
        conn = sqlite3.connect(os.path.join(self.root, jobs.JOBS_DB_FILENAME))
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    def _slice(self):
        return jobs.run_batch_job_slice(self.root, self.job_id, max_clips=5, capabilities={})

    def _clip_plan(self):
        conn = sqlite3.connect(os.path.join(self.root, jobs.JOBS_DB_FILENAME))
        try:
            return json.loads(conn.execute("SELECT clip_plan_json FROM job_clips").fetchone()[0])
        finally:
            conn.close()

    def test_a_saved_frames_dir_outside_the_root_is_refused(self):
        clip_plan = self._clip_plan()
        clip_plan["artifacts"]["frames_dir"] = os.path.join(self.elsewhere, "frames")
        self._edit("UPDATE job_clips SET clip_plan_json = ?", json.dumps(clip_plan))
        result = self._slice()
        self.assertFalse(result["success"], result)
        self.assertEqual(result["status"], "job_paths_mismatch")
        self.execute.assert_not_called()
        self.assertEqual(_tree(self.elsewhere), self.before)

    def test_a_saved_output_root_elsewhere_is_refused(self):
        conn = sqlite3.connect(os.path.join(self.root, jobs.JOBS_DB_FILENAME))
        plan = json.loads(conn.execute("SELECT plan_json FROM jobs").fetchone()[0])
        conn.close()
        plan["output_root"]["project_root"] = self.elsewhere
        self._edit("UPDATE jobs SET plan_json = ?", json.dumps(plan))
        result = self._slice()
        self.assertFalse(result["success"], result)
        self.execute.assert_not_called()

    def test_saved_session_only_params_are_refused(self):
        conn = sqlite3.connect(os.path.join(self.root, jobs.JOBS_DB_FILENAME))
        params = json.loads(conn.execute("SELECT params_json FROM jobs").fetchone()[0])
        conn.close()
        params["session_only"] = True
        self._edit("UPDATE jobs SET params_json = ?", json.dumps(params))
        result = self._slice()
        self.assertFalse(result["success"], result)
        self.execute.assert_not_called()

    def test_control_an_unedited_job_resumes(self):
        result = self._slice()
        self.assertTrue(result.get("success"), result)
        self.execute.assert_called_once()


class AnalysisDeletionGuardTests(unittest.TestCase):
    """New recursive deletes in the analysis code must be reviewed against these rules."""

    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ANALYSIS_FILES = (
        "src/utils/media_analysis.py",
        "src/utils/media_analysis_jobs.py",
        "src/utils/analysis_store.py",
        "src/utils/analysis_memory.py",
        "src/analysis_dashboard.py",
        "src/control_panel.py",
        "src/batch_cli.py",
    )
    # Each one deletes only a folder it has proved is its own, or is the explicit,
    # HIGH-risk cleanup_artifacts action.
    ALLOWED_RMTREE = {
        ("src/utils/media_analysis.py", "_release_session_root"),
        ("src/utils/media_analysis.py", "_drop_brain_db_and_rmtree"),
        ("src/utils/media_analysis.py", "cleanup_artifacts"),
        ("src/utils/media_analysis.py", "execute_plan_async"),  # the clip's frames folder
        ("src/utils/media_analysis.py", "_transcribe_with_http_provider"),  # the folder it just made
    }

    def _functions(self, rel):
        import ast

        with open(os.path.join(self.REPO, rel), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield fn, [n for n in ast.walk(fn) if isinstance(n, ast.Call)]

    @staticmethod
    def _name(call):
        func = call.func
        return getattr(func, "attr", None) or getattr(func, "id", None)

    def test_recursive_deletes_in_analysis_code_are_the_reviewed_ones(self):
        found = set()
        for rel in self.ANALYSIS_FILES:
            if not os.path.isfile(os.path.join(self.REPO, rel)):
                continue
            for fn, calls in self._functions(rel):
                if any(self._name(c) in {"rmtree", "removedirs"} for c in calls):
                    found.add((rel, fn.name))
        self.assertEqual(found, self.ALLOWED_RMTREE)

    def test_the_unguarded_delete_is_used_only_by_cleanup_artifacts(self):
        callers = {fn.name for fn, calls in self._functions("src/utils/media_analysis.py")
                   if any(self._name(c) == "_drop_brain_db_and_rmtree" for c in calls)}
        self.assertEqual(callers, {"cleanup_artifacts"})

    def test_session_roots_are_made_only_by_create_session_root(self):
        offenders = []
        for base in ("src",):
            for dirpath, _, files in os.walk(os.path.join(self.REPO, base)):
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    with open(path, encoding="utf-8") as handle:
                        text = handle.read()
                    rel = os.path.relpath(path, self.REPO).replace(os.sep, "/")
                    if "analysis-session-" in text and rel != "src/utils/media_analysis.py":
                        offenders.append(rel)
        self.assertEqual(offenders, [])
        mkdtemp_callers = {fn.name for fn, calls in self._functions("src/utils/media_analysis.py")
                           if any(self._name(c) == "mkdtemp" for c in calls)}
        # The provider's folder lies inside a clip's own folder and goes with the request.
        self.assertEqual(mkdtemp_callers, {"create_session_root", "_transcribe_with_http_provider"})


if __name__ == "__main__":
    unittest.main()
