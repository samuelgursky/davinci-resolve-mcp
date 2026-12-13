"""Every tool that writes a caller-named file obeys the same output-folder rule.

One table of bad destinations runs against each writer of the compound and the
granular server: a path outside the output folders, a hidden file inside one, a
link, and a file that already exists. None may reach Resolve or change a byte.
The controls are a normal export and an export into a folder the operator added.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from src.utils.mcp_import_stubs import install_mcp_stubs

install_mcp_stubs()

import src.server as server  # noqa: E402
from src.granular import folder as g_folder  # noqa: E402
from src.granular import gallery as g_gallery  # noqa: E402
from src.granular import media_pool as g_media_pool  # noqa: E402
from src.granular import project as g_project  # noqa: E402
from src.granular import resolve_211 as g_resolve_211  # noqa: E402
from src.granular import resolve_control as g_control  # noqa: E402
from src.granular import timeline as g_timeline  # noqa: E402
from src.granular import timeline_item as g_item  # noqa: E402
from src.utils import output_paths  # noqa: E402

OUTPUT_ENV = "DAVINCI_RESOLVE_MCP_OUTPUT_DIR"
KEEP = "keep me"


class FakeResolve:
    """Stands in for every Resolve object; its exports write the path they get."""

    def __init__(self) -> None:
        self.written = []
        self.settings = []

    def _write(self, path):
        self.written.append(path)
        if not os.path.isdir(os.path.dirname(path)):
            return False
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("exported")
        return True

    # Getters all lead back here.
    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self
    def GetMediaPool(self): return self
    def GetRootFolder(self): return self
    def GetCurrentFolder(self): return self
    def GetGallery(self): return self
    def GetGalleryStillAlbums(self): return [self]
    def GetCurrentStillAlbum(self): return self
    def GetCurrentTimeline(self): return self
    def GetStills(self): return [object()]
    def GetName(self): return "Root"
    def GetUniqueId(self): return "id-1"
    def GetVersion(self): return [21, 2, 0, 0, ""]
    def GetFusionCompByIndex(self, _index): return self
    def GetSubFolderList(self): return []
    def GetClipList(self): return []

    # Writers, with the arguments the real ones take.
    def Export(self, path, *_kind): return self._write(path)
    def ExportMetadata(self, path, _clips=None): return self._write(path)
    def ExportProject(self, _name, path, _stills=True): return self._write(path)
    def ArchiveProject(self, _name, path, *_flags): return self._write(path)
    def ExportLayoutPreset(self, _name, path): return self._write(path)
    def ExportUserPreferencesPreset(self, _name, path): return self._write(path)
    def ExportCurrentFrameAsStill(self, path): return self._write(path)
    def ExportFusionComp(self, path, _index): return self._write(path)
    def ExportLUT(self, _kind, path): return self._write(path)
    def SaveSettings(self, path): return self._write(path)

    def _preset(self, name, folder):
        os.makedirs(folder, exist_ok=True)
        return self._write(os.path.join(folder, f"{name}.xml"))

    ExportRenderPreset = _preset
    ExportBurnInPreset = _preset

    def ExportStills(self, _stills, folder, prefix, kind):
        return self._write(os.path.join(folder, f"{prefix}_1.1.1.{kind}"))

    def EncryptDCTL(self, _source, options):
        return self._write(os.path.join(options["OutputFolder"], options["Name"] + ".dctle"))

    def SetRenderSettings(self, settings):
        self.settings.append(settings)
        return True

    def RenderWithQuickExport(self, _preset, settings=None):
        self.settings.append(settings)
        return {"JobStatus": "Complete"}


def _compound(tool, action, key="path", **fixed):
    return lambda path, **extra: getattr(server, tool)(action, {**fixed, key: path, **extra})


def _granular(function, key, **fixed):
    return lambda path, **extra: function(**{**fixed, key: path, **extra})


#: name -> (file name the writer is asked for, call). Each call takes the path.
FILE_WRITERS = {
    "project_manager.export_project": ("a.drp", _compound("project_manager", "export_project", name="P")),
    "project_manager.safe_project_export": ("a.drp", _compound(
        "project_manager", "safe_project_export", name="P", allow_non_mcp_name=True, require_temp_path=False)),
    "project_manager.archive": ("a.dra", _compound("project_manager", "archive", name="P")),
    "project_manager.safe_project_archive": ("a.dra", _compound(
        "project_manager", "safe_project_archive", name="P", allow_non_mcp_name=True, require_temp_path=False)),
    "project_settings.export_frame_as_still": ("a.png", _compound("project_settings", "export_frame_as_still")),
    "media_pool.export_metadata": ("a.csv", _compound("media_pool", "export_metadata")),
    "folder.export": ("a.drb", _compound("folder", "export", key="export_path")),
    "timeline.export": ("a.otio", _compound("timeline", "export", type="otio")),
    "timeline.export_timeline_checked": ("a.otio", _compound(
        "timeline", "export_timeline_checked", format="otio", require_temp_path=False)),
    "layout_presets.export": ("a.preset", _compound("layout_presets", "export", name="L")),
    "resolve_control.export_user_preferences_preset": ("a.prefs", _compound(
        "resolve_control", "export_user_preferences_preset", name="U")),
    "timeline_item_fusion.export_comp": ("a.comp", _compound("timeline_item_fusion", "export_comp", index=1)),
    "timeline_item_color.export_lut": ("a.cube", _compound("timeline_item_color", "export_lut", type=1)),
    "timeline_item_color.safe_export_lut": ("a.cube", _compound(
        "timeline_item_color", "safe_export_lut", type=1, require_temp_path=False)),
    "fusion_comp.group_settings_export": ("a.setting", _compound(
        "fusion_comp", "group_settings_export", group_name="G")),
    "granular.export_folder": ("a.drb", _granular(g_folder.export_folder, "export_path", folder_name="root")),
    "granular.folder_export": ("a.drb", _granular(g_folder.folder_export, "file_path")),
    "granular.export_media_pool_metadata": ("a.csv", _granular(
        g_media_pool.export_media_pool_metadata, "file_path")),
    "granular.archive_project": ("a.dra", _granular(g_project.archive_project, "archive_path", project_name="P")),
    "granular.export_project_to_file": ("a.drp", _granular(
        g_project.export_project_to_file, "file_path", project_name="P")),
    "granular.export_current_frame_as_still": ("a.png", _granular(
        g_project.export_current_frame_as_still, "file_path")),
    "granular.export_layout_preset_tool": ("a.preset", _granular(
        g_control.export_layout_preset_tool, "export_path", preset_name="L")),
    "granular.export_user_preferences_preset": ("a.prefs", _granular(
        g_control.export_user_preferences_preset, "export_path", preset_name="U")),
    "granular.timeline_export": ("a.otio", _granular(
        g_timeline.timeline_export, "file_path", export_type="EXPORT_OTIO")),
    "granular.ti_export_fusion_comp": ("a.comp", _granular(g_item.ti_export_fusion_comp, "file_path")),
    "granular.ti_export_lut": ("a.cube", _granular(g_item.ti_export_lut, "path", export_type="EXPORT_LUT_33PTCUBE")),
}

#: Writers that take a folder and name the files in it themselves.
FOLDER_WRITERS = {
    "render_presets.export_render": ("R.xml", _compound("render_presets", "export_render", name="R")),
    "render_presets.export_burnin": ("R.xml", _compound("render_presets", "export_burnin", name="R")),
    "gallery_stills.export_stills": ("still_1.1.1.dpx", _compound(
        "gallery_stills", "export_stills", key="folder_path")),
    "granular.export_render_preset": ("R.xml", _granular(
        g_control.export_render_preset, "export_path", preset_name="R")),
    "granular.export_burn_in_preset": ("R.xml", _granular(
        g_control.export_burn_in_preset, "export_path", preset_name="R")),
    "granular.export_stills_from_album": ("still_1.1.1.dpx", _granular(
        g_gallery.export_stills_from_album, "folder_path", album_index=0)),
}

#: Tools that point a render at a folder.
RENDER_TARGETS = {
    "render.set_settings": lambda path: server.render("set_settings", {"settings": {"TargetDir": path}}),
    "render.safe_set_render_settings": lambda path: server.render(
        "safe_set_render_settings", {"settings": {"TargetDir": path}}),
    "render.quick_export": lambda path: server.render(
        "quick_export", {"preset": "H.264", "params": {"TargetDir": path}}),
    "render.safe_quick_export": lambda path: server.render("safe_quick_export", {
        "preset": "H.264", "target_dir": path, "allow_render": True, "require_temp_target": False}),
    "granular.set_render_settings": lambda path: g_project.set_render_settings({"TargetDir": path}),
    "granular.render_with_quick_export": lambda path: g_project.render_with_quick_export(
        "H.264", target_dir=path),
}


class WriterCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="writers-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self._folder("home")
        self.root = self._folder("root")
        self.outside = self._folder("outside")
        self.fake = FakeResolve()
        patches = [mock.patch.dict(os.environ, {
            OUTPUT_ENV: self.root, "HOME": self.home, "USERPROFILE": self.home,
            "DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT": os.path.join(self.home, "Documents", "analysis")})]
        patches += [mock.patch.object(server, name, value) for name, value in {
            "get_resolve": lambda: self.fake,
            "_check": lambda: (self.fake, self.fake, None),
            "_get_mp": lambda: (self.fake, self.fake, self.fake, None),
            "_get_tl": lambda: (self.fake, self.fake, None),
            "_get_item": lambda _p: (self.fake, self.fake, None),
            "_resolve_fusion_comp": lambda _p, **_k: (self.fake, None),
            "_find_fusion_group": lambda _comp, _name: self.fake,
            "_has_method": lambda obj, name: hasattr(obj, name),
            "_render_settings_snapshot": lambda _proj: {},
        }.items()]
        for module in (g_folder, g_gallery, g_media_pool, g_project, g_control, g_timeline, g_item, g_resolve_211):
            for name, value in {
                "get_resolve": lambda: self.fake,
                "get_current_project": lambda: (self.fake, self.fake),
                "_get_mp": lambda: (self.fake, self.fake, None),
                "_get_timeline": lambda: (self.fake, self.fake, None),
                "_get_timeline_item": lambda *_a: (self.fake, None),
                "_requires_method": lambda *_a: None,
                "resolve": self.fake,
            }.items():
                if hasattr(module, name):
                    patches.append(mock.patch.object(module, name, value))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _folder(self, name: str) -> str:
        path = os.path.join(self.base, name)
        os.makedirs(path)
        return path

    def _victim(self, *parts: str) -> str:
        path = os.path.join(*parts)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(KEEP)
        return path

    def _read(self, path: str) -> str:
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def assertRefused(self, result) -> None:
        text = str(result)
        self.assertIn("refused", text)
        self.assertNotIn("'success': True", text)
        self.assertEqual(self.fake.written, [], "Resolve was asked to write")


class FileWriters(WriterCase):
    def test_outside_the_output_folders_is_refused(self) -> None:
        for label, (name, call) in FILE_WRITERS.items():
            with self.subTest(writer=label):
                target = os.path.join(self.outside, name)
                result = call(target)
                self.assertRefused(result)
                self.assertFalse(os.path.lexists(target))
                self.assertIn(OUTPUT_ENV, str(result), "the refusal says how to approve the folder")
                self.fake.written.clear()

    def test_shell_profile_and_hidden_names_are_refused_even_inside(self) -> None:
        os.makedirs(os.path.join(self.root, ".hidden"))
        for label, (name, call) in FILE_WRITERS.items():
            with self.subTest(writer=label):
                self.assertRefused(call(os.path.join(self.root, ".hidden", name)))
                self.assertRefused(call(os.path.join(self.home, ".zshrc")))

    def test_links_are_refused_and_not_followed(self) -> None:
        for label, (name, call) in FILE_WRITERS.items():
            with self.subTest(writer=label):
                victim = self._victim(self.outside, "victim")
                link = os.path.join(self.root, name)
                os.symlink(victim, link)
                try:
                    self.assertRefused(call(link))
                    self.assertRefused(call(link, overwrite=True))
                finally:
                    os.unlink(link)
                self.assertEqual(self._read(victim), KEEP)

    def test_an_existing_file_needs_overwrite(self) -> None:
        for label, (name, call) in FILE_WRITERS.items():
            with self.subTest(writer=label):
                target = self._victim(self.root, name)
                self.assertRefused(call(target))
                self.assertEqual(self._read(target), KEEP)
                call(target, overwrite=True)
                self.assertEqual(self._read(target), "exported")
                os.unlink(target)
                self.fake.written.clear()

    def test_a_normal_export_works(self) -> None:
        for label, (name, call) in FILE_WRITERS.items():
            with self.subTest(writer=label):
                target = os.path.join(self.root, "new folder", name)
                if label == "project_settings.export_frame_as_still":  # wants the folder to exist
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                result = call(target)
                self.assertNotIn("refused", str(result))
                self.assertEqual(self._read(target), "exported", result)
                self.assertEqual(os.listdir(os.path.dirname(target)), [name], "nothing else is left behind")
                shutil.rmtree(os.path.dirname(target))

    def test_an_approved_extra_folder_works(self) -> None:
        documents = os.path.join(self.home, "Documents", "exports")
        os.makedirs(documents)
        with mock.patch.dict(os.environ, {OUTPUT_ENV: os.pathsep.join(["default", self.outside])}):
            for label, (name, call) in FILE_WRITERS.items():
                for folder in (self.outside, documents):
                    with self.subTest(writer=label, folder=folder):
                        target = os.path.join(folder, name)
                        result = call(target)
                        self.assertTrue(os.path.isfile(target), result)
                        os.unlink(target)


class FolderWriters(WriterCase):
    def test_bad_folders_are_refused(self) -> None:
        os.symlink(self.outside, os.path.join(self.root, "link"))
        for label, (_name, call) in FOLDER_WRITERS.items():
            for folder in (self.outside, os.path.join(self.root, "link"), os.path.join(self.root, ".config"),
                           self.home):
                with self.subTest(writer=label, folder=folder):
                    self.assertRefused(call(folder))
        self.assertEqual(os.listdir(self.outside), [])

    def test_an_existing_file_is_kept(self) -> None:
        for label, (name, call) in FOLDER_WRITERS.items():
            with self.subTest(writer=label):
                target = self._victim(self.root, name)
                call(self.root)
                self.assertEqual(self._read(target), KEEP)
                for leftover in os.listdir(self.root):
                    os.unlink(os.path.join(self.root, leftover))

    def test_a_normal_export_works(self) -> None:
        for label, (name, call) in FOLDER_WRITERS.items():
            with self.subTest(writer=label):
                folder = os.path.join(self.root, "new")
                result = call(folder)
                self.assertEqual(self._read(os.path.join(folder, name)), "exported", result)
                self.assertEqual(os.listdir(folder), [name])
                shutil.rmtree(folder)

    def test_a_still_prefix_is_a_name_not_a_path(self) -> None:
        os.makedirs(os.path.join(self.root, "stills"))
        for prefix in ("../escape", "/tmp/escape", ".hidden"):
            with self.subTest(prefix=prefix):
                self.assertRefused(server.gallery_stills("export_stills", {
                    "folder_path": os.path.join(self.root, "stills"), "prefix": prefix}))
                self.assertRefused(g_gallery.export_stills_from_album(
                    0, os.path.join(self.root, "stills"), file_prefix=prefix))


class RenderTargets(WriterCase):
    def test_an_unapproved_folder_never_reaches_resolve(self) -> None:
        for label, call in RENDER_TARGETS.items():
            with self.subTest(tool=label):
                result = call(self.outside)
                self.assertIn("refused", str(result))
                self.assertIn(OUTPUT_ENV, str(result))
                self.assertEqual(self.fake.settings, [])

    def test_approved_and_standard_folders_are_passed_on(self) -> None:
        movies = os.path.join(self.home, "Movies")
        os.makedirs(movies)
        with mock.patch.dict(os.environ, {OUTPUT_ENV: os.pathsep.join(["default", self.outside])}):
            for label, call in RENDER_TARGETS.items():
                for folder in (self.outside, movies):
                    with self.subTest(tool=label, folder=folder):
                        call(folder)
                        self.assertEqual(self.fake.settings[-1]["TargetDir"], folder)
                        self.fake.settings.clear()

    def test_a_render_name_is_not_a_path(self) -> None:
        for name in ("../../evil", "/tmp/evil", "..\\evil"):
            with self.subTest(name=name):
                result = server.render("set_settings", {"settings": {"TargetDir": self.root, "CustomName": name}})
                self.assertIn("refused", str(result))
                self.assertIn("refused", str(g_project.set_render_settings({"CustomName": name})))
                self.assertEqual(self.fake.settings, [])
        server.render("set_settings", {"settings": {"TargetDir": self.root, "CustomName": "Film v2.1"}})
        self.assertEqual(self.fake.settings[-1]["CustomName"], "Film v2.1")

    def test_settings_without_a_folder_keep_the_projects_own(self) -> None:
        server.render("set_settings", {"settings": {"ExportVideo": True}})
        self.assertEqual(self.fake.settings, [{"ExportVideo": True}])


class DctlEncryption(WriterCase):
    def test_both_servers_confine_the_encrypted_copy(self) -> None:
        source = self._victim(self.base, "look.dctl")
        calls = {
            "dctl.encrypt_native": lambda path: server.dctl(
                "encrypt_native", {"input_path": source, "output_path": path}),
            "granular.encrypt_dctl_native": lambda path: g_resolve_211.encrypt_dctl_native(source, path),
        }
        with mock.patch.object(server, "_resolve_safe_dir", lambda path: path), \
                mock.patch.object(g_resolve_211, "_resolve_safe_dir", lambda path: path):
            for label, call in calls.items():
                with self.subTest(tool=label):
                    self.assertRefused(call(os.path.join(self.outside, "deep", "look.dctle")))
                    self.assertEqual(os.listdir(self.outside), [])
                    target = os.path.join(self.root, "look.dctle")
                    self.assertTrue(call(target)["success"])
                    self.assertEqual(self._read(target), "exported")
                    os.unlink(target)
                    self.fake.written.clear()


if __name__ == "__main__":
    unittest.main()
