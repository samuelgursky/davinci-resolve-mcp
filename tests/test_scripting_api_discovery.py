"""Where Developer/Scripting is, across Resolve versions, installs and platforms.

The scripting library was already found wherever Resolve was installed. The
scripting directory was one fixed path per platform, plus the macOS bundles.
A build that keeps it somewhere else (Windows has always used `Support`; a
macOS 21.2 install was reported with it there too), or a Resolve installed to
another drive or volume, was not found.

These tests build real directories in a temporary folder and describe other
platforms as text, so they say the same thing on every machine.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import install  # noqa: E402
from src.utils import platform as platform_utils  # noqa: E402

MAC_SYSTEM = "/Library/Application Support/Blackmagic Design/DaVinci Resolve"


def _scripting_dir(root: Path, *, whole: bool = True) -> str:
    """Make `root` a scripting directory; `whole` puts the module in it."""
    (root / "Modules").mkdir(parents=True)
    if whole:
        (root / "Modules" / "DaVinciResolveScript.py").write_text("", encoding="utf-8")
    return str(root)


class CandidateListTest(unittest.TestCase):
    """What is looked at, in what order. Nothing here touches the disk."""

    def test_macos_lists_both_system_spellings_then_the_install_then_the_bundles(self):
        lib = "/Volumes/Work/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
        candidates = platform_utils.scripting_api_candidates("darwin", lib_path=lib)
        self.assertEqual(candidates[:3], [
            MAC_SYSTEM + "/Developer/Scripting",
            MAC_SYSTEM + "/Support/Developer/Scripting",
            "/Volumes/Work/DaVinci Resolve.app/Contents/Resources/Developer/Scripting",
        ])
        # Compared with one kind of slash: the bundle entries are joined with
        # the host's separator, and this test also runs on Windows.
        listed = [candidate.replace("\\", "/") for candidate in candidates]
        for bundle in platform_utils._macos_bundles():
            self.assertIn(bundle + "/Contents/Resources/Developer/Scripting", listed)

    def test_windows_follows_the_environment_and_a_moved_install(self):
        env = {"PROGRAMDATA": r"E:\Data", "PROGRAMFILES": r"E:\Programs"}
        with mock.patch.dict(os.environ, env, clear=True):
            candidates = platform_utils.scripting_api_candidates(
                "windows", lib_path=r"D:\Apps\Resolve\fusionscript.dll")
        self.assertEqual(candidates, [
            r"E:\Data\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting",
            r"E:\Data\Blackmagic Design\DaVinci Resolve\Developer\Scripting",
            r"E:\Programs\Blackmagic Design\DaVinci Resolve\Developer\Scripting",
            r"D:\Apps\Resolve\Developer\Scripting",
            r"D:\Apps\Resolve\Support\Developer\Scripting",
        ])

    def test_windows_without_the_variable_still_names_the_usual_place(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            candidates = platform_utils.scripting_api_candidates("windows")
        self.assertEqual(candidates[0],
                         r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting")

    def test_linux_follows_the_library_in_each_layout_it_has_shipped_in(self):
        for lib in ("/data/resolve/libs/Fusion/fusionscript.so", "/data/resolve/libs/fusionscript.so",
                    "/data/resolve/bin/fusionscript.so"):
            candidates = platform_utils.scripting_api_candidates("linux", lib_path=lib)
            self.assertEqual(candidates[0], "/opt/resolve/Developer/Scripting")
            self.assertIn("/data/resolve/Developer/Scripting", candidates, lib)

    def test_no_candidate_is_listed_twice(self):
        # The default macOS library sits in the first bundle, so the directory
        # derived from it is also that bundle's own entry.
        lib = platform_utils._macos_lib_candidates()[0].replace("\\", "/")
        candidates = platform_utils.scripting_api_candidates("darwin", lib_path=lib)
        first_bundle = platform_utils._macos_bundles()[0] + "/Contents/Resources/Developer/Scripting"
        self.assertEqual(candidates.count(first_bundle), 1)
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_an_unknown_platform_has_nothing_to_look_at(self):
        self.assertEqual(platform_utils.scripting_api_candidates("plan9"), [])

    def test_everything_the_installer_names_the_server_also_looks_at(self):
        # Two lists of the same places drift. The installer's is the older one.
        windows_env = {"PROGRAMDATA": r"C:\ProgramData", "PROGRAMFILES": r"C:\Program Files"}
        for system, name in (("Darwin", "darwin"), ("Windows", "windows"), ("Linux", "linux")):
            table = install.RESOLVE_PATHS[system]
            with mock.patch.dict(os.environ, windows_env if name == "windows" else {}, clear=True), \
                    mock.patch.object(platform_utils.os.path, "expanduser", return_value="/home/{user}"):
                known = set(platform_utils.scripting_api_candidates(name, lib_path=table["lib"][0]))
            for listed in table["api"]:
                self.assertIn(listed, known, f"install.py names a {system} directory the server never checks")


class DiscoveryTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _discover(self, candidates):
        with mock.patch.object(platform_utils, "scripting_api_candidates", return_value=candidates):
            return platform_utils.discover_scripting_api("darwin")

    def test_the_first_candidate_that_exists_is_used(self):
        first = _scripting_dir(self.tmp / "first")
        second = _scripting_dir(self.tmp / "second")
        self.assertEqual(self._discover([str(self.tmp / "absent"), first, second]), first)

    def test_a_directory_with_the_module_beats_an_earlier_one_without(self):
        # An uninstall leaves the system-wide directory behind, empty.
        husk = _scripting_dir(self.tmp / "husk", whole=False)
        whole = _scripting_dir(self.tmp / "whole")
        self.assertEqual(self._discover([husk, whole]), whole)

    def test_with_no_module_anywhere_an_existing_directory_still_counts(self):
        husk = _scripting_dir(self.tmp / "husk", whole=False)
        self.assertEqual(self._discover([str(self.tmp / "absent"), husk]), husk)

    def test_nothing_found_is_none(self):
        self.assertIsNone(self._discover([str(self.tmp / "absent")]))
        self.assertIsNone(self._discover([]))


class ResolvedPathsTest(unittest.TestCase):
    """get_resolve_paths(), which is what the server and the bridge actually use."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB")}

    def _paths(self, *, system=(), bundles=(), platform_name="darwin"):
        """Resolve paths with this machine's own installs out of the picture."""
        with mock.patch.object(platform_utils, "get_platform", return_value=platform_name), \
                mock.patch.object(platform_utils, "_system_api_candidates", return_value=list(system)), \
                mock.patch.object(platform_utils, "_macos_api_candidates", return_value=list(bundles)), \
                mock.patch.object(platform_utils, "discover_scripting_lib", return_value=None), \
                mock.patch.dict(os.environ, self.env, clear=True):
            return platform_utils.get_resolve_paths()

    def _install_at(self, bundle: Path) -> str:
        lib = bundle / "Contents" / "Libraries" / "Fusion" / "fusionscript.so"
        lib.parent.mkdir(parents=True)
        lib.write_text("", encoding="utf-8")
        _scripting_dir(bundle / "Contents" / "Resources" / "Developer" / "Scripting")
        return str(lib)

    @unittest.skipIf(os.name == "nt", "builds a macOS bundle out of real folders, which needs POSIX paths")
    def test_a_resolve_on_another_volume_brings_its_scripting_directory(self):
        bundle = self.tmp / "Volumes" / "Work" / "DaVinci Resolve.app"
        self.env["RESOLVE_SCRIPT_LIB"] = self._install_at(bundle)
        paths = self._paths()
        expected = str(bundle / "Contents" / "Resources" / "Developer" / "Scripting")
        self.assertEqual(paths["api_path"], expected)
        self.assertEqual(paths["modules_path"], os.path.join(expected, "Modules"))

    @unittest.skipUnless(os.name == "nt", "builds a Windows install out of real folders, which needs Windows paths")
    def test_a_resolve_on_another_drive_brings_its_scripting_directory(self):
        root = self.tmp / "Apps" / "Resolve"
        root.mkdir(parents=True)
        (root / "fusionscript.dll").write_text("", encoding="utf-8")
        expected = _scripting_dir(root / "Developer" / "Scripting")
        self.env["RESOLVE_SCRIPT_LIB"] = str(root / "fusionscript.dll")
        self.assertEqual(self._paths(platform_name="windows")["api_path"], expected)

    @unittest.skipIf(os.name == "nt", "builds a Linux tree out of real folders, which needs POSIX paths")
    def test_a_resolve_outside_opt_brings_its_scripting_directory(self):
        root = self.tmp / "data" / "resolve"
        lib = root / "libs" / "Fusion" / "fusionscript.so"
        lib.parent.mkdir(parents=True)
        lib.write_text("", encoding="utf-8")
        expected = _scripting_dir(root / "Developer" / "Scripting")
        self.env["RESOLVE_SCRIPT_LIB"] = str(lib)
        self.assertEqual(self._paths(platform_name="linux")["api_path"], expected)

    def test_the_system_wide_directory_is_still_preferred_when_it_is_whole(self):
        system = _scripting_dir(self.tmp / "Library" / "Developer" / "Scripting")
        self.env["RESOLVE_SCRIPT_LIB"] = self._install_at(self.tmp / "DaVinci Resolve.app")
        self.assertEqual(self._paths(system=[system])["api_path"], system)

    def test_the_other_system_spelling_is_found(self):
        # The layout reported for macOS 21.2: under Support, as on Windows.
        absent = str(self.tmp / "Library" / "Developer" / "Scripting")
        under_support = _scripting_dir(self.tmp / "Library" / "Support" / "Developer" / "Scripting")
        self.assertEqual(self._paths(system=[absent, under_support])["api_path"], under_support)

    def test_an_explicit_directory_wins_and_the_modules_path_follows(self):
        system = _scripting_dir(self.tmp / "system")
        chosen = _scripting_dir(self.tmp / "chosen", whole=False)
        self.env["RESOLVE_SCRIPT_API"] = chosen
        paths = self._paths(system=[system])
        self.assertEqual(paths["api_path"], chosen)
        self.assertEqual(paths["modules_path"], os.path.join(chosen, "Modules"))

    def test_an_explicit_directory_that_is_not_there_is_ignored(self):
        system = _scripting_dir(self.tmp / "system")
        self.env["RESOLVE_SCRIPT_API"] = str(self.tmp / "gone")
        self.assertEqual(self._paths(system=[system])["api_path"], system)

    def test_with_nothing_on_the_machine_the_default_is_named(self):
        # The failure message has to name the place people expect to find it.
        self.assertEqual(self._paths()["api_path"], MAC_SYSTEM + "/Developer/Scripting")
        self.assertEqual(self._paths(platform_name="linux")["api_path"], "/opt/resolve/Developer/Scripting")


