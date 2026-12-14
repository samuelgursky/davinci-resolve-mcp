"""Whose Resolve supplies the scripting library and module this server loads.

Both are loaded into this process: a native library and a Python module. On a
machine with several accounts, anyone can run a program called Resolve, and
anyone can fill a folder they own. So a process counts only when the current
user runs it, and a file counts only when nobody but the user, root or an
administrator could have put it there.

The process list and file ownership are fakes. No Resolve is contacted.
"""

from __future__ import annotations

import ast
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import install  # noqa: E402
from scripts import doctor  # noqa: E402
from src.utils import platform as platform_utils  # noqa: E402
from src.utils import resolve_runtime as rr  # noqa: E402

ME = os.getuid() if hasattr(os, "getuid") else 501
#: No account has this id, so it is neither root, nor this user, nor an administrator.
STRANGER = 987654

REAL_LSTAT = os.lstat


def _touch(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return str(path)


def _bundle(root: Path, name: str = "DaVinci Resolve.app") -> tuple[str, str]:
    """A macOS app on disk. Returns (executable, scripting library)."""
    contents = root / name / "Contents"
    return (_touch(contents / "MacOS" / "Resolve"),
            _touch(contents / "Libraries" / "Fusion" / "fusionscript.so"))


def _ps(*processes: tuple[int, int, str]):
    """A `ps` that knows (pid, uid, command line) and answers the columns it is asked for."""
    def run(argv, *args, **kwargs):
        columns = argv[-1]
        rows = []
        for pid, uid, command in processes:
            values = {"pid": pid, "uid": uid, "comm": command.split(" -")[0], "args": command}
            rows.append(" ".join(str(values[column.strip("=")]) for column in columns.split(",")))
        return mock.Mock(returncode=0, stdout="\n".join(rows) + "\n")
    return run


def _ownership(changes: dict[str, dict[str, int]]):
    """Report another owner (`uid`) or extra permission bits (`mode`) for the named paths."""
    def lstat(path, *args, **kwargs):
        real = REAL_LSTAT(path, *args, **kwargs)
        change = changes.get(os.fspath(path))
        if change is None or stat.S_ISLNK(real.st_mode):
            return real
        fields = list(real)[:10]
        fields[0] |= change.get("mode", 0)
        fields[4] = change.get("uid", fields[4])
        return os.stat_result(fields)
    return mock.patch.object(os, "lstat", lstat)


class _TempFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))


@unittest.skipIf(os.name == "nt", "process owners and POSIX file owners do not exist on Windows")
class RunningResolveOwnerTest(_TempFolder):
    def _lib(self, *processes):
        with mock.patch.object(rr.platform, "system", return_value="Darwin"), \
                mock.patch.object(rr.subprocess, "run", side_effect=_ps(*processes)):
            return rr.running_resolve_lib()

    def test_another_users_resolve_is_ignored(self):
        exe, _ = _bundle(self.tmp)
        self.assertIsNone(self._lib((10, STRANGER, exe)))

    def test_our_own_is_used_even_when_another_users_is_listed_first(self):
        theirs, _ = _bundle(self.tmp / "theirs")
        ours, our_lib = _bundle(self.tmp / "ours")
        self.assertEqual(self._lib((10, STRANGER, theirs), (11, ME, ours + " -nogui")), our_lib)

    def test_both_installs_on_one_machine_are_found(self):
        for folder in ("installer/DaVinci Resolve", "store"):
            exe, lib = _bundle(self.tmp / folder)
            self.assertEqual(self._lib((10, ME, exe)), lib, folder)

    def test_a_process_whose_owner_cannot_be_read_is_not_used(self):
        exe, _ = _bundle(self.tmp)
        answer = _ps((10, ME, exe))

        def run(argv, *args, **kwargs):
            if "uid" in argv[-1]:
                raise OSError("no such column")
            return answer(argv)

        with mock.patch.object(rr.platform, "system", return_value="Darwin"), \
                mock.patch.object(rr.subprocess, "run", side_effect=run):
            self.assertIsNone(rr.running_resolve_lib())

    def test_our_process_running_a_strangers_file_is_not_used(self):
        exe, lib = _bundle(self.tmp)
        with _ownership({lib: {"uid": STRANGER}}):
            self.assertIsNone(self._lib((10, ME, exe)))

    def test_another_users_resolve_still_counts_as_running(self):
        """Whether one is up decides whether a second may be launched. That must not change."""
        exe, _ = _bundle(self.tmp)
        with mock.patch.object(rr.platform, "system", return_value="Darwin"), \
                mock.patch.object(rr.subprocess, "run", side_effect=_ps((10, STRANGER, exe))):
            self.assertTrue(rr.runtime_mode()["running"])


