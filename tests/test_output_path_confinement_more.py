"""More caller-named write locations stay inside an output root.

media_pool_item(action="extract_frames") output_dir,
resolve_control(action="export_execution_report") path,
fusion_comp(action="group_settings_splice_inputs") dest_path, and the
media_analysis correction actions' clip_dir all wrote wherever the caller
said. These tests pin the refusal, and that a path inside the root still works.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from src.utils import output_paths


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fake = types.ModuleType("DaVinciResolveScript")
        fake.scriptapp = lambda *a, **k: None
        sys.modules.setdefault("DaVinciResolveScript", fake)
        from src import server

        cls.server = server

    def setUp(self) -> None:
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="confine-more-root-"))
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="confine-more-outside-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.outside, True)
        patcher = mock.patch.dict(os.environ, {output_paths.OUTPUT_ROOT_ENV: self.root})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_refused(self, result, path) -> None:
        self.assertEqual((result.get("error") or {}).get("code"), "OUTPUT_PATH_REFUSED", result)
        self.assertFalse(os.path.exists(path), "a refused call wrote anyway")


class _FakeClip:
    def __init__(self, path):
        self._path = path

    def GetClipProperty(self, key):
        return self._path if key == "File Path" else ""


class ExtractFrames(_Base):
    def _call(self, params):
        clip = _FakeClip(__file__)
        spawned = []

        def fake_run(cmd, **_kwargs):
            spawned.append(cmd)
            with open(cmd[-1], "wb") as handle:
                handle.write(b"jpg")

        with mock.patch.object(self.server, "_get_mp", return_value=(None, None, mock.Mock(), None)), \
                mock.patch.object(self.server, "_find_clip", return_value=clip), \
                mock.patch.object(self.server.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(self.server, "safe_run", side_effect=fake_run):
            result = self.server.media_pool_item("extract_frames", {"clip_id": "x", "timestamps": [1.0], **params})
        return result, spawned

    def test_outside_the_root_is_refused(self) -> None:
        target = os.path.join(self.outside, "frames")
        result, spawned = self._call({"output_dir": target})
        self._assert_refused(result, target)
        self.assertEqual(spawned, [])

    def test_frames_go_into_a_fresh_folder_and_never_replace_a_file(self) -> None:
        existing = os.path.join(self.root, "frame_0000.jpg")
        with open(existing, "wb") as handle:
            handle.write(b"keep")
        result, _ = self._call({"output_dir": self.root})
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(result["output_dir"], self.root)
        self.assertEqual(os.path.dirname(result["output_dir"]), self.root)
        with open(existing, "rb") as handle:
            self.assertEqual(handle.read(), b"keep")


class ExecutionReport(_Base):
    def _export(self, path, **extra):
        began = self.server.resolve_control("begin_execution", {"request": "confinement test"})
        self.addCleanup(self.server.resolve_control, "end_execution", {})
        return self.server.resolve_control("export_execution_report", {
            "execution_id": began.get("execution_id"), "path": path, **extra})

    def test_outside_the_root_is_refused(self) -> None:
        target = os.path.join(self.outside, "report.md")
        self._assert_refused(self._export(target), target)

    def test_existing_file_needs_overwrite(self) -> None:
        target = os.path.join(self.root, "report.md")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("keep")
        result = self._export(target)
        self.assertEqual((result.get("error") or {}).get("code"), "OUTPUT_PATH_REFUSED", result)
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "keep")
        self.assertTrue(self._export(target, overwrite=True).get("success"))

    def test_inside_the_root_writes(self) -> None:
        target = os.path.join(self.root, "sub", "report.md")
        result = self._export(target)
        self.assertTrue(result.get("success"), result)
        self.assertTrue(os.path.isfile(target))


_SETTING = """{
\tTools = ordered() {
\t\tGroup1 = GroupOperator {
\t\t\tInputs = ordered() {
\t\t\t\tInput1 = InstanceInput { SourceOp = "T", Source = "A", },
\t\t\t},
\t\t\tTools = ordered() {
\t\t\t\tT = TextPlus { },
\t\t\t},
\t\t},
\t},
}
"""


class FusionSplice(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.source = os.path.join(self.outside, "source.setting")
        self.template = os.path.join(self.outside, "template.setting")
        for path in (self.source, self.template):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(_SETTING)

    def _splice(self, dest, **extra):
        return self.server._fusion_group_settings_splice_inputs({
            "source_path": self.source, "template_path": self.template, "dest_path": dest, **extra})

    def test_outside_the_root_is_refused(self) -> None:
        target = os.path.join(self.outside, "out.setting")
        self._assert_refused(self._splice(target), target)

    def test_existing_file_needs_overwrite(self) -> None:
        target = os.path.join(self.root, "out.setting")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("keep")
        self.assertEqual((self._splice(target).get("error") or {}).get("code"), "OUTPUT_PATH_REFUSED")
        self.assertTrue(self._splice(target, overwrite=True).get("success"))

    def test_inside_the_root_writes(self) -> None:
        target = os.path.join(self.root, "out.setting")
        result = self._splice(target)
        self.assertTrue(result.get("success"), result)
        self.assertTrue(os.path.isfile(target))


class CorrectionsClipDir(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.project_root = os.path.join(self.root, "project")
        self.clip_dir = os.path.join(self.project_root, "clips", "clip_a")
        os.makedirs(self.clip_dir)

    def _media(self, action, **params):
        root = {"success": True, "project_root": self.project_root}
        with mock.patch.object(self.server, "_check", return_value=(mock.Mock(), mock.Mock(), None)), \
                mock.patch.object(self.server, "_project_name_and_id", return_value=("p", "pid")), \
                mock.patch.object(self.server, "resolve_media_analysis_output_root", return_value=root):
            result = self.server.media_analysis(action, {"project_name": "p", **params})
            return asyncio.run(result) if inspect.isawaitable(result) else result

    def _update(self, clip_dir):
        return self._media("update_clip_field", clip_id="c1", clip_dir=clip_dir,
                           field_path="visual.shot_size", new_value="wide")

    def test_absolute_dir_outside_clips_is_refused(self) -> None:
        self._assert_refused(self._update(self.outside), os.path.join(self.outside, "corrections.json"))

    def test_traversal_out_of_clips_is_refused(self) -> None:
        escape = os.path.join(self.clip_dir, "..", "..")
        self._assert_refused(self._update(escape), os.path.join(self.project_root, "corrections.json"))

    def test_symlinked_clip_dir_out_of_clips_is_refused(self) -> None:
        link = os.path.join(self.project_root, "clips", "linked")
        os.symlink(self.outside, link)
        self._assert_refused(self._update(link), os.path.join(self.outside, "corrections.json"))

    def test_reads_are_confined_too(self) -> None:
        with open(os.path.join(self.outside, "corrections.json"), "w", encoding="utf-8") as handle:
            json.dump({"current": {"x": 1}, "changelog": []}, handle)
        result = self._media("list_corrections", clip_id="c1", clip_dir=self.outside)
        self.assertEqual((result.get("error") or {}).get("code"), "OUTPUT_PATH_REFUSED", result)

    def test_a_clip_dir_inside_clips_writes_by_path_or_by_name(self) -> None:
        for clip_dir in (self.clip_dir, "clip_a"):
            result = self._update(clip_dir)
            self.assertTrue(result.get("success"), result)
        self.assertTrue(os.path.isfile(os.path.join(self.clip_dir, "corrections.json")))


if __name__ == "__main__":
    unittest.main()
