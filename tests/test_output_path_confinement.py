"""Caller-named output paths stay inside an output root.

`timeline.author_offline` (output_path), `media_analysis.mix_plan`
(output_path) and `media_analysis.grade_loop` (output_dir) wrote wherever the
caller said: a prompt-injected agent could replace a shell profile or a
project file by naming it as an output. They now go through
`output_paths.confine_output_path`, the Python counterpart of the advanced
server's output-root rule.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from src.utils import output_paths


class ConfineOutputPath(unittest.TestCase):
    def setUp(self) -> None:
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="confine-root-"))
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="confine-outside-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.outside, True)
        patcher = mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.root})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _refused(self, value, **kwargs) -> str:
        with self.assertRaises(output_paths.OutputPathRefused) as caught:
            output_paths.confine_output_path(value, **kwargs)
        return str(caught.exception)

    def test_inside_the_root_is_allowed(self) -> None:
        target = os.path.join(self.root, "sub", "out.drt")
        self.assertEqual(output_paths.confine_output_path(target), target)

    def test_outside_the_root_is_refused(self) -> None:
        self.assertIn("outside the output root", self._refused(os.path.join(self.outside, "x")))

    def test_dotdot_traversal_is_refused(self) -> None:
        self.assertIn("outside", self._refused(os.path.join(self.root, "..", os.path.basename(self.outside), "x")))

    def test_symlinked_parent_out_of_the_root_is_refused(self) -> None:
        os.symlink(self.outside, os.path.join(self.root, "link"))
        self.assertIn("outside", self._refused(os.path.join(self.root, "link", "x.edl")))

    def test_symlink_at_the_destination_is_refused(self) -> None:
        os.symlink(os.path.join(self.outside, "victim"), os.path.join(self.root, "dest.edl"))
        self.assertIn("symbolic link", self._refused(os.path.join(self.root, "dest.edl")))

    def test_existing_file_needs_overwrite(self) -> None:
        target = os.path.join(self.root, "exists.wav")
        open(target, "w", encoding="utf-8").close()
        self.assertIn("already exists", self._refused(target))
        self.assertEqual(output_paths.confine_output_path(target, overwrite=True), target)

    def test_relative_and_empty_paths_are_refused(self) -> None:
        self.assertIn("absolute", self._refused("out.edl"))
        self.assertIn("non-empty", self._refused(""))
        self.assertIn("NUL", self._refused(self.root + "/a\0b"))

    def test_dir_kind(self) -> None:
        self.assertEqual(output_paths.confine_output_path(self.root, kind="dir"), self.root)
        target = os.path.join(self.root, "file")
        open(target, "w", encoding="utf-8").close()
        self.assertIn("not a directory", self._refused(target, kind="dir"))
        self.assertIn("output root itself", self._refused(self.root))

    def test_optional_passes_none_through(self) -> None:
        self.assertIsNone(output_paths.confine_optional_output_path(None))
        self.assertIsNone(output_paths.confine_optional_output_path(""))

    def test_default_roots_are_temp_and_the_outputs_folder_not_the_analysis_root(self) -> None:
        analysis = os.path.join(self.outside, "analysis")
        os.makedirs(analysis)
        with mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: "",
                                          "DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT": analysis}), \
                mock.patch.object(output_paths.tempfile, "gettempdir", return_value=self.root):
            roots = output_paths.output_roots()
            self.assertIn(self.root, roots)
            self.assertIn(os.path.join(analysis, "outputs"), roots)
            self.assertNotIn(analysis, roots)
            if os.name == "posix":
                self.assertIn(os.path.realpath("/tmp"), roots)
            # The registry sits beside outputs/, not in it. (Skipped where this
            # test's scratch folder is itself under /tmp, a root in its own right.)
            if not output_paths._inside(os.path.realpath("/tmp"), analysis):
                registry = os.path.join(analysis, "analysis_registry.json")
                open(registry, "w", encoding="utf-8").close()
                with self.assertRaises(output_paths.OutputPathRefused):
                    output_paths.confine_output_path(registry, overwrite=True)

    def test_hard_linked_file_is_never_replaced(self) -> None:
        victim = os.path.join(self.outside, "victim")
        open(victim, "w", encoding="utf-8").close()
        link = os.path.join(self.root, "link.wav")
        os.link(victim, link)
        self.assertIn("hard link", self._refused(link, overwrite=True))

    def test_dangling_symlink_at_destination_is_refused(self) -> None:
        os.symlink(os.path.join(self.outside, "missing"), os.path.join(self.root, "d.edl"))
        self.assertIn("symbolic link", self._refused(os.path.join(self.root, "d.edl"), overwrite=True))

    def test_write_atomically_replaces_a_late_symlink_instead_of_following_it(self) -> None:
        target = os.path.join(self.root, "late.edl")
        confined = output_paths.confine_output_path(target)
        victim = os.path.join(self.outside, "victim")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("keep")
        with output_paths.write_atomically(confined) as staging:
            os.symlink(victim, target)  # planted between the check and the write
            with open(staging, "w", encoding="utf-8") as fh:
                fh.write("new")
        self.assertFalse(os.path.islink(target))
        with open(victim, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep")

    def test_write_atomically_leaves_nothing_on_failure(self) -> None:
        target = os.path.join(self.root, "fail.edl")
        with self.assertRaises(RuntimeError):
            with output_paths.write_atomically(target) as staging:
                raise RuntimeError("writer broke")
        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.root), [])

    def test_vanishing_component_is_a_refusal_not_a_crash(self) -> None:
        with mock.patch.object(output_paths, "_check_existing", side_effect=FileNotFoundError(2, "gone")):
            self.assertIn("could not be checked", self._refused(os.path.join(self.root, "x")))


class ToolsRefuseOutsideTheRoot(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fake = types.ModuleType("DaVinciResolveScript")
        fake.scriptapp = lambda *a, **k: None
        sys.modules.setdefault("DaVinciResolveScript", fake)
        from src import server

        cls.server = server

    def setUp(self) -> None:
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="confine-tool-root-"))
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="confine-tool-outside-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.outside, True)
        patcher = mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.root})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _media(self, **kwargs):
        result = self.server.media_analysis(**kwargs)
        return asyncio.run(result) if inspect.isawaitable(result) else result

    def _assert_refused(self, result, path) -> None:
        self.assertEqual((result.get("error") or {}).get("code"), "OUTPUT_PATH_REFUSED", result)
        self.assertFalse(os.path.exists(path), "a refused call wrote anyway")

    def test_author_offline(self) -> None:
        target = os.path.join(self.outside, "escape.drt")
        result = self.server.timeline("author_offline", {
            "clips": [{"path": "/m/A.mov", "start_frame": 0, "end_frame": 24}], "output_path": target})
        self._assert_refused(result, target)

    def test_author_offline_existing_file(self) -> None:
        target = os.path.join(self.root, "exists.drt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("keep")
        result = self.server.timeline("author_offline", {
            "clips": [{"path": "/m/A.mov", "start_frame": 0, "end_frame": 24}], "output_path": target})
        self.assertEqual(result["error"]["code"], "OUTPUT_PATH_REFUSED")
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep")

    def test_author_offline_inside_the_root_writes(self) -> None:
        from src.utils import offline_fallback
        if not offline_fallback.capabilities()["available"]:
            self.skipTest("node and the authoring bridge required")
        target = os.path.join(self.root, "ok.edl")
        clip = {"path": "/m/A.mov", "start_frame": 0, "end_frame": 24, "media_start_tc_frame": 86400}
        result = self.server.timeline("author_offline", {"clips": [clip], "output_path": target,
                                                          "target": "edl"})
        self.assertTrue(result.get("success"), result)
        self.assertEqual(result["output_path"], target)
        self.assertTrue(os.path.getsize(target) > 0)
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".resolve-mcp-")], [])
        again = self.server.timeline("author_offline", {"clips": [clip], "output_path": target,
                                                         "target": "edl", "overwrite": True})
        self.assertTrue(again.get("success"), again)

    def test_grade_loop_writes_into_a_fresh_subfolder(self) -> None:
        from src.utils import grade_loop as grade_loop_mod
        named = os.path.join(self.root, "luts")
        os.makedirs(named)
        existing = os.path.join(named, "look_0050.cube")
        with open(existing, "w", encoding="utf-8") as fh:
            fh.write("keep")
        seen = {}

        def fake_run(source, lut, *, output_dir=None, **kwargs):
            seen["dir"] = output_dir
            return {"converged": None}

        with mock.patch.object(grade_loop_mod, "run", fake_run):
            result = self._media(action="grade_loop", params={
                "source_path": "/x.mov", "lut_path": "/look.cube", "dry_run": False, "output_dir": named})
        self.assertTrue(result.get("success"), result)
        self.assertEqual(os.path.dirname(seen["dir"]), named)
        self.assertEqual(os.listdir(seen["dir"]), [])
        with open(existing, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep")

    def test_mix_plan_renders_through_a_staging_file(self) -> None:
        from src.utils import mix_plan as mix_plan_mod
        target = os.path.join(self.root, "premix.wav")
        written = {}

        def fake_render(dialogue, *, output_path=None, **kwargs):
            written["path"] = output_path
            with open(output_path, "w", encoding="utf-8") as fh:
                fh.write("wav")
            return {"premix_path": output_path}

        with mock.patch.object(mix_plan_mod, "render", fake_render):
            result = self._media(action="mix_plan", params={
                "dialogue": ["/d.wav"], "dry_run": False, "output_path": target})
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(written["path"], target)
        self.assertEqual(result["premix_path"], target)
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "wav")
        refused = self._media(action="mix_plan", params={
            "dialogue": ["/d.wav"], "dry_run": False, "output_path": target})
        self.assertEqual(refused["error"]["code"], "OUTPUT_PATH_REFUSED")

    def test_mix_plan(self) -> None:
        target = os.path.join(self.outside, "escape.wav")
        result = self._media(action="mix_plan", params={
            "dialogue": ["/nonexistent/dialogue.wav"], "dry_run": False, "output_path": target})
        self._assert_refused(result, target)

    def test_mix_plan_never_replaces_a_stem_it_reads(self) -> None:
        stems = {name: os.path.join(self.root, f"{name}.wav") for name in ("dialogue", "music", "sfx")}
        for path in stems.values():
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("stem")
        for name, path in stems.items():
            with self.subTest(name):
                result = self._media(action="mix_plan", params={
                    "dialogue": [stems["dialogue"]], "music": [stems["music"]], "sfx": [stems["sfx"]],
                    "dry_run": False, "overwrite": True, "output_path": path})
                self._assert_refused(result, os.path.join(self.root, "nothing"))
                with open(path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "stem")

    def test_grade_loop(self) -> None:
        target = os.path.join(self.outside, "luts")
        result = self._media(action="grade_loop", params={
            "source_path": "/nonexistent/clip.mov", "lut_path": "/nonexistent/look.cube",
            "dry_run": False, "output_dir": target})
        self._assert_refused(result, target)


if __name__ == "__main__":
    unittest.main()