class WindowsProcessTest(_TempFolder):
    """Windows hides another account's command line from an ordinary user."""

    def _lib(self, command_line):
        exe = _touch(self.tmp / "Resolve.exe")
        _touch(self.tmp / "fusionscript.dll")
        row = "\t".join(("7", "Resolve.exe", exe, command_line.format(exe=exe)))

        def run(argv, *args, **kwargs):
            if argv[0] == "wmic":
                raise FileNotFoundError(2, "not found: wmic")
            return mock.Mock(returncode=0, stdout=row)

        with mock.patch.object(rr.platform, "system", return_value="Windows"), \
                mock.patch.object(rr.subprocess, "run", side_effect=run):
            return rr.running_resolve_lib()

    def test_a_process_with_a_hidden_command_line_supplies_nothing(self):
        self.assertIsNone(self._lib(""))

    def test_a_process_we_can_read_supplies_the_library(self):
        self.assertEqual(self._lib('"{exe}"'), str(self.tmp / "fusionscript.dll"))


@unittest.skipIf(os.name == "nt", "POSIX file owners do not exist on Windows")
class KnownFolderOwnerTest(_TempFolder):
    """The fixed install folders, looked at when no Resolve is running."""

    def _lib(self, *libs, changes=None):
        with mock.patch.object(rr, "running_resolve_lib", return_value=None), \
                mock.patch.object(platform_utils, "_macos_lib_candidates", return_value=list(libs)), \
                _ownership(changes or {}):
            return platform_utils.discover_scripting_lib("darwin")

    def test_a_strangers_install_is_passed_over_for_the_next(self):
        _, first = _bundle(self.tmp / "first")
        _, second = _bundle(self.tmp / "second")
        self.assertEqual(self._lib(first, second, changes={first: {"uid": STRANGER}}), second)

    def test_a_folder_on_the_way_owned_by_a_stranger_is_refused(self):
        _, lib = _bundle(self.tmp / "install")
        self.assertIsNone(self._lib(lib, changes={str(self.tmp / "install"): {"uid": STRANGER}}))

    def test_what_anyone_can_write_to_is_refused(self):
        _, lib = _bundle(self.tmp / "install")
        for path in (lib, os.path.dirname(lib), str(self.tmp / "install")):
            self.assertIsNone(self._lib(lib, changes={path: {"mode": 0o002}}), path)

    def test_a_shared_folder_that_protects_its_entries_is_accepted_further_up(self):
        """`/tmp` is like this: anyone may add, nobody may replace what is not theirs."""
        _, lib = _bundle(self.tmp / "install")
        sticky = {"mode": 0o002 | stat.S_ISVTX}
        self.assertEqual(self._lib(lib, changes={str(self.tmp): sticky}), lib)
        self.assertIsNone(self._lib(lib, changes={os.path.dirname(lib): sticky}))

    def test_a_link_to_a_strangers_file_is_refused(self):
        _, theirs = _bundle(self.tmp / "theirs")
        link = self.tmp / "fusionscript.so"
        link.symlink_to(theirs)
        self.assertIsNone(self._lib(str(link), changes={theirs: {"uid": STRANGER}}))

    def test_root_and_administrators_are_accepted_owners(self):
        """The installer leaves root; dragging the app into place leaves the administrator.

        Group-write is accepted too: the macOS installer sets it on its own folder.
        """
        import grp
        import pwd
        _, lib = _bundle(self.tmp / "install")
        installed = {str(self.tmp / "install"): {"uid": 0, "mode": 0o020}, lib: {"uid": 0}}
        self.assertEqual(self._lib(lib, changes=installed), lib)

        account = mock.Mock(pw_name="operator", pw_gid=20)
        admin_gid = 80
        with mock.patch.object(pwd, "getpwuid", return_value=account), \
                mock.patch.object(grp, "getgrnam", return_value=mock.Mock(gr_gid=admin_gid)):
            for groups, expected in (([20, admin_gid], lib), ([20], None)):
                with mock.patch.object(os, "getgrouplist", return_value=groups):
                    self.assertEqual(self._lib(lib, changes={lib: {"uid": STRANGER}}), expected, groups)