class InstallerFallbackTest(unittest.TestCase):

    def test_setup_finds_a_scripting_directory_its_own_table_does_not_name(self):
        dead = {key: {"api": ["/nonexistent/api"], "lib": ["/nonexistent/lib"]} for key in install.RESOLVE_PATHS}
        env = {key: value for key, value in os.environ.items()
               if key not in ("RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB")}
        with mock.patch.object(install, "RESOLVE_PATHS", dead), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(platform_utils, "discover_scripting_lib", return_value="/found/fusionscript.so"), \
                mock.patch.object(platform_utils, "discover_scripting_api",
                                  return_value="/found/Developer/Scripting") as lookup:
            api_path, lib_path = install.find_resolve_paths()
        self.assertEqual((api_path, lib_path), ("/found/Developer/Scripting", "/found/fusionscript.so"))
        # It is told where the library was found, so it can follow it.
        lookup.assert_called_once_with(lib_path="/found/fusionscript.so")

    def test_setup_keeps_what_its_table_finds(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = {key: {"api": [tmp], "lib": ["/nonexistent/lib"]} for key in install.RESOLVE_PATHS}
            env = {key: value for key, value in os.environ.items()
                   if key not in ("RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB")}
            with mock.patch.object(install, "RESOLVE_PATHS", table), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(platform_utils, "discover_scripting_lib", return_value=None), \
                    mock.patch.object(platform_utils, "discover_scripting_api") as lookup:
                api_path, _ = install.find_resolve_paths()
        self.assertEqual(api_path, tmp)
        lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
