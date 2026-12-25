"""close_dialog clicks Cancel in a dialog on the list, and in nothing else."""
import subprocess
import sys
import unittest
from unittest import mock

from src import server
from src.utils import resolve_dialog_close as close, resolve_ui_state

GONE = {"status": "ok", "windows": 1, "dialogs": []}


def _open(*titles):
    return {"status": "ok", "windows": 1 + len(titles), "dialogs": [{"title": t} for t in titles]}


def _cancel(answer="clicked", states=(GONE,), title="Preferences", pids=frozenset({4242}), code=0, stderr="",
            raises=None):
    run = mock.Mock(return_value=subprocess.CompletedProcess([], code, answer + "\n", stderr), side_effect=raises)
    left = list(states)
    read = mock.Mock(side_effect=lambda: left.pop(0) if len(left) > 1 else left[0])
    with mock.patch.object(close.time, "sleep"):
        return close.cancel(title, lambda: set(pids), run, read, wait=0.02), run, read


class ScriptTest(unittest.TestCase):
    def test_the_only_click_is_on_the_one_cancel_after_every_check(self):
        script = close._SCRIPT
        self.assertEqual(script.count("click item 1 of cancels"), 1)
        self.assertEqual(script.count("click "), 1)
        for verb in ("key code", "keystroke", "perform", "set value", "set frontmost", "AXPress"):
            self.assertNotIn(verb, script)
        before = script[:script.index("click item")]
        for check in ("if frontmost of p then return", 'if (count of windows of p) is 0 then return "no_window"', "(count of ds) > 1", "is not theTitle",
                      "(count of cancels) is not 1 or others is not 1"):
            self.assertIn(check, before)

    @unittest.skipUnless(sys.platform == "darwin", "osacompile is on macOS only")
    def test_it_compiles(self):
        done = subprocess.run(["osacompile", "-o", "/dev/null", "-e", close._SCRIPT], capture_output=True, text=True)
        self.assertNotIn("error", done.stderr.lower().replace("/dev/null", ""), done.stderr)


class CancelTest(unittest.TestCase):
    def test_the_list_is_what_was_measured(self):
        self.assertEqual(close.CANCELS, {"New Timeline Properties": "Create", "Preferences": "Save",
                                         "Project Settings": "Save", "Smart Bin": "Create"})

    def test_closed_when_the_window_shows_no_dialog(self):
        out, run, _ = _cancel(states=[_open("Preferences"), GONE])
        self.assertEqual((out["closed"], out["clicked"], out["error"]), (True, True, None))
        run.assert_called_once_with(close._SCRIPT, "4242", "Preferences", "Save")

    def test_a_title_off_the_list_runs_nothing(self):
        for title in ("Dialog", "preferences", "Preferences ", "Keyboard Customization", "Save Changes"):
            out, run, read = _cancel(title=title)
            self.assertEqual(out["code"], "DIALOG_NOT_KNOWN")
            run.assert_not_called()
            read.assert_not_called()

    def test_every_refusal_says_nothing_was_clicked(self):
        for answer, code in (("in_front", "RESOLVE_IN_FRONT"), ("no_window", "NO_WINDOW"), ("none", "NO_DIALOG"),
                             ("several", "DIALOG_NOT_KNOWN"), ("other\tQuit", "DIALOG_NOT_KNOWN"),
                             ("shape", "DIALOG_NOT_KNOWN")):
            out, _, read = _cancel(answer)
            self.assertEqual((out["closed"], out["clicked"], out["code"]), (False, False, code))
            read.assert_not_called()

    def test_still_open(self):
        out, _, _ = _cancel(states=[_open("Preferences")])
        self.assertEqual((out["closed"], out["code"]), (False, "DIALOG_STILL_OPEN"))
        self.assertIn("still open", out["error"])

    def test_a_dialog_that_follows_is_reported_and_not_clicked(self):
        out, run, _ = _cancel(states=[_open("Save Changes")])
        self.assertEqual((out["closed"], out["code"]), (False, "DIALOG_STILL_OPEN"))
        self.assertIn("Another dialog", out["error"])
        self.assertEqual(run.call_count, 1)

    def test_no_window_or_no_reading_is_not_closed(self):
        for state in ({"status": "ok", "windows": 0, "dialogs": []}, {"status": "unknown", "reason": "x"},
                      {"status": "unknown", "windows": 1}):
            out, _, _ = _cancel(states=[state])
            self.assertEqual((out["closed"], out["code"]), (False, "DIALOG_UNCONFIRMED"))

    def test_after_a_timeout_or_an_odd_answer_the_window_decides(self):
        late = subprocess.TimeoutExpired("osascript", 1)
        self.assertEqual(_cancel(raises=late)[0], {"closed": True, "clicked": None, "code": None, "error": None})
        self.assertFalse(_cancel(raises=late, states=[_open("Preferences")])[0]["closed"])
        self.assertIsNone(_cancel("", code=1, stderr="odd", states=[_open("Preferences")])[0]["clicked"])
        self.assertIsNone(_cancel("what", states=[_open("Preferences")])[0]["clicked"])

    def test_no_permission_no_osascript_or_no_single_resolve(self):
        self.assertIn("Accessibility", _cancel("", code=1, stderr="not allowed assistive access")[0]["error"])
        self.assertEqual(_cancel(raises=OSError("gone"))[0]["code"], "DIALOG_UNREADABLE")
        for pids in ((), (1, 2)):
            out, run, _ = _cancel(pids=pids)
            self.assertEqual(out["code"], "DIALOG_UNREADABLE")
            run.assert_not_called()


class ActionTest(unittest.TestCase):
    def call(self, params, answer=None, platform="darwin"):
        with mock.patch.object(server.sys, "platform", platform), \
                mock.patch.object(close, "cancel", return_value=answer) as cancel, \
                mock.patch.object(server, "get_resolve", side_effect=AssertionError("connected")):
            return server.resolve_control("close_dialog", params), cancel

    def test_closed(self):
        out, cancel = self.call({"title": "Preferences"}, {"closed": True, "clicked": True, "code": None, "error": None})
        self.assertTrue(out["closed"])
        cancel.assert_called_once_with("Preferences")

    def test_not_closed_is_an_error_with_what_is_open(self):
        out, _ = self.call({"title": "Preferences"}, {"closed": False, "clicked": True, "code": "DIALOG_STILL_OPEN",
                                                      "error": "x", "dialogs": [{"title": "Preferences"}]})
        self.assertEqual(out["error"]["code"], "DIALOG_STILL_OPEN")
        self.assertEqual(out["error"]["state"]["dialogs"], [{"title": "Preferences"}])

    def test_title_is_required_and_other_systems_are_refused(self):
        for params in ({}, {"title": ""}, {"title": 3}):
            out, cancel = self.call(params)
            self.assertEqual(out["error"]["code"], "INVALID_PARAMETER")
            cancel.assert_not_called()
        out, cancel = self.call({"title": "Preferences"}, platform="win32")
        self.assertEqual(out["error"]["code"], "UNSUPPORTED_PLATFORM")
        cancel.assert_not_called()

    def test_ui_state_and_close_dialog_share_one_list(self):
        self.assertIs(close.CANCELS, resolve_ui_state.CANCELS)


if __name__ == "__main__":
    unittest.main()