@unittest.skipIf(os.name == "nt", "POSIX file owners do not exist on Windows")
class ScriptingFolderOwnerTest(_TempFolder):
    """Developer/Scripting holds a Python module that is imported."""

    def _scripting(self, name):
        module = _touch(self.tmp / name / "Developer" / "Scripting" / "Modules" / "DaVinciResolveScript.py")
        return str(Path(module).parent.parent), module

    def _api(self, *candidates, changes=None):
        with mock.patch.object(platform_utils, "scripting_api_candidates", return_value=list(candidates)), \
                _ownership(changes or {}):
            return platform_utils.discover_scripting_api("darwin")

    def test_a_strangers_module_is_passed_over_for_the_next(self):
        first, module = self._scripting("first")
        second, _ = self._scripting("second")
        self.assertEqual(self._api(first, second, changes={module: {"uid": STRANGER}}), second)

    def test_a_module_anyone_can_write_is_refused(self):
        folder, module = self._scripting("install")
        for path in (module, os.path.dirname(module)):
            self.assertIsNone(self._api(folder, changes={path: {"mode": 0o002}}), path)

    def test_an_empty_folder_of_a_strangers_is_refused(self):
        folder = self.tmp / "husk"
        folder.mkdir()
        self.assertIsNone(self._api(str(folder), changes={str(folder): {"uid": STRANGER}}))

    def test_the_installers_own_open_folder_further_up_is_accepted(self):
        """Blackmagic's macOS installer leaves `/Library/.../DaVinci Resolve` open to all."""
        folder, module = self._scripting("DaVinci Resolve")
        vendor = str(self.tmp / "DaVinci Resolve")
        changes = {vendor: {"uid": 0, "mode": 0o022}, module: {"uid": 0}}
        self.assertEqual(self._api(folder, changes=changes), folder)

    def test_a_folder_a_stranger_put_into_that_open_folder_is_refused(self):
        folder, _ = self._scripting("DaVinci Resolve")
        vendor = str(self.tmp / "DaVinci Resolve")
        changes = {vendor: {"uid": 0, "mode": 0o022},
                   os.path.join(vendor, "Developer"): {"uid": STRANGER}}
        self.assertIsNone(self._api(folder, changes=changes))


