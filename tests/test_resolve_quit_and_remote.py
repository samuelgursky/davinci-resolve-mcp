"""Quitting and restarting Resolve, and a configured remote Resolve.

Quit drops unsaved work, and it used to ask the wrong object to save (Project has no
SaveProject), then report success without looking at the process. Restart slept for five
seconds and started whichever install came first in a list. And when a configured remote
Resolve did not answer, the tools went on to use one on this machine.

Every process function is faked: no test here can reach a real Resolve.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

import src.server as s
from src import analysis_dashboard as dashboard
from src.granular import common, resolve_control
from src.utils import app_control, resolve_acquire, resolve_connection, resolve_runtime
from src.utils import platform as resolve_platform
from tests.fake_project_manager import UNTITLED, FakeProjectManager, FakeResolve

EXE = "/Applications/Other/DaVinci Resolve.app/Contents/MacOS/Resolve"
BUNDLE = "/Applications/Other/DaVinci Resolve.app"


def row(pid, args=EXE):
    return {"pid": pid, "comm": args.split(" -nogui")[0], "args": args}


class _Processes(unittest.TestCase):
    """A process list, a clock, and a Resolve whose Quit can remove its own process."""

    def setUp(self):
        self.rows = [row(41)]
        self.ours = lambda rows: rows
        self.trusted = True
        self.now = 0.0
        self.launched = []
        self.pm = FakeProjectManager()
        self.resolve = FakeResolve(self.pm)
        self.resolve.on_quit = lambda: setattr(self, "rows", [r for r in (self.rows or []) if r["pid"] != 41])
        self.after_launch = [row(99)]
        patches = [
            mock.patch.object(resolve_runtime, "_resolve_rows", side_effect=lambda: self.rows),
            mock.patch.object(resolve_runtime, "_our_rows", side_effect=lambda rows: self.ours(rows)),
            mock.patch.object(resolve_runtime, "distrust_reason",
                              side_effect=lambda path: None if self.trusted else "owned by someone else"),
            mock.patch.object(app_control.time, "sleep", side_effect=self._sleep),
            mock.patch.object(app_control.time, "monotonic", side_effect=lambda: self.now),
            mock.patch.object(app_control, "launch_detached", side_effect=self._launch),
            mock.patch("subprocess.run", side_effect=AssertionError("ran a command")),
            mock.patch.object(app_control.platform, "system", return_value="Darwin"),
            mock.patch.object(app_control.os.path, "exists", return_value=True),
            mock.patch.object(s, "get_resolve", return_value=self.resolve),
            mock.patch.object(resolve_control, "get_resolve", return_value=self.resolve),
            mock.patch.object(resolve_control, "_try_connect", return_value=self.resolve, create=True),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("RESOLVE_SCRIPT_HOST", None)
        os.environ.pop("DAVINCI_RESOLVE_BRIDGE", None)

    def _sleep(self, seconds):
        self.now += seconds

    def _launch(self, command):
        self.launched.append(command)
        self.rows = [*(self.rows or []), *self.after_launch]


def _ok(result):
    return "success" in result.lower() if isinstance(result, str) else bool(result.get("success"))


QUITS = (("compound", lambda: s.resolve_control("quit")), ("quit_app", lambda: resolve_control.quit_app()),
         ("quit_resolve", lambda: resolve_control.quit_resolve()), ("restart", lambda: resolve_control.restart_app()))


class QuitTest(_Processes):
    def each(self, prepare, check, calls=QUITS):
        for label, call in calls:
            with self.subTest(tool=label):
                self.doCleanups()
                self.setUp()
                prepare()
                check(call())

    def test_it_saves_before_quitting(self):
        def check(result):
            self.assertTrue(_ok(result), result)
            self.assertEqual((self.pm.lost, self.resolve.quits), ([], 1))
            self.assertLess(self.pm.log.index("SaveProject"), self.pm.log.index("Quit"))
        self.each(lambda: None, check)

    def test_restart_discards_the_previous_render_folder(self):
        with mock.patch.object(app_control.render_target, "forget_targets") as forget:
            self.assertTrue(_ok(resolve_control.restart_app()))
        forget.assert_called_once()

    def test_it_does_not_quit_when_the_work_cannot_be_saved(self):
        for key, answer in (("SaveProject", False), ("SaveProject", None), ("SaveProject", RuntimeError("gone")),
                            ("GetCurrentProject", RuntimeError("gone")), ("Project.GetName", None),
                            ("Project.IsRenderingInProgress", True), ("Project.IsRenderingInProgress", None)):
            def check(result):
                self.assertFalse(_ok(result), result)
                self.assertEqual((self.resolve.quits, self.launched), (0, []))
            with self.subTest(fails=key, answer=answer):
                self.each(lambda: self.pm.fail.update({key: answer}), check)

    def test_it_does_not_quit_on_a_never_saved_project(self):
        def prepare():
            self.resolve.manager = self.pm = FakeProjectManager(UNTITLED)

        def check(result):
            self.assertFalse(_ok(result), result)
            self.assertEqual((self.resolve.quits, self.pm.calls["SaveProject"]), (0, 0))
        self.each(prepare, check)

    def _untitled(self, **kwargs):
        self.resolve.manager = self.pm = FakeProjectManager(UNTITLED, **kwargs)

    def test_the_refusal_names_the_way_to_discard(self):
        self._untitled()
        self.assertIn("discard_untitled", str(s.resolve_control("quit")))
        self._untitled()
        self.assertIn("save_project=False", resolve_control.quit_app())
        self._untitled()
        self.assertIn("save_project=False", str(resolve_control.quit_resolve()))

    def test_an_unsaved_untitled_project_is_discarded_when_confirmed(self):
        self._untitled()
        asked = s.resolve_control("quit", {"discard_untitled": True})
        self.assertEqual(asked.get("status"), "confirmation_required", asked)
        self.assertEqual(self.resolve.quits, 0)
        self.assertEqual(asked["preview"]["project"], UNTITLED)
        done = s.resolve_control("quit", {"discard_untitled": True, "confirm_token": asked["confirm_token"]})
        self.assertTrue(done.get("success"), done)
        self.assertEqual((self.resolve.quits, self.pm.calls["SaveProject"]), (1, 0))
        self.assertEqual(done["discarded_project"], UNTITLED)

    def test_the_confirmation_is_for_the_contents_it_showed(self):
        self._untitled()
        asked = s.resolve_control("quit", {"discard_untitled": True})
        self.pm.fail["Project.GetTimelineCount"] = 3
        refused = s.resolve_control("quit", {"discard_untitled": True, "confirm_token": asked["confirm_token"]})
        self.assertFalse(_ok(refused), refused)
        self.assertEqual(self.resolve.quits, 0)

    def test_discard_is_refused_unless_the_project_is_unsaved_and_untitled(self):
        def saved_under_that_name():
            self._untitled()
            self.pm.saved[UNTITLED] = self.pm.open

        def list_unreadable(answer):
            def prepare():
                self._untitled()
                self.pm.fail["GetProjectListInCurrentFolder"] = answer
            return prepare

        def rendering():
            self._untitled()
            self.pm.open.rendering = True
        for label, prepare in (("named", lambda: None), ("saved", saved_under_that_name),
                               ("no list", list_unreadable(None)), ("list fails", list_unreadable(RuntimeError("x"))),
                               ("rendering", rendering)):
            for token in ({}, {"confirm_token": "made-up"}):
                with self.subTest(label, token=token):
                    self.doCleanups()
                    self.setUp()
                    prepare()
                    result = s.resolve_control("quit", {"discard_untitled": True, **token})
                    self.assertFalse(_ok(result), result)
                    self.assertNotIn("confirm_token", result)
                    self.assertEqual((self.resolve.quits, self.pm.lost), (0, []))

    def test_a_flag_that_is_not_true_discards_nothing(self):
        for value in (False, "false", None, "perhaps"):
            with self.subTest(value=value):
                self._untitled()
                self.assertFalse(_ok(s.resolve_control("quit", {"discard_untitled": value})))
                self.assertEqual(self.resolve.quits, 0)

    def test_a_resolve_that_stays_is_not_a_success(self):
        """Resolve can answer Quit with a dialog. It is left running, and nothing is killed."""
        def check(result):
            self.assertFalse(_ok(result), result)
            self.assertIn("still running", str(result))
            self.assertEqual(self.launched, [])
            self.assertLess(self.now, 120)
        self.each(lambda: setattr(self.resolve, "on_quit", lambda: None), check)

    def test_a_connection_that_drops_during_quit_is_not_a_failure(self):
        def prepare():
            gone = self.resolve.on_quit

            def drop():
                gone()
                raise RuntimeError("connection lost")
            self.resolve.on_quit = drop
        self.each(prepare, lambda result: self.assertTrue(_ok(result), result))

    def test_an_unreadable_process_list_is_reported(self):
        result = None
        self.rows = None
        result = s.resolve_control("quit")
        self.assertTrue(result["success"])
        self.assertIsNone(result["exited"])

    def test_the_documented_flags_still_work(self):
        self.pm.fail["SaveProject"] = False
        self.assertTrue(_ok(resolve_control.quit_app(save_project=False)))
        self.assertEqual((self.resolve.quits, self.pm.calls["SaveProject"]), (1, 0))
        self.doCleanups()
        self.setUp()
        self.pm.fail["SaveProject"] = False
        self.assertTrue(_ok(resolve_control.quit_app(force=True)))
        self.assertEqual(self.resolve.quits, 1)


class RestartTest(_Processes):
    def test_it_waits_for_the_old_one_and_starts_the_same_install(self):
        self.assertTrue(_ok(resolve_control.restart_app()))
        self.assertEqual(self.launched, [["open", BUNDLE]])
        resolve_control._try_connect.assert_called()

    def test_a_headless_resolve_comes_back_headless(self):
        self.rows = [row(41, EXE + " -nogui")]
        self.after_launch = [row(99, EXE + " -nogui")]
        self.assertTrue(_ok(resolve_control.restart_app()))
        self.assertEqual(self.launched, [[EXE, "-nogui"]])

    def test_it_does_not_start_on_a_guess(self):
        for rows in (None, [], [row(41), row(42)], [{"pid": 41, "comm": EXE, "args": None}], [row(41, "Resolve")]):
            with self.subTest(rows=rows):
                self.doCleanups()
                self.setUp()
                self.rows = rows
                self.assertFalse(_ok(resolve_control.restart_app()))
                self.assertEqual((self.resolve.quits, self.launched), (0, []))

    def test_it_does_not_start_a_program_of_another_account(self):
        for change in ({"ours": lambda rows: []}, {"trusted": False}):
            self.doCleanups()
            self.setUp()
            self.__dict__.update(change)
            self.assertFalse(_ok(resolve_control.restart_app()))
            self.assertEqual((self.resolve.quits, self.launched), (0, []))

    def test_another_install_answering_is_not_a_success(self):
        self.after_launch = [row(99, "/Applications/DaVinci Resolve.app/Contents/MacOS/Resolve")]
        self.assertFalse(_ok(resolve_control.restart_app()))

    def test_a_resolve_that_never_answers_is_not_a_success(self):
        resolve_control._try_connect.return_value = None
        self.assertFalse(_ok(resolve_control.restart_app()))

    def test_a_remote_resolve_is_not_restarted_here(self):
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "suite-2"}):
            self.assertFalse(_ok(resolve_control.restart_app()))
        self.assertEqual((self.resolve.quits, self.launched), (0, []))


class DeadRemoteTest(unittest.TestCase):
    """A configured remote that does not answer: nothing on this machine is used instead."""

    def setUp(self):
        self.module = mock.Mock()
        self.module.scriptapp.return_value = None
        self.bridge = mock.Mock(ENV_ENABLE="DAVINCI_RESOLVE_BRIDGE", BridgeUnavailable=RuntimeError,
                                BridgeCallError=ValueError)
        self.bridge.bridge_enabled.return_value = False
        self.env = {"RESOLVE_SCRIPT_HOST": "suite-2"}

    def acquire(self, server, env):
        local = {"rows": mock.Mock(return_value=[]), "launch": mock.Mock()}
        clean = {k: v for k, v in os.environ.items() if k not in ("RESOLVE_SCRIPT_HOST", "DAVINCI_RESOLVE_BRIDGE")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                mock.patch.object(server, "dvr_script", self.module), \
                mock.patch.object(server, "resolve", None), \
                mock.patch.object(resolve_connection, "bridge_client", self.bridge), \
                mock.patch.object(resolve_runtime, "_resolve_rows", local["rows"]), \
                mock.patch.object(resolve_runtime, "launch_command", return_value=["resolve"]), \
                mock.patch.object(server, "launch_detached", local["launch"]), \
                mock.patch.object(server, "_is_resolve_handle_live", side_effect=bool), \
                mock.patch.object(server, "_try_connect", getattr(server, "_try_connect_unpatched", server._try_connect)), \
                mock.patch.object(server, "resolve_is_running",
                                  getattr(server, "_resolve_is_running_unpatched", server.resolve_is_running)), \
                mock.patch.object(server.time, "sleep"):
            handle, launch = resolve_acquire.decide(server)
            direct = getattr(server, "_launch_resolve_unpatched", server._launch_resolve)()
            message = s._not_connected_error() if server is s else None
        return handle, launch, direct, message, local

    def test_nothing_local_is_called(self):
        for server in (s, common):
            for module in (self.module, None):
                with self.subTest(server=server.__name__, module=bool(module)):
                    self.bridge.reset_mock()
                    self.module = module
                    handle, launch, direct, message, local = self.acquire(server, self.env)
                    self.assertEqual((handle, launch, bool(direct)), (None, False, False))
                    self.bridge.connect.assert_not_called()
                    local["launch"].assert_not_called()
                    if message:
                        self.assertIn("suite-2", message["error"]["message"])

    def test_every_direct_call_named_the_remote(self):
        self.acquire(s, self.env)
        for call in self.module.scriptapp.call_args_list:
            self.assertEqual(call.args[:2], ("Resolve", "suite-2"))

    def test_without_a_remote_the_local_ways_still_work(self):
        for env in ({}, {"RESOLVE_SCRIPT_HOST": "127.0.0.1"}, {"RESOLVE_SCRIPT_HOST": "localhost"},
                    {"RESOLVE_SCRIPT_HOST": " "}):
            with self.subTest(env=env):
                self.bridge.reset_mock()
                self.bridge.connect.side_effect = RuntimeError("no bridge")
                _, launch, direct, _, local = self.acquire(s, env)
                self.assertTrue(launch)
                self.bridge.connect.assert_called()
                local["launch"].assert_called()

    def test_the_panel_names_the_remote(self):
        with mock.patch.dict(os.environ, self.env):
            self.assertIn("suite-2", dashboard._not_connected_message(False))
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": ""}):
            self.assertIn("External scripting", dashboard._not_connected_message(False))

    def test_a_bridge_that_fails_a_call_is_no_resolve(self):
        self.bridge.connect.side_effect = ValueError("bridge_timeout")
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": ""}), \
                mock.patch.object(resolve_connection, "bridge_client", self.bridge):
            self.assertIsNone(resolve_connection.connect_resolve(self.module))


class ProcessReadingTest(unittest.TestCase):
    def rows(self, system, *outputs):
        with mock.patch.object(resolve_runtime.platform, "system", return_value=system), \
                mock.patch.object(resolve_runtime.subprocess, "run", side_effect=[
                    mock.Mock(returncode=0, stdout=out) for out in outputs]):
            return resolve_runtime._resolve_rows(), None

    def test_a_windows_resolve_that_hides_its_command_line_is_running(self):
        """WMIC was asked for the command line only, which an elevated Resolve withholds."""
        out = "\r\r\n\r\r\nCommandLine=\r\r\nExecutablePath=\r\r\nName=Resolve.exe\r\r\nProcessId=4242\r\r\n\r\r\n"
        rows, _ = self.rows("Windows", out)
        self.assertEqual([r["pid"] for r in rows], [4242])
        self.assertIn("ProcessId", " ".join(resolve_runtime.WINDOWS_PROCESS_READERS[0][0]))

    def test_windows_rows_keep_path_pid_and_flags(self):
        exe = r"D:\Apps\DaVinci Resolve\Resolve.exe"
        out = (f'CommandLine="{exe}" -nogui\r\r\nExecutablePath={exe}\r\r\nName=Resolve.exe\r\r\nProcessId=7\r\r\n'
               f'\r\r\nCommandLine="{exe}"\r\r\nExecutablePath={exe}\r\r\nName=Resolve.exe\r\r\nProcessId=8\r\r\n')
        rows, _ = self.rows("Windows", out)
        self.assertEqual([(r["pid"], r["comm"], r["args"]) for r in rows],
                         [(7, exe, f'"{exe}" -nogui'), (8, exe, f'"{exe}"')])

    def test_names_match_without_case_on_windows_only(self):
        with mock.patch.object(resolve_runtime.platform, "system", return_value="Windows"):
            self.assertTrue(resolve_runtime._is_resolve_command(r'"C:\DAVINCI RESOLVE\RESOLVE.EXE"'))
        with mock.patch.object(resolve_runtime.platform, "system", return_value="Linux"):
            self.assertFalse(resolve_runtime._is_resolve_command("/OPT/RESOLVE/BIN/RESOLVE"))

    def test_headless_is_the_flag_itself(self):
        with mock.patch.object(resolve_runtime.platform, "system", return_value="Linux"):
            for args, headless in (("/opt/resolve/bin/resolve -nogui", True),
                                   ("/opt/resolve/bin/resolve", False),
                                   ("/opt/resolve/bin/resolve /jobs/show-nogui-test.drp", False),
                                   ("/opt/resolve/bin/resolve --title=-nogui-ish", False)):
                with self.subTest(args=args), mock.patch.object(
                        resolve_runtime, "_resolve_rows", return_value=[{"pid": 1, "comm": None, "args": args}]):
                    self.assertEqual(resolve_runtime.runtime_mode()["headless"], headless)

    def test_a_mounted_drive_is_not_an_install_location_on_windows(self):
        kinds = {"C:\\": 3, "F:\\": 3, "Z:\\": 4, "E:\\": 2}
        with mock.patch.object(resolve_platform.os.path, "isdir", side_effect=lambda p: p in kinds), \
                mock.patch.object(resolve_platform, "_windows_drive_type", side_effect=lambda p: kinds[p]):
            found = "\n".join(resolve_platform._windows_lib_candidates())
        self.assertIn("F:\\", found)
        self.assertNotIn("Z:\\", found)
        self.assertNotIn("E:\\", found)


class GranularPageTest(_Processes):
    def test_switch_page_waits_for_playback_to_stop(self):
        with mock.patch.object(resolve_control._playback_guard, "playhead_moving",
                               return_value={"playing": True, "timecodes": ["1", "2"]}), \
                mock.patch.object(resolve_control, "open_page_serialized") as opened:
            self.assertIn("Playback is running", resolve_control.switch_page("color"))
            opened.assert_not_called()

    def test_switch_page_works_when_stopped(self):
        with mock.patch.object(resolve_control, "open_page_serialized", return_value=True) as opened:
            self.resolve.GetCurrentPage = lambda: "color"
            self.assertIn("Successfully", resolve_control.switch_page("color"))
            opened.assert_called_once_with(self.resolve, "color")


if __name__ == "__main__":
    unittest.main()