@unittest.skipIf(os.name == "nt", "POSIX file owners do not exist on Windows")
class ResolvedPathsTrustTest(_TempFolder):
    """get_resolve_paths(), whose answer the server puts on sys.path and in the environment."""

    def setUp(self):
        super().setUp()
        _, self.lib = _bundle(self.tmp / "app")
        module = _touch(self.tmp / "Scripting" / "Modules" / "DaVinciResolveScript.py")
        self.api = str(Path(module).parent.parent)

    def _paths(self, changes, *, others=(), env=None):
        base = {key: value for key, value in os.environ.items()
                if key not in ("RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB")}
        with mock.patch.object(platform_utils, "get_platform", return_value="darwin"), \
                mock.patch.object(platform_utils, "_default_resolve_paths",
                                  return_value=(self.api, self.lib)), \
                mock.patch.object(platform_utils, "scripting_api_candidates", return_value=[self.api]), \
                mock.patch.object(platform_utils, "_macos_lib_candidates", return_value=[self.lib, *others]), \
                mock.patch.object(rr, "running_resolve_lib", return_value=None), \
                mock.patch.dict(os.environ, {**base, **(env or {})}, clear=True), \
                _ownership(changes):
            return platform_utils.get_resolve_paths()

    def test_a_normal_install_is_used(self):
        paths = self._paths({self.lib: {"uid": 0}, self.api: {"uid": 0}})
        self.assertEqual((paths["lib_path"], paths["api_path"]), (self.lib, self.api))

    def test_a_refused_library_cannot_be_loaded_through_the_module_either(self):
        """Blackmagic's module loads the default library by itself when the one it is
        given fails, so refusing the library has to keep the module away as well."""
        with self.assertLogs(level="WARNING") as logs:
            paths = self._paths({self.lib: {"uid": STRANGER}})
        for name, path in paths.items():
            self.assertFalse(os.path.lexists(path), name)
            self.assertTrue(os.path.isabs(path), name)
        self.assertIn(self.lib, "".join(logs.output))
        self.assertIn("RESOLVE_SCRIPT_LIB", "".join(logs.output))

    def test_a_refused_default_gives_way_to_another_install(self):
        _, other = _bundle(self.tmp / "other")
        paths = self._paths({self.lib: {"uid": STRANGER}}, others=[other])
        self.assertEqual((paths["lib_path"], paths["api_path"]), (other, self.api))

    def test_a_refused_scripting_folder_is_not_put_on_the_import_path(self):
        module = os.path.join(self.api, "Modules", "DaVinciResolveScript.py")
        for path in (self.api, module):
            paths = self._paths({path: {"uid": STRANGER}})
            self.assertEqual(paths["lib_path"], self.lib, path)
            self.assertFalse(os.path.lexists(paths["modules_path"]), path)

    def test_a_refusal_survives_being_written_to_the_environment_and_read_back(self):
        """The server exports what it gets, and later lookups read that as an override."""
        stranger = {self.lib: {"uid": STRANGER}}
        first = self._paths(stranger)
        env = {"RESOLVE_SCRIPT_LIB": first["lib_path"], "RESOLVE_SCRIPT_API": first["api_path"]}
        self.assertEqual(self._paths(stranger, env=env), first)

    def test_what_the_operator_names_is_used_whoever_owns_it(self):
        env = {"RESOLVE_SCRIPT_LIB": self.lib, "RESOLVE_SCRIPT_API": self.api}
        paths = self._paths({self.lib: {"uid": STRANGER}, self.api: {"uid": STRANGER, "mode": 0o002}}, env=env)
        self.assertEqual((paths["lib_path"], paths["api_path"]), (self.lib, self.api))


@unittest.skipIf(os.name == "nt", "POSIX file owners do not exist on Windows")
class DoctorProbeTest(_TempFolder):
    """The diagnostic imports the same module and library, in a child process."""

    def _probe(self, changes, env=None):
        _, lib = _bundle(self.tmp)
        module = _touch(self.tmp / "Scripting" / "Modules" / "DaVinciResolveScript.py")
        answer = mock.Mock(returncode=0, stdout='{"import_ok": true}', stderr="")
        base = {key: value for key, value in os.environ.items() if not key.startswith("RESOLVE_SCRIPT_")}
        with mock.patch.object(doctor, "RESOLVE_LIB", Path(lib)), \
                mock.patch.object(doctor, "RESOLVE_MODULES", Path(module).parent), \
                mock.patch.object(doctor, "PYTHON", Path(sys.executable)), \
                mock.patch.object(doctor.subprocess, "run", return_value=answer) as run, \
                mock.patch.dict(os.environ, {**base, **(env or {})}, clear=True), \
                _ownership({{"lib": lib, "module": module}[name]: change for name, change in changes.items()}):
            return doctor.resolve_probe(), run.called

    def test_a_strangers_install_is_reported_and_not_imported(self):
        for name in ("lib", "module"):
            probe, started = self._probe({name: {"uid": STRANGER}})
            self.assertFalse(started, name)
            self.assertIn("another user", probe["error"])

    def test_a_normal_install_and_one_the_operator_names_are_probed(self):
        probe, started = self._probe({})
        self.assertTrue(probe["import_ok"] and started)
        _, started = self._probe({"lib": {"uid": STRANGER}}, env={"RESOLVE_SCRIPT_LIB": "named"})
        self.assertTrue(started)


#: The only places that may read the machine-wide process list. It names every
#: user's processes, so a path taken from it is not to be loaded or run;
#: `running_resolve_lib` is the one reader that checks the owner first.
PROCESS_LIST_READERS = {
    "src/utils/resolve_runtime.py": {
        "_process_lines", "_resolve_rows", "resolve_processes", "running_resolve_lib", "runtime_mode",
        "running_pids",          # process ids only
        "relaunch_command"},     # this user's process only, and the file passes the owner check
    "src/utils/launched_resolve.py": {"resolve_pids"},   # process ids only
    "src/utils/running_servers.py": {"without_entry"},   # this user's only, and the path is only shown
    "scripts/doctor.py": {"_discovered_default"},        # prints where the app is
    "scripts/resolve_headless.py": {"stop"},         # is any still up
}
PROCESS_LIST_NAMES = {"_process_table", "_process_lines", "_resolve_rows", "resolve_processes"}


class ProcessListReadersGuard(unittest.TestCase):
    def test_no_new_code_takes_paths_from_the_machine_wide_process_list(self):
        found = {}
        for folder in ("src", "scripts"):
            for path in sorted((PROJECT_ROOT / folder).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for function in ast.walk(tree):
                    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    for node in ast.walk(function):
                        if isinstance(node, ast.Call):
                            name = getattr(node.func, "attr", getattr(node.func, "id", None))
                            if name in PROCESS_LIST_NAMES:
                                found.setdefault(path.relative_to(PROJECT_ROOT).as_posix(), set()).add(function.name)
        self.assertEqual(found, PROCESS_LIST_READERS,
                         "to find the running Resolve's library, call running_resolve_lib()")


@unittest.skipIf(os.name == "nt", "POSIX ownership")
class SetupWritesOnlyTrustedPaths(unittest.TestCase):
    """Setup puts what it finds into a client's config, where it counts as the user's own choice."""

    def test_a_default_location_filled_by_someone_else_is_passed_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            lib = _touch(root / "planted" / "fusionscript.so")
            module = _touch(root / "planted" / "Modules" / "DaVinciResolveScript.py")
            table = {"api": [str(root / "planted")], "lib": [lib]}
            found = {"discover_scripting_lib": mock.Mock(return_value=None),
                     "discover_scripting_api": mock.Mock(return_value=None)}
            clean = {k: v for k, v in os.environ.items() if not k.startswith("RESOLVE_SCRIPT_")}
            with mock.patch.object(install, "RESOLVE_PATHS", {install.SYSTEM: table, "Linux": table}), \
                    mock.patch.multiple(platform_utils, **found), mock.patch.dict(os.environ, clean, clear=True):
                self.assertEqual(install.find_resolve_paths(), (str(root / "planted"), lib))
                with _ownership({lib: {"uid": STRANGER}, module: {"uid": STRANGER}}):
                    self.assertEqual(install.find_resolve_paths(), (None, None))


if __name__ == "__main__":
    unittest.main()
